"""MVP-023b: POST /v1/documents/{id}/versions/{vid}/reindex over HTTP (real PostgreSQL and S3).

Published state is built through the real queue (claim), staging (IndexingService) and publication
(PublicationService) via ``integration.helpers_indexing``. Requests go through Starlette's
TestClient, so identity parsing, body validation and problem handlers run for real. The worker run
for a reindex job is the real IndexingService/PublicationService with the fake embedder.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.application.read_service import ReadService
from dkms.application.reindex_service import ReindexService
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
NOT_FOUND_FIELDS = ("type", "title", "status", "detail", "code")


# ----------------------------------------------------------------------- setup


def _app(env: Env, db: Engine, store: ObjectStore) -> FastAPI:
    session_factory = build_sessionmaker(db)
    services = ServiceContainer(
        env.settings,
        read_service=ReadService(session_factory, store, env.settings),
        reindex_service=ReindexService(session_factory, env.settings),
    )
    return create_app(env.settings, services=services)


def _headers(tenant: str, user: str, roles: str | None) -> dict[str, str]:
    headers = {"X-User-Id": user, "X-Tenant-Id": tenant}
    if roles is not None:
        headers["X-User-Roles"] = roles
    return headers


def _post(
    app: FastAPI,
    doc_id: UUID,
    version_id: UUID,
    *,
    tenant: str,
    user: str = ALICE,
    roles: str | None = None,
    body: Any = None,
) -> Any:
    path = f"/v1/documents/{doc_id}/versions/{version_id}/reindex"
    client = TestClient(app, raise_server_exceptions=False)
    return client.post(
        path, json={} if body is None else body, headers=_headers(tenant, user, roles)
    )


def _get(app: FastAPI, path: str, *, tenant: str, user: str = ALICE) -> Any:
    client = TestClient(app, raise_server_exceptions=False)
    return client.get(path, headers=_headers(tenant, user, None))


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
    result = env.publish(staged)
    assert result.version_id == version_id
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


def _archive(env: Env, doc: Doc) -> None:
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE id = :d"),
            {"d": doc.document_id},
        )


def _reindex_jobs(env: Env, version_id: UUID) -> list[tuple[Any, ...]]:
    return env.rows(
        "SELECT id, status, kind, pipeline_fingerprint, run_key, attempts, max_attempts, "
        "claim_generation FROM processing_jobs WHERE document_version_id = :v "
        "AND kind = 'REINDEX_VERSION' ORDER BY created_at, id",
        {"v": version_id},
    )


def _active_reindex(env: Env, version_id: UUID) -> list[tuple[Any, ...]]:
    return [
        row
        for row in _reindex_jobs(env, version_id)
        if row[1] in ("PENDING", "LEASED", "RETRY_WAIT")
    ]


def _pointers(env: Env, doc: Doc) -> tuple[Any, ...]:
    return env.rows(
        "SELECT current_version_id, search_version_id, row_revision FROM documents WHERE id = :d",
        {"d": doc.document_id},
    )[0]


def _version_count(env: Env, doc: Doc) -> int:
    return int(
        env.scalar(
            "SELECT count(*) FROM document_versions WHERE document_id = :d",
            {"d": doc.document_id},
        )
    )


def _reindex_audit(env: Env, doc: Doc) -> int:
    return int(
        env.scalar(
            "SELECT count(*) FROM audit_events "
            "WHERE tenant_id = :t AND action = 'REINDEX_REQUESTED'",
            {"t": doc.tenant},
        )
    )


def _active_generation(env: Env, version_id: UUID) -> UUID:
    value = env.scalar(
        "SELECT active_index_generation_id FROM document_versions WHERE id = :v", {"v": version_id}
    )
    assert value is not None
    return value  # type: ignore[no-any-return]


def _complete_reindex(env: Env, job_id: UUID, worker: str = "w-reindex") -> Any:
    """Claim the reindex job, stage it with the real service and publish it (real 021 and 022)."""
    lease = env.queue.claim(worker, lease_seconds=300)
    assert lease is not None and lease.job_id == job_id
    receipt = env.service().stage(lease, lambda: False)
    return env.service_under_test.publish(lease, receipt)


@pytest.fixture
def env_with_db(db_engine: Engine, s3_store: ObjectStore) -> Iterator[tuple[Env, Engine]]:  # noqa: F811
    yield Env(db_engine, s3_store), db_engine


@pytest.fixture
def env(env_with_db: tuple[Env, Engine]) -> Env:
    return env_with_db[0]


@pytest.fixture
def app(env_with_db: tuple[Env, Engine], s3_store: ObjectStore) -> FastAPI:
    env, db = env_with_db
    return _app(env, db, s3_store)


def _alice_doc(env: Env) -> Doc:
    return env.new_document(owner=ALICE)


# ----------------------------------------------------------------------- accepted


def test_owner_reindex_of_ready_version_is_accepted_and_changes_no_state(
    env: Env, app: FastAPI
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    _set_current(env, doc, v1)
    gen_before = _active_generation(env, v1)
    pointers_before = _pointers(env, doc)
    version_row_before = env.rows("SELECT * FROM document_versions WHERE id = :v", {"v": v1})
    versions_before = _version_count(env, doc)
    assert pointers_before[1] == v1  # search pointer = v1 after the first publication

    response = _post(app, doc.document_id, v1, tenant=doc.tenant)

    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"job_id", "document_id", "version_id", "kind", "status", "links"}
    assert body["document_id"] == str(doc.document_id)
    assert body["version_id"] == str(v1)
    assert body["kind"] == "REINDEX_VERSION"
    assert body["status"] == "PENDING"
    assert body["links"] == {"processing": f"/v1/documents/{doc.document_id}/processing"}
    assert response.headers["location"] == body["links"]["processing"]
    _no_forbidden_text(response)
    assert str(gen_before) not in response.text

    jobs = _reindex_jobs(env, v1)
    assert len(jobs) == 1
    job_id, status, kind, fingerprint, run_key, attempts, max_attempts, claim_gen = jobs[0]
    assert str(job_id) == body["job_id"]
    assert (status, kind, attempts, claim_gen) == ("PENDING", "REINDEX_VERSION", 0, 0)
    assert fingerprint == compute_pipeline_fingerprint(env.settings)
    assert max_attempts == env.settings.worker_max_attempts
    assert isinstance(run_key, UUID)

    # No new version, no pointer, status or generation movement.
    assert _version_count(env, doc) == versions_before
    assert _pointers(env, doc) == pointers_before
    assert env.rows("SELECT * FROM document_versions WHERE id = :v", {"v": v1}) == (
        version_row_before
    )
    assert env.version(v1) == ("READY", gen_before, None)
    assert _reindex_audit(env, doc) == 1

    # The processing view shows the PENDING reindex next to the READY version.
    processing = _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant)
    assert processing.status_code == 200, processing.text
    view = processing.json()
    assert view["search_version_id"] == str(v1)
    assert view["versions"]["items"][0]["index_status"] == "READY"
    assert view["versions"]["items"][0]["active_index_generation_id"] == str(gen_before)
    statuses = [(j["id"], j["kind"], j["status"]) for j in view["jobs"]]
    assert (str(job_id), "REINDEX_VERSION", "PENDING") in statuses
    _no_forbidden_text(processing)


def test_reindex_runs_to_publication_and_keeps_the_search_pointer(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    gen_old = _active_generation(env, v1)
    pointers_before = _pointers(env, doc)

    response = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert response.status_code == 202, response.text
    job_id = UUID(response.json()["job_id"])

    result = _complete_reindex(env, job_id)

    gen_new = _active_generation(env, v1)
    assert gen_new != gen_old
    assert result.generation_id == gen_new
    assert result.promoted is False  # same version as the searchable one: pointer unchanged
    assert env.generation(gen_new)[0] == "READY"
    assert env.generation(gen_old)[0] == "READY"  # the old generation stays readable
    assert env.job(job_id)[0] == "SUCCEEDED"
    assert env.version(v1) == ("READY", gen_new, None)
    assert _pointers(env, doc) == pointers_before  # search pointer and revision unchanged
    assert _version_count(env, doc) == 1

    # Evidence is served from the new active generation, and the search pointer still names v1.
    processing = _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant).json()
    assert processing["search_version_id"] == str(v1)
    chunks = _get(app, f"/v1/documents/{doc.document_id}/versions/{v1}/chunks", tenant=doc.tenant)
    assert chunks.status_code == 200, chunks.text
    assert chunks.json()["items"][0]["generation_id"] == str(gen_new)
    _no_forbidden_text(chunks)


def test_reindex_of_historical_version_is_accepted_and_never_promotes(
    env: Env, app: FastAPI
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    v2, _ = _publish(env, doc)
    assert env.version(v1)[0] == "SUPERSEDED"
    assert _pointers(env, doc)[1] == v2

    response = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert response.status_code == 202, response.text
    job_id = UUID(response.json()["job_id"])
    pointers_before = _pointers(env, doc)

    result = _complete_reindex(env, job_id)

    assert result.promoted is False
    assert _pointers(env, doc) == pointers_before
    assert _pointers(env, doc)[1] == v2
    assert env.version(v1)[0] == "SUPERSEDED"
    assert env.job(job_id)[0] == "SUCCEEDED"


def test_failed_reindex_of_ready_version_leaves_it_ready_and_searchable(
    env: Env, app: FastAPI
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    gen = _active_generation(env, v1)
    pointers_before = _pointers(env, doc)

    response = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert response.status_code == 202, response.text
    job_id = UUID(response.json()["job_id"])

    lease = env.queue.claim("w-reindex", lease_seconds=300)
    assert lease is not None and lease.job_id == job_id
    env.queue.fail(lease, code="PARSE_UNREADABLE", retryable=False)

    assert env.job(job_id)[0] == "DEAD"
    assert env.job(job_id)[2] == "PARSE_UNREADABLE"
    assert env.version(v1) == ("READY", gen, None)  # index_status and active generation untouched
    assert env.generation(gen)[0] == "READY"
    assert _pointers(env, doc) == pointers_before
    chunks = _get(app, f"/v1/documents/{doc.document_id}/versions/{v1}/chunks", tenant=doc.tenant)
    assert chunks.status_code == 200, chunks.text
    processing = _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant).json()
    dead = [j for j in processing["jobs"] if j["id"] == str(job_id)]
    assert dead[0]["status"] == "DEAD"
    assert dead[0]["last_error_detail"] is None
    assert processing["versions"]["items"][0]["index_status"] == "READY"


# ----------------------------------------------------------------------- one active job


def test_second_request_while_pending_leased_or_retry_wait_is_409(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)

    first = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert first.status_code == 202, first.text
    job_id = UUID(first.json()["job_id"])

    # PENDING
    second = _post(app, doc.document_id, v1, tenant=doc.tenant)
    _assert_problem(second, 409, "REINDEX_ALREADY_RUNNING")
    assert len(_reindex_jobs(env, v1)) == 1
    assert _reindex_audit(env, doc) == 1

    # LEASED
    lease = env.queue.claim("w-reindex", lease_seconds=300)
    assert lease is not None and lease.job_id == job_id
    _assert_problem(
        _post(app, doc.document_id, v1, tenant=doc.tenant), 409, "REINDEX_ALREADY_RUNNING"
    )

    # RETRY_WAIT
    env.queue.fail(lease, code="STORAGE_UNAVAILABLE", retryable=True)
    assert env.job(job_id)[0] == "RETRY_WAIT"
    _assert_problem(
        _post(app, doc.document_id, v1, tenant=doc.tenant), 409, "REINDEX_ALREADY_RUNNING"
    )
    assert len(_reindex_jobs(env, v1)) == 1


def test_new_reindex_is_accepted_after_the_previous_run_is_dead_or_succeeded(
    env: Env, app: FastAPI
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)

    first = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert first.status_code == 202, first.text
    job_id = UUID(first.json()["job_id"])
    lease = env.queue.claim("w-reindex", lease_seconds=300)
    assert lease is not None
    env.queue.fail(lease, code="PARSE_UNREADABLE", retryable=False)
    assert env.job(job_id)[0] == "DEAD"

    retry = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert retry.status_code == 202, retry.text
    second_job = UUID(retry.json()["job_id"])
    assert second_job != job_id

    _complete_reindex(env, second_job)
    assert env.job(second_job)[0] == "SUCCEEDED"

    third = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert third.status_code == 202, third.text
    assert env.job(UUID(third.json()["job_id"]))[0] == "PENDING"
    assert len(_reindex_jobs(env, v1)) == 3
    assert env.version(v1)[0] == "READY"


def test_concurrent_requests_give_exactly_one_202_and_one_409(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    barrier = threading.Barrier(2)
    statuses: list[int] = []
    codes: list[str] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def post() -> None:
        try:
            barrier.wait(timeout=30)
            response = _post(app, doc.document_id, v1, tenant=doc.tenant)
            with lock:
                statuses.append(response.status_code)
                if response.status_code != 202:
                    codes.append(response.json()["code"])
        except BaseException as exc:  # surfaced below; a thread must never fail silently
            errors.append(exc)

    threads = [threading.Thread(target=post) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, errors
    assert sorted(statuses) == [202, 409]
    assert codes == ["REINDEX_ALREADY_RUNNING"]
    assert len(_active_reindex(env, v1)) == 1
    assert len(_reindex_jobs(env, v1)) == 1
    assert _reindex_audit(env, doc) == 1


# ----------------------------------------------------------------------- authorization


def test_bob_on_private_document_gets_the_same_404_as_an_absent_document(
    env: Env, app: FastAPI
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    jobs_before = len(_reindex_jobs(env, v1))

    denied = _post(app, doc.document_id, v1, tenant=doc.tenant, user=BOB)
    absent = _post(app, uuid4(), uuid4(), tenant=doc.tenant, user=BOB)

    denied_body = _assert_problem(denied, 404, "DOCUMENT_NOT_FOUND")
    absent_body = _assert_problem(absent, 404, "DOCUMENT_NOT_FOUND")
    assert {k: denied_body[k] for k in NOT_FOUND_FIELDS} == {
        k: absent_body[k] for k in NOT_FOUND_FIELDS
    }
    assert len(_reindex_jobs(env, v1)) == jobs_before
    assert "reindex" not in denied.text.lower()
    _no_forbidden_text(denied, absent)


def test_bob_on_tenant_visible_document_is_404_because_read_only_cannot_reindex(
    env: Env, app: FastAPI
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    _set_visibility(env, doc, "TENANT")

    # Bob can read the document (processing is 200) but cannot reindex it.
    readable = _get(app, f"/v1/documents/{doc.document_id}/processing", tenant=doc.tenant, user=BOB)
    assert readable.status_code == 200, readable.text

    response = _post(app, doc.document_id, v1, tenant=doc.tenant, user=BOB)
    _assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
    assert _reindex_jobs(env, v1) == []


def test_same_tenant_admin_may_reindex(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)

    response = _post(app, doc.document_id, v1, tenant=doc.tenant, user=ADMIN, roles=ROLE_ADMIN)

    assert response.status_code == 202, response.text
    assert len(_reindex_jobs(env, v1)) == 1


def test_other_tenant_admin_gets_404(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    other_tenant = f"{doc.tenant}-other"

    response = _post(app, doc.document_id, v1, tenant=other_tenant, user=ADMIN, roles=ROLE_ADMIN)

    _assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
    assert _reindex_jobs(env, v1) == []


def test_version_of_another_document_is_the_same_404(env: Env, app: FastAPI) -> None:
    doc_a = _alice_doc(env)
    doc_b = env.new_document(owner=ALICE)
    v_a, _ = _publish(env, doc_a)
    v_b, _ = _publish(env, doc_b)

    mismatched = _post(app, doc_a.document_id, v_b, tenant=doc_a.tenant)
    absent_version = _post(app, doc_a.document_id, uuid4(), tenant=doc_a.tenant)
    absent_doc = _post(app, uuid4(), v_a, tenant=doc_a.tenant)

    bodies = [
        _assert_problem(r, 404, "DOCUMENT_NOT_FOUND")
        for r in (mismatched, absent_version, absent_doc)
    ]
    assert all(
        {k: b[k] for k in NOT_FOUND_FIELDS} == {k: bodies[0][k] for k in NOT_FOUND_FIELDS}
        for b in bodies
    )
    assert _reindex_jobs(env, v_b) == []
    assert _reindex_jobs(env, v_a) == []


def test_archived_document_is_404(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    _archive(env, doc)

    response = _post(app, doc.document_id, v1, tenant=doc.tenant)

    _assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
    assert _reindex_jobs(env, v1) == []


@pytest.mark.parametrize(
    "body",
    [{"priority": 1}, {"run_key": str(uuid4())}, {"fingerprint": None}, [], "not-an-object"],
)
def test_non_empty_or_non_object_body_is_422_and_creates_no_job(
    env: Env, app: FastAPI, body: Any
) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)

    response = _post(app, doc.document_id, v1, tenant=doc.tenant, body=body)

    _assert_problem(response, 422, "VALIDATION_ERROR")
    assert _reindex_jobs(env, v1) == []
    assert _reindex_audit(env, doc) == 0


def test_absent_body_is_422(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        f"/v1/documents/{doc.document_id}/versions/{v1}/reindex",
        headers=_headers(doc.tenant, ALICE, None),
    )
    _assert_problem(response, 422, "VALIDATION_ERROR")
    assert _reindex_jobs(env, v1) == []


def test_no_identity_is_401(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(f"/v1/documents/{doc.document_id}/versions/{v1}/reindex", json={})
    _assert_problem(response, 401, "UNAUTHENTICATED")
    assert _reindex_jobs(env, v1) == []


def test_idempotency_key_is_not_required(env: Env, app: FastAPI) -> None:
    doc = _alice_doc(env)
    v1, _ = _publish(env, doc)
    response = _post(app, doc.document_id, v1, tenant=doc.tenant)
    assert response.status_code == 202
    assert "idempotency-key" not in {k.lower() for k in response.headers}
