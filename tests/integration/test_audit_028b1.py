"""MVP-028b1: audit coverage over HTTP against real PostgreSQL and S3.

Covers: read success audits (short transactions), read-audit failure isolation, mutation audit
atomicity (rolls back with the mutation and aborts it when the insert fails), denial rows without
foreign details, upload rejection audits and counters, and missing identity (no audit, no tenant).
Failure injection patches the audit repository or a service seam; no sleeps are used.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from dkms.adapters.db.repositories import AuditRepository
from dkms.application import collection_service as collection_module
from dkms.application import document_service as document_module
from dkms.telemetry.metrics import (
    AUDIT_WRITE_FAILURES_TOTAL,
    IDEMPOTENCY_CONFLICTS_TOTAL,
    UPLOAD_FAILURES_TOTAL,
)
from integration import helpers_audit as audit_fixtures
from integration.helpers_audit import ALICE, BOB, SECRET_TITLE, Env

# The fixtures live in helpers_audit. Module-level names make pytest register them in this module
# too; `env` needs `engine` and `owner` by name, so all three are bound here.
engine = audit_fixtures.engine
owner = audit_fixtures.owner
env = audit_fixtures.env

pytestmark = pytest.mark.integration

ALLOWED_METADATA_KEYS = {"page_size", "result_count"}
READ_ACTIONS = {
    "DOCUMENT_READ",
    "DOCUMENT_LISTED",
    "VERSION_LISTED",
    "COLLECTION_READ",
    "COLLECTION_LISTED",
}


def _failing_insert(self: AuditRepository, **_: Any) -> None:
    raise RuntimeError(f"audit storage down {SECRET_TITLE}")


@pytest.fixture
def fail_audit_inserts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every audit insert raises. The message is secret-shaped to prove it is never logged."""

    monkeypatch.setattr(AuditRepository, "insert", _failing_insert)


# --------------------------------------------------------------------- read success audits


def test_document_collection_and_list_reads_write_success_audits(env: Env) -> None:
    app = env.app()
    doc = env.upload_ok(app)
    cid = env.call(app, "POST", "/v1/collections", json_body={"name": "Permits"}).json()["id"]
    assert (
        env.call(
            app, "POST", f"/v1/collections/{cid}/documents", json_body={"document_id": doc}
        ).status_code
        == 201
    )

    assert env.call(app, "GET", f"/v1/documents/{doc}").status_code == 200
    assert env.call(app, "GET", "/v1/documents?limit=5").status_code == 200
    assert env.call(app, "GET", f"/v1/documents/{doc}/versions?limit=5").status_code == 200
    assert env.call(app, "GET", f"/v1/collections/{cid}").status_code == 200
    assert env.call(app, "GET", "/v1/collections?limit=5").status_code == 200
    assert env.call(app, "GET", f"/v1/collections/{cid}/documents?limit=5").status_code == 200

    expected = {
        "DOCUMENT_READ": 1,
        "DOCUMENT_LISTED": 2,  # /v1/documents and the collection's member list
        "VERSION_LISTED": 1,
        "COLLECTION_READ": 1,
        "COLLECTION_LISTED": 1,
    }
    for action, count in expected.items():
        rows = env.audit(action=action)
        assert len(rows) == count, (action, rows)
        assert all(row["outcome"] == "SUCCESS" for row in rows)
        assert all(row["actor_user_id"] == ALICE for row in rows)

    member_rows = [r for r in env.audit(action="DOCUMENT_LISTED") if r["collection_id"] == cid]
    assert len(member_rows) == 1
    assert env.audit(action="DOCUMENT_READ")[0]["document_id"] == doc
    assert env.audit(action="COLLECTION_READ")[0]["collection_id"] == cid

    for row in env.audit():
        assert SECRET_TITLE not in json.dumps(row, default=str)
        if row["action"] in READ_ACTIONS:
            assert set(row["metadata"]) <= ALLOWED_METADATA_KEYS, row["metadata"]


# --------------------------------------------------------------- read audit failure isolation


