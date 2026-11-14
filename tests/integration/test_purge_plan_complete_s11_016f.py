"""S11-016f: `dkms purge-plan` lists 100% of what an independent scan finds (DKMS-016).

The fixture is a RICH document built through the production code paths:

- the API (Starlette TestClient on ``create_app`` with the services built from settings): an
  upload with title, description, metadata and an external reference; the same upload replayed
  with its Idempotency-Key; a version append; a PATCH; a reindex; keyword searches; two
  collections (one TENANT-visible); relations in both directions with two other documents;
- the real worker services (``IndexingService`` and ``PublicationService``) for every job, the
  Stage 1 write shape for versions 2 and 3, and REFRESH_LEXICAL through the real scheduler;
- one FAILED generation: version 3's refresh has its artifact write refused, then the retry (due at
  once) publishes a copy;
- an orphan derived object (the F-08 crash window), an orphan original (no version row) and a
  deleted artifact (the versioned bucket keeps a noncurrent version and a delete marker).

Negative controls: a second document of the same tenant (unrelated, in the PRIVATE collection of the
document under test) and a document of another tenant. Neither may appear in the plan.

The expected set is computed WITHOUT the plan's code, SQL or builders:

(a) Database, as the owner. The scan reads ``information_schema`` (foreign keys paired by position,
    so composite keys are not cross-joined; primary keys; column types) and finds rows by four
    rules: the foreign-key walk from found owned rows; a uuid column equal to a found id (locators
    without an FK); a case-insensitive text search of every text, json, jsonb and uuid column for
    the found ids (locators outside the FK graph, such as audit metadata); one hop from the owned
    rows to their shared parents (collections, embedding profiles). A tenant column is never a
    locator, so tenant scoping is not assumed. Owned tables are those with a column named
    document_id, document_version_id, source_document_id, target_document_id or *generation_id,
    and the FK children of owned tables.
(b) Bucket, as a raw boto3 client. ``ListObjectVersions`` over the WHOLE bucket selects every key
    that contains the document, version or generation id, plus every object key stored in a found
    row. The scan records the current objects, the noncurrent versions and the delete markers.

Assertions are two-sided: nothing the independent scan finds is missing from the plan, and the plan
lists nothing the scan does not find.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import boto3
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from dkms.adapters.db.repositories import indexing as indexing_repository
from dkms.adapters.db.repositories.indexing import language_config_for
from dkms.adapters.storage.keys import derived_artifact_key, original_object_key
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.api.services import ServiceContainer
from dkms.cli.main import main
from dkms.cli.models import seed_profile
from dkms.config import EMBEDDING_MODEL_REVISION, Settings
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore, StorageUnavailable
from integration.conftest import drop_database, with_driver
from integration.helpers_indexing import Env, Staged
from integration.test_refresh_lexical_s11_014e3 import (
    LEGACY_INSERT_CHUNK_SQL,
    LEGACY_INSERT_GENERATION_SQL,
    VaryingEmbedder,
    _FaultyStore,
    _handler,
    _indexing,
    _queue,
    _run_once,
)

pytestmark = pytest.mark.integration

WORKER = "w-f16"
ALICE = "alice"
AUDIT_KEY = "f16-audit-hash-key-not-a-secret-0123456789"

# Distinctive values that must never reach the plan output (checked case-insensitively).
TITLE_MARK = "MARKER-TITLE-F16-7d41"
DESC_MARK = "MARKER-DESC-F16-2b9e"
FILE_MARK = "MARKER-FILE-F16-c35a"
META_MARK = "MARKER-META-F16-90fe"
REF_MARK = "MARKER-REF-F16-e718"
CHUNK_MARK = "MARKER-CHUNK-F16-4a06"
IDENT_TEXT = "GP 2026/0777"
MARKERS = (TITLE_MARK, DESC_MARK, FILE_MARK, META_MARK, REF_MARK, CHUNK_MARK, IDENT_TEXT)

BODY_1 = (
    f"# {TITLE_MARK}\n\nSolicitud {IDENT_TEXT} de permiso. {CHUNK_MARK} texto normativo.\n\n"
    "## Requisitos\n\nDocumentacion completa del expediente.\n"
).encode()
BODY_2 = (
    f"# Version dos\n\nSegundo texto con {IDENT_TEXT} y {CHUNK_MARK}.\n\n"
    "## Anexos\n\nSin cambios sustanciales.\n"
).encode()
BODY_3 = b"# Version tres\n\nTercer texto del expediente con permiso.\n"
PLAIN_BODY = b"# Documento\n\nTexto corto de un documento auxiliar.\n"
ORPHAN_JSON = b'{"orphan": true}'
STRAY = b"stray original bytes"

LOCATOR_COLUMNS = frozenset({"document_id", "document_version_id", "source_document_id"})
LOCATOR_SUFFIXES = ("generation_id", "target_document_id")
TEXT_TYPES = frozenset({"text", "character varying", "jsonb", "json", "uuid"})
OWNED_EXPECTED = frozenset(
    {
        "documents",
        "document_versions",
        "document_references",
        "upload_operations",
        "audit_events",
        "collection_documents",
        "processing_jobs",
        "index_generations",
        "extractions",
        "chunks",
        "chunk_embeddings",
        "chunk_identifiers",
        "generation_embedding_status",
        "document_relations",
    }
)
# (plan place, table, key columns). The plan reports these places with keys.
KEYED_PLACES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("documents", "documents", ("id",)),
    ("document_versions", "document_versions", ("id",)),
    ("extractions", "extractions", ("id",)),
    ("index_generations", "index_generations", ("id",)),
    (
        "generation_embedding_status",
        "generation_embedding_status",
        ("index_generation_id", "embedding_profile_id"),
    ),
    ("chunks", "chunks", ("id",)),
    ("chunk_embeddings", "chunk_embeddings", ("chunk_id", "embedding_profile_id")),
    ("upload_operations", "upload_operations", ("id",)),
    ("processing_jobs", "processing_jobs", ("id",)),
    ("document_relations", "document_relations", ("source_document_id", "target_document_id")),
    ("collection_documents", "collection_documents", ("collection_id",)),
)
AUDIT_UNATTRIBUTED_PLACE = "audit_events (document_id IS NULL)"
AUDIT_OTHER_DOCUMENT_PLACE = "audit_events (other document_id, names this document)"


# ---------------------------------------------------------------------------- the fixture


@dataclass(frozen=True)
class Fixture:
    """The ids of the world and the means to reach each store."""

    tenant: str
    other_tenant: str
    doc: UUID
    versions: tuple[UUID, UUID, UUID]
    neighbour: UUID  # doc -> neighbour, RELATED (the document is the source)
    incoming: UUID  # incoming -> doc, AMENDS (the document is the target)
    control: UUID  # same tenant, unrelated, in the PRIVATE collection of doc
    other_tenant_doc: UUID  # another tenant
    legacy_generation: UUID
    refresh_job: UUID
    orphan_derived_key: str
    orphan_original_key: str
    missing_key: str
    admin_dsn: str  # owner, plain libpq URI on the throwaway database
    runtime_dsn: str  # dkms_runtime, plain libpq URI on the throwaway database
    bucket: str
    settings: Settings  # S3 settings of the versioned bucket


def _headers(tenant: str, user: str) -> dict[str, str]:
    return {"X-User-Id": user, "X-Tenant-Id": tenant}


def _meta(title: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"title": title, "language": "es", "visibility": "PRIVATE"}
    body.update(extra)
    return body


def _upload(
    client: TestClient, tenant: str, key: str, filename: str, body: bytes, meta: dict[str, Any]
) -> dict[str, Any]:
    response = client.post(
        "/v1/documents",
        data={"metadata": json.dumps(meta)},
        files={"file": (filename, body, "text/plain")},
        headers={**_headers(tenant, ALICE), "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    result: dict[str, Any] = response.json()
    return result


def _append(
    client: TestClient, tenant: str, doc: UUID, expected: UUID, key: str, body: bytes
) -> dict[str, Any]:
    response = client.post(
        f"/v1/documents/{doc}/versions",
        data={"metadata": json.dumps({"expected_current_version_id": str(expected)})},
        files={"file": ("f16-append.txt", body, "text/plain")},
        headers={**_headers(tenant, ALICE), "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    result: dict[str, Any] = response.json()
    return result


def _post(client: TestClient, tenant: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, json=body, headers=_headers(tenant, ALICE))
    assert response.status_code in (200, 201), response.text
    result: dict[str, Any] = response.json()
    return result


def _claim(env: Env, job_id: str) -> Any:
    lease = env.queue.claim(WORKER, lease_seconds=300)
    assert lease is not None and str(lease.job_id) == job_id, (lease, job_id)
    return lease


def _index(env: Env, job_id: str) -> Staged:
    """The worker's staging and publication for the one due job (IndexingService, real parser)."""
    lease = _claim(env, job_id)
    receipt = env.service().stage(lease, lambda: False)
    staged = Staged(lease.job_id, lease, receipt)
    env.publish(staged)
    return staged


