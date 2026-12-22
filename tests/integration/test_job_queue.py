"""MVP-016a: leased job queue on real PostgreSQL as the dkms_runtime role (plan 8.2).

Each test gets its own database created from the migrated template, because the claim is global
across tenants: a shared database would let other tests' due jobs leak into a claim.

Interleavings use threads and a Barrier, never sleeps. Lease expiry, retry eligibility and the
retry window are moved by explicit UPDATEs of the database clock columns that dkms_runtime may
write (lease_until, next_attempt_at). The reaper (MVP-016b) tests are at the end of this module.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import text

from dkms.application.job_queue import WORKER_CRASH_LOOP_CODE, LeaseLost
from dkms.domain import ValidationError
from integration import helpers_queue
from integration.helpers_queue import FINGERPRINT, Harness, _run_threads

# The ``h`` fixture (a fresh migrated database per test) lives in helpers_queue.
h = helpers_queue.h

pytestmark = pytest.mark.integration

PARSER_TIMEOUT = "PARSER_TIMEOUT"


# ---------------------------------------------------------------------------
# Claiming
# ---------------------------------------------------------------------------


def test_concurrent_claimers_never_share_a_job(h: Harness) -> None:
    job_ids = [h.seed().job_id for _ in range(8)]
    queue = h.queue()
    barrier = threading.Barrier(4)
    claimed: list[UUID] = []
    lock = threading.Lock()

    def claimer(index: int) -> Callable[[], None]:
        def run() -> None:
            barrier.wait(timeout=30)
            while True:
                lease = queue.claim(f"worker-{index}", lease_seconds=120)
                if lease is None:
                    return
                with lock:
                    claimed.append(lease.job_id)

        return run

    _run_threads([claimer(i) for i in range(4)])
    assert len(claimed) == len(set(claimed)) == len(job_ids)
    assert sorted(claimed) == sorted(job_ids)


def test_unexpired_lease_is_not_claimable(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None and first.job_id == seeded.job_id
    assert queue.claim("worker-2", lease_seconds=120) is None


def test_expired_lease_is_reclaimed_with_higher_generation_and_attempt(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None
    h.expire_lease(seeded.job_id)

    second = queue.claim("worker-2", lease_seconds=120)

    assert second is not None and second.job_id == seeded.job_id
    assert second.claim_generation > first.claim_generation
    assert second.attempt == first.attempt + 1 == 2
    row = h.job(seeded.job_id)
    assert row["status"] == "LEASED"
    assert row["lease_owner"] == "worker-2"
    assert row["attempts"] == 2


def test_attempts_at_the_cap_are_never_claimed(h: Harness) -> None:
    h.seed(attempts=3, max_attempts=3)
    assert h.queue().claim("worker-1", lease_seconds=120) is None


def test_claim_sets_version_processing_in_the_same_transaction(h: Harness) -> None:
    seeded = h.seed()
    lease = h.queue().claim("worker-1", lease_seconds=120)
    assert lease is not None
    version = h.version(seeded.version_id)
    assert version["index_status"] == "PROCESSING"
    assert version["error_code"] is None


def test_lease_keeps_tenant_document_version_and_fingerprint_lineage(h: Harness) -> None:
    alpha = h.seed(tenant="tenant-alpha")
    beta = h.seed(tenant="tenant-beta")
    queue = h.queue()
    leases = [queue.claim(f"worker-{i}", lease_seconds=120) for i in range(2)]
    by_job = {lease.job_id: lease for lease in leases if lease is not None}
    assert set(by_job) == {alpha.job_id, beta.job_id}
    for seeded in (alpha, beta):
        lease = by_job[seeded.job_id]
        assert lease.tenant_id == seeded.tenant
        assert lease.document_id == seeded.document_id
        assert lease.version_id == seeded.version_id
        assert lease.pipeline_fingerprint == FINGERPRINT
        assert lease.attempt == 1


# ---------------------------------------------------------------------------
# Heartbeat and fencing
# ---------------------------------------------------------------------------


def test_heartbeat_of_a_live_lease_extends_lease_until_from_db_clock(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    h.set_lease_until(seeded.job_id, 5)
    before = h.db_now()

    assert queue.heartbeat(lease, lease_seconds=120) is True

    new_until = h.job(seeded.job_id)["lease_until"]
    assert new_until >= before + timedelta(seconds=120)


def test_stale_worker_heartbeat_returns_false_and_stale_fail_raises_without_changes(
    h: Harness,
) -> None:
    seeded = h.seed()
    queue = h.queue()
    stale = queue.claim("worker-1", lease_seconds=120)
    assert stale is not None
    h.expire_lease(seeded.job_id)
    current = queue.claim("worker-2", lease_seconds=120)
    assert current is not None

    assert queue.heartbeat(stale, lease_seconds=120) is False
    job_before = h.job(seeded.job_id)
    version_before = h.version(seeded.version_id)

    with pytest.raises(LeaseLost):
        queue.fail(stale, code=PARSER_TIMEOUT, retryable=True)

    assert h.job(seeded.job_id) == job_before
    assert h.version(seeded.version_id) == version_before
    assert job_before["lease_owner"] == "worker-2"


def test_heartbeat_after_expiry_without_reclaim_returns_false(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    h.expire_lease(seeded.job_id)
    assert queue.heartbeat(lease, lease_seconds=120) is False


# ---------------------------------------------------------------------------
# Failure lifecycle
# ---------------------------------------------------------------------------


def test_retryable_fail_schedules_retry_wait_inside_the_delay_window(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue(uniform=lambda a, b: b)  # maximum delay after attempt 1: 30 s
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None

    t0 = h.db_now()
    queue.fail(lease, code="OBJECT_STORE_UNAVAILABLE", retryable=True)
    t1 = h.db_now()

    row = h.job(seeded.job_id)
    assert row["status"] == "RETRY_WAIT"
    assert row["lease_owner"] is None and row["lease_until"] is None
    assert row["last_error_code"] == "OBJECT_STORE_UNAVAILABLE"
    assert row["last_error_detail"] is None
    assert t0 + timedelta(seconds=30) <= row["next_attempt_at"] <= t1 + timedelta(seconds=30)
    version = h.version(seeded.version_id)
    assert version["index_status"] == "RETRY_WAIT"
    assert version["error_code"] == "OBJECT_STORE_UNAVAILABLE"


def test_retry_wait_job_is_claimed_only_after_next_attempt_at(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue(uniform=lambda a, b: b)
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    queue.fail(lease, code="OBJECT_STORE_UNAVAILABLE", retryable=True)

    h.move_next_attempt(seeded.job_id, 3600)
    assert queue.claim("worker-2", lease_seconds=120) is None

    h.move_next_attempt(seeded.job_id, -1)
    retry = queue.claim("worker-2", lease_seconds=120)
    assert retry is not None
    assert retry.job_id == seeded.job_id
    assert retry.attempt == 2


def test_retries_stop_at_max_attempts_and_terminalize_to_dead_failed(h: Harness) -> None:
    seeded = h.seed(max_attempts=2)
    queue = h.queue(uniform=lambda a, b: b)

    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None
    queue.fail(first, code=PARSER_TIMEOUT, retryable=True)
    assert h.job(seeded.job_id)["status"] == "RETRY_WAIT"
    h.move_next_attempt(seeded.job_id, -1)

    second = queue.claim("worker-1", lease_seconds=120)
    assert second is not None and second.attempt == 2
    queue.fail(second, code=PARSER_TIMEOUT, retryable=True)

    row = h.job(seeded.job_id)
    assert row["status"] == "DEAD"
    assert row["last_error_code"] == PARSER_TIMEOUT
    version = h.version(seeded.version_id)
    assert version["index_status"] == "FAILED"
    assert version["error_code"] == PARSER_TIMEOUT
    h.move_next_attempt(seeded.job_id, -1)
    assert queue.claim("worker-1", lease_seconds=120) is None


def test_terminal_fail_is_dead_and_version_failed_with_error_code(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None

    queue.fail(lease, code="UNSUPPORTED_FORMAT", retryable=False)

    row = h.job(seeded.job_id)
    assert row["status"] == "DEAD"
    assert row["lease_owner"] is None and row["lease_until"] is None
    assert row["last_error_code"] == "UNSUPPORTED_FORMAT"
    version = h.version(seeded.version_id)
    assert version["index_status"] == "FAILED"
    assert version["error_code"] == "UNSUPPORTED_FORMAT"


def test_failed_reindex_leaves_a_ready_version_untouched(h: Harness) -> None:
    seeded = h.seed()
    h.seed_ready_generation(seeded)
    reindex_job = h.add_job(
        seeded.tenant, seeded.document_id, seeded.version_id, kind="REINDEX_VERSION"
    )
    queue = h.queue()
    ready_before = h.version(seeded.version_id)
    assert ready_before["index_status"] == "READY"

    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None and lease.job_id == reindex_job
    assert h.version(seeded.version_id) == ready_before

    queue.fail(lease, code=PARSER_TIMEOUT, retryable=False)

    assert h.job(reindex_job)["status"] == "DEAD"
    assert h.version(seeded.version_id) == ready_before


def test_failed_retryable_reindex_leaves_a_ready_version_untouched(h: Harness) -> None:
    seeded = h.seed()
    h.seed_ready_generation(seeded)
    h.add_job(seeded.tenant, seeded.document_id, seeded.version_id, kind="REINDEX_VERSION")
    queue = h.queue(uniform=lambda a, b: b)
    ready_before = h.version(seeded.version_id)
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None

    queue.fail(lease, code=PARSER_TIMEOUT, retryable=True)

    assert h.version(seeded.version_id) == ready_before


def test_invalid_error_code_is_rejected_before_any_write(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    before = h.job(seeded.job_id)
    with pytest.raises(ValidationError):
        queue.fail(lease, code="Traceback (most recent call last)", retryable=True)
    assert h.job(seeded.job_id) == before


# ---------------------------------------------------------------------------
# Reaper: expired leases at the attempt cap (MVP-016b, plan 8.2)
# ---------------------------------------------------------------------------


def test_expired_lease_at_max_attempts_is_reaped_to_dead_with_failed_version_and_generations(
    h: Harness,
) -> None:
    seeded = h.seed(max_attempts=1)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    gen_id = h.add_building_generation(seeded, seeded.job_id, lease.claim_generation)
    ext_id = h.add_building_extraction(seeded, gen_id)
    h.expire_lease(seeded.job_id)

    assert queue.reap(limit=10) == 1

    row = h.job(seeded.job_id)
    assert row["status"] == "DEAD"
    assert row["lease_owner"] is None and row["lease_until"] is None
    assert row["last_error_code"] == WORKER_CRASH_LOOP_CODE == "WORKER_CRASH_LOOP"
    assert row["last_error_detail"] is None
    assert row["attempts"] == row["max_attempts"] == 1
    version = h.version(seeded.version_id)
    assert version["index_status"] == "FAILED"
    assert version["error_code"] == "WORKER_CRASH_LOOP"
    assert version["active_index_generation_id"] is None
    assert h.generation_status(gen_id) == "FAILED"
    assert h.extraction_status(ext_id) == "FAILED"


def test_unexpired_lease_at_max_attempts_is_not_reaped(h: Harness) -> None:
    seeded = h.seed(max_attempts=1)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    gen_id = h.add_building_generation(seeded, seeded.job_id, lease.claim_generation)
    before = h.job(seeded.job_id)

    assert queue.reap(limit=10) == 0

    assert h.job(seeded.job_id) == before
    assert h.version(seeded.version_id)["index_status"] == "PROCESSING"
    assert h.generation_status(gen_id) == "BUILDING"


def test_expired_lease_below_max_attempts_is_left_for_claim(h: Harness) -> None:
    seeded = h.seed(max_attempts=3)
    queue = h.queue()
    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None
    h.expire_lease(seeded.job_id)
    before = h.job(seeded.job_id)

    assert queue.reap(limit=10) == 0

    assert h.job(seeded.job_id) == before
    second = queue.claim("worker-2", lease_seconds=120)
    assert second is not None and second.job_id == seeded.job_id
    assert second.claim_generation > first.claim_generation
    assert second.attempt == 2


def test_reaper_keeps_ready_version_and_active_generation_while_job_goes_dead(h: Harness) -> None:
    seeded = h.seed()
    h.seed_ready_generation(seeded)
    reindex_job = h.add_job(
        seeded.tenant,
        seeded.document_id,
        seeded.version_id,
        kind="REINDEX_VERSION",
        max_attempts=1,
    )
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None and lease.job_id == reindex_job
    building = h.add_building_generation(seeded, reindex_job, lease.claim_generation)
    active_before = h.active_generation(seeded.version_id)
    ready_version_before = h.version(seeded.version_id)
    h.expire_lease(reindex_job)

    assert queue.reap(limit=10) == 1

    assert h.job(reindex_job)["status"] == "DEAD"
    assert h.job(reindex_job)["last_error_code"] == "WORKER_CRASH_LOOP"
    assert h.version(seeded.version_id) == ready_version_before
    assert h.version(seeded.version_id)["index_status"] == "READY"
    assert h.version(seeded.version_id)["error_code"] is None
    assert h.active_generation(seeded.version_id) == active_before
    assert h.generation_status(active_before) == "READY"
    assert h.generation_status(building) == "FAILED"


def test_concurrent_reapers_terminalize_each_job_exactly_once(h: Harness) -> None:
    seeds = [h.seed(max_attempts=1) for _ in range(6)]
    queue = h.queue()
    for _ in seeds:
        assert queue.claim("worker-1", lease_seconds=120) is not None
    with h.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE processing_jobs SET lease_until = clock_timestamp() - interval '1 second'"
                " WHERE status = 'LEASED'"
            )
        )
    barrier = threading.Barrier(4)
    counts: list[int] = []
    lock = threading.Lock()

    def reaper() -> None:
        barrier.wait(timeout=30)
        while True:
            reaped = queue.reap(limit=2)
            with lock:
                counts.append(reaped)
            if reaped == 0:
                return

    _run_threads([reaper for _ in range(4)])

    assert sum(counts) == len(seeds)
    for seeded in seeds:
        assert h.job(seeded.job_id)["status"] == "DEAD"
        assert h.version(seeded.version_id)["index_status"] == "FAILED"
    assert queue.reap(limit=10) == 0


def test_reaper_does_nothing_for_a_live_lease_while_a_heartbeat_holds_the_row(h: Harness) -> None:
    seeded = h.seed(max_attempts=1)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    before = h.job(seeded.job_id)
    results: list[int] = []

    # A fenced heartbeat holds the job row while the reaper runs (SKIP LOCKED skips it).
    with h.engine.connect() as conn:
        txn = conn.begin()
        conn.execute(
            text(
                "UPDATE processing_jobs SET lease_until = clock_timestamp() + "
                "interval '300 seconds' WHERE id = :id AND lease_owner = 'worker-1' "
                "AND status = 'LEASED'"
            ),
            {"id": seeded.job_id},
        )
        _run_threads([lambda: results.append(queue.reap(limit=10))])
        txn.commit()

    assert results == [0]
    assert queue.reap(limit=10) == 0
    assert queue.heartbeat(lease, lease_seconds=120) is True
    after = h.job(seeded.job_id)
    assert after["status"] == "LEASED"
    assert after["lease_owner"] == "worker-1"
    assert after["lease_until"] > before["lease_until"]


def test_expired_lease_heartbeat_fails_and_reaper_terminalizes_exactly_once(h: Harness) -> None:
    seeded = h.seed(max_attempts=1)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    h.expire_lease(seeded.job_id)

    # The worker's heartbeat (expired lease: fence fails) must not resurrect the job, and the
    # reaper afterwards terminalizes it exactly once.
    assert queue.heartbeat(lease, lease_seconds=120) is False
    assert queue.reap(limit=10) == 1
    assert queue.heartbeat(lease, lease_seconds=120) is False
    assert h.job(seeded.job_id)["status"] == "DEAD"


def test_reaped_job_is_never_claimable(h: Harness) -> None:
    seeded = h.seed(max_attempts=1)
    queue = h.queue()
    assert queue.claim("worker-1", lease_seconds=120) is not None
    h.expire_lease(seeded.job_id)
    assert queue.reap(limit=10) == 1

    h.move_next_attempt(seeded.job_id, -1)
    assert queue.claim("worker-2", lease_seconds=120) is None
    assert h.job(seeded.job_id)["status"] == "DEAD"


def test_reaper_keeps_tenant_lineage_and_leaves_other_tenants_alone(h: Harness) -> None:
    alpha = h.seed(tenant="tenant-alpha", max_attempts=1)
    beta = h.seed(tenant="tenant-beta", max_attempts=1)
    queue = h.queue()
    by_job = {}
    for index in range(2):
        lease = queue.claim(f"worker-{index}", lease_seconds=120)
        assert lease is not None
        by_job[lease.job_id] = lease
    alpha_gen = h.add_building_generation(
        alpha, alpha.job_id, by_job[alpha.job_id].claim_generation
    )
    beta_gen = h.add_building_generation(beta, beta.job_id, by_job[beta.job_id].claim_generation)
    h.expire_lease(alpha.job_id)

    assert queue.reap(limit=10) == 1

    alpha_row = h.job(alpha.job_id)
    assert alpha_row["status"] == "DEAD"
    assert h.generation_status(alpha_gen) == "FAILED"
    assert h.version(alpha.version_id)["error_code"] == "WORKER_CRASH_LOOP"
    beta_row = h.job(beta.job_id)
    assert beta_row["status"] == "LEASED"
    assert beta_row["lease_owner"] == "worker-1"
    assert h.generation_status(beta_gen) == "BUILDING"
    assert h.version(beta.version_id)["index_status"] == "PROCESSING"
    assert h.version(beta.version_id)["error_code"] is None
    with h.engine.connect() as conn:
        lineage = conn.execute(
            text(
                "SELECT tenant_id, document_id, document_version_id FROM processing_jobs "
                "WHERE id = :id"
            ),
            {"id": alpha.job_id},
        ).one()
    assert (lineage.tenant_id, lineage.document_id, lineage.document_version_id) == (
        alpha.tenant,
        alpha.document_id,
        alpha.version_id,
    )


def test_reap_rejects_a_non_positive_limit_before_any_write(h: Harness) -> None:
    with pytest.raises(ValueError):
        h.queue().reap(limit=0)


def test_release_on_the_last_attempt_keeps_the_job_claimable_and_uncounted(h: Harness) -> None:
    seeded = h.seed(max_attempts=1)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None

    queue.release(lease, code="JOB_INTERRUPTED")

    row = h.job(seeded.job_id)
    assert (row["status"], row["attempts"]) == ("RETRY_WAIT", 0)
    assert row["lease_owner"] is None and row["lease_until"] is None
    assert row["last_error_code"] == "JOB_INTERRUPTED"
    assert h.version(seeded.version_id)["index_status"] == "RETRY_WAIT"
    again = queue.claim("worker-2", lease_seconds=120)
    assert again is not None
    assert (again.job_id, again.attempt) == (seeded.job_id, 1)
    assert again.claim_generation == lease.claim_generation + 1


def test_release_by_a_stale_worker_changes_nothing(h: Harness) -> None:
    seeded = h.seed()
    queue = h.queue()
    stale = queue.claim("worker-1", lease_seconds=120)
    assert stale is not None
    h.set_lease_until(seeded.job_id, -1)
    assert queue.claim("worker-2", lease_seconds=120) is not None
    before = h.job(seeded.job_id)

    with pytest.raises(LeaseLost):
        queue.release(stale, code="JOB_INTERRUPTED")

    assert h.job(seeded.job_id) == before


def test_release_of_a_reindex_leaves_the_ready_version_untouched(h: Harness) -> None:
    seeded = h.seed()
    h.seed_ready_generation(seeded)
    reindex_job = h.add_job(
        seeded.tenant, seeded.document_id, seeded.version_id, kind="REINDEX_VERSION"
    )
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None and lease.job_id == reindex_job
    active_before = h.active_generation(seeded.version_id)
    version_before = h.version(seeded.version_id)

    queue.release(lease, code="JOB_INTERRUPTED")

    row = h.job(reindex_job)
    assert (row["status"], row["attempts"]) == ("RETRY_WAIT", 0)
    assert h.version(seeded.version_id) == version_before
    assert h.active_generation(seeded.version_id) == active_before
