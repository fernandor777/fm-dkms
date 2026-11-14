"""S11-016d: `python -m dkms.cli purge-plan` on real PostgreSQL (dkms_runtime) and the S3 emulator.

The fixture document (tenant T) is built through the real services and the real refresh path:

- a completed idempotent upload (version 1, the same request replayed once);
- version 2, staged with the Stage 1 write shape and then refreshed by REFRESH_LEXICAL, so the
  document has two READY generations of version 2 and one active copy;
- a collection membership, relations in both directions, an external reference;
- a search audit row (document_id NULL), which the plan must report as UNLOCATABLE;
- an orphan derived object written with no row (the F-08 crash window) and an orphan original with
  no version row;
- a missing derived object (deleted after the refresh). The bucket is versioned, so the delete
  leaves a noncurrent version and a delete marker, and the plan must list both.

The checks do not reuse the plan's own queries for their expectations. They count and list through
the owner connection and through a raw boto3 listing, with the tenant hash computed here. Every
marker value planted in the fixture must be absent from stdout and stderr.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import boto3
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import Engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import derived_artifact_key, original_object_key
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.application.audit_recorder import AuditRecorder
from dkms.application.document_service import DocumentService
from dkms.application.purge_plan import (
    DATABASE_RULES,
    VERDICTS,
    PurgePlanService,
    read_only_session,
)
from dkms.cli.main import main
from dkms.cli.purge_plan import NOT_FOUND_MESSAGE
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.documents import ValidatedUpload
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, Staged, db_engine  # noqa: F401
from integration.test_refresh_lexical_s11_014e3 import (  # noqa: F401
    REFRESH,
    _handler,
    _run_once,
    _stage_legacy,
)

pytestmark = pytest.mark.integration

ALICE = "alice"
TITLE_MARK = "MARKER-TITLE-5b2e"
FILE_MARK = "MARKER-FILE-9c1d"
META_MARK = "MARKER-META-3f7a"
DESC_MARK = "MARKER-DESC-8e04"
REF_MARK = "MARKER-REF-PERSON-4c2e"
CHUNK_MARK = "MARKER-CHUNK-61aa"
IDENT_TEXT = "GP 2026/0142"
IDENT_NORM = "GP20260142"
MARKERS = (
    TITLE_MARK,
    FILE_MARK,
    META_MARK,
    DESC_MARK,
    REF_MARK,
    CHUNK_MARK,
    IDENT_TEXT,
    IDENT_NORM,
)

BODY_1 = (
    f"# {TITLE_MARK}\n\nSolicitud {IDENT_TEXT} de permiso. {CHUNK_MARK} texto normativo.\n\n"
    "## Requisitos\n\nDocumentacion completa del expediente.\n"
).encode()
BODY_2 = (
    f"# Version dos\n\nSegundo texto con {IDENT_TEXT} y {CHUNK_MARK}.\n\n"
    "## Anexos\n\nSin cambios sustanciales.\n"
).encode()
ORPHAN_JSON = b'{"orphan": true}'
STRAY = b"stray original bytes"


# ---------------------------------------------------------------------------- bucket and DB helpers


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


def _bucket_state(client: Any, bucket: str) -> list[tuple[Any, ...]]:
    """Every version and delete marker of every key, with ETags: the byte-level bucket state."""
    rows: list[tuple[Any, ...]] = []
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket):
        for item in page.get("Versions", []):
            rows.append(
                (
                    "version",
                    item["Key"],
                    item["VersionId"],
                    item["IsLatest"],
                    item["ETag"],
                    item["Size"],
                )
            )
        for item in page.get("DeleteMarkers", []):
            rows.append(("marker", item["Key"], item["VersionId"], item["IsLatest"]))
    return sorted(rows)


def _owner(admin_dsn: str, database: str) -> psycopg.Connection[Any]:
    url = make_url(admin_dsn).set(database=database).render_as_string(hide_password=False)
    return psycopg.connect(url, autocommit=True)


def _database_state(admin_dsn: str, database: str) -> dict[str, tuple[int, str]]:
    """Per public table: row count and an MD5 over every row's text. Equal means byte-identical."""
    state: dict[str, tuple[int, str]] = {}
    with _owner(admin_dsn, database) as conn:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
            ).fetchall()
        ]
        for table in tables:
            count, digest = conn.execute(
                sql.SQL(
                    "SELECT count(*), md5(coalesce(string_agg(t::text, E'\\n' "
                    "ORDER BY t::text), '')) FROM {} t"
                ).format(sql.Identifier(table))
            ).fetchone()
            state[table] = (int(count), str(digest))
    return state