def _index_legacy(env: Env, job_id: str) -> Staged:
    """As `_index`, with the Stage 1 write shape, so that REFRESH_LEXICAL has work to do."""
    lease = _claim(env, job_id)
    with pytest.MonkeyPatch.context() as legacy:
        legacy.setattr(indexing_repository, "_INSERT_GENERATION_SQL", LEGACY_INSERT_GENERATION_SQL)
        legacy.setattr(indexing_repository, "_INSERT_CHUNK_SQL", LEGACY_INSERT_CHUNK_SQL)
        legacy.setattr(indexing_repository, "lexical_config_for", language_config_for)
        legacy.setattr(indexing_repository, "identifier_rows_for_batch", lambda **_: [])
        receipt = _indexing(env, VaryingEmbedder()).stage(lease, lambda: False)
    staged = Staged(lease.job_id, lease, receipt)
    env.publish(staged)
    return staged


def _refresh_job(env: Env, tenant: str, doc: UUID, version: UUID, source: UUID) -> UUID:
    """A due REFRESH_LEXICAL job for the version, carrying its source's pipeline fingerprint.

    The backfill gives a refresh job the fingerprint of the generation it copies; the refresh
    preflight refuses any other value (REFRESH_SOURCE_INVALID, ADR-014, S11-014e3).
    """
    fingerprint = env.scalar(
        "SELECT pipeline_fingerprint FROM index_generations WHERE id = :g", {"g": source}
    )
    job_id = uuid4()
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, "
                "kind, pipeline_fingerprint, run_key, status, attempts, max_attempts, "
                "next_attempt_at) VALUES (:id, :t, :d, :v, 'REFRESH_LEXICAL', :fp, :rk, "
                "'PENDING', 0, 5, now() - interval '1 second')"
            ),
            {"id": job_id, "t": tenant, "d": doc, "v": version, "fp": fingerprint, "rk": uuid4()},
        )
    return job_id


