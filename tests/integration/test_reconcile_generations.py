"""MVP-029c: generation reconciliation sweep on PostgreSQL (dkms_runtime) and HTTP S3.

Each test gets its own migrated throwaway database (``db_engine``), so counts are exact. Real
staging and publication (``helpers_indexing.Env``) build the generations. Ages are set with the
owner role (the guard trigger is disabled for one UPDATE of ``created_at``), leases are expired
with ``UPDATE`` (no sleeps). Interleavings use ``ReconcileHooks.before_lock`` and a joined thread.
"""

from __future__ import annotations

import hashlib
import io
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import derived_artifact_key, derived_generation_prefix
from dkms.application.publication_service import LEASE_LOST, PublicationDenied
from dkms.application.reconcile_service import (
    MODE_APPLY,
    MODE_DRY_RUN,
    GenerationReconciler,
    ReconcileHooks,
    SweepAction,
    SweepReport,
)
from dkms.domain import audit
from dkms.ports.object_store import ObjectStore, StorageNotFound, StorageUnavailable
from integration.helpers_indexing import Doc, Env, Staged, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

GRACE = timedelta(hours=1)
FAIL_KIND = "fail_generation"
OUTPUT_KIND = "delete_generation_output"


class FlakyDeleteStore:
    """Delegates everything; deleting keys under ``fail_prefix`` raises (a per-row failure)."""

    def __init__(self, inner: ObjectStore, fail_prefix: str) -> None:
        self._inner = inner
        self._fail_prefix = fail_prefix

    def put_stream(self, key: str, stream: Any, **kwargs: Any) -> Any:
        return self._inner.put_stream(key, stream, **kwargs)

    def open_stream(self, key: str) -> Any:
        return self._inner.open_stream(key)

    def stat(self, key: str) -> Any:
        return self._inner.stat(key)

    def iter_objects(self, prefix: str, *, older_than: Any) -> Any:
        return self._inner.iter_objects(prefix, older_than=older_than)

    def delete(self, key: str) -> None:
        if key.startswith(self._fail_prefix):
            raise StorageUnavailable("object storage is unavailable")
        self._inner.delete(key)

    def ping(self) -> None:
        self._inner.ping()


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