def _scalar(admin_dsn: str, database: str, statement: str, params: tuple[Any, ...]) -> Any:
    with _owner(admin_dsn, database) as conn:
        return conn.execute(statement, params).fetchone()[0]


def _keys(admin_dsn: str, database: str, statement: str, params: tuple[Any, ...]) -> set[str]:
    with _owner(admin_dsn, database) as conn:
        return {str(row[0]) for row in conn.execute(statement, params).fetchall()}


@pytest.fixture
def plan_bucket(s3_test_settings: Settings) -> Iterator[str]:
    """A dedicated bucket with versioning enabled, removed after the test."""
    name = f"dkms-plan-{uuid4().hex[:12]}"
    client = _raw_client(s3_test_settings)
    client.create_bucket(Bucket=name)
    client.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    try:
        yield name
    finally:
        _empty_bucket(client, name)
        client.delete_bucket(Bucket=name)


def _empty_bucket(client: Any, bucket: str) -> None:
    for item in _bucket_state(client, bucket):
        client.delete_object(Bucket=bucket, Key=item[1], VersionId=item[2])


@pytest.fixture
def versioned_settings(s3_test_settings: Settings, plan_bucket: str) -> Settings:
    return s3_test_settings.model_copy(update={"s3_bucket": plan_bucket})


@pytest.fixture
def store(versioned_settings: Settings) -> ObjectStore:
    return S3ObjectStore(versioned_settings)