def _put(store: ObjectStore, key: str, data: bytes, content_type: str) -> None:
    store.put_stream(
        key,
        io.BytesIO(data),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type=content_type,
    )


def _build(
    engine: Engine, api_settings: Settings, store: ObjectStore, tenants: list[str]
) -> dict[str, Any]:
    """Create the rich world through the API and the real worker services; return its ids."""
    env = Env(engine, store)
    client = TestClient(create_app(api_settings, services=ServiceContainer(api_settings)))
    tenant, other_tenant = tenants
    ids: dict[str, Any] = {}

    # The document: one upload with every metadata kind, then the same request replayed.
    meta = _meta(
        TITLE_MARK,
        description=DESC_MARK,
        doc_type="PROCESS_GUIDE",
        metadata={"department": META_MARK},
        references=[{"ref_type": "PROCESS_DEFINITION", "ref_id": REF_MARK}],
    )
    first = _upload(client, tenant, "f16-main", f"{FILE_MARK}.txt", BODY_1, meta)
    replay = _upload(client, tenant, "f16-main", f"{FILE_MARK}.txt", BODY_1, meta)
    assert (replay["document_id"], replay["version_id"]) == (
        first["document_id"],
        first["version_id"],
    )
    doc = UUID(first["document_id"])
    v1 = UUID(first["version_id"])
    _index(env, first["job_id"])

    # The other documents: a neighbour and an incoming relation source (both of the tenant), a
    # control of the tenant, and one document of another tenant.
    def plain(key: str, tag: str, owner_tenant: str) -> UUID:
        body = _upload(client, owner_tenant, key, f"f16-{tag}.txt", PLAIN_BODY, _meta(f"Doc {tag}"))
        _index(env, body["job_id"])
        return UUID(body["document_id"])

    neighbour = plain("f16-neighbour", "neighbour", tenant)
    incoming = plain("f16-incoming", "incoming", tenant)
    control = plain("f16-control", "control", tenant)
    other_doc = plain("f16-other", "other", other_tenant)

    # Collections: one TENANT-visible (the document only), one PRIVATE (document and control).
    tenant_coll = _post(
        client, tenant, "/v1/collections", {"name": "Expedientes F16", "visibility": "TENANT"}
    )["id"]
    private_coll = _post(client, tenant, "/v1/collections", {"name": "Privada F16"})["id"]
    _post(client, tenant, f"/v1/collections/{tenant_coll}/documents", {"document_id": str(doc)})
    _post(client, tenant, f"/v1/collections/{private_coll}/documents", {"document_id": str(doc)})
    _post(
        client, tenant, f"/v1/collections/{private_coll}/documents", {"document_id": str(control)}
    )

    # Relations in both directions with two other documents.
    _post(
        client,
        tenant,
        f"/v1/documents/{doc}/relations",
        {"target_document_id": str(neighbour), "relation_type": "RELATED"},
    )
    _post(
        client,
        tenant,
        f"/v1/documents/{incoming}/relations",
        {"target_document_id": str(doc), "relation_type": "AMENDS"},
    )

    # Version 2: appended through the API, indexed with the Stage 1 shape, then copied by the
    # REFRESH_LEXICAL path (the real scheduler), which publishes a new active generation.
    second = _append(client, tenant, doc, v1, "f16-append-2", BODY_2)
    v2 = UUID(second["version_id"])
    legacy = _index_legacy(env, second["job_id"])
    legacy_generation = legacy.receipt.generation_id
    _refresh_job(env, tenant, doc, v2, legacy_generation)
    assert _run_once(env.queue, _handler(env)) is True
    copy_generation = env.version(v2)[1]
    assert copy_generation is not None and copy_generation != legacy_generation

    # Version 3: legacy shape; the first refresh's artifact write is refused (a FAILED generation);
    # the retry is due at once and publishes a copy.
    third = _append(client, tenant, doc, v2, "f16-append-3", BODY_3)
    v3 = UUID(third["version_id"])
    legacy_v3 = _index_legacy(env, third["job_id"])
    refresh_job = _refresh_job(env, tenant, doc, v3, legacy_v3.receipt.generation_id)
    refused = _FaultyStore(env.store, write_error=StorageUnavailable("write refused"))
    assert (
        _run_once(
            _queue(env, retry_now=True),
            _handler(env, queue=_queue(env, retry_now=True), store=refused),
        )
        is True
    )
    assert env.job(refresh_job)[0] == "RETRY_WAIT"
    failed = env.rows(
        "SELECT id FROM index_generations WHERE document_version_id = :v AND status = 'FAILED'",
        {"v": v3},
    )
    assert len(failed) == 1, failed
    assert (
        _run_once(_queue(env, retry_now=True), _handler(env, queue=_queue(env, retry_now=True)))
        is True
    )
    assert env.job(refresh_job)[0] == "SUCCEEDED"

    # A PATCH (validity dates, If-Match with the current revision), a reindex, two searches.
    revision = client.get(f"/v1/documents/{doc}", headers=_headers(tenant, ALICE)).json()
    patched = client.patch(
        f"/v1/documents/{doc}",
        json={"valid_from": "2026-01-01", "valid_to": "2030-12-31"},
        headers={**_headers(tenant, ALICE), "If-Match": f'"{revision["row_revision"]}"'},
    )
    assert patched.status_code == 200, patched.text
    reindex = client.post(
        f"/v1/documents/{doc}/versions/{v1}/reindex", json={}, headers=_headers(tenant, ALICE)
    )
    assert reindex.status_code == 202, reindex.text
    _index(env, reindex.json()["job_id"])
    hit = client.post(
        "/v1/knowledge/search",
        json={"query": "permiso", "mode": "keyword", "limit": 10},
        headers=_headers(tenant, ALICE),
    )
    assert hit.status_code == 200, hit.text
    miss = client.post(
        "/v1/knowledge/search",
        json={"query": "f16-no-such-term", "mode": "keyword", "limit": 10},
        headers=_headers(tenant, ALICE),
    )
    assert miss.status_code == 200, miss.text

    # Objects: an orphan derived object (no row), an orphan original (no version row), and the
    # legacy generation's extraction deleted after the refresh has read it.
    orphan_derived = derived_artifact_key(tenant, doc, v2, uuid4())
    orphan_original = original_object_key(tenant, doc, uuid4())
    _put(store, orphan_derived, ORPHAN_JSON, "application/json")
    _put(store, orphan_original, STRAY, "text/plain")
    missing = str(
        env.scalar(
            "SELECT structured_json_object_key FROM extractions WHERE index_generation_id = :g",
            {"g": legacy_generation},
        )
    )
    store.delete(missing)
    ids.update(
        tenant=tenant,
        other_tenant=other_tenant,
        doc=doc,
        versions=(v1, v2, v3),
        neighbour=neighbour,
        incoming=incoming,
        control=control,
        other_doc=other_doc,
        legacy_generation=legacy_generation,
        refresh_job=refresh_job,
        orphan_derived=orphan_derived,
        orphan_original=orphan_original,
        missing=missing,
    )
    return ids