@pytest.fixture
def owner_dsn(db_engine: Engine, admin_dsn: str) -> str:  # noqa: F811
    """Owner/superuser DSN on this test's throwaway database (only used to set created_at)."""
    return (
        make_url(admin_dsn)
        .set(database=db_engine.url.database)
        .render_as_string(hide_password=False)
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _tenant() -> str:
    return f"tenant-{uuid4().hex[:12]}"


def _age_generation(owner_dsn: str, generation_id: UUID, interval: str = "2 hours") -> None:
    """Owner-only: move created_at back. The immutability trigger is disabled for this UPDATE."""
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(
            "ALTER TABLE index_generations DISABLE TRIGGER trg_index_generations_guard_update"
        )
        try:
            conn.execute(
                "UPDATE index_generations SET created_at = clock_timestamp() - %s::interval"
                " WHERE id = %s",
                (interval, generation_id),
            )
        finally:
            conn.execute(
                "ALTER TABLE index_generations ENABLE TRIGGER trg_index_generations_guard_update"
            )


def _sweep(
    env: Env,
    *,
    apply: bool,
    grace: timedelta = GRACE,
    page_size: int = 100,
    limit: int | None = None,
    hooks: ReconcileHooks | None = None,
    store: ObjectStore | None = None,
) -> SweepReport:
    reconciler = GenerationReconciler(
        build_sessionmaker(env.engine),
        store or env.store,
        grace=grace,
        page_size=page_size,
        limit=limit,
        hooks=hooks,
    )
    return reconciler.sweep_generations(apply=apply)


def _tenant_actions(report: SweepReport, tenant: str) -> list[tuple[str, str, str | None]]:
    return [(a.kind, a.result, a.reason) for a in report.actions if a.tenant_id == tenant]


def _prefix(doc: Doc, version_id: UUID, generation_id: UUID) -> str:
    return derived_generation_prefix(doc.tenant, doc.document_id, version_id, generation_id)


def _objects(env: Env, prefix: str) -> list[str]:
    # Listing bound only: every object under the prefix is listed.
    older_than = datetime.now(UTC) + timedelta(days=1)
    return sorted(obj.key for obj in env.store.iter_objects(prefix, older_than=older_than))


def _generation_status(env: Env, generation_id: UUID) -> str:
    return str(
        env.scalar("SELECT status FROM index_generations WHERE id = :g", {"g": generation_id})
    )


def _extraction_status(env: Env, generation_id: UUID) -> str:
    return str(
        env.scalar(
            "SELECT status FROM extractions WHERE index_generation_id = :g", {"g": generation_id}
        )
    )


def _lineage_counts(env: Env, tenant: str) -> dict[str, int]:
    queries = {
        "generations": "SELECT count(*) FROM index_generations WHERE tenant_id = :t",
        "extractions": "SELECT count(*) FROM extractions WHERE tenant_id = :t",
        "jobs": "SELECT count(*) FROM processing_jobs WHERE tenant_id = :t",
        "versions": "SELECT count(*) FROM document_versions WHERE tenant_id = :t",
        "chunks": "SELECT count(*) FROM chunks WHERE tenant_id = :t",
    }
    return {name: int(env.scalar(sql, {"t": tenant})) for name, sql in queries.items()}


def _audit_rows(env: Env, tenant: str, action: str, generation_id: UUID) -> int:
    return int(
        env.scalar(
            "SELECT count(*) FROM audit_events"
            " WHERE tenant_id = :t AND action = :a AND request_id = :r",
            {"t": tenant, "a": action, "r": f"reconcile-{generation_id}"},
        )
    )


def _reconcile_audit_total(env: Env, tenant: str) -> int:
    return int(
        env.scalar(
            "SELECT count(*) FROM audit_events"
            " WHERE tenant_id = :t AND actor_user_id = 'system:reconcile'",
            {"t": tenant},
        )
    )


def _stage_failed(env: Env, doc: Doc, *, data: bytes | None = None) -> tuple[UUID, Staged]:
    """A FAILED generation whose derived object was written before the failure (left behind)."""
    version_id = env.add_version(doc, data=data)
    staged = env.stage_version(doc, version_id)
    env.service().abandon_generation(staged.lease, staged.receipt.generation_id)
    assert env.generation(staged.receipt.generation_id)[0] == "FAILED"
    return version_id, staged


def _stage_building(env: Env, doc: Doc) -> tuple[UUID, Staged]:
    """A BUILDING generation with its derived object written and its job live (lease 300 s)."""
    version_id = env.add_version(doc)
    staged = env.stage_version(doc, version_id)
    assert env.generation(staged.receipt.generation_id)[0] == "BUILDING"
    return version_id, staged


def _stage_and_publish(env: Env, doc: Doc) -> tuple[UUID, Staged]:
    version_id = env.add_version(doc)
    staged = env.stage_version(doc, version_id)
    env.publish(staged)
    assert env.generation(staged.receipt.generation_id)[0] == "READY"
    return version_id, staged


def _exists(env: Env, key: str) -> bool:
    try:
        env.store.stat(key)
    except StorageNotFound:
        return False
    return True


def _put_raw(env: Env, key: str, payload: bytes) -> None:
    env.store.put_stream(
        key,
        io.BytesIO(payload),
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        content_type="application/octet-stream",
    )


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
# Protection: READY, active and historical generations
# ---------------------------------------------------------------------------


def test_ready_and_active_generation_is_never_touched(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_and_publish(env, doc)
    generation_id = staged.receipt.generation_id
    _age_generation(owner_dsn, generation_id)
    prefix = _prefix(doc, version_id, generation_id)
    objects_before = _objects(env, prefix)
    counts_before = _lineage_counts(env, tenant)

    report = _sweep(env, apply=True)

    assert report.counts.scanned == 0
    assert report.actions == []
    assert _generation_status(env, generation_id) == "READY"
    assert _objects(env, prefix) == objects_before and objects_before
    assert env.version(version_id)[1] == generation_id
    assert _lineage_counts(env, tenant) == counts_before
    assert _reconcile_audit_total(env, tenant) == 0


def test_historical_ready_generation_is_never_touched(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    v1, first = _stage_and_publish(env, doc)
    v2, second = _stage_and_publish(env, doc)
    assert env.pointers(doc)[0] == v2
    for staged in (first, second):
        _age_generation(owner_dsn, staged.receipt.generation_id)
    before = {
        staged.receipt.generation_id: _objects(
            env, _prefix(doc, v1 if staged is first else v2, staged.receipt.generation_id)
        )
        for staged in (first, second)
    }

    report = _sweep(env, apply=True)

    assert report.counts.scanned == 0
    assert report.actions == []
    for staged in (first, second):
        generation_id = staged.receipt.generation_id
        assert _generation_status(env, generation_id) == "READY"
        assert before[generation_id]


# ---------------------------------------------------------------------------
# Dry run, FAILED output, grace, live job
# ---------------------------------------------------------------------------


def test_dry_run_changes_nothing_and_reports_planned_actions(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    failed_version, failed = _stage_failed(env, doc)
    _age_generation(owner_dsn, failed.receipt.generation_id)
    building_version, building = _stage_building(env, doc)
    env.expire_lease(building.job_id)
    _age_generation(owner_dsn, building.receipt.generation_id)
    failed_prefix = _prefix(doc, failed_version, failed.receipt.generation_id)
    building_prefix = _prefix(doc, building_version, building.receipt.generation_id)
    objects_before = (_objects(env, failed_prefix), _objects(env, building_prefix))
    counts_before = _lineage_counts(env, tenant)
    audit_before = _reconcile_audit_total(env, tenant)

    report = _sweep(env, apply=False)

    assert report.mode == MODE_DRY_RUN
    assert report.counts.applied == 0
    assert report.counts.errors == 0
    assert _tenant_actions(report, tenant) == [
        (OUTPUT_KIND, "planned", None),
        (FAIL_KIND, "planned", None),
    ]
    assert _generation_status(env, building.receipt.generation_id) == "BUILDING"
    assert _generation_status(env, failed.receipt.generation_id) == "FAILED"
    assert (_objects(env, failed_prefix), _objects(env, building_prefix)) == objects_before
    assert _lineage_counts(env, tenant) == counts_before
    assert _reconcile_audit_total(env, tenant) == audit_before


def test_failed_generation_output_is_removed_on_apply_and_second_run_is_a_no_op(
    env: Env, owner_dsn: str
) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_failed(env, doc)
    generation_id = staged.receipt.generation_id
    _age_generation(owner_dsn, generation_id)
    artifact_key = derived_artifact_key(tenant, doc.document_id, version_id, generation_id)
    prefix = _prefix(doc, version_id, generation_id)
    assert _objects(env, prefix) == [artifact_key]
    counts_before = _lineage_counts(env, tenant)

    report = _sweep(env, apply=True)

    assert report.mode == MODE_APPLY
    assert _tenant_actions(report, tenant) == [(OUTPUT_KIND, "output_deleted", None)]
    assert report.counts.applied == 1
    assert report.counts.errors == 0
    assert _objects(env, prefix) == []
    assert _generation_status(env, generation_id) == "FAILED"
    assert _lineage_counts(env, tenant) == counts_before  # no DB row deleted
    assert _audit_rows(env, tenant, audit.GENERATION_OUTPUT_DELETED, generation_id) == 1
    assert env.audit_count(tenant, audit.GENERATION_OUTPUT_DELETED) == 1
    audit_objects = env.scalar(
        "SELECT metadata->>'objects' FROM audit_events WHERE tenant_id = :t AND action = :a",
        {"t": tenant, "a": audit.GENERATION_OUTPUT_DELETED},
    )
    assert audit_objects == "1"

    again = _sweep(env, apply=True)

    assert again.counts.scanned == 1  # the FAILED row is still a candidate ...
    assert again.actions == []  # ... but its output is already gone: no action, no audit
    assert again.counts.applied == 0
    assert _audit_rows(env, tenant, audit.GENERATION_OUTPUT_DELETED, generation_id) == 1


def test_freshly_failed_generation_is_inside_grace_until_aged(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_failed(env, doc)
    generation_id = staged.receipt.generation_id
    prefix = _prefix(doc, version_id, generation_id)
    objects_before = _objects(env, prefix)
    assert objects_before

    report = _sweep(env, apply=True)

    # Inside grace: not a candidate at all, so no action and the output stays intact.
    assert report.counts.scanned == 0
    assert report.actions == []
    assert _generation_status(env, generation_id) == "FAILED"
    assert _objects(env, prefix) == objects_before

    _age_generation(owner_dsn, generation_id)
    aged = _sweep(env, apply=True)

    assert _tenant_actions(aged, tenant) == [(OUTPUT_KIND, "output_deleted", None)]
    assert _objects(env, prefix) == []


def test_building_within_grace_is_not_a_candidate(env: Env) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_building(env, doc)
    env.expire_lease(staged.job_id)  # expired lease, but the row is still inside grace
    prefix = _prefix(doc, version_id, staged.receipt.generation_id)
    objects_before = _objects(env, prefix)

    report = _sweep(env, apply=True)

    assert report.counts.scanned == 0
    assert report.actions == []
    assert _generation_status(env, staged.receipt.generation_id) == "BUILDING"
    assert _objects(env, prefix) == objects_before and objects_before


def test_building_past_grace_with_expired_job_is_failed_and_its_output_removed(
    env: Env, owner_dsn: str
) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_building(env, doc)
    generation_id = staged.receipt.generation_id
    env.expire_lease(staged.job_id)
    _age_generation(owner_dsn, generation_id)
    prefix = _prefix(doc, version_id, generation_id)
    assert len(_objects(env, prefix)) == 1
    counts_before = _lineage_counts(env, tenant)

    report = _sweep(env, apply=True)

    assert _tenant_actions(report, tenant) == [
        (FAIL_KIND, "failed", None),
        (OUTPUT_KIND, "output_deleted", None),
    ]
    assert report.counts.applied == 2
    assert report.counts.errors == 0
    assert _generation_status(env, generation_id) == "FAILED"
    assert _extraction_status(env, generation_id) == "FAILED"
    assert _objects(env, prefix) == []
    assert _lineage_counts(env, tenant) == counts_before
    assert _audit_rows(env, tenant, audit.GENERATION_ABANDONED, generation_id) == 1
    assert _audit_rows(env, tenant, audit.GENERATION_OUTPUT_DELETED, generation_id) == 1
    error_code = env.scalar(
        "SELECT metadata->>'error_code' FROM audit_events WHERE tenant_id = :t AND action = :a",
        {"t": tenant, "a": audit.GENERATION_ABANDONED},
    )
    assert error_code == "GENERATION_ABANDONED"
    # The job is not touched by the generation sweep (the reaper owns job state).
    assert env.job(staged.job_id)[0] == "LEASED"

    again = _sweep(env, apply=True)

    assert again.counts.scanned == 1
    assert again.actions == []
    assert _reconcile_audit_total(env, tenant) == 2


def test_building_with_live_lease_is_skipped_as_live_job(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_building(env, doc)
    generation_id = staged.receipt.generation_id
    _age_generation(owner_dsn, generation_id)
    prefix = _prefix(doc, version_id, generation_id)
    objects_before = _objects(env, prefix)

    report = _sweep(env, apply=True)

    assert report.counts.scanned == 1
    assert report.counts.skipped_by_reason == {"live_job": 1}
    assert report.actions == []
    assert _generation_status(env, generation_id) == "BUILDING"
    assert _objects(env, prefix) == objects_before and objects_before
    assert _reconcile_audit_total(env, tenant) == 0


# ---------------------------------------------------------------------------
# Prefix isolation
# ---------------------------------------------------------------------------


def test_sibling_prefixes_are_never_deleted(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, failed = _stage_failed(env, doc)
    generation_id = failed.receipt.generation_id
    _age_generation(owner_dsn, generation_id)
    other_generation = uuid4()
    sibling_generation_key = derived_artifact_key(
        tenant, doc.document_id, version_id, other_generation
    )
    # A key whose text starts with the target generation ID but is not inside its prefix
    # (no trailing slash): it must survive a sweep of the target.
    string_prefix_key = (
        derived_generation_prefix(tenant, doc.document_id, version_id, generation_id)[:-1]
        + "x/extraction.json"
    )
    for key in (sibling_generation_key, string_prefix_key):
        _put_raw(env, key, b"{}")

    report = _sweep(env, apply=True)

    assert _tenant_actions(report, tenant) == [(OUTPUT_KIND, "output_deleted", None)]
    assert _objects(env, _prefix(doc, version_id, generation_id)) == []
    assert _exists(env, sibling_generation_key)
    assert _exists(env, string_prefix_key)


# ---------------------------------------------------------------------------
# Races
# ---------------------------------------------------------------------------


def test_publish_that_lands_before_the_sweep_lock_keeps_the_generation_ready(
    env: Env, owner_dsn: str
) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_building(env, doc)
    generation_id = staged.receipt.generation_id
    _age_generation(owner_dsn, generation_id)
    prefix = _prefix(doc, version_id, generation_id)
    objects_before = _objects(env, prefix)
    publish_outcome: dict[str, Any] = {}

    def publish_first(candidate_generation: UUID) -> None:
        # The sweep scanned this BUILDING row. The worker publishes it before the sweep locks.
        assert candidate_generation == generation_id
        thread, box = _run_in_thread(lambda: env.publish(staged))
        thread.join()
        publish_outcome.update(box)

    report = _sweep(env, apply=True, hooks=ReconcileHooks(before_lock=publish_first))

    assert "error" not in publish_outcome, publish_outcome.get("error")
    assert publish_outcome["result"].generation_id == generation_id
    assert _generation_status(env, generation_id) == "READY"
    assert _objects(env, prefix) == objects_before and objects_before
    assert report.actions == []
    assert report.counts.skipped_by_reason == {"renewed_or_changed": 1}
    assert _reconcile_audit_total(env, tenant) == 0


def test_sweep_that_commits_first_makes_the_late_publish_fail_and_keeps_no_output(
    env: Env, owner_dsn: str
) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    version_id, staged = _stage_building(env, doc)
    generation_id = staged.receipt.generation_id
    env.expire_lease(staged.job_id)
    _age_generation(owner_dsn, generation_id)

    report = _sweep(env, apply=True)

    assert _tenant_actions(report, tenant)[0] == (FAIL_KIND, "failed", None)
    assert _generation_status(env, generation_id) == "FAILED"
    with pytest.raises(PublicationDenied) as denied:
        env.publish(staged)
    assert denied.value.code == LEASE_LOST
    assert _generation_status(env, generation_id) == "FAILED"
    assert env.generation(generation_id)[1] is None


# ---------------------------------------------------------------------------
# Bounds and per-row failures
# ---------------------------------------------------------------------------


def test_a_row_failure_is_recorded_and_the_sweep_continues(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc_a = env.new_document(tenant=tenant)
    doc_b = env.new_document(tenant=tenant)
    version_a, failed_a = _stage_failed(env, doc_a)
    version_b, failed_b = _stage_failed(env, doc_b)
    gen_a = failed_a.receipt.generation_id
    gen_b = failed_b.receipt.generation_id
    _age_generation(owner_dsn, gen_a)
    _age_generation(owner_dsn, gen_b)
    fail_prefix = _prefix(doc_a, version_a, gen_a)
    flaky = FlakyDeleteStore(env.store, fail_prefix)

    first = _sweep(env, apply=True, store=flaky)

    assert first.counts.errors == 1
    error_actions = [a for a in first.actions if a.result == "error"]
    assert [(a.kind, a.reason) for a in error_actions] == [(OUTPUT_KIND, "StorageUnavailable")]
    assert _objects(env, fail_prefix) != []  # left for the next run
    assert _objects(env, _prefix(doc_b, version_b, gen_b)) == []
    assert _audit_rows(env, tenant, audit.GENERATION_OUTPUT_DELETED, gen_b) == 1

    second = _sweep(env, apply=True)

    assert _tenant_actions(second, tenant) == [(OUTPUT_KIND, "output_deleted", None)]
    assert _objects(env, fail_prefix) == []
    assert _generation_status(env, gen_a) == "FAILED"


def test_limit_and_page_size_bound_the_scan(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    for _ in range(3):
        _, staged = _stage_failed(env, env.new_document(tenant=tenant))
        _age_generation(owner_dsn, staged.receipt.generation_id)

    bounded = _sweep(env, apply=False, page_size=1, limit=2)

    assert bounded.counts.scanned == 2
    assert len(_tenant_actions(bounded, tenant)) == 2

    everything = _sweep(env, apply=False, page_size=1)

    assert everything.counts.scanned == 3
    assert len(_tenant_actions(everything, tenant)) == 3
    assert all(a.kind == OUTPUT_KIND for a in everything.actions if a.tenant_id == tenant)


def test_settled_failed_generations_do_not_starve_expired_building_rows(
    env: Env, owner_dsn: str
) -> None:
    tenant = _tenant()
    for _ in range(3):
        doc = env.new_document(tenant=tenant)
        version_id, staged = _stage_failed(env, doc)
        generation_id = staged.receipt.generation_id
        # Settled: the FAILED generation's output is already gone, so it costs a listing only.
        for key in _objects(env, _prefix(doc, version_id, generation_id)):
            env.store.delete(key)
        _age_generation(owner_dsn, generation_id)
    doc = env.new_document(tenant=tenant)
    _, building = _stage_building(env, doc)
    building_id = building.receipt.generation_id
    env.expire_lease(building.job_id)
    _age_generation(owner_dsn, building_id)

    # limit is per phase: the 3 settled FAILED rows fill only their own budget of 2.
    report = _sweep(env, apply=True, limit=2)

    assert report.counts.scanned == 3
    assert (FAIL_KIND, "failed", None) in _tenant_actions(report, tenant)
    assert _generation_status(env, building_id) == "FAILED"
    assert _extraction_status(env, building_id) == "FAILED"


def test_every_applied_action_has_its_audit_row(env: Env, owner_dsn: str) -> None:
    tenant = _tenant()
    doc = env.new_document(tenant=tenant)
    _, failed = _stage_failed(env, doc)
    _age_generation(owner_dsn, failed.receipt.generation_id)
    building_version, building = _stage_building(env, doc)
    env.expire_lease(building.job_id)
    _age_generation(owner_dsn, building.receipt.generation_id)

    report = _sweep(env, apply=True)

    applied: list[SweepAction] = [
        a
        for a in report.actions
        if a.tenant_id == tenant and a.result in ("failed", "output_deleted")
    ]
    assert len(applied) == 3
    expected_audit = {
        (FAIL_KIND, "failed"): audit.GENERATION_ABANDONED,
        (OUTPUT_KIND, "output_deleted"): audit.GENERATION_OUTPUT_DELETED,
    }
    for action in applied:
        generation_id = UUID(action.operation_id)
        audit_action = expected_audit[(action.kind, action.result)]
        assert _audit_rows(env, tenant, audit_action, generation_id) == 1, action
