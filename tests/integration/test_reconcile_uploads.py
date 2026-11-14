"""MVP-029b: upload reconciliation sweep on PostgreSQL (dkms_runtime) and HTTP S3.

Each test gets its own migrated throwaway database, so candidate counts are exact. Uploads go
through the real ``DocumentService``. Expired leases are produced by UPDATE of
``upload_operations.lease_until`` (permitted to dkms_runtime), never by waiting. Interleavings use
threading.Event and the sweep's ``before_lock`` hook, never sleeps.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import (
    derived_artifact_key,
    object_key_prefix_for_cleanup,
    original_object_key,
)
from dkms.application.document_service import (
    AcceptedUpload,
    DocumentService,
    ServiceHooks,
    UploadError,
)
from dkms.application.reconcile_service import (
    MODE_APPLY,
    MODE_DRY_RUN,
    ReconcileHooks,
    UploadReconciler,
    UploadSweepReport,
)
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.documents import CreateDocumentCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext
from dkms.ports.object_store import ObjectStore, StorageNotFound, StorageUnavailable

pytestmark = pytest.mark.integration

GRACE = timedelta(hours=1)
PAYLOAD = b"Solicitud de permiso para reconciliacion.\n"
RUNTIME_DRIVER_PREFIX = "postgresql+psycopg"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername=RUNTIME_DRIVER_PREFIX).render_as_string(hide_password=False)


class RaisingPutStore:
    """Delegates everything; every put raises StorageUnavailable (an interrupted reservation)."""

    def __init__(self, inner: ObjectStore) -> None:
        self._inner = inner

    def put_stream(self, key: str, stream: Any, **kwargs: Any) -> Any:
        raise StorageUnavailable("object storage is unavailable")

    def open_stream(self, key: str) -> Any:
        return self._inner.open_stream(key)

    def stat(self, key: str) -> Any:
        return self._inner.stat(key)

    def iter_objects(self, prefix: str, *, older_than: datetime) -> Any:
        return self._inner.iter_objects(prefix, older_than=older_than)

    def delete(self, key: str) -> None:
        self._inner.delete(key)

    def ping(self) -> None:
        self._inner.ping()


class RaisingDeleteStore(RaisingPutStore):
    """Puts and reads delegate; delete is unavailable (crash between abandon and delete)."""

    def put_stream(self, key: str, stream: Any, **kwargs: Any) -> Any:
        return self._inner.put_stream(key, stream, **kwargs)

    def delete(self, key: str) -> None:
        raise StorageUnavailable("object storage is unavailable")


@dataclass
class Env:
    engine: Engine
    owner_dsn: str
    factory: sessionmaker[Session]
    store: ObjectStore
    settings: Settings
    tmp_path: Path

    # -- uploads -----------------------------------------------------------------

    def identity(self, tenant: str) -> IdentityContext:
        return factories.make_identity(tenant, factories.USER_ALICE)

    def command(self) -> CreateDocumentCommand:
        return factories.make_create_document_command(collection_ids=())

    def upload(self, payload: bytes = PAYLOAD) -> ValidatedUpload:
        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        return ValidatedUpload(
            local_path=path,
            original_filename="guide.txt",
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def create(
        self,
        tenant: str,
        key: str,
        *,
        store: ObjectStore | None = None,
        hooks: ServiceHooks | None = None,
        payload: bytes = PAYLOAD,
    ) -> AcceptedUpload:
        service = DocumentService(self.factory, store or self.store, self.settings, hooks=hooks)
        return service.accept_initial_upload(
            self.identity(tenant), self.command(), self.upload(payload), key
        )

    def stuck_upload(self, tenant: str, key: str, *, object_left: bool) -> dict[str, Any]:
        """A reservation the request released (lease expired now) after an interrupted write.

        ``object_left=True``: the original was written, then the metadata step failed (the
        object stays). ``False``: the object write itself failed (no object).
        """

        def metadata_failure() -> None:
            raise RuntimeError("metadata step failed")

        if object_left:
            with pytest.raises(RuntimeError):
                self.create(tenant, key, hooks=ServiceHooks(after_put=metadata_failure))
        else:
            with pytest.raises(UploadError) as raised:
                self.create(tenant, key, store=RaisingPutStore(self.store))
            assert raised.value.code == "STORAGE_UNAVAILABLE"
        self.set_lease(tenant, key, "-2 hours")
        return self.operation(tenant, key)

    # -- database state -----------------------------------------------------------

    def set_lease(self, tenant: str, key: str, offset: str) -> None:
        """lease_until = clock_timestamp() + offset (for example '-2 hours' or '+1 hour')."""
        with self.engine.begin() as conn:
            updated = conn.execute(
                text(
                    "UPDATE upload_operations"
                    " SET lease_until = clock_timestamp() + CAST(:offset AS interval)"
                    " WHERE tenant_id = :t AND idempotency_key = :k"
                ),
                {"offset": offset, "t": tenant, "k": key},
            ).rowcount
        assert updated == 1

    def operation(self, tenant: str, key: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        "SELECT id, status, lease_until, updated_at, document_id, version_id,"
                        " object_key FROM upload_operations"
                        " WHERE tenant_id = :t AND idempotency_key = :k"
                    ),
                    {"t": tenant, "k": key},
                )
                .mappings()
                .one()
            )
        return dict(row)

    def operations_state(self) -> list[tuple[Any, ...]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, status, lease_until, updated_at, object_key"
                    " FROM upload_operations ORDER BY id"
                )
            ).all()
        return [tuple(row) for row in rows]

    def counts(self, tenant: str) -> dict[str, int]:
        queries = {
            "documents": "SELECT count(*) FROM documents WHERE tenant_id = :t",
            "versions": "SELECT count(*) FROM document_versions WHERE tenant_id = :t",
            "jobs": "SELECT count(*) FROM processing_jobs WHERE tenant_id = :t",
            "audit": "SELECT count(*) FROM audit_events WHERE tenant_id = :t",
        }
        with self.engine.connect() as conn:
            return {
                name: int(conn.execute(text(sql), {"t": tenant}).scalar_one())
                for name, sql in queries.items()
            }

    def audit_rows(self, tenant: str, action: str, operation_id: UUID) -> int:
        with self.engine.connect() as conn:
            return int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM audit_events"
                        " WHERE tenant_id = :t AND action = :a AND request_id = :r"
                    ),
                    {"t": tenant, "a": action, "r": f"reconcile-{operation_id}"},
                ).scalar_one()
            )

    def all_audit_actions(self) -> list[str]:
        with self.engine.connect() as conn:
            return [
                str(row[0])
                for row in conn.execute(
                    text("SELECT action FROM audit_events WHERE actor_user_id = 'system:reconcile'")
                ).all()
            ]

    # -- object store -----------------------------------------------------------

    def object_exists(self, key: str) -> bool:
        try:
            self.store.stat(key)
        except StorageNotFound:
            return False
        return True

    def tenant_objects(self, tenant: str) -> list[str]:
        return sorted(
            obj.key
            for obj in self.store.iter_objects(
                object_key_prefix_for_cleanup(tenant),
                older_than=datetime.now(UTC) + timedelta(days=1),
            )
        )

    def put_raw(self, key: str, payload: bytes) -> None:
        self.store.put_stream(
            key,
            io.BytesIO(payload),
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            content_type="application/octet-stream",
        )

    def reset_object_key(self, op_id: UUID, new_key: str) -> None:
        """Owner-only fixture: the guard trigger is disabled for this one UPDATE, then restored."""
        with psycopg.connect(self.owner_dsn, autocommit=True) as conn:
            conn.execute(
                "ALTER TABLE upload_operations DISABLE TRIGGER trg_upload_operations_guard_keys"
            )
            try:
                conn.execute(
                    "UPDATE upload_operations SET object_key = %s WHERE id = %s",
                    (new_key, op_id),
                )
            finally:
                conn.execute(
                    "ALTER TABLE upload_operations ENABLE TRIGGER trg_upload_operations_guard_keys"
                )

    # -- sweep ---------------------------------------------------------------------

    def sweep(
        self,
        *,
        apply: bool,
        store: ObjectStore | None = None,
        grace: timedelta = GRACE,
        page_size: int = 100,
        limit: int | None = None,
        hooks: ReconcileHooks | None = None,
    ) -> UploadSweepReport:
        reconciler = UploadReconciler(
            self.factory,
            store or self.store,
            grace=grace,
            page_size=page_size,
            limit=limit,
            hooks=hooks,
        )
        return reconciler.sweep_uploads(apply=apply)


def _assert_actions_audited(env: Env, report: UploadSweepReport) -> None:
    """Every applied action has exactly one audit row written by the reconciler."""
    expected = {
        ("abandon_upload", "abandoned"): audit.UPLOAD_ABANDONED,
        ("abandon_upload", "abandoned_no_object"): audit.UPLOAD_ABANDONED,
        ("delete_original", "original_deleted"): audit.ORIGINAL_ORPHAN_DELETED,
    }
    for action in report.actions:
        audit_action = expected.get((action.kind, action.result))
        if audit_action is None:
            continue
        operation = UUID(action.operation_id)
        assert env.audit_rows(action.tenant_id, audit_action, operation) == 1, action


def _ops_with_status(env: Env, status: str) -> int:
    with env.engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM upload_operations WHERE status = :s"), {"s": status}
            ).scalar_one()
        )


def _actions(report: UploadSweepReport, tenant: str) -> list[tuple[str, str, str | None]]:
    return [(a.kind, a.result, a.reason) for a in report.actions if a.tenant_id == tenant]


@pytest.fixture
def env(
    empty_db: Any,
    run_alembic: Any,
    s3_store: ObjectStore,
    s3_test_settings: Settings,
    tmp_path: Path,
) -> Iterator[Env]:
    result = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    engine = create_engine(_sqla(empty_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield Env(
            engine=engine,
            owner_dsn=empty_db.migrator_dsn,
            factory=build_sessionmaker(engine),
            store=s3_store,
            settings=s3_test_settings,
            tmp_path=tmp_path,
        )
    finally:
        engine.dispose()


def _tenant() -> str:
    return f"tenant-{uuid4().hex[:12]}"


def _run_in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, dict[str, Any]]:
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # captured for the asserting thread
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


# ---------------------------------------------------------------------------
# Dry-run, scan eligibility and paging
# ---------------------------------------------------------------------------


def test_dry_run_changes_nothing_and_reports_planned_actions(env: Env) -> None:
    tenant = _tenant()
    left = env.stuck_upload(tenant, "dry-left", object_left=True)
    empty = env.stuck_upload(tenant, "dry-empty", object_left=False)
    state_before = env.operations_state()
    objects_before = env.tenant_objects(tenant)
    audit_before = env.counts(tenant)["audit"]

    report = env.sweep(apply=False)

    assert report.mode == MODE_DRY_RUN
    assert report.counts.applied == 0
    assert report.counts.errors == 0
    assert report.counts.eligible == 2
    assert report.counts.skipped_by_reason == {}
    assert _actions(report, tenant) == [
        ("abandon_upload", "planned", None),
        ("abandon_upload", "planned", None),
    ]
    assert env.operations_state() == state_before
    assert env.tenant_objects(tenant) == objects_before
    assert env.counts(tenant)["audit"] == audit_before
    assert env.object_exists(left["object_key"])
    assert empty["status"] == "IN_PROGRESS"


def test_active_unexpired_lease_is_not_a_candidate(env: Env) -> None:
    tenant = _tenant()
    env.stuck_upload(tenant, "active-0001", object_left=True)
    env.set_lease(tenant, "active-0001", "+15 minutes")

    report = env.sweep(apply=True)

    assert report.counts.scanned == 0
    assert report.actions == []
    assert _ops_with_status(env, "IN_PROGRESS") == 1


def test_expired_but_within_grace_is_not_a_candidate(env: Env) -> None:
    tenant = _tenant()
    env.stuck_upload(tenant, "grace-0001", object_left=True)
    env.set_lease(tenant, "grace-0001", "-10 minutes")

    report = env.sweep(apply=True)

    assert report.counts.scanned == 0
    assert report.actions == []
    assert env.operation(tenant, "grace-0001")["status"] == "IN_PROGRESS"


def test_renewed_after_scan_is_skipped_as_renewed_or_changed(env: Env) -> None:
    tenant = _tenant()
    env.stuck_upload(tenant, "renew-0001", object_left=True)
    renewed = env.operation(tenant, "renew-0001")

    def renew(_operation_id: UUID) -> None:
        env.set_lease(tenant, "renew-0001", "+15 minutes")

    report = env.sweep(apply=True, hooks=ReconcileHooks(before_lock=renew))

    assert report.counts.scanned == 1
    assert report.counts.skipped_by_reason == {"renewed_or_changed": 1}
    assert report.actions == []
    row = env.operation(tenant, "renew-0001")
    assert row["status"] == "IN_PROGRESS"
    assert row["id"] == renewed["id"]
    assert env.object_exists(row["object_key"])


def test_paging_and_limit_cover_both_tenants(env: Env) -> None:
    tenant_a, tenant_b = _tenant(), _tenant()
    env.stuck_upload(tenant_a, "page-a-1", object_left=False)
    env.stuck_upload(tenant_a, "page-a-2", object_left=False)
    env.stuck_upload(tenant_b, "page-b-1", object_left=False)

    dry = env.sweep(apply=False, page_size=1)
    assert dry.counts.scanned == 3
    assert {a.tenant_id for a in dry.actions} == {tenant_a, tenant_b}

    limited = env.sweep(apply=False, page_size=1, limit=2)
    assert limited.counts.scanned == 2

    applied = env.sweep(apply=True, page_size=2)
    assert applied.counts.applied == 3
    assert _ops_with_status(env, "ABANDONED") == 3


def test_settled_abandoned_rows_do_not_starve_expired_in_progress_uploads(env: Env) -> None:
    tenant = _tenant()
    for index in range(3):
        env.stuck_upload(tenant, f"settled-{index}", object_left=False)
    assert env.sweep(apply=True).counts.applied == 3
    assert _ops_with_status(env, "ABANDONED") == 3

    live = env.stuck_upload(tenant, "live-0001", object_left=True)
    assert env.object_exists(live["object_key"])

    # limit is per phase: the 3 settled ABANDONED rows fill only their own budget of 2.
    report = env.sweep(apply=True, limit=2)

    assert report.counts.scanned == 3
    assert ("abandon_upload", "abandoned", None) in _actions(report, tenant)
    assert ("delete_original", "original_deleted", None) in _actions(report, tenant)
    assert env.operation(tenant, "live-0001")["status"] == "ABANDONED"
    assert not env.object_exists(live["object_key"])
    _assert_actions_audited(env, report)


# ---------------------------------------------------------------------------
# Apply: abandon, object deletion, audit, idempotency
# ---------------------------------------------------------------------------


def test_apply_abandons_deletes_the_orphan_original_audits_and_is_idempotent(env: Env) -> None:
    tenant = _tenant()
    env.create(tenant, "committed-0001")
    committed_row = env.operation(tenant, "committed-0001")
    left = env.stuck_upload(tenant, "left-0001", object_left=True)
    assert env.object_exists(left["object_key"])
    versions_before = env.counts(tenant)["versions"]

    report = env.sweep(apply=True)

    assert report.mode == MODE_APPLY
    assert _actions(report, tenant) == [
        ("abandon_upload", "abandoned", None),
        ("delete_original", "original_deleted", None),
    ]
    assert report.counts.applied == 2
    assert report.counts.errors == 0
    assert report.counts.eligible == 1
    assert not env.object_exists(left["object_key"])
    row = env.operation(tenant, "left-0001")
    assert row["status"] == "ABANDONED"
    assert row["object_key"] == left["object_key"]
    assert row["document_id"] == left["document_id"]
    assert row["version_id"] == left["version_id"]
    _assert_actions_audited(env, report)
    assert env.counts(tenant)["versions"] == versions_before

    # Committed rows and their originals are retained.
    committed_now = env.operation(tenant, "committed-0001")
    assert committed_now["status"] == "COMMITTED"
    assert committed_now["object_key"] == committed_row["object_key"]
    assert env.object_exists(committed_row["object_key"])

    # A second apply run finds nothing to do.
    again = env.sweep(apply=True)
    assert again.actions == []
    assert again.counts.applied == 0


def test_expired_reservation_without_object_is_abandoned_as_no_object(env: Env) -> None:
    tenant = _tenant()
    env.stuck_upload(tenant, "empty-0001", object_left=False)

    report = env.sweep(apply=True)

    assert _actions(report, tenant) == [("abandon_upload", "abandoned_no_object", None)]
    assert report.counts.applied == 1
    _assert_actions_audited(env, report)
    assert env.operation(tenant, "empty-0001")["status"] == "ABANDONED"

    again = env.sweep(apply=True)
    assert again.actions == []
    assert again.counts.skipped_by_reason == {"no_object": 1}


def test_abandoned_leftover_is_deleted_by_a_later_run_after_a_delete_failure(env: Env) -> None:
    tenant = _tenant()
    left = env.stuck_upload(tenant, "crash-0001", object_left=True)

    failed = env.sweep(apply=True, store=RaisingDeleteStore(env.store))

    assert failed.counts.errors == 1
    assert _actions(failed, tenant) == [
        ("abandon_upload", "abandoned", None),
        ("delete_original", "error", "StorageUnavailable"),
    ]
    assert env.object_exists(left["object_key"]), "the failed delete must leave the object"
    assert env.operation(tenant, "crash-0001")["status"] == "ABANDONED"

    recovered = env.sweep(apply=True)

    assert recovered.counts.errors == 0
    assert _actions(recovered, tenant) == [("delete_original", "original_deleted", None)]
    assert not env.object_exists(left["object_key"])
    _assert_actions_audited(env, recovered)
    assert env.sweep(apply=True).actions == []


def test_audit_failure_after_delete_is_counted_and_not_undone(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = _tenant()
    left = env.stuck_upload(tenant, "audit-0001", object_left=True)

    def audit_down(self: UploadReconciler, snap: Any) -> None:
        raise RuntimeError("audit store unavailable")

    monkeypatch.setattr(UploadReconciler, "_record_orphan_deleted", audit_down)
    report = env.sweep(apply=True)

    assert report.counts.errors == 1
    assert _actions(report, tenant) == [
        ("abandon_upload", "abandoned", None),
        ("delete_original", "audit_failed", "RuntimeError"),
    ]
    assert not env.object_exists(left["object_key"]), "the delete is not undone"
    assert env.operation(tenant, "audit-0001")["status"] == "ABANDONED"


# ---------------------------------------------------------------------------
# Safety: referenced keys, malformed and foreign keys
# ---------------------------------------------------------------------------


def test_referenced_key_is_protected_even_when_the_row_looks_in_progress(env: Env) -> None:
    """Corrupt state: a committed version uses the key but the operation row says IN_PROGRESS."""
    tenant = _tenant()
    committed = env.create(tenant, "corrupt-0001")
    row_before = env.operation(tenant, "corrupt-0001")
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE upload_operations SET status = 'IN_PROGRESS',"
                " lease_until = clock_timestamp() - interval '2 hours'"
                " WHERE id = :id"
            ),
            {"id": row_before["id"]},
        )

    report = env.sweep(apply=True)

    assert report.counts.skipped_by_reason == {"key_referenced": 1}
    assert report.actions == []
    assert env.object_exists(row_before["object_key"])
    assert env.counts(tenant)["versions"] == 1
    assert env.operation(tenant, "corrupt-0001")["status"] == "IN_PROGRESS"
    assert committed.version_number == 1


def test_malformed_and_foreign_keys_are_never_deleted(env: Env) -> None:
    tenant = _tenant()
    foreign_tenant = _tenant()
    foreign_original = original_object_key(foreign_tenant, uuid4(), uuid4())
    derived = derived_artifact_key(tenant, uuid4(), uuid4(), uuid4())
    env.put_raw(foreign_original, b"foreign tenant original")
    env.put_raw(derived, b"derived artifact")
    foreign_row = env.stuck_upload(tenant, "foreign-0001", object_left=False)
    derived_row = env.stuck_upload(tenant, "derived-0001", object_left=False)
    env.reset_object_key(foreign_row["id"], foreign_original)
    env.reset_object_key(derived_row["id"], derived)

    dry = env.sweep(apply=False)
    assert _actions(dry, tenant) == [
        ("abandon_upload", "planned", None),
        ("abandon_upload", "planned", None),
    ]

    applied = env.sweep(apply=True)

    assert applied.counts.skipped_by_reason == {"malformed_key": 2}
    assert all(a.kind != "delete_original" for a in applied.actions)
    assert env.object_exists(foreign_original)
    assert env.object_exists(derived)
    assert env.operation(tenant, "foreign-0001")["status"] == "ABANDONED"
    assert env.operation(tenant, "derived-0001")["status"] == "ABANDONED"

    again = env.sweep(apply=True)
    assert again.actions == []
    assert again.counts.skipped_by_reason == {"malformed_key": 2}
    assert env.object_exists(foreign_original) and env.object_exists(derived)


# ---------------------------------------------------------------------------
# Races with the uploader (threading.Event, no sleeps)
# ---------------------------------------------------------------------------


def test_uploader_that_finalizes_before_the_sweep_locks_is_left_intact(env: Env) -> None:
    """(a) The upload commits first; the sweep then finds COMMITTED and skips.

    Order: the row expires, the sweep scans it as a candidate, and only then does the uploader
    commit. The uploader waits for the scan (``scanned``), because a commit before the scan would
    leave the sweep with no candidate at all. The sweep then reaches its lock step after the
    commit, as the test name says. The asserted outcome is unchanged.
    """
    tenant = _tenant()
    key = "race-commit-0001"
    expired, scanned, uploader_done = threading.Event(), threading.Event(), threading.Event()

    def expire_after_put() -> None:
        env.set_lease(tenant, key, "-2 hours")
        expired.set()
        scanned.wait(timeout=60)

    def uploader() -> AcceptedUpload:
        try:
            return env.create(tenant, key, hooks=ServiceHooks(after_put=expire_after_put))
        finally:
            uploader_done.set()

    thread, box = _run_in_thread(uploader)
    assert expired.wait(timeout=60)

    def wait_for_uploader(_operation_id: UUID) -> None:
        scanned.set()
        uploader_done.wait(timeout=60)

    report = env.sweep(apply=True, hooks=ReconcileHooks(before_lock=wait_for_uploader))
    thread.join(timeout=120)

    assert not thread.is_alive()
    assert "error" not in box, box.get("error")
    accepted: AcceptedUpload = box["result"]
    assert accepted.replayed is False
    assert report.counts.skipped_by_reason == {"renewed_or_changed": 1}
    assert report.actions == []
    row = env.operation(tenant, key)
    assert row["status"] == "COMMITTED"
    assert env.object_exists(row["object_key"])
    assert env.counts(tenant)["versions"] == 1


def test_sweep_that_abandons_first_fences_the_uploader_and_deletes_the_original(env: Env) -> None:
    """(b) The sweep takes the lock first; the late uploader is fenced and commits nothing."""
    tenant = _tenant()
    key = "race-abandon-0001"
    expired, swept = threading.Event(), threading.Event()

    def expire_then_wait_for_sweep() -> None:
        env.set_lease(tenant, key, "-2 hours")
        expired.set()
        swept.wait(timeout=60)

    service = DocumentService(
        env.factory,
        env.store,
        env.settings,
        hooks=ServiceHooks(after_put=expire_then_wait_for_sweep),
    )
    identity = env.identity(tenant)
    command = env.command()
    upload = env.upload()
    thread, box = _run_in_thread(
        lambda: service.accept_initial_upload(identity, command, upload, key)
    )
    assert expired.wait(timeout=60)

    try:
        report = env.sweep(apply=True)
    finally:
        swept.set()
    thread.join(timeout=120)

    assert not thread.is_alive()
    error = box.get("error")
    assert isinstance(error, UploadError), box
    assert error.code == "UPLOAD_KEY_ABANDONED"
    assert "result" not in box
    assert _actions(report, tenant) == [
        ("abandon_upload", "abandoned", None),
        ("delete_original", "original_deleted", None),
    ]
    assert env.counts(tenant)["versions"] == 0
    assert env.counts(tenant)["documents"] == 0
    row = env.operation(tenant, key)
    assert row["status"] == "ABANDONED"
    assert not env.object_exists(row["object_key"])
    _assert_actions_audited(env, report)


def test_audit_action_names_are_the_reconciliation_vocabulary(env: Env) -> None:
    tenant = _tenant()
    left = env.stuck_upload(tenant, "vocab-0001", object_left=True)
    report = env.sweep(apply=True)
    _assert_actions_audited(env, report)
    assert not env.object_exists(left["object_key"])
    assert sorted(env.all_audit_actions()) == sorted(
        [audit.UPLOAD_ABANDONED, audit.ORIGINAL_ORPHAN_DELETED]
    )
    # Report JSON is stable and carries no object keys.
    rendered = report.to_json()
    assert json.loads(rendered)["schema_version"] == 1
    assert left["object_key"] not in rendered