def _raw_client(settings: Settings) -> Any:
    """A plain boto3 client, so the independent listing never goes through the adapter."""
    assert settings.s3_access_key_id is not None and settings.s3_secret_access_key is not None
    return boto3.session.Session().client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
    )


def _empty_bucket(client: Any, bucket: str) -> None:
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket):
        for item in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
            client.delete_object(Bucket=bucket, Key=item["Key"], VersionId=item["VersionId"])


@pytest.fixture(scope="module")
def fixture_world(
    migrated_db: Any,
    admin_dsn: str,
    runtime_base_dsn: str,
    s3_test_settings: Settings,
) -> Iterator[Fixture]:
    """One throwaway database and one versioned bucket for the module, built once."""
    database = f"dkms_t_f16_{uuid4().hex[:12]}"
    # A clone of the migrated template (head revision), owned by the migrator role.
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(database), sql.Identifier(migrated_db.name)
            )
        )
    admin = make_url(admin_dsn).set(database=database).render_as_string(hide_password=False)
    runtime = (
        make_url(runtime_base_dsn).set(database=database).render_as_string(hide_password=False)
    )
    bucket = f"dkms-f16-{uuid4().hex[:12]}"
    raw = _raw_client(s3_test_settings)
    raw.create_bucket(Bucket=bucket)
    raw.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    settings = s3_test_settings.model_copy(update={"s3_bucket": bucket})
    store = S3ObjectStore(settings)
    owner = create_engine(with_driver(admin))
    engine = create_engine(with_driver(runtime))
    try:
        tenants = [f"tenant-f16-{uuid4().hex[:10]}", f"tenant-f16-other-{uuid4().hex[:10]}"]
        for tenant in tenants:
            seed_profile(owner, tenant, EMBEDDING_MODEL_REVISION)
        api_settings = settings.model_copy(
            update={
                "database_url": SecretStr(with_driver(runtime)),
                "embedding_backend": "fake",
                "parser_backend": "text_only",
                "audit_hash_key": SecretStr(AUDIT_KEY),
            }
        )
        ids = _build(engine, api_settings, store, tenants)
        yield Fixture(
            tenant=ids["tenant"],
            other_tenant=ids["other_tenant"],
            doc=ids["doc"],
            versions=ids["versions"],
            neighbour=ids["neighbour"],
            incoming=ids["incoming"],
            control=ids["control"],
            other_tenant_doc=ids["other_doc"],
            legacy_generation=ids["legacy_generation"],
            refresh_job=ids["refresh_job"],
            orphan_derived_key=ids["orphan_derived"],
            orphan_original_key=ids["orphan_original"],
            missing_key=ids["missing"],
            admin_dsn=admin,
            runtime_dsn=runtime,
            bucket=bucket,
            settings=settings,
        )
    finally:
        engine.dispose()
        owner.dispose()
        _empty_bucket(raw, bucket)
        raw.delete_bucket(Bucket=bucket)
        drop_database(admin_dsn, database)


# ---------------------------------------------------------------------------- independent scan


@dataclass(frozen=True)
class Schema:
    tables: tuple[str, ...]
    columns: dict[str, tuple[tuple[str, str], ...]]
    pks: dict[str, tuple[str, ...]]
    fks: tuple[tuple[str, str, str, str], ...]  # (child, child column, parent, parent column)


@dataclass
class Scan:
    """What the independent scan found. ``rows`` are the owned or matched rows of each table."""

    rows: dict[str, dict[tuple[str, ...], dict[str, Any]]]
    how: dict[str, dict[tuple[str, ...], str]]
    shared: dict[str, dict[tuple[str, ...], dict[str, Any]]]
    ids: set[str]


def _connect(dsn: str) -> psycopg.Connection[Any]:
    return psycopg.connect(dsn, autocommit=True, connect_timeout=10)


