"""MVP-028b2: search audit, JOB_DEAD audit, added denial audits and job gauges (real PG + S3).

Search requests go through the real route, service and scope SQL; published state is built through
the real queue, staging and publication (``helpers_indexing``). The query text is distinctive so the
tests can prove it never reaches an audit row, a log line or a metric label.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from dkms.adapters.db.repositories import AuditRepository
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.job_gauges import sample_job_gauges
from dkms.application.job_queue import JobQueue
from dkms.application.read_service import ReadService
from dkms.application.search_service import SearchService
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.domain.audit import query_hash
from dkms.domain.jobs import JobLease
from dkms.main import create_app
from dkms.ports.embeddings import EmbeddingUnavailable
from dkms.telemetry.metrics import AUDIT_WRITE_FAILURES_TOTAL, JOBS_GAUGE, SEARCH_FAILURES_TOTAL
from integration.helpers_indexing import Doc, db_engine  # noqa: F401
from integration.helpers_indexing import Env as IndexEnv
from integration.test_audit_028b1 import (  # noqa: F401
    ALICE,
    BOB,
    SECRET_TITLE,
    engine,
    env,
    owner,
)
from integration.test_audit_028b1 import (
    Env as HttpEnv,
)

pytestmark = pytest.mark.integration

KEY = b"audit-query-key-0123456789abcdef"
MARKER = "zebrapermit"
BODY = f"{MARKER} requisitos para cercas cerca de humedales.".encode()
SEARCH_PATH = "/v1/knowledge/search"


class _FailingQueryEmbedder:
    """Provider double: the embedding service is down. Used only for the outage path."""

    def embed_query(self, query: str) -> list[float]:
        raise EmbeddingUnavailable("embedding service down")


def _settings() -> Settings:
    return Settings(_env_file=None, environment="test")


def _search_client(
    db: Engine, store: Any, *, embedder: Any = None, key: bytes | None = KEY
) -> TestClient:
    settings = _settings()
    factory = build_sessionmaker(db)
    search = SearchService(factory, embedder=embedder, audit_hash_key=key)
    services = ServiceContainer(
        settings,
        read_service=ReadService(factory, store, settings),
        search_service=search,  # type: ignore[arg-type]
    )
    app: FastAPI = create_app(settings, services=services)
    return TestClient(app, raise_server_exceptions=False)


def _headers(tenant: str, user: str = ALICE) -> dict[str, str]:
    return {"X-User-Id": user, "X-Tenant-Id": tenant}


def _published(idx: IndexEnv, tenant: str) -> Doc:
    doc = idx.new_document(tenant=tenant, owner=ALICE)
    version = idx.add_version(doc, data=BODY)
    idx.publish(idx.stage_version(doc, version))
    return doc


def _audit(db: Engine, tenant: str, action: str) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT tenant_id, action, outcome, actor_user_id, request_id, document_id::text "
                "AS document_id, document_version_id::text AS document_version_id, "
                "collection_id::text AS collection_id, metadata FROM audit_events "
                "WHERE tenant_id = :t AND action = :a ORDER BY occurred_at, id"
            ),
            {"t": tenant, "a": action},
        ).mappings()
        return [dict(row) for row in rows]


def _set_max_attempts(db: Engine, job_id: UUID, value: int) -> None:
    with db.begin() as conn:
        conn.execute(
            text("UPDATE processing_jobs SET max_attempts = :m WHERE id = :j"),
            {"m": value, "j": job_id},
        )


# ------------------------------------------------------------------------------- search audit


def test_search_success_writes_one_keyed_audit_row_without_query_text(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    _published(IndexEnv(db_engine, s3_store), tenant)
    client = _search_client(db_engine, s3_store)
    query = f"  {MARKER.upper()}  "

    response = client.post(
        SEARCH_PATH, json={"query": query, "mode": "keyword"}, headers=_headers(tenant)
    )

    assert response.status_code == 200, response.text
    result_count = len(response.json()["results"])
    assert result_count >= 1
    rows = _audit(db_engine, tenant, "SEARCH_EXECUTED")
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "SUCCESS"
    assert row["actor_user_id"] == ALICE
    assert row["document_id"] is None and row["document_version_id"] is None
    assert row["metadata"] == {
        "mode": "keyword",
        "limit": 10,
        "result_count": result_count,
        "outcome_code": "OK",
        "query_len": len(query),
        "filter_counts": {
            "collection_ids": 0,
            "document_types": 0,
            "reference": 0,
            "version_ids": 0,
        },
        "query_hash": query_hash(KEY, tenant, query),
    }
    serialized = json.dumps(row, default=str).lower()
    assert MARKER not in serialized


def test_search_audit_has_no_query_hash_without_a_configured_key(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    _published(IndexEnv(db_engine, s3_store), tenant)
    client = _search_client(db_engine, s3_store, key=None)

    response = client.post(
        SEARCH_PATH, json={"query": MARKER, "mode": "keyword"}, headers=_headers(tenant)
    )

    assert response.status_code == 200
    rows = _audit(db_engine, tenant, "SEARCH_EXECUTED")
    assert len(rows) == 1
    assert "query_hash" not in rows[0]["metadata"]
    assert rows[0]["metadata"]["outcome_code"] == "OK"


def test_embedding_outage_is_audited_as_a_failure_and_counted(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    _published(IndexEnv(db_engine, s3_store), tenant)
    client = _search_client(db_engine, s3_store, embedder=_FailingQueryEmbedder())
    failures_before = SEARCH_FAILURES_TOTAL.value({"reason": "embedding_unavailable"})

    response = client.post(
        SEARCH_PATH, json={"query": MARKER, "mode": "semantic"}, headers=_headers(tenant)
    )

    assert response.status_code == 503
    assert response.json()["code"] == "EMBEDDING_UNAVAILABLE"
    rows = _audit(db_engine, tenant, "SEARCH_EXECUTED")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "FAILURE"
    assert rows[0]["metadata"]["outcome_code"] == "EMBEDDING_UNAVAILABLE"
    assert rows[0]["metadata"]["result_count"] == 0
    assert rows[0]["metadata"]["mode"] == "semantic"
    assert MARKER not in json.dumps(rows[0], default=str).lower()
    assert SEARCH_FAILURES_TOTAL.value({"reason": "embedding_unavailable"}) - failures_before == 1


def test_schema_rejected_search_is_audited_as_an_invalid_failure(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    client = _search_client(db_engine, s3_store)
    invalid_before = SEARCH_FAILURES_TOTAL.value({"reason": "invalid"})

    empty = client.post(
        SEARCH_PATH, json={"query": "", "mode": "keyword"}, headers=_headers(tenant)
    )
    bad_mode = client.post(
        SEARCH_PATH, json={"query": MARKER, "mode": "bogus"}, headers=_headers(tenant)
    )

    assert empty.status_code == 422
    assert bad_mode.status_code == 422
    rows = _audit(db_engine, tenant, "SEARCH_EXECUTED")
    assert len(rows) == 2
    assert all(row["outcome"] == "FAILURE" for row in rows)
    assert all(row["metadata"]["outcome_code"] == "VALIDATION_ERROR" for row in rows)
    assert rows[0]["metadata"]["query_len"] == 0
    assert rows[0]["metadata"]["mode"] == "keyword"
    assert rows[1]["metadata"]["mode"] == "invalid"
    assert MARKER not in json.dumps(rows, default=str).lower()
    assert SEARCH_FAILURES_TOTAL.value({"reason": "invalid"}) - invalid_before == 2


def test_unreadable_collection_filter_is_audited_as_denied(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    _published(IndexEnv(db_engine, s3_store), tenant)
    client = _search_client(db_engine, s3_store)
    body = {"query": MARKER, "mode": "keyword", "filters": {"collection_ids": [str(uuid4())]}}

    response = client.post(SEARCH_PATH, json=body, headers=_headers(tenant))

    assert response.status_code == 404
    rows = _audit(db_engine, tenant, "SEARCH_EXECUTED")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "DENIED"
    assert rows[0]["metadata"]["outcome_code"] == "NOT_FOUND"
    assert rows[0]["metadata"]["filter_counts"]["collection_ids"] == 1
    assert str(body["filters"]["collection_ids"][0]) not in json.dumps(rows[0], default=str)


def test_search_audit_failure_leaves_the_response_unchanged(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    _published(IndexEnv(db_engine, s3_store), tenant)
    client = _search_client(db_engine, s3_store)
    body = {"query": MARKER, "mode": "keyword"}
    healthy = client.post(SEARCH_PATH, json=body, headers=_headers(tenant))
    assert healthy.status_code == 200

    def failing_insert(self: AuditRepository, **_: Any) -> None:
        raise RuntimeError(f"audit storage down {MARKER}")

    monkeypatch.setattr(AuditRepository, "insert", failing_insert)
    failures_before = AUDIT_WRITE_FAILURES_TOTAL.value()
    caplog.set_level(logging.ERROR, logger="dkms.application.audit")

    degraded = client.post(SEARCH_PATH, json=body, headers=_headers(tenant))

    assert degraded.status_code == 200
    assert degraded.json()["results"] == healthy.json()["results"]
    assert AUDIT_WRITE_FAILURES_TOTAL.value() - failures_before == 1
    failures = [r for r in caplog.records if r.getMessage() == "audit_write_failed"]
    assert len(failures) == 1
    assert getattr(failures[0], "action", None) == "SEARCH_EXECUTED"
    assert getattr(failures[0], "error_class", None) == "RuntimeError"
    assert MARKER not in caplog.text
    assert "audit storage down" not in caplog.text


# ------------------------------------------------------------------------------ JOB_DEAD


def _claimed_last_attempt(idx: IndexEnv, tenant: str) -> tuple[JobQueue, JobLease, Doc, UUID]:
    """A job whose single allowed attempt is claimed (max_attempts = 1)."""
    doc = idx.new_document(tenant=tenant, owner=ALICE)
    version = idx.add_version(doc)
    job = idx.add_job(doc, version)
    _set_max_attempts(idx.engine, job, 1)
    queue = JobQueue(UnitOfWork(build_sessionmaker(idx.engine)))
    lease = queue.claim("w-dead", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    return queue, lease, doc, version


def _raise_on_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_insert(self: AuditRepository, **_: Any) -> None:
        raise RuntimeError("audit storage down")

    monkeypatch.setattr(AuditRepository, "insert", failing_insert)


def test_fail_to_dead_writes_job_dead_in_the_dead_transition(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    idx = IndexEnv(db_engine, s3_store)
    queue, lease, doc, version = _claimed_last_attempt(idx, tenant)

    queue.fail(lease, code="CORRUPT_FILE", retryable=False)

    assert idx.job(lease.job_id)[0] == "DEAD"
    rows = _audit(db_engine, tenant, "JOB_DEAD")
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_user_id"] == "system:worker"
    assert row["outcome"] == "FAILURE"
    assert row["request_id"] == f"job-{lease.job_id}"
    assert row["document_id"] == str(doc.document_id)
    assert row["document_version_id"] == str(version)
    assert row["collection_id"] is None
    assert row["metadata"] == {"code": "CORRUPT_FILE", "attempts": 1}


def test_job_dead_audit_rolls_back_with_a_failed_dead_transition(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    idx = IndexEnv(db_engine, s3_store)
    queue, lease, _, _ = _claimed_last_attempt(idx, tenant)
    _raise_on_audit(monkeypatch)

    with pytest.raises(RuntimeError):
        queue.fail(lease, code="CORRUPT_FILE", retryable=False)
    monkeypatch.undo()

    assert idx.job(lease.job_id)[0] == "LEASED"
    assert _audit(db_engine, tenant, "JOB_DEAD") == []


def test_reaped_job_writes_job_dead_and_rolls_back_when_the_audit_fails(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = f"s28b2-{uuid4().hex[:10]}"
    idx = IndexEnv(db_engine, s3_store)
    queue, lease, doc, version = _claimed_last_attempt(idx, tenant)
    idx.expire_lease(lease.job_id)

    _raise_on_audit(monkeypatch)
    with pytest.raises(RuntimeError):
        queue.reap(limit=5)
    monkeypatch.undo()
    assert idx.job(lease.job_id)[0] == "LEASED"
    assert _audit(db_engine, tenant, "JOB_DEAD") == []

    assert queue.reap(limit=5) == 1
    assert idx.job(lease.job_id)[0] == "DEAD"
    rows = _audit(db_engine, tenant, "JOB_DEAD")
    assert len(rows) == 1
    assert rows[0]["actor_user_id"] == "system:worker"
    assert rows[0]["document_id"] == str(doc.document_id)
    assert rows[0]["document_version_id"] == str(version)
    assert rows[0]["metadata"] == {"code": "WORKER_CRASH_LOOP", "attempts": 1}


# ------------------------------------------------------------------------------ job gauges


def test_job_gauges_count_queued_and_dead_jobs_from_the_database(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,
) -> None:
    idx = IndexEnv(db_engine, s3_store)
    states = {"PENDING": 0, "RETRY_WAIT": 0, "DEAD": 0, "SUCCEEDED": 0}
    for state in ("PENDING", "RETRY_WAIT", "DEAD", "SUCCEEDED"):
        doc = idx.new_document(tenant=f"s28b2-{uuid4().hex[:10]}", owner=ALICE)
        job = idx.add_job(doc, idx.add_version(doc))
        if state != "PENDING":
            with db_engine.begin() as conn:
                conn.execute(
                    text("UPDATE processing_jobs SET status = :s WHERE id = :j"),
                    {"s": state, "j": job},
                )
        states[state] += 1

    with build_sessionmaker(db_engine)() as session:
        sampled = sample_job_gauges(session)

    expected_queued = states["PENDING"] + states["RETRY_WAIT"]
    assert sampled == {"queued": expected_queued, "dead": states["DEAD"]}
    assert JOBS_GAUGE.value({"state": "queued"}) == expected_queued
    assert JOBS_GAUGE.value({"state": "dead"}) == states["DEAD"]


# ------------------------------------------------------------------------- added denials


def test_added_read_denials_are_audited_and_leave_the_404s_unchanged(
    env: HttpEnv,  # noqa: F811
) -> None:
    app = env.app()
    doc = env.upload_ok(app)
    cid = env.call(app, "POST", "/v1/collections", json_body={"name": "Permits"}).json()["id"]

    statuses = [
        env.call(app, "GET", f"/v1/documents/{doc}", user=BOB).status_code,
        env.call(app, "GET", f"/v1/documents/{doc}/versions?limit=5", user=BOB).status_code,
        env.call(app, "GET", f"/v1/collections/{cid}", user=BOB).status_code,
        env.call(app, "GET", f"/v1/collections/{cid}/documents?limit=5", user=BOB).status_code,
    ]

    assert statuses == [404, 404, 404, 404]
    rows = env.audit(action="ACCESS_DENIED")
    assert len(rows) == 4
    by_action = {row["metadata"]["action"]: row for row in rows}
    assert set(by_action) == {"document_read", "version_list", "collection_read", "document_list"}
    assert all(row["outcome"] == "DENIED" and row["actor_user_id"] == BOB for row in rows)
    assert by_action["document_read"]["document_id"] == doc
    assert by_action["version_list"]["document_id"] == doc
    assert by_action["collection_read"]["collection_id"] == cid
    assert by_action["document_list"]["collection_id"] == cid
    serialized = json.dumps(rows, default=str)
    assert SECRET_TITLE not in serialized
    assert ALICE not in serialized