@pytest.fixture
def cli_env(
    db_engine: Engine,  # noqa: F811
    versioned_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Engine]:
    """Environment for `dkms.cli.main` only: runtime DSN and the versioned plan bucket."""
    assert versioned_settings.s3_access_key_id is not None
    assert versioned_settings.s3_secret_access_key is not None
    monkeypatch.setenv("DKMS_ENVIRONMENT", "test")
    monkeypatch.setenv("DKMS_DATABASE_URL", db_engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("DKMS_S3_ENDPOINT_URL", str(versioned_settings.s3_endpoint_url))
    monkeypatch.setenv("DKMS_S3_BUCKET", str(versioned_settings.s3_bucket))
    monkeypatch.setenv("DKMS_S3_REGION", versioned_settings.s3_region)
    monkeypatch.setenv(
        "DKMS_S3_ACCESS_KEY_ID", versioned_settings.s3_access_key_id.get_secret_value()
    )
    monkeypatch.setenv(
        "DKMS_S3_SECRET_ACCESS_KEY", versioned_settings.s3_secret_access_key.get_secret_value()
    )
    yield db_engine


# ---------------------------------------------------------------------------- the fixture world


@dataclass
class World:
    env: Env
    tenant: str
    other_tenant: str
    doc: Doc
    doc_id: UUID
    neighbour: Doc
    other_doc_id: UUID
    v1: UUID
    v2: UUID
    legacy_generation: UUID
    copy_generation: UUID
    collection_id: UUID
    orphan_derived_key: str
    orphan_original_key: str
    missing_key: str


def _build_world(
    db_engine: Engine,  # noqa: F811
    store: ObjectStore,
    tmp_path: Path,
) -> World:
    env = Env(db_engine, store)
    tenant = f"tenant-plan-{uuid4().hex[:10]}"
    other_tenant = f"tenant-other-{uuid4().hex[:10]}"

    # A second document in the same tenant: the relation's other end and a neighbour for isolation.
    neighbour = env.new_document(tenant=tenant, owner=ALICE, title="Vecino")
    other = env.new_document(tenant=other_tenant, owner=ALICE, title="Otro inquilino")

    # Version 1: a completed idempotent upload, replayed once with the same key.
    payload = BODY_1
    path = tmp_path / f"{uuid4().hex}.bin"
    path.write_bytes(payload)
    upload = ValidatedUpload(
        local_path=path,
        original_filename=f"{FILE_MARK}.md",
        mime_type="text/markdown",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    command = factories.make_create_document_command(
        title=TITLE_MARK,
        description=DESC_MARK,
        doc_type="PROCESS_GUIDE",
        language="es",
        metadata={"department": META_MARK},
        references=(
            factories.make_external_reference(ref_type="PROCESS_DEFINITION", ref_id=REF_MARK),
        ),
        collection_ids=(),
    )
    identity = factories.make_identity(tenant, factories.USER_ALICE)
    service = DocumentService(build_sessionmaker(db_engine), store, env.settings)
    key = f"plan-{uuid4().hex[:12]}"
    accepted = service.accept_initial_upload(identity, command, upload, key)
    replay = service.accept_initial_upload(identity, command, upload, key)
    assert replay.replayed is True
    assert (replay.document_id, replay.version_id) == (accepted.document_id, accepted.version_id)

    doc = Doc(tenant, accepted.document_id, neighbour.profile_id, [accepted.version_id])
    lease = env.queue.claim("w-plan", lease_seconds=300)
    assert lease is not None and lease.job_id == accepted.job_id
    receipt = env.service().stage(lease, lambda: False)
    env.publish(Staged(accepted.job_id, lease, receipt))

    # Version 2: staged in the Stage 1 shape, then copied by the REFRESH_LEXICAL path.
    v2 = env.add_version(doc, data=BODY_2)
    # _stage_legacy calls monkeypatch.undo(), which would also undo the DKMS_* environment that
    # cli_env set. It gets its own context, so the CLI environment of the test is untouched.
    with pytest.MonkeyPatch.context() as legacy:
        staged_v2 = _stage_legacy(env, legacy, doc, v2)
    legacy_generation = staged_v2.receipt.generation_id
    env.add_job(doc, v2, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True
    copy_generation = env.version(v2)[1]
    assert copy_generation is not None and copy_generation != legacy_generation

    # Collection membership, and relations in both directions.
    collection_id = uuid4()
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO collections (id, tenant_id, owner_user_id, name, created_by) "
                "VALUES (:id, :t, 'alice', 'Expedientes 2026', 'alice')"
            ),
            {"id": collection_id, "t": tenant},
        )
        conn.execute(
            text(
                "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by)"
                " VALUES (:t, :c, :d, 'alice')"
            ),
            {"t": tenant, "c": collection_id, "d": doc.document_id},
        )
        conn.execute(
            text(
                "INSERT INTO document_relations (tenant_id, source_document_id, "
                "target_document_id, relation_type, created_by) "
                "VALUES (:t, :s, :g, 'RELATED', 'alice'), (:t, :g, :s, 'AMENDS', 'alice')"
            ),
            {"t": tenant, "s": doc.document_id, "g": neighbour.document_id},
        )

    # A search row carries no document ID. It is counted as UNLOCATABLE, never attributed.
    recorder = AuditRecorder(build_sessionmaker(db_engine))
    recorder.record_search(
        identity,
        mode="keyword",
        limit=10,
        result_count=1,
        outcome=audit.SUCCESS,
        outcome_code="OK",
        query_len=18,
        query_hash=None,
        filter_counts={},
    )

    # Orphans: an object with no row (the F-08 crash window), and a stray original.
    orphan_derived_key = derived_artifact_key(tenant, doc.document_id, v2, uuid4())
    store.put_stream(
        orphan_derived_key,
        io.BytesIO(ORPHAN_JSON),
        size_bytes=len(ORPHAN_JSON),
        sha256=hashlib.sha256(ORPHAN_JSON).hexdigest(),
        content_type="application/json",
    )
    orphan_original_key = original_object_key(tenant, doc.document_id, uuid4())
    store.put_stream(
        orphan_original_key,
        io.BytesIO(STRAY),
        size_bytes=len(STRAY),
        sha256=hashlib.sha256(STRAY).hexdigest(),
        content_type="text/plain",
    )

    # Missing: the legacy generation's artifact is deleted (versioned bucket: a delete marker).
    with env.engine.connect() as conn:
        missing_key = str(
            conn.execute(
                text(
                    "SELECT structured_json_object_key FROM extractions "
                    "WHERE index_generation_id = :g"
                ),
                {"g": legacy_generation},
            ).scalar_one()
        )
    store.delete(missing_key)

    return World(
        env=env,
        tenant=tenant,
        other_tenant=other_tenant,
        doc=doc,
        doc_id=doc.document_id,
        neighbour=neighbour,
        other_doc_id=other.document_id,
        v1=accepted.version_id,
        v2=v2,
        legacy_generation=legacy_generation,
        copy_generation=copy_generation,
        collection_id=collection_id,
        orphan_derived_key=orphan_derived_key,
        orphan_original_key=orphan_original_key,
        missing_key=missing_key,
    )


@pytest.fixture
def world(
    db_engine: Engine,  # noqa: F811
    store: ObjectStore,
    tmp_path: Path,
) -> World:
    return _build_world(db_engine, store, tmp_path)


def _plan(
    capsys: pytest.CaptureFixture[str], tenant: str, document_id: UUID
) -> tuple[int, dict[str, Any] | None, str, str]:
    code = main(["purge-plan", "--tenant-id", tenant, "--document-id", str(document_id)])
    captured = capsys.readouterr()
    report = json.loads(captured.out) if captured.out else None
    return code, report, captured.out, captured.err


def _places(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["place"]: entry for entry in report["places"]}


# ---------------------------------------------------------------------------- the plan


def test_plan_lists_every_artifact_and_object_of_the_fixture_document(
    cli_env: Engine,
    admin_dsn: str,
    versioned_settings: Settings,
    plan_bucket: str,
    world: World,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = cli_env.url.database or ""
    code, report, out, err = _plan(capsys, world.tenant, world.doc_id)
    assert code == 0, err
    assert report is not None
    assert report["schema_version"] == 1
    assert report["blocked_by_legal_hold"] is False
    assert report["purge_state"] is None
    places = _places(report)
    assert set(places) == {rule.place for rule in DATABASE_RULES}
    assert all(entry["verdict"] in VERDICTS for entry in places.values())

    # Every count equals the owner's count of the same rows (no plan query is reused here).
    doc = str(world.doc_id)
    count_sql = {
        "documents": "SELECT count(*) FROM documents WHERE id = %s",
        "document_versions": "SELECT count(*) FROM document_versions WHERE document_id = %s",
        "extractions": "SELECT count(*) FROM extractions WHERE document_id = %s",
        "index_generations": "SELECT count(*) FROM index_generations WHERE document_id = %s",
        "generation_embedding_status": (
            "SELECT count(*) FROM generation_embedding_status g JOIN index_generations i "
            "ON i.id = g.index_generation_id WHERE i.document_id = %s"
        ),
        "chunks": "SELECT count(*) FROM chunks WHERE document_id = %s",
        "chunk_embeddings": (
            "SELECT count(*) FROM chunk_embeddings e JOIN chunks c ON c.id = e.chunk_id "
            "WHERE c.document_id = %s"
        ),
        "chunk_identifiers": (
            "SELECT count(*) FROM chunk_identifiers i JOIN chunks c ON c.id = i.chunk_id "
            "WHERE c.document_id = %s"
        ),
        "document_references": "SELECT count(*) FROM document_references WHERE document_id = %s",
        "upload_operations": "SELECT count(*) FROM upload_operations WHERE document_id = %s",
        "audit_events": "SELECT count(*) FROM audit_events WHERE document_id = %s",
        "collection_documents": "SELECT count(*) FROM collection_documents WHERE document_id = %s",
        "processing_jobs": "SELECT count(*) FROM processing_jobs WHERE document_id = %s",
        "document_relations": (
            "SELECT count(*) FROM document_relations "
            "WHERE source_document_id = %s OR target_document_id = %s"
        ),
    }
    for place, statement in count_sql.items():
        params: tuple[Any, ...] = (doc, doc) if place == "document_relations" else (doc,)
        expected = _scalar(admin_dsn, database, statement, params)
        assert places[place]["count"] == expected, place

    assert places["document_versions"]["count"] == 2
    assert places["index_generations"]["count"] == 3
    assert places["index_generations"]["details"]["by_status"] == {"READY": 3}
    assert places["upload_operations"]["details"]["by_status"] == {"COMMITTED": 1}
    assert places["processing_jobs"]["count"] == 3  # upload, legacy stage, refresh
    assert places["document_relations"]["details"] == {"as_source": 1, "as_target": 1}
    assert places["collections"]["keys"] == [[str(world.collection_id)]]
    assert places["collection_documents"]["keys"] == [[str(world.collection_id)]]
    assert places["document_references"]["count"] == 1
    assert places["document_references"]["keys"] == []
    assert places["chunk_identifiers"]["count"] > 0
    assert "PERMIT_CASE" in places["chunk_identifiers"]["details"]["by_identifier_kind"]
    assert places["chunks"]["count"] > 0
    assert places["alembic_version"]["count"] is None
    assert places["embedding_profiles"]["count"] is None

    unlocatable = places["audit_events (document_id IS NULL)"]
    assert unlocatable["verdict"] == "UNLOCATABLE"
    assert unlocatable["details"]["by_action"].get("SEARCH_EXECUTED", 0) >= 1
    assert "F-13" in unlocatable["reason"]
    assert places["audit_events"]["details"]["by_action"].get("DOCUMENT_CREATED", 0) >= 1

    # Relations in both directions: the document as source and as target.
    rows = places["document_relations"]["keys"]
    assert [str(world.doc_id), str(world.neighbour.document_id)] in rows
    assert [str(world.neighbour.document_id), str(world.doc_id)] in rows

    # Every key the database stores for the document, and the object listing, agree with an
    # independent scan of the bucket (tenant hash computed here, not by the builders).
    _assert_objects_match_independent_scan(
        report, world, admin_dsn, database, _raw_client(versioned_settings), plan_bucket
    )

    # Nothing from the fixture's content, names or identifiers reaches stdout or stderr.
    for marker in MARKERS:
        assert marker not in out
        assert marker not in err
    assert report["tenant_id"] == world.tenant


def _assert_objects_match_independent_scan(
    report: dict[str, Any],
    world: World,
    admin_dsn: str,
    database: str,
    client: Any,
    bucket: str,
) -> None:
    tenant_hash = hashlib.sha256(world.tenant.encode("utf-8")).hexdigest()
    prefixes = (
        f"originals/{tenant_hash}/{world.doc_id}/",
        f"derived/{tenant_hash}/{world.doc_id}/",
    )
    doc = str(world.doc_id)
    referenced = _keys(
        admin_dsn,
        database,
        "SELECT object_key FROM document_versions WHERE document_id = %s "
        "UNION SELECT object_key FROM upload_operations WHERE document_id = %s "
        "UNION SELECT structured_json_object_key FROM extractions WHERE document_id = %s",
        (doc, doc, doc),
    )
    current: set[str] = set()
    versions: set[tuple[str, str]] = set()
    markers: set[tuple[str, str]] = set()
    for prefix in prefixes:
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            current.update(item["Key"] for item in page.get("Contents", []))
        for page in client.get_paginator("list_object_versions").paginate(
            Bucket=bucket, Prefix=prefix
        ):
            for item in page.get("Versions", []):
                if not item["IsLatest"]:
                    versions.add((item["Key"], item["VersionId"]))
            for item in page.get("DeleteMarkers", []):
                markers.add((item["Key"], item["VersionId"]))

    expected_found = {key for key in referenced if key in current}
    expected_missing = {key for key in referenced if key not in current}
    expected_orphans = current - referenced
    objects = report["objects"]
    plan_found = {entry["key"] for entry in objects["found"] if entry["key"] is not None}
    plan_missing = {entry["key"] for entry in objects["missing"] if entry["key"] is not None}
    plan_orphans = {entry["key"] for entry in objects["orphans"] if entry["key"] is not None}
    assert plan_found == expected_found
    assert plan_missing == expected_missing
    assert plan_orphans == expected_orphans
    assert world.orphan_derived_key in plan_orphans
    assert world.orphan_original_key in plan_orphans
    assert world.missing_key in plan_missing
    assert objects["versions"]["status"] == "enumerated"
    plan_noncurrent = {(e["key"], e["version_id"]) for e in objects["versions"]["noncurrent"]}
    plan_markers = {(e["key"], e["version_id"]) for e in objects["versions"]["delete_markers"]}
    assert plan_noncurrent == versions
    assert plan_markers == markers
    # The deleted artifact keeps its bytes as a noncurrent version, and the plan says so.
    assert any(key == world.missing_key for key, _ in plan_noncurrent)
    assert any(key == world.missing_key for key, _ in plan_markers)
    for entry in objects["missing"]:
        if entry["key"] == world.missing_key:
            assert entry["referenced_by"] == ["extractions.structured_json_object_key"]
    assert report["summary"]["orphans"] == len(expected_orphans)
    assert report["summary"]["objects_missing"] == len(expected_missing)


# ---------------------------------------------------------------------------- read-only


def test_the_plan_transaction_is_read_only_and_refuses_writes(
    db_engine: Engine,  # noqa: F811
) -> None:
    sessions = build_sessionmaker(db_engine)
    with read_only_session(sessions) as session:
        assert session.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
        assert session.execute(text("SHOW transaction_isolation")).scalar_one() == "repeatable read"
    statements = [
        "DELETE FROM documents WHERE false",
        "UPDATE documents SET title = title WHERE false",
        "INSERT INTO collections (id, tenant_id, owner_user_id, name, created_by) "
        "VALUES (gen_random_uuid(), 'x', 'x', 'x', 'x')",
    ]
    for statement in statements:
        with pytest.raises(DBAPIError) as raised:
            with read_only_session(sessions) as session:
                session.execute(text(statement))
        assert raised.value.orig.sqlstate == "25006", statement  # read_only_sql_transaction


def test_every_statement_the_plan_sends_is_a_read_or_the_read_only_setting(
    db_engine: Engine,  # noqa: F811
    store: ObjectStore,
    world: World,
) -> None:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement)

    event.listen(db_engine, "before_cursor_execute", record)
    try:
        PurgePlanService(build_sessionmaker(db_engine), store).plan(world.tenant, world.doc_id)
    finally:
        event.remove(db_engine, "before_cursor_execute", record)

    assert statements
    assert any(
        " ".join(s.split()) == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        for s in statements
    )
    for statement in statements:
        first = statement.strip().split()[0].upper()
        assert first in {"SELECT", "SET", "SHOW"}, statement[:40]
        lowered = statement.lower()
        for keyword in ("insert ", "update ", "delete ", "truncate ", "alter ", "drop "):
            assert keyword not in lowered, statement[:80]


def test_database_and_bucket_are_byte_identical_before_and_after_the_plan(
    cli_env: Engine,
    admin_dsn: str,
    versioned_settings: Settings,
    plan_bucket: str,
    world: World,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = cli_env.url.database or ""
    client = _raw_client(versioned_settings)
    db_before = _database_state(admin_dsn, database)
    bucket_before = _bucket_state(client, plan_bucket)
    assert db_before["document_versions"][0] == 2  # the state is real, not empty
    assert bucket_before

    first_code, first, first_out, _ = _plan(capsys, world.tenant, world.doc_id)
    second_code, second, second_out, _ = _plan(capsys, world.tenant, world.doc_id)

    assert first_code == second_code == 0
    assert first_out == second_out  # the plan is deterministic for the same state
    assert first is not None and second is not None
    assert _database_state(admin_dsn, database) == db_before
    assert _bucket_state(client, plan_bucket) == bucket_before


def test_the_plan_does_not_read_the_migrator_dsn(
    cli_env: Engine,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(
        "DKMS_MIGRATION_DATABASE_URL", "postgresql+psycopg://dkms:MIGRATOR-NEVER-USED@nowhere/dkms"
    )
    code, report, out, err = _plan(capsys, world.tenant, world.doc_id)
    assert code == 0, err
    assert "MIGRATOR-NEVER-USED" not in out + err


# ---------------------------------------------------------------------------- not found


@pytest.mark.parametrize("case", ["other-tenant", "unknown-id"])
def test_a_document_outside_the_tenant_gives_exit_one_and_no_plan(
    case: str,
    cli_env: Engine,
    world: World,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if case == "other-tenant":
        tenant, document_id = world.other_tenant, world.doc_id
    else:
        tenant, document_id = world.tenant, uuid4()
    code, report, out, err = _plan(capsys, tenant, document_id)
    assert code == 1
    assert report is None
    assert out == ""
    assert err.strip().splitlines()[-1] == NOT_FOUND_MESSAGE
    assert str(document_id) not in err and tenant not in err


# ---------------------------------------------------------------------------- legal hold, purge


def test_legal_hold_is_reported_and_a_purge_state_is_listed_per_tenant_only(
    cli_env: Engine,
    admin_dsn: str,
    world: World,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = cli_env.url.database or ""
    with _owner(admin_dsn, database) as conn:
        conn.execute("UPDATE documents SET legal_hold = true WHERE id = %s", (world.doc_id,))
    code, report, _, _ = _plan(capsys, world.tenant, world.doc_id)
    assert code == 0
    assert report is not None
    assert report["blocked_by_legal_hold"] is True
    assert report["legal_hold"] is True

    with _owner(admin_dsn, database) as conn:
        conn.execute(
            "UPDATE documents SET purge_state = 'PURGE_REQUESTED' WHERE id = %s", (world.doc_id,)
        )
        conn.execute(
            "UPDATE documents SET purge_state = 'PURGED' WHERE id = %s", (world.other_doc_id,)
        )
    code, report, _, _ = _plan(capsys, world.tenant, world.doc_id)
    assert report is not None
    assert report["purge_state"] == "PURGE_REQUESTED"
    assert report["tenant_purge_states"] == [
        {"document_id": str(world.doc_id), "purge_state": "PURGE_REQUESTED"}
    ]
    # A purge state does not hide the document from the plan: the plan still lists its rows.
    assert _places(report)["documents"]["count"] == 1
    assert _places(report)["document_versions"]["count"] == 2

    code, other, _, _ = _plan(capsys, world.other_tenant, world.other_doc_id)
    assert code == 0 and other is not None
    assert other["tenant_purge_states"] == [
        {"document_id": str(world.other_doc_id), "purge_state": "PURGED"}
    ]


# ---------------------------------------------------------------------------- unversioned bucket


def test_an_unversioned_bucket_lists_current_objects_and_no_noncurrent_versions(
    s3_test_settings: Settings,
) -> None:
    """Without versioning a delete is permanent, so no noncurrent version can exist."""
    bucket = f"dkms-plain-{uuid4().hex[:12]}"
    client = _raw_client(s3_test_settings)
    client.create_bucket(Bucket=bucket)
    settings = s3_test_settings.model_copy(update={"s3_bucket": bucket})
    store = S3ObjectStore(settings)
    try:
        prefix = f"derived/{hashlib.sha256(b'plain').hexdigest()}/"
        kept = prefix + "kept"
        gone = prefix + "gone"
        for key in (kept, gone):
            store.put_stream(
                key,
                io.BytesIO(b"x"),
                size_bytes=1,
                sha256=hashlib.sha256(b"x").hexdigest(),
                content_type="text/plain",
            )
        store.delete(gone)
        listed = [item.key for item in store.list_objects(prefix)]
        versions = list(store.list_object_versions(prefix))
        assert listed == [kept]
        assert not [v for v in versions if not v.is_latest or v.is_delete_marker]
    finally:
        _empty_bucket(client, bucket)
        client.delete_bucket(Bucket=bucket)