def _read_schema(conn: psycopg.Connection[Any]) -> Schema:
    tables = tuple(
        str(row[0])
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1"
        ).fetchall()
    )
    columns: dict[str, list[tuple[str, str]]] = {table: [] for table in tables}
    for table, column, data_type in conn.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    ).fetchall():
        columns[str(table)].append((str(column), str(data_type)))
    pks: dict[str, list[str]] = {table: [] for table in tables}
    for table, column in conn.execute(
        "SELECT kcu.table_name, kcu.column_name FROM information_schema.table_constraints tc "
        "JOIN information_schema.key_column_usage kcu ON kcu.constraint_name = tc.constraint_name "
        "AND kcu.table_schema = tc.table_schema AND kcu.table_name = tc.table_name "
        "WHERE tc.constraint_type = 'PRIMARY KEY' AND tc.table_schema = 'public' "
        "ORDER BY 1, kcu.ordinal_position"
    ).fetchall():
        pks[str(table)].append(str(column))
    # Composite keys are paired by the position in the referenced unique constraint, so a
    # (tenant_id, document_id) foreign key yields one pair per column and never a cross product.
    fks = [
        (str(c), str(cc), str(p), str(pc))
        for c, cc, p, pc in conn.execute(
            "SELECT kc.table_name, kc.column_name, pc.table_name, pc.column_name "
            "FROM information_schema.referential_constraints rc "
            "JOIN information_schema.key_column_usage kc "
            "  ON kc.constraint_name = rc.constraint_name "
            " AND kc.constraint_schema = rc.constraint_schema "
            "JOIN information_schema.key_column_usage pc "
            "  ON pc.constraint_name = rc.unique_constraint_name "
            " AND pc.constraint_schema = rc.unique_constraint_schema "
            " AND pc.ordinal_position = kc.position_in_unique_constraint "
            "WHERE kc.table_schema = 'public' ORDER BY 1, 2"
        ).fetchall()
    ]
    assert all(pks[table] for table in tables), "every table must have a primary key"
    return Schema(
        tables=tables,
        columns={table: tuple(cols) for table, cols in columns.items()},
        pks={table: tuple(cols) for table, cols in pks.items()},
        fks=tuple(pair for pair in fks if "tenant_id" not in (pair[1], pair[3])),
    )


def _is_locator(column: str) -> bool:
    return column in LOCATOR_COLUMNS or column.endswith(LOCATOR_SUFFIXES)


def _owned_tables(schema: Schema) -> set[str]:
    owned = {"documents"}
    for table, columns in schema.columns.items():
        if any(_is_locator(name) for name, _ in columns):
            owned.add(table)
    changed = True
    while changed:
        changed = False
        for child, _, parent, _ in schema.fks:
            if parent in owned and child not in owned:
                owned.add(child)
                changed = True
    return owned


def _select_by(
    conn: psycopg.Connection[Any], table: str, column: str, values: list[str]
) -> list[dict[str, Any]]:
    query = sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE {}::text = ANY(%s)").format(
        sql.Identifier(table), sql.Identifier(column)
    )
    return [dict(row[0]) for row in conn.execute(query, (values,)).fetchall()]


def _search_text(
    conn: psycopg.Connection[Any], table: str, column: str, patterns: list[str]
) -> list[dict[str, Any]]:
    query = sql.SQL("SELECT to_jsonb(t) FROM {} t WHERE lower({}::text) LIKE ANY(%s)").format(
        sql.Identifier(table), sql.Identifier(column)
    )
    return [dict(row[0]) for row in conn.execute(query, (patterns,)).fetchall()]


def _scan_database(conn: psycopg.Connection[Any], schema: Schema, document: str) -> Scan:
    owned = _owned_tables(schema)
    rows: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {t: {} for t in schema.tables}
    how: dict[str, dict[tuple[str, ...], str]] = {t: {} for t in schema.tables}
    shared: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {t: {} for t in schema.tables}
    ids: set[str] = {document}

    def add(table: str, row: dict[str, Any], rule: str) -> bool:
        key = tuple(str(row[column]) for column in schema.pks[table])
        if key in rows[table]:
            return False
        rows[table][key] = row
        how[table][key] = rule
        return True

    changed = True
    while changed:
        changed = False
        # 1. Foreign-key walk from found owned parents to their owned children.
        for child, child_col, parent, parent_col in schema.fks:
            if child in owned and parent in owned:
                values = sorted(
                    {str(r[parent_col]) for r in rows[parent].values() if r.get(parent_col)}
                )
                if values:
                    for row in _select_by(conn, child, child_col, values):
                        changed |= add(child, row, f"fk {child}.{child_col}")
        # 2. Any uuid column of an owned table equal to a found id (locators without an FK).
        for table in sorted(owned):
            for column, data_type in schema.columns[table]:
                if data_type == "uuid":
                    for row in _select_by(conn, table, column, sorted(ids)):
                        changed |= add(table, row, f"uuid {table}.{column}")
        # 3. The ids of found owned rows are ids to look for.
        for table in sorted(owned):
            for row in rows[table].values():
                value = row.get("id")
                if value and str(value) not in ids:
                    ids.add(str(value))
                    changed = True
        # 4. Brute force: every text, json, jsonb and uuid column of every table, for every id.
        patterns = [f"%{value}%" for value in sorted(ids)]
        for table in schema.tables:
            for column, data_type in schema.columns[table]:
                if data_type in TEXT_TYPES:
                    for row in _search_text(conn, table, column, patterns):
                        changed |= add(table, row, f"text {table}.{column}")

    # 5. One hop from found owned rows to their shared parents (collections, profiles).
    for child, child_col, parent, parent_col in schema.fks:
        if child in owned and parent not in owned:
            values = sorted({str(r[child_col]) for r in rows[child].values() if r.get(child_col)})
            if values:
                for row in _select_by(conn, parent, parent_col, values):
                    key = tuple(str(row[column]) for column in schema.pks[parent])
                    shared[parent][key] = row
    return Scan(rows=rows, how=how, shared=shared, ids=ids)


