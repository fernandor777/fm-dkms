"""MVP-023a: processing status and active evidence reads over HTTP (real PostgreSQL and S3).

State is built through the real queue (claim), staging (IndexingService) and publication
(PublicationService) via ``integration.helpers_indexing``. Only narrow SQL is used for states the
pipeline does not reach yet (RETRY_WAIT, DEAD, FAILED, visibility, lifecycle). Requests go through
Starlette's TestClient, so identity parsing and problem handlers run for real.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.api.services import ServiceContainer
from dkms.application.read_service import ReadService
from dkms.config import Settings
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, Staged, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

ALICE = "user-alice"
BOB = "user-bob"
ADMIN = "user-admin"
ROLE_ADMIN = "DKMS_ADMIN"
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
FORBIDDEN_FRAGMENTS = ("derived/", "originals/")


def _app(env: Env, db: Engine, store: ObjectStore) -> FastAPI:
    reads = ReadService(build_sessionmaker(db), store, env.settings)
    return create_app(env.settings, services=ServiceContainer(env.settings, read_service=reads))


def _get(
    app: FastAPI,
    path: str,
    *,
    tenant: str,
    user: str = ALICE,
    roles: str | None = None,
) -> Any:
    headers = {"X-User-Id": user, "X-Tenant-Id": tenant}
    if roles is not None:
        headers["X-User-Roles"] = roles
    return TestClient(app, raise_server_exceptions=False).get(path, headers=headers)


def _assert_problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["code"] == code
    assert body["request_id"] == response.headers["x-request-id"]
    return body


def _no_forbidden_text(*responses: Any) -> None:
    for response in responses:
        for fragment in FORBIDDEN_FRAGMENTS:
            assert fragment not in response.text, f"{fragment!r} leaked in {response.url}"


def _publish(env: Env, doc: Doc, data: bytes | None = None) -> tuple[UUID, Staged]:
    """Add a version, claim its job, stage the generation and publish it (real 021 and 022)."""
    version_id = env.add_version(doc, data=data)
    staged = env.stage_version(doc, version_id)
    env.publish(staged)
    return version_id, staged


def _set_current(env: Env, doc: Doc, version_id: UUID) -> None:
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET current_version_id = :v WHERE id = :d"),
            {"v": version_id, "d": doc.document_id},
        )


def _set_visibility(env: Env, doc: Doc, visibility: str) -> None:
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET visibility = :vis WHERE id = :d"),
            {"vis": visibility, "d": doc.document_id},
        )


def _job_row(env: Env, job_id: UUID, **fields: Any) -> None:
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with env.engine.begin() as conn:
        conn.execute(
            text(f"UPDATE processing_jobs SET {assignments} WHERE id = :id"),
            {"id": job_id, **fields},
        )


def _version_row(env: Env, version_id: UUID, **fields: Any) -> None:
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with env.engine.begin() as conn:
        conn.execute(
            text(f"UPDATE document_versions SET {assignments} WHERE id = :v"),
            {"v": version_id, **fields},
        )


def _processing(app: FastAPI, env: Env, doc: Doc, **kwargs: Any) -> dict[str, Any]:
    response = _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant, **kwargs)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _extraction_path(doc: Doc, version_id: UUID, query: str = "") -> str:
    return f"/v1/documents/{doc.document_id}/versions/{version_id}/extraction{query}"


def _chunks_path(doc: Doc, version_id: UUID, query: str = "") -> str:
    return f"/v1/documents/{doc.document_id}/versions/{version_id}/chunks{query}"


def _all_chunks(app: FastAPI, doc: Doc, version_id: UUID, *, tenant: str, limit: int) -> list:
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        query = f"?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        response = _get(app, _chunks_path(doc, version_id, query), tenant=tenant)
        assert response.status_code == 200, response.text
        page = response.json()
        items.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return items


def _all_blocks(app: FastAPI, doc: Doc, version_id: UUID, *, tenant: str, limit: int) -> list:
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        query = f"?limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        response = _get(app, _extraction_path(doc, version_id, query), tenant=tenant)
        assert response.status_code == 200, response.text
        blocks = response.json()["blocks"]
        items.extend(blocks["items"])
        cursor = blocks["next_cursor"]
        if cursor is None:
            return items


@pytest.fixture
def app(env_with_db: tuple[Env, Engine], s3_store: ObjectStore) -> FastAPI:
    env, db = env_with_db
    return _app(env, db, s3_store)


@pytest.fixture
def env_with_db(db_engine: Engine, s3_store: ObjectStore) -> Iterator[tuple[Env, Engine]]:  # noqa: F811
    yield Env(db_engine, s3_store), db_engine


@pytest.fixture
def env(env_with_db: tuple[Env, Engine]) -> Env:
    return env_with_db[0]


def _alice_doc(env: Env) -> Doc:
    return env.new_document(owner=ALICE)


# ----------------------------------------------------------------------- processing status


def test_status_progresses_queued_processing_retry_failed_ready(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1 = env.add_version(doc)
    job = env.add_job(doc, v1)
    _set_current(env, doc, v1)

    body = _processing(app, env, doc, user=ALICE)
    assert body["versions"]["items"][0]["index_status"] == "QUEUED"
    assert [j["status"] for j in body["jobs"]] == ["PENDING"]
    assert body["current_version_id"] == str(v1)
    assert body["search_version_id"] is None

    lease = env.queue.claim("w-1", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    body = _processing(app, env, doc)
    assert body["jobs"][0]["status"] == "LEASED"
    assert body["jobs"][0]["attempts"] == 1
    assert body["jobs"][0]["last_error_detail"] is None

    # Retryable failure: RETRY_WAIT with a due time in the future.
    _job_row(
        env,
        job,
        status="RETRY_WAIT",
        lease_owner=None,
        lease_until=None,
        last_error_code="STORAGE_UNAVAILABLE",
        next_attempt_at=env.scalar("SELECT now() + interval '1 hour'"),
    )
    _version_row(env, v1, index_status="RETRY_WAIT")
    body = _processing(app, env, doc)
    assert body["jobs"][0]["status"] == "RETRY_WAIT"
    assert body["jobs"][0]["last_error_code"] == "STORAGE_UNAVAILABLE"
    assert body["jobs"][0]["next_attempt_at"] is not None
    assert body["versions"]["items"][0]["index_status"] == "RETRY_WAIT"

    # The retry becomes due, is claimed again, staged and published: READY.
    _job_row(env, job, next_attempt_at=env.scalar("SELECT now() - interval '1 second'"))
    retry = env.queue.claim("w-2", lease_seconds=300)
    assert retry is not None and retry.job_id == job
    receipt = env.service().stage(retry, lambda: False)
    env.publish(Staged(job, retry, receipt))
    body = _processing(app, env, doc)
    assert body["jobs"][0]["status"] == "SUCCEEDED"
    assert body["versions"]["items"][0]["index_status"] == "READY"
    assert body["versions"]["items"][0]["active_index_generation_id"] == str(receipt.generation_id)
    assert body["search_version_id"] == str(v1)

    # A second version that fails terminally shows FAILED with a DEAD job.
    v2 = env.add_version(doc)
    dead = env.add_job(doc, v2)
    env.queue.claim("w-3", lease_seconds=300)
    _job_row(env, dead, status="DEAD", lease_owner=None, lease_until=None, last_error_code="PARSE")
    _version_row(env, v2, index_status="FAILED", error_code="PARSE")
    body = _processing(app, env, doc)
    by_id = {entry["version_id"]: entry for entry in body["versions"]["items"]}
    assert by_id[str(v2)]["index_status"] == "FAILED"
    assert by_id[str(v2)]["active_index_generation_id"] is None
    assert {j["status"] for j in body["jobs"]} >= {"SUCCEEDED", "DEAD"}
    _no_forbidden_text(_get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant))


def test_reindex_in_flight_shows_leased_job_and_ready_version(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, staged = _publish(env, doc)
    _set_current(env, doc, v1)
    generation = staged.receipt.generation_id

    reindex = env.add_job(doc, v1, kind="REINDEX_VERSION")
    lease = env.queue.claim("w-r", lease_seconds=300)
    assert lease is not None and lease.job_id == reindex

    body = _processing(app, env, doc)
    job = body["jobs"][0]
    assert job["kind"] == "REINDEX_VERSION"
    assert job["status"] == "LEASED"
    version = body["versions"]["items"][0]
    assert version["index_status"] == "READY"
    assert version["active_index_generation_id"] == str(generation)
    assert body["search_version_id"] == str(v1)

    # The searchable evidence is still served while the reindex runs.
    extraction = _get(app, _extraction_path(doc, v1), tenant=doc.tenant)
    assert extraction.status_code == 200, extraction.text
    assert extraction.json()["generation_id"] == str(generation)


# ------------------------------------------------------------------------ authorization


def test_bob_gets_identical_404_and_admins_follow_the_policy(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    missing = uuid4()
    paths = [
        f"/v1/documents/{doc.document_id}/processing",
        _extraction_path(doc, v1),
        _chunks_path(doc, v1),
    ]

    bodies = []
    for path in paths:
        response = _get(app, path, tenant=doc.tenant, user=BOB)
        body = _assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
        body.pop("request_id")
        bodies.append(body)
        # Same status and body as a document that does not exist at all.
        absent = _get(app, path.replace(str(doc.document_id), str(missing)), tenant=doc.tenant)
        absent_body = _assert_problem(absent, 404, "DOCUMENT_NOT_FOUND")
        absent_body.pop("request_id")
        assert absent_body == body
    assert all(body == bodies[0] for body in bodies)

    # Each Bob request and each absent-document probe is audited once (requested IDs only).
    denied = env.rows(
        "SELECT metadata->>'action' FROM audit_events WHERE tenant_id = :t "
        "AND action = 'ACCESS_DENIED' AND outcome = 'DENIED'",
        {"t": doc.tenant},
    )
    assert sorted(row[0] for row in denied) == [
        "chunks",
        "chunks",
        "extraction",
        "extraction",
        "processing",
        "processing",
    ]

    # Same-tenant admin reads the document.
    for path in paths:
        response = _get(app, path, tenant=doc.tenant, user=ADMIN, roles=ROLE_ADMIN)
        assert response.status_code == 200, response.text

    # Admin of another tenant: uniform 404 (the document is not theirs).
    other_tenant = f"other-{doc.tenant}"
    for path in paths:
        response = _get(app, path, tenant=other_tenant, user=ADMIN, roles=ROLE_ADMIN)
        _assert_problem(response, 404, "DOCUMENT_NOT_FOUND")


def test_tenant_visibility_document_is_readable_by_a_colleague(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    _set_visibility(env, doc, "TENANT")
    for path in (
        f"/v1/documents/{doc.document_id}/processing",
        _extraction_path(doc, v1),
        _chunks_path(doc, v1),
    ):
        response = _get(app, path, tenant=doc.tenant, user=BOB)
        assert response.status_code == 200, response.text


def test_version_of_another_document_is_not_found(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    other = _alice_doc(env)
    _publish(env, doc)
    other_version, _ = _publish(env, other)
    response = _get(app, _chunks_path(doc, other_version), tenant=doc.tenant)
    _assert_problem(response, 404, "DOCUMENT_NOT_FOUND")


# -------------------------------------------------------------- evidence readiness and leaks


def test_building_and_failed_generations_never_appear(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, published = _publish(env, doc)
    _set_current(env, doc, v1)
    # v2 stays BUILDING (staged, not published); v3 is staged and then marked FAILED.
    v2 = env.add_version(doc)
    building = env.stage_version(doc, v2)
    v3 = env.add_version(doc)
    failed = env.stage_version(doc, v3)
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE index_generations SET status = 'FAILED' WHERE id = :g"),
            {"g": failed.receipt.generation_id},
        )
    staged_ids = [str(building.receipt.generation_id), str(failed.receipt.generation_id)]

    responses = [
        _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant),
        _get(app, _extraction_path(doc, v1), tenant=doc.tenant),
        _get(app, _chunks_path(doc, v1, "?limit=100"), tenant=doc.tenant),
        _get(app, _extraction_path(doc, v2), tenant=doc.tenant),
        _get(app, _chunks_path(doc, v3), tenant=doc.tenant),
    ]
    for response in responses:
        assert response.status_code in (200, 409), response.text
        for generation_id in staged_ids:
            assert generation_id not in response.text
    _assert_problem(responses[3], 409, "INDEX_NOT_READY")
    _assert_problem(responses[4], 409, "INDEX_NOT_READY")
    # Only the published generation's chunks are returned for v1.
    chunks = responses[2].json()["items"]
    assert chunks and all(
        c["generation_id"] == str(published.receipt.generation_id) for c in chunks
    )
    assert len(chunks) == published.receipt.expected_chunk_count
    _no_forbidden_text(*responses)


def test_historical_superseded_version_keeps_its_evidence(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, first = _publish(env, doc)
    _set_current(env, doc, v1)
    v2, second = _publish(env, doc)
    _set_current(env, doc, v2)

    body = _processing(app, env, doc)
    by_id = {entry["version_id"]: entry for entry in body["versions"]["items"]}
    assert by_id[str(v1)]["index_status"] == "SUPERSEDED"
    assert by_id[str(v1)]["active_index_generation_id"] == str(first.receipt.generation_id)
    assert body["search_version_id"] == str(v2)

    extraction = _get(app, _extraction_path(doc, v1), tenant=doc.tenant)
    assert extraction.status_code == 200, extraction.text
    assert extraction.json()["generation_id"] == str(first.receipt.generation_id)
    chunks = _get(app, _chunks_path(doc, v1), tenant=doc.tenant)
    assert chunks.status_code == 200, chunks.text
    assert chunks.json()["items"][0]["generation_id"] == str(first.receipt.generation_id)


def test_version_without_active_generation_is_index_not_ready(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    queued = env.add_version(doc)
    for path in (_extraction_path(doc, queued), _chunks_path(doc, queued)):
        _assert_problem(_get(app, path, tenant=doc.tenant), 409, "INDEX_NOT_READY")


def test_object_keys_never_appear_in_any_response(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    keys = [
        str(row[0])
        for row in env.rows(
            "SELECT object_key FROM document_versions WHERE tenant_id = :t "
            "UNION ALL SELECT structured_json_object_key FROM extractions WHERE tenant_id = :t",
            {"t": doc.tenant},
        )
    ]
    responses = [
        _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant),
        _get(app, _extraction_path(doc, v1, "?limit=200"), tenant=doc.tenant),
        _get(app, _chunks_path(doc, v1, "?limit=100"), tenant=doc.tenant),
    ]
    for response in responses:
        assert response.status_code == 200, response.text
        for key in keys:
            assert key not in response.text
    _no_forbidden_text(*responses)


# ---------------------------------------------------------------------- evidence content


def test_extraction_summary_and_blocks_are_stable_across_pages(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, staged = _publish(env, doc)
    full = _all_blocks(app, doc, v1, tenant=doc.tenant, limit=200)
    paged = _all_blocks(app, doc, v1, tenant=doc.tenant, limit=3)
    assert len(full) > 3
    assert [b["ordinal"] for b in full] == list(range(len(full)))
    assert paged == full
    assert len({b["ordinal"] for b in paged}) == len(paged)

    summary = _get(app, _extraction_path(doc, v1, "?limit=1"), tenant=doc.tenant).json()
    assert set(summary) == {
        "version_id",
        "generation_id",
        "extraction_id",
        "parser_id",
        "parser_version",
        "page_count",
        "language_detected",
        "created_at",
        "blocks",
    }
    assert summary["generation_id"] == str(staged.receipt.generation_id)
    assert summary["blocks"]["next_cursor"] is not None
    assert set(summary["blocks"]["items"][0]) == {
        "ordinal",
        "text",
        "section_path",
        "page_start",
        "page_end",
        "source_locator",
    }


def test_chunks_paginate_in_ordinal_order_without_embeddings(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, staged = _publish(env, doc)
    total = staged.receipt.expected_chunk_count
    assert total > 2
    chunks = _all_chunks(app, doc, v1, tenant=doc.tenant, limit=2)
    assert [c["ordinal"] for c in chunks] == list(range(total))
    assert len({c["id"] for c in chunks}) == total
    assert set(chunks[0]) == {
        "id",
        "generation_id",
        "ordinal",
        "content",
        "content_hash",
        "page_start",
        "page_end",
        "section_path",
        "char_start",
        "char_end",
        "token_count",
        "source_locator",
    }
    assert "embedding" not in json.dumps(chunks)


def test_cursor_from_a_replaced_generation_and_bad_cursors_are_422(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, first = _publish(env, doc)
    first_page = _get(app, _chunks_path(doc, v1, "?limit=1"), tenant=doc.tenant).json()
    cursor = first_page["next_cursor"]
    assert cursor is not None

    # Reindex the same version: a new generation becomes active.
    reindex = env.add_job(doc, v1, kind="REINDEX_VERSION")
    lease = env.queue.claim("w-re", lease_seconds=300)
    assert lease is not None and lease.job_id == reindex
    receipt = env.service().stage(lease, lambda: False)
    env.publish(Staged(reindex, lease, receipt))
    assert receipt.generation_id != first.receipt.generation_id

    stale = _get(app, _chunks_path(doc, v1, f"?limit=1&cursor={cursor}"), tenant=doc.tenant)
    _assert_problem(stale, 422, "VALIDATION_ERROR")
    for query in ("?cursor=not-a-cursor", "?limit=0", "?limit=101"):
        _assert_problem(
            _get(app, _chunks_path(doc, v1, query), tenant=doc.tenant), 422, "VALIDATION_ERROR"
        )
    # A block cursor is not a chunk cursor (different tag), and a chunk cursor is not a block one.
    fresh = _get(app, _extraction_path(doc, v1, "?limit=1"), tenant=doc.tenant).json()
    block_cursor = fresh["blocks"]["next_cursor"]
    _assert_problem(
        _get(app, _chunks_path(doc, v1, f"?cursor={block_cursor}"), tenant=doc.tenant),
        422,
        "VALIDATION_ERROR",
    )
    _assert_problem(
        _get(app, _extraction_path(doc, v1, f"?cursor={cursor}"), tenant=doc.tenant),
        422,
        "VALIDATION_ERROR",
    )
    too_big = _get(app, _extraction_path(doc, v1, "?limit=201"), tenant=doc.tenant)
    _assert_problem(too_big, 422, "VALIDATION_ERROR")


def test_missing_extraction_artifact_is_a_sanitized_internal_error(
    env: Env, s3_store: ObjectStore
) -> None:
    doc = _alice_doc(env)
    version_id, staged = _publish(env, doc)
    key = env.rows(
        "SELECT structured_json_object_key FROM extractions WHERE index_generation_id = :g",
        {"g": staged.receipt.generation_id},
    )[0][0]
    s3_store.delete(str(key))
    app = _app(env, env.engine, s3_store)

    response = _get(app, _extraction_path(doc, version_id), tenant=doc.tenant)

    body = _assert_problem(response, 500, "INTERNAL_ERROR")
    assert str(key) not in response.text
    assert "derived/" not in response.text
    assert "NoSuchKey" not in response.text
    assert body["detail"] == "The index evidence could not be read."


def test_unavailable_extraction_storage_maps_to_sanitized_503(
    env: Env, s3_test_settings: Settings
) -> None:
    doc = _alice_doc(env)
    version_id, _ = _publish(env, doc)
    closed_settings = s3_test_settings.model_copy(update={"s3_endpoint_url": "http://127.0.0.1:1"})
    unavailable_store = S3ObjectStore(closed_settings, connect_timeout=0.25, read_timeout=0.25)
    app = _app(env, env.engine, unavailable_store)

    response = _get(app, _extraction_path(doc, version_id), tenant=doc.tenant)

    body = _assert_problem(response, 503, "STORAGE_UNAVAILABLE")
    assert "127.0.0.1" not in response.text
    assert "derived/" not in response.text
    assert body["detail"] == "Index storage is temporarily unavailable. Retry later."


def test_processing_reads_are_audited(env: Env, app: FastAPI) -> None:
    """MVP-028b1: processing, extraction and chunk reads write one SUCCESS audit each."""
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    _set_current(env, doc, v1)

    assert _processing(app, env, doc, user=ALICE)["current_version_id"] == str(v1)
    assert _get(app, _extraction_path(doc, v1, "?limit=2"), tenant=doc.tenant).status_code == 200
    assert _get(app, _chunks_path(doc, v1, "?limit=2"), tenant=doc.tenant).status_code == 200

    with env.engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT action, outcome, document_id::text AS document_id,
                       document_version_id::text AS version_id, metadata
                FROM audit_events
                WHERE tenant_id = :t AND action = ANY(:actions)
                ORDER BY action
                """
            ),
            {"t": doc.tenant, "actions": ["PROCESSING_READ", "EXTRACTION_READ", "CHUNKS_READ"]},
        ).mappings()
        audited = [dict(row) for row in rows]

    assert [row["action"] for row in audited] == [
        "CHUNKS_READ",
        "EXTRACTION_READ",
        "PROCESSING_READ",
    ]
    for row in audited:
        assert row["outcome"] == "SUCCESS"
        assert row["document_id"] == str(doc.document_id)
        assert set(row["metadata"]) == {"page_size", "result_count"}
    assert audited[0]["version_id"] == str(v1)
    assert audited[1]["version_id"] == str(v1)
    assert audited[0]["metadata"]["page_size"] == "2"