def test_read_audit_failure_leaves_the_response_unchanged(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = env.app()
    doc = env.upload_ok(app)  # written while audit inserts still succeed
    before = AUDIT_WRITE_FAILURES_TOTAL.value()
    monkeypatch.setattr(AuditRepository, "insert", _failing_insert)

    caplog.set_level(logging.ERROR, logger="dkms.application.audit")
    get_response = env.call(app, "GET", f"/v1/documents/{doc}")
    list_response = env.call(app, "GET", "/v1/documents?limit=5")

    assert get_response.status_code == 200, get_response.text
    assert get_response.json()["id"] == doc
    assert get_response.json()["title"] == SECRET_TITLE
    assert list_response.status_code == 200, list_response.text
    assert [item["id"] for item in list_response.json()["items"]] == [doc]
    assert AUDIT_WRITE_FAILURES_TOTAL.value() - before == 2

    failures = [r for r in caplog.records if r.getMessage() == "audit_write_failed"]
    assert len(failures) == 2
    assert all(getattr(r, "error_class", None) == "RuntimeError" for r in failures)
    assert all(getattr(r, "action", None) in {"DOCUMENT_READ", "DOCUMENT_LISTED"} for r in failures)
    assert "audit storage down" not in caplog.text
    assert SECRET_TITLE not in caplog.text


def test_read_response_is_identical_with_and_without_audit_failure(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = env.app()
    doc = env.upload_ok(app)
    healthy = env.call(app, "GET", f"/v1/documents/{doc}").json()
    monkeypatch.setattr(AuditRepository, "insert", _failing_insert)
    degraded = env.call(app, "GET", f"/v1/documents/{doc}")
    assert degraded.status_code == 200
    assert degraded.json() == healthy


# -------------------------------------------------------------- mutation atomicity


def test_collection_audit_rolls_back_with_the_mutation(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = env.app()

    def fail_after_audit(view_row: Any) -> Any:
        raise RuntimeError("failure after the audit insert")

    # _view runs after the audit insert inside the same transaction.
    monkeypatch.setattr(collection_module, "_view", fail_after_audit)
    response = env.call(app, "POST", "/v1/collections", json_body={"name": "Rollback"})

    assert response.status_code == 500
    assert env.count("collections") == 0
    assert env.audit(action="COLLECTION_CREATED") == []


def test_document_audit_rolls_back_with_the_mutation(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = env.app()

    def fail_after_audit(*_: Any, **__: Any) -> Any:
        raise RuntimeError("failure after the audit insert")

    # accepted_body runs after the DOCUMENT_CREATED insert inside the same transaction.
    monkeypatch.setattr(document_module, "accepted_body", fail_after_audit)
    response = env.upload(app)

    assert response.status_code == 500
    assert env.count("documents") == 0
    assert env.count("document_versions") == 0
    assert env.audit(action="DOCUMENT_CREATED") == []


def test_collection_mutation_aborts_when_its_audit_insert_fails(
    env: Env, fail_audit_inserts: None
) -> None:
    app = env.app()
    response = env.call(app, "POST", "/v1/collections", json_body={"name": "NoAudit"})

    assert response.status_code == 500
    assert env.count("collections") == 0


def test_document_mutation_aborts_when_its_audit_insert_fails(
    env: Env, fail_audit_inserts: None
) -> None:
    app = env.app()
    response = env.upload(app)

    assert response.status_code == 500
    assert env.count("documents") == 0
    assert env.count("document_versions") == 0
    assert env.count("processing_jobs") == 0


# ------------------------------------------------------------------------- denials


def test_denial_rows_carry_no_foreign_resource_details(env: Env) -> None:
    app = env.app()
    doc = env.upload_ok(app)

    processing = env.call(app, "GET", f"/v1/documents/{doc}/processing", user=BOB)
    assert processing.status_code == 404
    denied = env.audit(action="ACCESS_DENIED")
    assert len(denied) == 1
    assert denied[0]["outcome"] == "DENIED"
    assert denied[0]["actor_user_id"] == BOB
    assert denied[0]["metadata"] == {"action": "processing"}
    serialized = json.dumps(denied[0], default=str)
    assert SECRET_TITLE not in serialized
    assert ALICE not in serialized

    append = env.upload(app, path=f"/v1/documents/{doc}/versions", user=BOB)
    assert append.status_code == 404
    rejected = env.audit(action="UPLOAD_REJECTED")
    assert len(rejected) == 1
    row = rejected[0]
    assert row["outcome"] == "DENIED"
    assert row["metadata"] == {"code": "DOCUMENT_NOT_FOUND"}
    assert row["document_id"] is None
    assert row["document_version_id"] is None
    assert doc not in json.dumps(row, default=str)
    assert ALICE not in json.dumps(row, default=str)


# ------------------------------------------------------------------- upload rejections


def test_upload_rejections_are_audited_and_counted(env: Env) -> None:
    app = env.app()
    validation_before = UPLOAD_FAILURES_TOTAL.value({"reason": "validation"})
    conflict_before = UPLOAD_FAILURES_TOTAL.value({"reason": "conflict"})

    bad = env.upload(app, metadata={"language": "en"})  # title missing
    assert bad.status_code == 422, bad.text
    code = bad.json()["code"]

    key = f"reuse-{uuid4().hex[:16]}"
    first = env.upload(app, key=key)
    assert first.status_code == 202, first.text
    reused = env.upload(app, key=key, file_bytes=b"different content entirely\n")
    assert reused.status_code == 409, reused.text
    assert reused.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    rows = env.audit(action="UPLOAD_REJECTED")
    assert [(r["outcome"], r["metadata"]) for r in rows] == [
        ("FAILURE", {"code": code}),
        ("FAILURE", {"code": "IDEMPOTENCY_KEY_REUSED"}),
    ]
    for row in rows:
        serialized = json.dumps(row, default=str)
        assert SECRET_TITLE not in serialized
        assert "secret-guide.txt" not in serialized
        assert row["document_id"] is None

    assert UPLOAD_FAILURES_TOTAL.value({"reason": "validation"}) - validation_before == 1
    assert UPLOAD_FAILURES_TOTAL.value({"reason": "conflict"}) - conflict_before == 1


def test_idempotency_conflict_counter_counts_reuse_once_and_not_successful_replays(
    env: Env,
) -> None:
    """S11-013e: same key and different payload counts once; a successful replay never counts."""
    app = env.app()
    reused_before = IDEMPOTENCY_CONFLICTS_TOTAL.value({"reason": "IDEMPOTENCY_KEY_REUSED"})
    key = f"metric-{uuid4().hex[:16]}"

    first = env.upload(app, key=key)
    assert first.status_code == 202, first.text
    replay = env.upload(app, key=key)
    assert replay.status_code == 202, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert IDEMPOTENCY_CONFLICTS_TOTAL.value({"reason": "IDEMPOTENCY_KEY_REUSED"}) == reused_before

    reused = env.upload(app, key=key, file_bytes=b"different content entirely\n")
    assert reused.status_code == 409, reused.text
    assert reused.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert (
        IDEMPOTENCY_CONFLICTS_TOTAL.value({"reason": "IDEMPOTENCY_KEY_REUSED"}) - reused_before == 1
    )


def test_upload_rejection_audit_failure_only_logs(
    env: Env, fail_audit_inserts: None, caplog: pytest.LogCaptureFixture
) -> None:
    app = env.app()
    caplog.set_level(logging.ERROR, logger="dkms.application.audit")
    response = env.upload(app, metadata={"language": "en"})

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    failures = [r for r in caplog.records if r.getMessage() == "audit_write_failed"]
    assert len(failures) == 1
    assert getattr(failures[0], "action", None) == "UPLOAD_REJECTED"
    assert SECRET_TITLE not in caplog.text


# ------------------------------------------------------------------ missing identity


def test_missing_identity_writes_no_audit_and_invents_no_tenant(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    app = env.app()
    caplog.set_level(logging.WARNING, logger="dkms.api.identity")

    get_response = env.call(app, "GET", f"/v1/documents/{uuid4()}", user=None, tenant=env.tenant)
    post_response = env.upload(app, user="")  # blank user: identity rejected before the body
    no_tenant = env.call(app, "GET", "/v1/collections", user=ALICE, omit_tenant=True)

    for response in (get_response, no_tenant):
        assert response.status_code == 401, response.text
        assert response.json()["code"] == "UNAUTHENTICATED"
        assert env.audit(request_id=response.headers["x-request-id"]) == []
    assert post_response.status_code == 401, post_response.text
    assert env.audit(request_id=post_response.headers["x-request-id"]) == []

    # No request in this test was authenticated, so the tenant has no audit rows at all.
    assert env.audit() == []
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert env.count("collections") == 0
    assert env.count("documents") == 0
    with env.owner.connect() as conn:
        invented = conn.execute(
            text("SELECT count(*) FROM audit_events WHERE tenant_id IS NULL OR tenant_id = ''")
        ).scalar_one()
    assert invented == 0