def _bucket_scan(client: Any, bucket: str, ids: set[str], referenced: set[str]) -> dict[str, Any]:
    """Every key that contains an id, plus every referenced key, with its versions and markers."""
    latest: dict[str, bool] = {}
    noncurrent: set[tuple[str, str]] = set()
    markers: set[tuple[str, str]] = set()
    names: set[str] = set()
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket):
        for item in page.get("Versions", []):
            names.add(item["Key"])
            if item["IsLatest"]:
                latest[item["Key"]] = True
            else:
                noncurrent.add((item["Key"], item["VersionId"]))
        for item in page.get("DeleteMarkers", []):
            names.add(item["Key"])
            if item["IsLatest"]:
                latest[item["Key"]] = False
            markers.add((item["Key"], item["VersionId"]))
    matched = {name for name in names if any(value in name for value in ids)}
    keys = matched | referenced
    return {
        "keys": keys,
        "current": {key for key in keys if latest.get(key, False)},
        "noncurrent": {pair for pair in noncurrent if pair[0] in keys},
        "markers": {pair for pair in markers if pair[0] in keys},
    }


def _referenced_keys(scan: Scan) -> set[str]:
    found: set[str] = set()
    for table_rows in scan.rows.values():
        for row in table_rows.values():
            for value in row.values():
                if isinstance(value, str) and value.startswith(("originals/", "derived/")):
                    found.add(value)
    return found


@pytest.fixture(scope="module")
def independent(fixture_world: Fixture) -> Iterator[tuple[Schema, Scan]]:
    """The independent database scan, computed once for the module (owner connection)."""
    with _connect(fixture_world.admin_dsn) as conn:
        schema = _read_schema(conn)
        scan = _scan_database(conn, schema, str(fixture_world.doc))
    yield schema, scan


# ---------------------------------------------------------------------------- plan and checks


