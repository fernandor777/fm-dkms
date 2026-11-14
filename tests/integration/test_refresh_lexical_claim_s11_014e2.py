"""S11-014e2: REFRESH_LEXICAL claims, cap, reaper, fencing and dispatch on real PostgreSQL.

ADR-014 (S11-014e2). The claim takes index jobs first, unchanged. A REFRESH_LEXICAL job is
claimed only when no index job is due, in the same transaction, under a transaction-scoped
advisory lock and the cap ``DKMS_REFRESH_LEXICAL_MAX_LEASED`` (live leases only). The reaper,
fencing and failure rules apply to refresh jobs as to index jobs, and never demote a version with
an active READY generation.

The harness and the ``h`` fixture (fresh database cloned from the migrated template per test)
come from ``test_job_queue``. Interleavings use threads and a Barrier, never sleeps. Lease expiry
and retry eligibility are moved by explicit database clock UPDATEs. No object store, parser or
model runs.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text

from dkms.adapters.db.repositories.jobs import REFRESH_CLAIM_LOCK_KEY, REFRESH_CLAIM_SQL
from dkms.adapters.db.session import build_sessionmaker
from dkms.application.job_gauges import sample_job_gauges
from dkms.application.job_queue import WORKER_CRASH_LOOP_CODE, JobQueue, LeaseLost
from dkms.application.publication_service import PublicationService
from dkms.application.refresh_lexical_service import RefreshLexicalService
from dkms.config import Settings
from dkms.domain.jobs import JobKind, JobLease
from dkms.telemetry.metrics import DEAD_JOBS_TOTAL
from dkms.worker.dispatch import KindDispatchHandler
from dkms.worker.refresh_lexical import RefreshLexicalHandler
from dkms.worker.scheduler import Scheduler
from integration import test_job_queue as queue_harness
from integration.test_job_queue import Harness, Seed, _run_threads

# The ``h`` fixture (a fresh migrated database per test) is shared with test_job_queue.
h = queue_harness.h

pytestmark = pytest.mark.integration

REFRESH = "REFRESH_LEXICAL"
REFRESH_SOURCE_INVALID = "REFRESH_SOURCE_INVALID"
PARSER_TIMEOUT = "PARSER_TIMEOUT"


def _seed_refresh(harness: Harness, *, max_attempts: int = 3) -> tuple[Seed, UUID]:
    """A version that serves a READY generation, plus a PENDING REFRESH_LEXICAL job on it."""
    seed = harness.seed()
    harness.seed_ready_generation(seed)
    job = harness.add_job(
        seed.tenant, seed.document_id, seed.version_id, kind=REFRESH, max_attempts=max_attempts
    )
    return seed, job


def _live_refresh_leases(harness: Harness) -> int:
    with harness.engine.connect() as conn:
        value: int = conn.execute(
            text(
                "SELECT count(*) FROM processing_jobs WHERE kind = 'REFRESH_LEXICAL' "
                "AND status = 'LEASED' AND lease_until > clock_timestamp()"
            )
        ).scalar_one()
        return value


def _claim_all(queue: JobQueue, owner: str) -> list[JobLease]:
    leases: list[JobLease] = []
    while True:
        lease = queue.claim(owner, lease_seconds=120)
        if lease is None:
            return leases
        leases.append(lease)


class _NoIndexHandler:
    """Stands in for the index pipeline; a refresh job must never reach it."""

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        raise AssertionError("an index handler must not run for a REFRESH_LEXICAL job")


# ---------------------------------------------------------------------------
# Priority: index jobs first, a refresh job never while an index job is due
# ---------------------------------------------------------------------------


def test_index_job_is_claimed_before_a_due_refresh_job(h: Harness) -> None:
    _, refresh_job = _seed_refresh(h)  # created first, so refresh is the older due row
    index = h.seed()
    queue = h.queue()

    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None
    assert first.job_id == index.job_id
    assert first.kind is JobKind.INDEX_VERSION

    second = queue.claim("worker-2", lease_seconds=120)
    assert second is not None
    assert second.job_id == refresh_job
    assert second.kind is JobKind.REFRESH_LEXICAL
    assert queue.claim("worker-3", lease_seconds=120) is None


def test_refresh_is_not_claimed_while_an_index_job_is_due_but_held_by_another_claim(
    h: Harness,
) -> None:
    _, refresh_job = _seed_refresh(h)
    index = h.seed()
    # Another transaction holds the index job row, so the index claim skips it. It is still due,
    # so the refresh claim must refuse as well.
    with h.engine.connect() as conn:
        txn = conn.begin()
        conn.execute(
            text("UPDATE processing_jobs SET updated_at = clock_timestamp() WHERE id = :id"),
            {"id": index.job_id},
        )
        assert h.queue().claim("worker-1", lease_seconds=120) is None
        txn.rollback()

    assert h.job(refresh_job)["status"] == "PENDING"
    assert h.job(refresh_job)["attempts"] == 0
    lease = h.queue().claim("worker-1", lease_seconds=120)
    assert lease is not None and lease.job_id == index.job_id


def test_index_job_waiting_for_retry_does_not_block_a_due_refresh_job(h: Harness) -> None:
    _, refresh_job = _seed_refresh(h)
    index = h.seed()
    queue = h.queue(uniform=lambda a, b: b)
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None and lease.job_id == index.job_id
    queue.fail(lease, code=PARSER_TIMEOUT, retryable=True)
    h.move_next_attempt(index.job_id, 3600)  # RETRY_WAIT, not due

    claimed = queue.claim("worker-2", lease_seconds=120)

    assert claimed is not None and claimed.job_id == refresh_job
    assert claimed.kind is JobKind.REFRESH_LEXICAL
    assert h.job(index.job_id)["status"] == "RETRY_WAIT"


def test_index_job_at_the_attempt_cap_does_not_block_a_due_refresh_job(h: Harness) -> None:
    _, refresh_job = _seed_refresh(h)
    h.seed(attempts=3, max_attempts=3)  # never claimable, so never due

    claimed = h.queue().claim("worker-1", lease_seconds=120)

    assert claimed is not None and claimed.job_id == refresh_job


def test_claim_returns_the_kind_of_the_job_it_leased(h: Harness) -> None:
    index = h.seed()
    _, refresh_job = _seed_refresh(h)
    queue = h.queue()
    leases = {lease.job_id: lease for lease in _claim_all(queue, "worker-1")}
    assert leases[index.job_id].kind is JobKind.INDEX_VERSION
    assert leases[refresh_job].kind is JobKind.REFRESH_LEXICAL


# ---------------------------------------------------------------------------
# Cap: live refresh leases only, disabled at 0, index jobs unaffected
# ---------------------------------------------------------------------------


def test_second_worker_cannot_claim_a_refresh_job_while_one_is_live_leased(h: Harness) -> None:
    _, first_job = _seed_refresh(h)
    _, second_job = _seed_refresh(h)
    queue = h.queue()

    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None and first.kind is JobKind.REFRESH_LEXICAL
    assert queue.claim("worker-2", lease_seconds=120) is None

    other = second_job if first.job_id == first_job else first_job
    assert h.job(other)["status"] == "PENDING"
    assert h.job(other)["attempts"] == 0
    assert _live_refresh_leases(h) == 1


def test_refresh_job_is_claimable_again_after_its_lease_expires(h: Harness) -> None:
    _, job = _seed_refresh(h)
    queue = h.queue()
    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None and first.job_id == job
    assert _live_refresh_leases(h) == 1

    h.expire_lease(job)
    second = queue.claim("worker-2", lease_seconds=120)

    assert second is not None and second.job_id == job
    assert second.kind is JobKind.REFRESH_LEXICAL
    assert second.claim_generation == first.claim_generation + 1
    assert second.attempt == 2
    assert h.job(job)["lease_owner"] == "worker-2"


def test_cap_of_two_allows_two_live_refresh_leases_and_no_third(h: Harness) -> None:
    for _ in range(3):
        _seed_refresh(h)

    claimed = [
        JobQueue(h.uow, refresh_lexical_max_leased=2).claim(f"w-{i}", lease_seconds=120)
        for i in range(3)
    ]

    assert sum(1 for lease in claimed if lease is not None) == 2
    assert _live_refresh_leases(h) == 2


def test_cap_zero_disables_refresh_claims_but_not_index_claims(h: Harness) -> None:
    index = h.seed()
    _, refresh_job = _seed_refresh(h)
    disabled = JobQueue(h.uow, refresh_lexical_max_leased=0)

    first = disabled.claim("worker-1", lease_seconds=120)
    assert first is not None and first.job_id == index.job_id
    assert disabled.claim("worker-1", lease_seconds=120) is None
    assert h.job(refresh_job)["status"] == "PENDING"
    assert h.job(refresh_job)["attempts"] == 0

    # The same job is claimable once the cap allows it.
    enabled = h.queue()
    lease = enabled.claim("worker-2", lease_seconds=120)
    assert lease is not None and lease.job_id == refresh_job


def test_refresh_claim_waits_for_the_advisory_lock_of_an_in_flight_claim(h: Harness) -> None:
    """Deterministic lock check: a claim started while another claim holds the lock waits for it.

    The holder plays an in-flight refresh claim (the lock, then the production claim statement
    leases ``first``, uncommitted). The second claim must block on the lock. The bounded join is
    a negative check that the thread is still running, not a sleep. Without the lock the second
    claim would finish at once, skip the row the holder has locked, and lease ``second``.
    """
    _, first = _seed_refresh(h)
    _, second = _seed_refresh(h)
    holder = h.engine.connect()
    try:
        txn = holder.begin()
        holder.execute(
            text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"),
            {"key": REFRESH_CLAIM_LOCK_KEY},
        )
        leased = (
            holder.execute(
                text(REFRESH_CLAIM_SQL),
                {"worker_id": "worker-holder", "lease_seconds": 120, "max_leased": 1},
            )
            .mappings()
            .first()
        )
        assert leased is not None and leased["id"] == first

        results: list[JobLease | None] = []
        waiter = threading.Thread(
            target=lambda: results.append(h.queue().claim("worker-waiter", lease_seconds=120)),
            daemon=True,
        )
        waiter.start()
        waiter.join(timeout=2)
        assert waiter.is_alive(), "the second claim did not wait for the advisory lock"

        txn.commit()
    finally:
        holder.close()
    waiter.join(timeout=120)
    assert not waiter.is_alive()
    assert results == [None]
    assert h.job(second)["status"] == "PENDING"
    assert _live_refresh_leases(h) == 1


@pytest.mark.parametrize("cap", [1, 2])
def test_concurrent_claimers_never_exceed_the_refresh_cap(h: Harness, cap: int) -> None:
    for _ in range(6):
        _seed_refresh(h)
    queue = JobQueue(h.uow, refresh_lexical_max_leased=cap)
    threads = 6
    barrier = threading.Barrier(threads)
    claimed: list[UUID] = []
    lock = threading.Lock()

    def claimer(index: int) -> Callable[[], None]:
        def run() -> None:
            barrier.wait(timeout=30)
            for lease in _claim_all(queue, f"worker-{index}"):
                with lock:
                    claimed.append(lease.job_id)

        return run

    _run_threads([claimer(i) for i in range(threads)])

    assert len(claimed) == len(set(claimed)) == cap
    assert _live_refresh_leases(h) == cap


# ---------------------------------------------------------------------------
# Fencing: a stale claim of a refresh job cannot heartbeat, fail or change state
# ---------------------------------------------------------------------------


def test_stale_refresh_claim_cannot_heartbeat_or_fail(h: Harness) -> None:
    seed, job = _seed_refresh(h)
    queue = h.queue()
    stale = queue.claim("worker-1", lease_seconds=120)
    assert stale is not None
    h.expire_lease(job)
    current = queue.claim("worker-2", lease_seconds=120)
    assert current is not None and current.job_id == job
    assert current.claim_generation > stale.claim_generation

    job_before = h.job(job)
    version_before = h.version(seed.version_id)

    assert queue.heartbeat(stale, lease_seconds=120) is False
    with pytest.raises(LeaseLost):
        queue.fail(stale, code=PARSER_TIMEOUT, retryable=True)

    assert h.job(job) == job_before
    assert h.version(seed.version_id) == version_before
    assert job_before["lease_owner"] == "worker-2"


# ---------------------------------------------------------------------------
# Reaper: refresh leases are requeued below the cap and dead-lettered at it
# ---------------------------------------------------------------------------


def test_expired_refresh_lease_below_the_cap_is_left_for_the_claim(h: Harness) -> None:
    _, job = _seed_refresh(h, max_attempts=3)
    queue = h.queue()
    first = queue.claim("worker-1", lease_seconds=120)
    assert first is not None
    h.expire_lease(job)
    before = h.job(job)

    assert queue.reap(limit=10) == 0

    assert h.job(job) == before
    second = queue.claim("worker-2", lease_seconds=120)
    assert second is not None and second.job_id == job and second.attempt == 2


def test_expired_refresh_lease_at_the_cap_is_dead_lettered_and_the_ready_version_stays_active(
    h: Harness,
) -> None:
    seed, job = _seed_refresh(h, max_attempts=1)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None and lease.job_id == job
    building = h.add_building_generation(seed, job, lease.claim_generation)
    extraction = h.add_building_extraction(seed, building)
    active_before = h.active_generation(seed.version_id)
    version_before = h.version(seed.version_id)
    assert version_before["index_status"] == "READY"
    h.expire_lease(job)

    assert queue.reap(limit=10) == 1

    row = h.job(job)
    assert row["status"] == "DEAD"
    assert row["last_error_code"] == WORKER_CRASH_LOOP_CODE
    assert row["lease_owner"] is None and row["lease_until"] is None
    assert h.version(seed.version_id) == version_before
    assert h.active_generation(seed.version_id) == active_before
    assert active_before is not None
    assert h.generation_status(active_before) == "READY"
    assert h.generation_status(building) == "FAILED"
    assert h.extraction_status(extraction) == "FAILED"


def test_dead_refresh_job_is_never_claimed_again(h: Harness) -> None:
    _, job = _seed_refresh(h, max_attempts=1)
    queue = h.queue()
    assert queue.claim("worker-1", lease_seconds=120) is not None
    h.expire_lease(job)
    assert queue.reap(limit=10) == 1

    h.move_next_attempt(job, -1)
    assert queue.claim("worker-2", lease_seconds=120) is None
    assert h.job(job)["status"] == "DEAD"


# ---------------------------------------------------------------------------
# Failure: a refresh failure never demotes a version with an active generation
# ---------------------------------------------------------------------------


def test_terminal_refresh_failure_is_dead_and_leaves_the_ready_version_untouched(
    h: Harness,
) -> None:
    seed, job = _seed_refresh(h)
    queue = h.queue()
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    ready = h.version(seed.version_id)
    active = h.active_generation(seed.version_id)

    queue.fail(lease, code=PARSER_TIMEOUT, retryable=False)

    row = h.job(job)
    assert row["status"] == "DEAD" and row["last_error_code"] == PARSER_TIMEOUT
    assert h.version(seed.version_id) == ready
    assert h.active_generation(seed.version_id) == active


def test_retryable_refresh_failure_waits_and_leaves_the_ready_version_untouched(
    h: Harness,
) -> None:
    seed, job = _seed_refresh(h)
    queue = h.queue(uniform=lambda a, b: b)
    lease = queue.claim("worker-1", lease_seconds=120)
    assert lease is not None
    ready = h.version(seed.version_id)

    queue.fail(lease, code=PARSER_TIMEOUT, retryable=True)

    row = h.job(job)
    assert row["status"] == "RETRY_WAIT" and row["attempts"] == 1
    assert h.version(seed.version_id) == ready


# ---------------------------------------------------------------------------
# Dispatch end to end: real scheduler, real queue, the REFRESH_LEXICAL handler (S11-014e3)
# ---------------------------------------------------------------------------


def _dispatch_scheduler(harness: Harness) -> Scheduler:
    queue = harness.queue()
    refresh = RefreshLexicalHandler(
        RefreshLexicalService(
            harness.uow,
            queue,
            Settings(_env_file=None, environment="test"),
            object(),  # type: ignore[arg-type]
        ),
        queue,
        publication=PublicationService(harness.uow),
    )
    dispatch = KindDispatchHandler(
        {
            JobKind.INDEX_VERSION: _NoIndexHandler(),
            JobKind.REINDEX_VERSION: _NoIndexHandler(),
            JobKind.REFRESH_LEXICAL: refresh,
        }
    )
    return Scheduler(
        queue,
        dispatch,
        worker_id="worker-dispatch",
        lease_seconds=120,
        heartbeat_seconds=30.0,
        stop=threading.Event(),
        poll_seconds=0.01,
        supervise_tick_seconds=0.01,
    )


def _job_dead_audit(harness: Harness, tenant: str) -> list[dict[str, Any]]:
    with harness.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT actor_user_id, metadata FROM audit_events "
                "WHERE tenant_id = :t AND action = 'JOB_DEAD' ORDER BY occurred_at, id"
            ),
            {"t": tenant},
        ).mappings()
        return [dict(row) for row in rows]


def test_refresh_job_runs_through_dispatch_and_dies_terminally_on_an_unusable_source(
    h: Harness,
) -> None:
    # The seeded READY generation has no extraction and no embedding status (S11-014e3 preflight),
    # so the real handler refuses it with REFRESH_SOURCE_INVALID before any copy starts.
    seed, job = _seed_refresh(h, max_attempts=3)
    ready = h.version(seed.version_id)
    active = h.active_generation(seed.version_id)
    dead_before = DEAD_JOBS_TOTAL.value({"error_code": REFRESH_SOURCE_INVALID})

    assert _dispatch_scheduler(h).run_once() is True

    row = h.job(job)
    # Terminal failure: DEAD at once, although attempts remain (max_attempts 3).
    assert row["status"] == "DEAD"
    assert row["attempts"] == 1
    assert row["last_error_code"] == REFRESH_SOURCE_INVALID == "REFRESH_SOURCE_INVALID"
    assert row["lease_owner"] is None and row["lease_until"] is None
    assert h.version(seed.version_id) == ready
    assert h.active_generation(seed.version_id) == active
    assert active is not None
    assert h.generation_status(active) == "READY"
    audit = _job_dead_audit(h, seed.tenant)
    assert [entry["metadata"] for entry in audit] == [
        {"code": REFRESH_SOURCE_INVALID, "attempts": 1}
    ]
    dead_after = DEAD_JOBS_TOTAL.value({"error_code": REFRESH_SOURCE_INVALID})
    assert dead_after - dead_before == 1


def test_refresh_jobs_are_counted_by_the_existing_job_gauges(h: Harness) -> None:
    _seed_refresh(h)
    with build_sessionmaker(h.engine)() as session:
        counts = sample_job_gauges(session)
    assert counts == {"queued": 1, "dead": 0}
