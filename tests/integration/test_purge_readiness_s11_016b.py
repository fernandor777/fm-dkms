"""S11-016b: purge readiness read exclusion (migration 0011, real PostgreSQL, real S3 emulator).

A document whose purge_state is not NULL is invisible and unwritable for EVERY identity of its
tenant: the owner, a same-tenant admin and another member. The state is set through the migrator
role (the schema owner), because nothing in Stage 1.1 sets it and dkms_runtime has no UPDATE on it.

Each test builds real state through the production paths (``Harness``: DocumentService,
VersionService, the real queue, staging and publication), then checks that a CONTROL twin (same
owner, same TENANT visibility, same relations and collection) is served by every surface before the
purge, and that the purged document is absent from every surface after it. The matrix covers:

  - document list, GET by ID, version history, processing, content download, extraction, chunks;
  - search: keyword (title, content, identifier), semantic and hybrid, through the HTTP route and
    through the candidate SQL on a resolved scope;
  - relations: list (both directions), creation and deletion, and the other end of a relation;
  - legally_superseded (a purged SOURCE does not supersede) and the valid_on filter;
  - collection document lists and attach;
  - PATCH, reindex, version append, and the lock and predicate helpers used by the writers;
  - worker work for a purged document: the source load is refused, a mid-flight publication is
    refused, and the refresh backfill neither enqueues nor counts it;
  - legal_hold = true: stored only, every surface still serves the document.

Fakes: the 1024-dim deterministic embedder and the word tokenizer. Their vectors prove the
relational contract only (no model runs), as in test_vector_search.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

import factories
from dkms.adapters.db.postgres_search import identifier_candidates, keyword_candidates
from dkms.adapters.db.postgres_vector import load_active_profile, vector_candidates
from dkms.adapters.db.repositories.documents import DocumentRepository
from dkms.adapters.db.repositories.indexing import IndexingRepository
from dkms.adapters.db.repositories.processing import ProcessingRepository
from dkms.adapters.db.repositories.publication import PublicationRepository
from dkms.adapters.db.repositories.refresh_backfill import RefreshBackfillRepository
from dkms.adapters.db.scope import resolve_scope, search_read_transaction
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionService
from dkms.application.document_relation_service import DocumentRelationService
from dkms.application.document_service import DocumentService
from dkms.application.document_visibility_service import DocumentVisibilityService
from dkms.application.publication_service import PublicationDenied
from dkms.application.read_service import ReadService
from dkms.application.reindex_service import ReindexService
from dkms.application.search_service import SearchService
from dkms.application.upload_protocol import AcceptedUpload, UploadError
from dkms.application.version_service import VersionService
from dkms.domain.documents import NewVersionCommand
from dkms.domain.identity import IdentityContext
from dkms.domain.jobs import JobKind, JobLease
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.main import create_app
from dkms.worker.handlers import TerminalJobError
from integration.conftest import with_database, with_driver
from integration.helpers_indexing import Env, FakeEmbedder, Staged, db_engine  # noqa: F401
from integration.test_currency_s11_015b import (  # noqa: F401
    ALICE,
    BOB,
    MARKER,
    Harness,
    _seed_profile,
    _tenant,
)

pytestmark = pytest.mark.integration

ADMIN = "user-admin-016b"
IDENTIFIER = "LIC-ES-2023-0098"
PURGED_TITLE = "Permit under purge"
PURGE_REQUESTED = "PURGE_REQUESTED"
PURGED = "PURGED"
# who -> (user, roles header). The owner owns the purged document; the admin is a same-tenant
# admin; the member is another user of the tenant who reads TENANT documents and owns nothing.
WHO: dict[str, tuple[str, str | None]] = {
    "owner": (ALICE, None),
    "admin": (ADMIN, "DKMS_ADMIN"),
    "member": (BOB, None),
}


class QueryEmbedder(FakeEmbedder):
    """The fake 1024-dim embedder with a query vector. Relational contract only; no model runs."""

    def embed_query(self, query: str) -> list[float]:
        value = 1.0 / (1024**0.5)
        return [value] * 1024


@dataclass
class Env16b:
    """The Harness, the full HTTP app and a migrator engine, on one throwaway database."""

    h: Harness
    client: TestClient
    migrator: Engine
    tenant: str


@dataclass(frozen=True)
class World:
    tenant: str
    purged: AcceptedUpload
    twin: AcceptedUpload
    held: AcceptedUpload
    late: AcceptedUpload
    collection_id: str


def _body(label: str) -> bytes:
    return f"{MARKER} requirements for {IDENTIFIER}, {label}, for fence construction.".encode()


def _publish(
    h: Harness,
    tenant: str,
    *,
    title: str,
    valid_from: date | None = None,
    valid_to: date | None = None,
) -> AcceptedUpload:
    """One TENANT document owned by Alice, first version indexed and published through the queue."""
    doc = h.create(tenant, owner=ALICE, title=title, body=_body(title), visibility="TENANT")
    if valid_from is not None or valid_to is not None:
        h.set_validity(doc.document_id, valid_from, valid_to)
    h.index_and_publish(doc.version_id)
    return doc


def _services(h: Harness) -> ServiceContainer:
    settings = h.settings
    return ServiceContainer(
        settings,
        document_service=DocumentService(h.factory, h.store, settings),
        version_service=VersionService(h.factory, h.store, settings),
        read_service=ReadService(h.factory, h.store, settings),
        collection_service=CollectionService(h.factory, sharing=settings.tenant_sharing_policy()),
        document_visibility_service=DocumentVisibilityService(
            h.factory, sharing=settings.tenant_sharing_policy()
        ),
        document_relation_service=DocumentRelationService(h.factory),
        reindex_service=ReindexService(h.factory, settings),
        search_service=SearchService(h.factory, embedder=QueryEmbedder()),  # type: ignore[arg-type]
    )


@pytest.fixture
def env(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
    tmp_path: Path,
    admin_dsn: str,
) -> Iterator[Env16b]:
    harness = Harness(Env(db_engine, s3_store), tmp_path)
    app: FastAPI = create_app(harness.settings, services=_services(harness))
    migrator = create_engine(with_driver(with_database(admin_dsn, db_engine.url.database or "")))
    try:
        yield Env16b(
            h=harness,
            client=TestClient(app, raise_server_exceptions=False),
            migrator=migrator,
            tenant=_tenant("purge16b"),
        )
    finally:
        migrator.dispose()


def _headers(tenant: str, who: str) -> dict[str, str]:
    user, roles = WHO[who]
    headers = {"X-User-Id": user, "X-Tenant-Id": tenant}
    if roles is not None:
        headers["X-User-Roles"] = roles
    return headers


def _identity(tenant: str, who: str) -> IdentityContext:
    user, roles = WHO[who]
    return factories.make_identity(tenant, user, frozenset({roles}) if roles else frozenset())


def _json(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, f"{response.status_code}: {response.text}"
    return response.json()


def _build_world(e: Env16b) -> World:
    """Purged document, control twin, held document and late document; one TENANT collection."""
    h, client, tenant = e.h, e.client, e.tenant
    _seed_profile(h.engine, tenant)
    purged = _publish(
        h, tenant, title=PURGED_TITLE, valid_from=date(2020, 1, 1), valid_to=date(2030, 12, 31)
    )
    twin = _publish(
        h, tenant, title="Permit control", valid_from=date(2020, 1, 1), valid_to=date(2030, 12, 31)
    )
    held = _publish(h, tenant, title="Permit on hold")
    late = _publish(h, tenant, title="Permit late attach")
    created = client.post(
        "/v1/collections",
        json={"name": "Purge set", "visibility": "TENANT"},
        headers=_headers(tenant, "owner"),
    )
    collection_id = str(_json(created, 201)["id"])
    for document in (purged, twin, held):
        attached = client.post(
            f"/v1/collections/{collection_id}/documents",
            json={"document_id": str(document.document_id)},
            headers=_headers(tenant, "owner"),
        )
        assert attached.status_code in (200, 201), attached.text
    # The purged document is the SOURCE of a REPEALS relation to the control.
    repeals = client.post(
        f"/v1/documents/{purged.document_id}/relations",
        json={"target_document_id": str(twin.document_id), "relation_type": "REPEALS"},
        headers=_headers(tenant, "owner"),
    )
    assert repeals.status_code == 201, repeals.text
    related = client.post(
        f"/v1/documents/{twin.document_id}/relations",
        json={"target_document_id": str(held.document_id), "relation_type": "RELATED"},
        headers=_headers(tenant, "owner"),
    )
    assert related.status_code == 201, related.text
    return World(tenant, purged, twin, held, late, collection_id)


def _set_purge_state(e: Env16b, document_id: UUID, state: str) -> None:
    """The privileged path: the migrator (schema owner) sets the column, as Stage 2 will."""
    with e.migrator.begin() as conn:
        conn.execute(
            text("UPDATE documents SET purge_state = :state WHERE id = :doc"),
            {"state": state, "doc": document_id},
        )


def _scalar(e: Env16b, statement: str, params: dict[str, Any]) -> Any:
    with e.migrator.connect() as conn:
        return conn.execute(text(statement), params).scalar_one()


def _rows(e: Env16b, statement: str, params: dict[str, Any]) -> list[Any]:
    with e.migrator.connect() as conn:
        return [row[0] for row in conn.execute(text(statement), params).all()]


def _listed(e: Env16b, world: World, who: str, **params: Any) -> list[str]:
    response = e.client.get(
        "/v1/documents", params={"limit": 100, **params}, headers=_headers(world.tenant, who)
    )
    return [str(item["id"]) for item in _json(response)["items"]]


def _denial(response: Any) -> tuple[int, dict[str, Any]]:
    body = response.json()
    body.pop("request_id", None)
    return response.status_code, body


def _get_document(e: Env16b, world: World, who: str, document_id: UUID) -> Any:
    return e.client.get(f"/v1/documents/{document_id}", headers=_headers(world.tenant, who))


def _search_versions(e: Env16b, world: World, who: str, **body: Any) -> set[str]:
    response = e.client.post("/v1/knowledge/search", json=body, headers=_headers(world.tenant, who))
    return {str(item["version_id"]) for item in _json(response)["results"]}


def _chunk_ids(e: Env16b, version_id: UUID) -> set[UUID]:
    return set(_rows(e, "SELECT id FROM chunks WHERE document_version_id = :v", {"v": version_id}))


def _candidate_chunks(e: Env16b, world: World, who: str) -> dict[str, set[UUID]]:
    """Chunk IDs from the candidate SQL itself (keyword, identifier, vector) on a resolved scope."""
    command = SearchCommand(
        query=MARKER,
        mode="keyword",
        filters=SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=50,
    )
    identity = _identity(world.tenant, who)
    with search_read_transaction(e.h.factory) as session:
        scope = resolve_scope(session, identity, command, "published")
        keyword = {c.chunk_id for c in keyword_candidates(session, scope, MARKER)}
        identifier = {c.chunk_id for c in identifier_candidates(session, scope, IDENTIFIER)}
        profile_id, _values = load_active_profile(session, world.tenant)
        vector = {
            c.chunk_id
            for c in vector_candidates(
                session,
                scope,
                QueryEmbedder().embed_query(MARKER),
                embedding_profile_id=profile_id,
            )
        }
    return {"keyword": keyword, "identifier": identifier, "vector": vector}


# ---------------------------------------------------------------------------------------------
# Control: before the purge every surface serves the document to every identity
# ---------------------------------------------------------------------------------------------


def test_controls_are_served_on_every_surface_before_the_purge(env: Env16b) -> None:
    world = _build_world(env)
    doc, version = world.purged.document_id, world.purged.version_id
    for who in WHO:
        headers = _headers(world.tenant, who)
        assert str(doc) in _listed(env, world, who), who
        assert _get_document(env, world, who, doc).status_code == 200, who
        assert _json(env.client.get(f"/v1/documents/{doc}/versions", headers=headers))["items"]
        for suffix in ("content", "extraction", "chunks"):
            url = f"/v1/documents/{doc}/versions/{version}/{suffix}"
            assert env.client.get(url, headers=headers).status_code == 200, (who, suffix)
        assert env.client.get(f"/v1/documents/{doc}/processing", headers=headers).status_code == 200
        assert str(version) in _search_versions(env, world, who, query=MARKER, mode="keyword"), who
        assert str(version) in _search_versions(
            env, world, who, query=IDENTIFIER, mode="keyword"
        ), who
        assert str(version) in _search_versions(
            env, world, who, query=PURGED_TITLE, mode="keyword"
        ), who
        assert str(version) in _search_versions(env, world, who, query=MARKER, mode="semantic"), who
        assert str(version) in _search_versions(env, world, who, query=MARKER, mode="hybrid"), who
        chunks = _candidate_chunks(env, world, who)
        own = _chunk_ids(env, version)
        assert own and own <= chunks["keyword"] and own <= chunks["vector"], who
        assert own & chunks["identifier"], who
        relations = _json(env.client.get(f"/v1/documents/{doc}/relations", headers=headers))
        assert [item["document_id"] for item in relations["items"]] == [
            str(world.twin.document_id)
        ], who
        members = _json(
            env.client.get(f"/v1/collections/{world.collection_id}/documents", headers=headers)
        )
        assert str(doc) in [item["id"] for item in members["items"]], who
        twin_detail = _json(_get_document(env, world, who, world.twin.document_id))
        assert twin_detail["currency"]["legally_superseded"] is True, who


# ---------------------------------------------------------------------------------------------
# Document reads: list, GET, versions, processing
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", [PURGE_REQUESTED, PURGED], ids=["requested", "purged"])
def test_document_list_get_versions_and_processing_hide_the_purged_document(
    env: Env16b, state: str
) -> None:
    world = _build_world(env)
    doc = world.purged.document_id
    _set_purge_state(env, doc, state)
    for who in WHO:
        listed = _listed(env, world, who)
        assert str(doc) not in listed, who
        assert str(world.twin.document_id) in listed, who
        assert str(world.held.document_id) in listed, who
        denied = _get_document(env, world, who, doc)
        missing = _get_document(env, world, who, uuid4())
        assert denied.status_code == 404 and _denial(denied) == _denial(missing), who
        assert PURGED_TITLE not in denied.text, who
        for path in (f"/v1/documents/{doc}/versions", f"/v1/documents/{doc}/processing"):
            response = env.client.get(path, headers=_headers(world.tenant, who))
            assert response.status_code == 404, (who, path)
            assert PURGED_TITLE not in response.text, (who, path)


# ---------------------------------------------------------------------------------------------
# Content, extraction and chunks of the purged version
# ---------------------------------------------------------------------------------------------


def test_content_extraction_and_chunks_are_not_served_for_a_purged_document(env: Env16b) -> None:
    world = _build_world(env)
    doc, version = world.purged.document_id, world.purged.version_id
    _set_purge_state(env, doc, PURGE_REQUESTED)
    for who in WHO:
        headers = _headers(world.tenant, who)
        for suffix in ("content", "extraction", "chunks"):
            response = env.client.get(
                f"/v1/documents/{doc}/versions/{version}/{suffix}", headers=headers
            )
            assert response.status_code == 404, (who, suffix)
            assert MARKER not in response.text, (who, suffix)
        twin_content = env.client.get(
            f"/v1/documents/{world.twin.document_id}/versions/{world.twin.version_id}/content",
            headers=headers,
        )
        assert twin_content.status_code == 200, who


# ---------------------------------------------------------------------------------------------
# Search: keyword (title, content, identifier), semantic, hybrid and the candidate SQL
# ---------------------------------------------------------------------------------------------


def test_search_never_returns_a_purged_chunk_on_any_branch(env: Env16b) -> None:
    world = _build_world(env)
    purged_version = str(world.purged.version_id)
    twin_version = str(world.twin.version_id)
    own = _chunk_ids(env, world.purged.version_id)
    assert own <= _candidate_chunks(env, world, "owner")["keyword"]
    _set_purge_state(env, world.purged.document_id, PURGE_REQUESTED)
    # (body, the control twin is expected too). The purged title matches only the purged document.
    queries = (
        ({"query": MARKER, "mode": "keyword"}, True),
        ({"query": IDENTIFIER, "mode": "keyword"}, True),
        ({"query": PURGED_TITLE, "mode": "keyword"}, False),
        ({"query": MARKER, "mode": "semantic"}, True),
        ({"query": MARKER, "mode": "hybrid"}, True),
    )
    for who in WHO:
        for body, twin_expected in queries:
            versions = _search_versions(env, world, who, **body)
            assert purged_version not in versions, (who, body)
            assert (twin_version in versions) is twin_expected, (who, body)
        chunks = _candidate_chunks(env, world, who)
        assert not own & chunks["keyword"], who
        assert not own & chunks["identifier"], who
        assert not own & chunks["vector"], who
        assert chunks["vector"], who


# ---------------------------------------------------------------------------------------------
# Relations: list (both directions), creation, deletion
# ---------------------------------------------------------------------------------------------


def test_relations_of_a_purged_document_are_hidden_and_cannot_be_written(env: Env16b) -> None:
    world = _build_world(env)
    doc, twin = world.purged.document_id, world.twin.document_id
    _set_purge_state(env, doc, PURGE_REQUESTED)
    for who in WHO:
        headers = _headers(world.tenant, who)
        assert env.client.get(f"/v1/documents/{doc}/relations", headers=headers).status_code == 404
        created = env.client.post(
            f"/v1/documents/{doc}/relations",
            json={"target_document_id": str(twin), "relation_type": "AMENDS"},
            headers=headers,
        )
        assert created.status_code == 404, (who, created.text)
        into_purged = env.client.post(
            f"/v1/documents/{twin}/relations",
            json={"target_document_id": str(doc), "relation_type": "AMENDS"},
            headers=headers,
        )
        assert into_purged.status_code == 404, (who, into_purged.text)
        removed = env.client.delete(
            f"/v1/documents/{doc}/relations",
            params={"target_document_id": str(twin), "relation_type": "REPEALS"},
            headers=headers,
        )
        assert removed.status_code == 404, (who, removed.text)
        # The neighbour's list hides the purged end and keeps the live one.
        neighbours = _json(env.client.get(f"/v1/documents/{twin}/relations", headers=headers))
        ids = [item["document_id"] for item in neighbours["items"]]
        assert str(doc) not in ids, who
        assert str(world.held.document_id) in ids, who


# ---------------------------------------------------------------------------------------------
# legally_superseded and valid_on
# ---------------------------------------------------------------------------------------------


def test_a_purged_source_does_not_supersede_and_valid_on_drops_it(env: Env16b) -> None:
    world = _build_world(env)
    doc, twin = world.purged.document_id, world.twin.document_id
    on_day = "2026-06-01"
    _set_purge_state(env, doc, PURGE_REQUESTED)
    for who in WHO:
        detail = _json(_get_document(env, world, who, twin))
        assert "legally_superseded" not in detail["currency"], who
        listed = _listed(env, world, who, valid_on=on_day)
        assert str(doc) not in listed and str(twin) in listed, who
        hits = _search_versions(
            env,
            world,
            who,
            query=MARKER,
            mode="keyword",
            filters={"valid_on": on_day},
        )
        assert str(world.purged.version_id) not in hits, who
        assert str(world.twin.version_id) in hits, who


def test_a_readable_source_still_supersedes_before_the_purge(env: Env16b) -> None:
    """The control of the test above: the same relation flags the twin for every identity."""
    world = _build_world(env)
    for who in WHO:
        detail = _json(_get_document(env, world, who, world.twin.document_id))
        assert detail["currency"]["legally_superseded"] is True, who


# ---------------------------------------------------------------------------------------------
# Collections: document lists and attach
# ---------------------------------------------------------------------------------------------


def test_collection_lists_and_attach_do_not_serve_a_purged_document(env: Env16b) -> None:
    world = _build_world(env)
    doc = world.purged.document_id
    attach_late = env.client.post(
        f"/v1/collections/{world.collection_id}/documents",
        json={"document_id": str(world.late.document_id)},
        headers=_headers(world.tenant, "owner"),
    )
    assert attach_late.status_code in (200, 201), attach_late.text
    _set_purge_state(env, doc, PURGE_REQUESTED)
    for who in WHO:
        headers = _headers(world.tenant, who)
        members = _json(
            env.client.get(f"/v1/collections/{world.collection_id}/documents", headers=headers)
        )
        ids = [item["id"] for item in members["items"]]
        assert str(doc) not in ids, who
        assert str(world.twin.document_id) in ids, who
        assert str(world.late.document_id) in ids, who
        attached = env.client.post(
            f"/v1/collections/{world.collection_id}/documents",
            json={"document_id": str(doc)},
            headers=headers,
        )
        assert attached.status_code == 404, (who, attached.text)


# ---------------------------------------------------------------------------------------------
# Writes: PATCH, reindex, version append, and the predicate and lock helpers
# ---------------------------------------------------------------------------------------------


def test_patch_reindex_and_version_append_refuse_a_purged_document(env: Env16b) -> None:
    world = _build_world(env)
    doc, version = world.purged.document_id, world.purged.version_id
    revision = _json(_get_document(env, world, "owner", doc))["row_revision"]
    # Controls: the owner can PATCH and reindex the control twin before the purge.
    twin_revision = _json(_get_document(env, world, "owner", world.twin.document_id))[
        "row_revision"
    ]
    patched = env.client.patch(
        f"/v1/documents/{world.twin.document_id}",
        json={"visibility": "PRIVATE"},
        headers={**_headers(world.tenant, "owner"), "If-Match": f'"{twin_revision}"'},
    )
    assert patched.status_code == 200, patched.text
    reindexed = env.client.post(
        f"/v1/documents/{world.twin.document_id}/versions/{world.twin.version_id}/reindex",
        json={},
        headers=_headers(world.tenant, "owner"),
    )
    assert reindexed.status_code == 202, reindexed.text

    _set_purge_state(env, doc, PURGE_REQUESTED)
    with env.h.factory.begin() as session:
        repo = DocumentRepository(session)
        for who in WHO:
            identity = _identity(world.tenant, who)
            assert not repo.is_readable(identity, doc), who
            assert not repo.is_writable(identity, doc), who
            assert repo.lock_writable(identity, doc) is None, who
    for who in WHO:
        headers = {**_headers(world.tenant, who), "If-Match": f'"{revision}"'}
        patched = env.client.patch(
            f"/v1/documents/{doc}", json={"visibility": "PRIVATE"}, headers=headers
        )
        assert patched.status_code == 404, (who, patched.text)
        reindexed = env.client.post(
            f"/v1/documents/{doc}/versions/{version}/reindex",
            json={},
            headers=_headers(world.tenant, who),
        )
        assert reindexed.status_code == 404, (who, reindexed.text)
        appender = VersionService(env.h.factory, env.h.store, env.h.settings)
        with pytest.raises(UploadError) as refused:
            appender.append_version(
                _identity(world.tenant, who),
                doc,
                NewVersionCommand(expected_current_version_id=version, source_client=None),
                env.h.upload(_body(f"appended by {who}")),
                f"append-{uuid4().hex}",
            )
        assert refused.value.status == 404, who
    assert (
        _scalar(env, "SELECT visibility FROM documents WHERE id = :doc", {"doc": doc}) == "TENANT"
    )


# ---------------------------------------------------------------------------------------------
# Worker: queued work for a purged document stages nothing; a mid-flight publication is refused
# ---------------------------------------------------------------------------------------------


def test_queued_index_job_of_a_purged_document_stages_nothing(env: Env16b) -> None:
    world = _build_world(env)
    h = env.h
    queued = h.append(
        world.purged, world.purged.version_id, _body("queued revision"), tenant=world.tenant
    )
    _set_purge_state(env, world.purged.document_id, PURGE_REQUESTED)
    lease = h.claim(queued.version_id)
    with pytest.raises(TerminalJobError) as refused:
        h.env.service().stage(lease, lambda: False)
    assert str(refused.value) == "SOURCE_UNAVAILABLE"
    generations = _scalar(
        env,
        "SELECT count(*) FROM index_generations WHERE document_version_id = :v",
        {"v": queued.version_id},
    )
    assert generations == 0


def test_publication_of_a_purged_document_is_refused_and_nothing_becomes_active(
    env: Env16b,
) -> None:
    world = _build_world(env)
    h = env.h
    queued = h.append(
        world.purged, world.purged.version_id, _body("in flight revision"), tenant=world.tenant
    )
    lease = h.claim(queued.version_id)
    receipt = h.env.service().stage(lease, lambda: False)
    _set_purge_state(env, world.purged.document_id, PURGE_REQUESTED)
    with pytest.raises(PublicationDenied) as denied:
        h.env.publish(Staged(lease.job_id, lease, receipt))
    assert denied.value.code == "VERSION_STATE"
    active = _scalar(
        env,
        "SELECT active_index_generation_id FROM document_versions WHERE id = :v",
        {"v": queued.version_id},
    )
    assert active is None
    pointer = _scalar(
        env,
        "SELECT search_version_id FROM documents WHERE id = :doc",
        {"doc": world.purged.document_id},
    )
    assert pointer == world.purged.version_id


def test_worker_source_and_processing_reads_return_nothing_for_a_purged_document(
    env: Env16b,
) -> None:
    world = _build_world(env)
    doc, version = world.purged.document_id, world.purged.version_id
    lease = JobLease(
        job_id=uuid4(),
        kind=JobKind.INDEX_VERSION,
        tenant_id=world.tenant,
        document_id=doc,
        version_id=version,
        worker_id="worker-016b",
        claim_generation=1,
        lease_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5),
        pipeline_fingerprint="e" * 64,
        attempt=1,
    )
    control = dataclasses.replace(
        lease, document_id=world.twin.document_id, version_id=world.twin.version_id
    )
    _set_purge_state(env, doc, PURGE_REQUESTED)
    with env.h.factory.begin() as session:
        indexing = IndexingRepository(session)
        assert indexing.load_source_version(lease) is None
        assert indexing.load_source_version(control) is not None
        assert (
            PublicationRepository(session).lock_document(tenant_id=world.tenant, document_id=doc)
            is None
        )
        processing = ProcessingRepository(session)
        assert (
            processing.active_evidence(tenant_id=world.tenant, document_id=doc, version_id=version)
            is None
        )
        assert (
            processing.chunk_page(
                tenant_id=world.tenant, document_id=doc, version_id=version, after=None, limit=50
            )
            == []
        )
        assert (
            processing.active_evidence(
                tenant_id=world.tenant,
                document_id=world.twin.document_id,
                version_id=world.twin.version_id,
            )
            is not None
        )


def test_refresh_backfill_neither_enqueues_nor_counts_a_purged_document(env: Env16b) -> None:
    world = _build_world(env)
    doc, version = world.purged.document_id, world.purged.version_id
    stale = "f" * 64  # no generation carries this fingerprint, so every READY generation is stale

    def candidate_versions() -> set[str]:
        with env.h.factory.begin() as session:
            rows = RefreshBackfillRepository(session).candidate_page(
                current_fingerprint=stale, tenant_id=world.tenant, after=None, page_size=50
            )
        return {str(row["version_id"]) for row in rows}

    before = candidate_versions()
    assert {str(version), str(world.twin.version_id), str(world.held.version_id)} <= before
    _set_purge_state(env, doc, PURGE_REQUESTED)
    after = candidate_versions()
    assert str(version) not in after
    assert {str(world.twin.version_id), str(world.held.version_id)} <= after
    generation = _scalar(
        env,
        "SELECT id FROM index_generations WHERE document_version_id = :v AND status = 'READY'",
        {"v": version},
    )
    with env.h.factory.begin() as session:
        inserted = RefreshBackfillRepository(session).insert_refresh_job(
            job_id=uuid4(),
            tenant_id=world.tenant,
            version_id=version,
            source_generation_id=generation,
            current_fingerprint=stale,
            run_key=uuid4(),
            max_attempts=3,
        )
    assert inserted is None
    jobs = _scalar(
        env,
        "SELECT count(*) FROM processing_jobs WHERE document_version_id = :v "
        "AND kind = 'REFRESH_LEXICAL'",
        {"v": version},
    )
    assert jobs == 0


# ---------------------------------------------------------------------------------------------
# legal_hold: stored only, no read effect
# ---------------------------------------------------------------------------------------------


def test_a_legal_hold_document_is_fully_readable_by_every_identity(env: Env16b) -> None:
    world = _build_world(env)
    held, version = world.held.document_id, world.held.version_id
    with env.migrator.begin() as conn:
        conn.execute(text("UPDATE documents SET legal_hold = true WHERE id = :doc"), {"doc": held})
    for who in WHO:
        headers = _headers(world.tenant, who)
        assert str(held) in _listed(env, world, who), who
        assert _get_document(env, world, who, held).status_code == 200, who
        assert env.client.get(f"/v1/documents/{held}/versions", headers=headers).status_code == 200
        assert (
            env.client.get(f"/v1/documents/{held}/processing", headers=headers).status_code == 200
        )
        assert env.client.get(f"/v1/documents/{held}/relations", headers=headers).status_code == 200
        for suffix in ("content", "extraction", "chunks"):
            url = f"/v1/documents/{held}/versions/{version}/{suffix}"
            assert env.client.get(url, headers=headers).status_code == 200, (who, suffix)
        assert str(version) in _search_versions(env, world, who, query=MARKER, mode="keyword"), who
    assert _scalar(env, "SELECT legal_hold FROM documents WHERE id = :doc", {"doc": held}) is True


def test_replayed_version_upload_of_a_purged_document_is_refused_for_every_identity(
    env: Env16b,
) -> None:
    """A committed upload replayed after the purge is re-authorized for WRITE: the uniform 404."""
    world = _build_world(env)
    doc, version = world.purged.document_id, world.purged.version_id
    body = _body("replayed upload")
    key = f"replay-{uuid4().hex}"
    service = VersionService(env.h.factory, env.h.store, env.h.settings)

    def append(who: str) -> AcceptedUpload:
        return service.append_version(
            _identity(world.tenant, who),
            doc,
            NewVersionCommand(expected_current_version_id=version, source_client=None),
            env.h.upload(body),
            key,
        )

    first = append("owner")
    assert first.status_code == 202
    _set_purge_state(env, doc, PURGE_REQUESTED)
    for who in WHO:
        with pytest.raises(UploadError) as refused:
            append(who)
        assert refused.value.status == 404, who