def _plan(world: Fixture, capsys: pytest.CaptureFixture[str], tenant: str, doc: UUID) -> Any:
    """The real CLI, with the runtime role and the versioned bucket. Returns (code, out, err)."""
    assert world.settings.s3_access_key_id and world.settings.s3_secret_access_key
    with pytest.MonkeyPatch.context() as env:
        env.setenv("DKMS_ENVIRONMENT", "test")
        env.setenv("DKMS_DATABASE_URL", with_driver(world.runtime_dsn))
        env.setenv("DKMS_S3_ENDPOINT_URL", str(world.settings.s3_endpoint_url))
        env.setenv("DKMS_S3_BUCKET", world.bucket)
        env.setenv("DKMS_S3_REGION", world.settings.s3_region)
        env.setenv("DKMS_S3_ACCESS_KEY_ID", world.settings.s3_access_key_id.get_secret_value())
        env.setenv(
            "DKMS_S3_SECRET_ACCESS_KEY", world.settings.s3_secret_access_key.get_secret_value()
        )
        code = main(["purge-plan", "--tenant-id", tenant, "--document-id", str(doc)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _place_index(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["place"]: entry for entry in report["places"]}


def _plan_keys(entry: dict[str, Any]) -> set[tuple[str, ...]]:
    return {tuple(key) for key in entry["keys"]}


def _database_diffs(report: dict[str, Any], world: Fixture, scan: Scan) -> dict[str, list[str]]:
    """Each row the scan finds that the plan does not list, and each the plan lists alone."""
    doc = str(world.doc)
    places = _place_index(report)
    diffs: dict[str, list[str]] = {}

    def compare(place: str, expected: set[tuple[str, ...]]) -> None:
        plan = _plan_keys(places[place])
        missing = sorted(expected - plan)
        extra = sorted(plan - expected)
        if missing:
            diffs.setdefault(place, []).append(f"found by the scan, not listed: {missing}")
        if extra:
            diffs.setdefault(place, []).append(f"listed, not found by the scan: {extra}")

    for place, table, columns in KEYED_PLACES:
        expected = {tuple(str(row[c]) for c in columns) for row in scan.rows[table].values()}
        compare(place, expected)
    collections: set[tuple[str, ...]] = {
        (str(row["id"]),) for row in scan.shared["collections"].values()
    }
    compare("collections", collections)

    # Audit rows. The rows whose document_id is this document are listed under "audit_events".
    # Rows of another document (or none) that name this one in their metadata or in
    # document_version_id are listed under the other-document place (F-30); the scan finds them
    # with the same rules, so both places are compared with the scan, in both directions.
    attributed = {
        (str(row["id"]),) for row in scan.rows["audit_events"].values() if row["document_id"] == doc
    }
    compare("audit_events", attributed)
    other_scan = {
        (str(row["id"]),) for row in scan.rows["audit_events"].values() if row["document_id"] != doc
    }
    other_plan = {(key[0],) for key in _plan_keys(places[AUDIT_OTHER_DOCUMENT_PLACE])}
    for missing in sorted(other_scan - other_plan):
        row = scan.rows["audit_events"][missing]
        how = scan.how["audit_events"][missing]
        diffs.setdefault("audit_events", []).append(
            f"found by the scan ({how}), not listed: audit row {missing[0]} "
            f"action={row['action']} document_id={row['document_id']} "
            f"metadata={json.dumps(row['metadata'], sort_keys=True)}"
        )
    for extra in sorted(other_plan - other_scan):
        diffs.setdefault(AUDIT_OTHER_DOCUMENT_PLACE, []).append(f"listed, not found: {extra}")

    # Count-only places (the plan withholds the keys of these rows).
    if int(places["document_references"]["count"]) != len(scan.rows["document_references"]):
        diffs.setdefault("document_references", []).append("count differs from the scan")
    chunk_rows = scan.rows["chunk_identifiers"]
    if int(places["chunk_identifiers"]["count"]) != len(chunk_rows):
        diffs.setdefault("chunk_identifiers", []).append("row count differs from the scan")
    chunk_ids = {(str(row["chunk_id"]),) for row in chunk_rows.values()}
    if _plan_keys(places["chunk_identifiers"]) != chunk_ids:
        diffs.setdefault("chunk_identifiers", []).append("chunk ids differ from the scan")
    return diffs


def test_the_scan_covers_the_seventeen_tables_and_the_owned_set(
    independent: tuple[Schema, Scan],
) -> None:
    schema, _ = independent
    assert len(schema.tables) == 17
    owned = _owned_tables(schema)
    assert owned == OWNED_EXPECTED
    assert not owned & {"collections", "embedding_profiles", "alembic_version"}


def test_the_fixture_has_the_shapes_the_plan_must_cover(
    fixture_world: Fixture, independent: tuple[Schema, Scan]
) -> None:
    _, scan = independent
    doc = str(fixture_world.doc)
    assert len(scan.rows["document_versions"]) == 3
    statuses = [str(g["status"]) for g in scan.rows["index_generations"].values()]
    assert statuses.count("FAILED") == 1
    assert statuses.count("READY") >= 4
    assert len(scan.rows["collection_documents"]) == 2
    visibility = sorted(str(r["visibility"]) for r in scan.shared["collections"].values())
    assert visibility == ["PRIVATE", "TENANT"]
    relations = {
        (str(r["source_document_id"]), str(r["target_document_id"]))
        for r in scan.rows["document_relations"].values()
    }
    assert relations == {
        (doc, str(fixture_world.neighbour)),
        (str(fixture_world.incoming), doc),
    }
    assert len(scan.rows["document_references"]) == 1
    # The upload and the two version appends each commit one operation; the replay adds none.
    statuses = [str(u["status"]) for u in scan.rows["upload_operations"].values()]
    assert statuses == ["COMMITTED"] * 3, statuses
    actions = {str(r["action"]) for r in scan.rows["audit_events"].values()}
    assert {"DOCUMENT_CREATED", "REINDEX_REQUESTED", "DOCUMENT_RELATION_ADDED"} <= actions
    kinds = {str(j["kind"]) for j in scan.rows["processing_jobs"].values()}
    assert {"INDEX_VERSION", "REFRESH_LEXICAL", "REINDEX_VERSION"} <= kinds
    with _connect(fixture_world.admin_dsn) as conn:
        found = conn.execute(
            "SELECT count(*) FROM documents WHERE id IN (%s, %s)",
            (str(fixture_world.control), str(fixture_world.other_tenant_doc)),
        ).fetchone()
    assert found == (2,), "the negative controls must exist, or their absence proves nothing"


def test_plan_lists_every_database_row_the_independent_scan_finds(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scan = independent
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    diffs = _database_diffs(json.loads(out), fixture_world, scan)
    detail = "\n".join(f"  {place}: {'; '.join(lines)}" for place, lines in sorted(diffs.items()))
    assert diffs == {}, "purge-plan does not match the independent database scan:\n" + detail


def test_plan_counts_match_the_scan_for_every_place_except_audit(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scan = independent
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    places = _place_index(json.loads(out))
    for place, table, _ in KEYED_PLACES:
        assert places[place]["count"] == len(scan.rows[table]), place
    assert places["collections"]["count"] == len(scan.shared["collections"])
    assert places["embedding_profiles"]["count"] is None
    assert places["alembic_version"]["count"] is None
    assert scan.rows["alembic_version"] == {}
    assert scan.rows["embedding_profiles"] == {}
    # The embedding profile is shared configuration: another document of the tenant uses it too.
    with _connect(fixture_world.admin_dsn) as conn:
        for (profile_id,) in [key for key in scan.shared["embedding_profiles"]]:
            others = conn.execute(
                "SELECT count(*) FROM index_generations WHERE embedding_profile_id = %s "
                "AND document_id <> %s",
                (profile_id, str(fixture_world.doc)),
            ).fetchone()
            assert others is not None and others[0] > 0, "the profile is not shared"


def test_every_independent_database_hit_has_a_verdict_in_the_plan(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scan = independent
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    places = _place_index(json.loads(out))
    table_to_place = {table: place for place, table, _ in KEYED_PLACES}
    table_to_place.update(
        {
            "audit_events": "audit_events",
            "document_references": "document_references",
            "chunk_identifiers": "chunk_identifiers",
        }
    )
    for table, rows in scan.rows.items():
        if rows:
            place = table_to_place[table]
            assert place in places, table
            assert places[place]["verdict"] in {"DELETE", "REDACT", "KEEP", "UNLOCATABLE"}, table


def test_the_unattributed_audit_count_is_the_tenant_wide_null_count(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The plan counts audit rows with no document_id for the whole tenant (F-13), not per doc."""
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    unattributed = _place_index(json.loads(out))[AUDIT_UNATTRIBUTED_PLACE]
    with _connect(fixture_world.admin_dsn) as conn:
        row = conn.execute(
            "SELECT count(*) FROM audit_events WHERE tenant_id = %s AND document_id IS NULL",
            (fixture_world.tenant,),
        ).fetchone()
    assert row is not None and unattributed["count"] == row[0] and row[0] > 0
    assert unattributed["verdict"] == "UNLOCATABLE"


def _object_diffs(
    objects: dict[str, Any], expected: dict[str, Any], referenced: set[str]
) -> list[str]:
    """Object keys and versions the plan and the bucket scan disagree on. Empty when equal."""

    def keys(section: str) -> set[str]:
        return {entry["key"] for entry in objects[section] if entry["key"] is not None}

    present = expected["current"]
    diffs: list[str] = []
    if objects["versions"]["status"] != "enumerated":
        diffs.append("versions are not enumerated")
    checks = {
        "found": (keys("found"), referenced & present),
        "missing": (keys("missing"), referenced - present),
        "orphans": (keys("orphans"), (expected["keys"] & present) - referenced),
    }
    for name, (plan, scan) in checks.items():
        if plan != scan:
            diffs.append(
                f"{name}: plan-only {sorted(plan - scan)}, scan-only {sorted(scan - plan)}"
            )
    noncurrent = {(e["key"], e["version_id"]) for e in objects["versions"]["noncurrent"]}
    markers = {(e["key"], e["version_id"]) for e in objects["versions"]["delete_markers"]}
    if noncurrent != expected["noncurrent"]:
        diffs.append("noncurrent versions differ")
    if markers != expected["markers"]:
        diffs.append("delete markers differ")
    for section in ("found", "missing", "orphans"):
        if not all(entry["canonical"] for entry in objects[section]):
            diffs.append(f"a key in {section} is withheld as not canonical")
    return diffs


def test_plan_objects_equal_the_independent_bucket_scan(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scan = independent
    ids = {str(fixture_world.doc)}
    ids |= {str(key[0]) for key in scan.rows["document_versions"]}
    ids |= {str(key[0]) for key in scan.rows["index_generations"]}
    referenced = _referenced_keys(scan)
    expected = _bucket_scan(
        _raw_client(fixture_world.settings), fixture_world.bucket, ids, referenced
    )
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    objects = json.loads(out)["objects"]
    assert _object_diffs(objects, expected, referenced) == []
    # The fixture's own promises: the stray objects and the deleted artifact.
    listed = {entry["key"] for entry in objects["orphans"]}
    assert fixture_world.orphan_derived_key in listed
    assert fixture_world.orphan_original_key in listed
    assert fixture_world.missing_key in {entry["key"] for entry in objects["missing"]}
    assert any(e["key"] == fixture_world.missing_key for e in objects["versions"]["delete_markers"])


def test_the_comparators_fail_on_a_planted_difference(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Positive control: each comparator must report a row the plan drops or invents."""
    _, scan = independent
    ids = {str(fixture_world.doc)}
    ids |= {str(key[0]) for key in scan.rows["document_versions"]}
    ids |= {str(key[0]) for key in scan.rows["index_generations"]}
    referenced = _referenced_keys(scan)
    expected = _bucket_scan(
        _raw_client(fixture_world.settings), fixture_world.bucket, ids, referenced
    )
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    baseline = _database_diffs(json.loads(out), fixture_world, scan)

    dropped = json.loads(out)
    relations = next(p for p in dropped["places"] if p["place"] == "document_relations")
    relations["keys"] = relations["keys"][1:]
    assert "document_relations" in _database_diffs(dropped, fixture_world, scan)
    assert "document_relations" not in baseline

    invented = json.loads(out)
    chunks = next(p for p in invented["places"] if p["place"] == "chunks")
    chunks["keys"] = [*chunks["keys"], ["00000000-0000-4000-8000-000000000000"]]
    assert "chunks" in _database_diffs(invented, fixture_world, scan)
    assert "chunks" not in baseline

    objects = json.loads(out)["objects"]
    assert _object_diffs(objects, expected, referenced) == []
    objects["orphans"] = objects["orphans"][1:]
    assert any("orphans" in d for d in _object_diffs(objects, expected, referenced))
    objects = json.loads(out)["objects"]
    objects["versions"]["delete_markers"] = []
    assert _object_diffs(objects, expected, referenced) != []


def test_negative_controls_are_absent_from_the_plan(
    fixture_world: Fixture,
    independent: tuple[Schema, Scan],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scan = independent
    client = _raw_client(fixture_world.settings)
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    controls = [str(fixture_world.control), str(fixture_world.other_tenant_doc)]
    for control in controls:
        keys_of_control = [
            item["Key"]
            for page in client.get_paginator("list_object_versions").paginate(
                Bucket=fixture_world.bucket
            )
            for item in page.get("Versions", [])
            if control in item["Key"]
        ]
        assert keys_of_control, "the control has no object (the check would be vacuous)"
        assert control not in out, "a control document appears in the plan"
        assert not [k for k in keys_of_control if k in out], "a control object appears in the plan"
    assert fixture_world.other_tenant not in out
    for table_rows in scan.rows.values():
        for row in table_rows.values():
            assert not {str(v) for v in row.values() if v} & set(controls)


def test_plan_output_contains_no_fixture_content(
    fixture_world: Fixture, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _plan(fixture_world, capsys, fixture_world.tenant, fixture_world.doc)
    assert code == 0, err
    lowered = (out + err).lower()
    for marker in MARKERS:
        assert marker.lower() not in lowered, marker
    assert json.loads(out)["tenant_id"] == fixture_world.tenant
