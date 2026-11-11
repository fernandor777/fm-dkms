"""MVP-016a: leased job queue on real PostgreSQL as the dkms_runtime role (plan 8.2).

Each test gets its own database created from the migrated template, because the claim is global
across tenants: a shared database would let other tests' due jobs leak into a claim.

Interleavings use threads and a Barrier, never sleeps. Lease expiry, retry eligibility and the
retry window are moved by explicit UPDATEs of the database clock columns that dkms_runtime may
write (lease_until, next_attempt_at). The reaper (MVP-016b) tests are at the end of this module.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.session import build_sessionmaker
from dkms.application.job_queue import WORKER_CRASH_LOOP_CODE, JobQueue, LeaseLost
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain import ValidationError

pytestmark = pytest.mark.integration

FINGERPRINT = "c" * 64
PARSER_TIMEOUT = "PARSER_TIMEOUT"


def _driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@dataclass(frozen=True)
class Seed:
    tenant: str
    document_id: UUID
    version_id: UUID
    job_id: UUID


class Harness:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.uow = UnitOfWork(build_sessionmaker(engine))

    def queue(self, uniform: Callable[[float, float], float] | None = None) -> JobQueue:
        if uniform is None:
            return JobQueue(self.uow)
        return JobQueue(self.uow, uniform=uniform)

    # -- seeding (dkms_runtime holds INSERT on these tables) ----------------------

    def seed(
        self,
        tenant: str | None = None,
        *,
        attempts: int = 0,
        max_attempts: int = 3,
        version_status: str = "QUEUED",
    ) -> Seed:
        tenant = tenant or f"tenant-{uuid4().hex[:12]}"
        doc_id, ver_id = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, 'alice', 'Permit', 'en', 'alice')"
                ),
                {"id": doc_id, "t": tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                    "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                    "created_by) VALUES (:id, :t, :d, 1, :key, :sha, 1024, 'text/plain', "
                    "'guide.txt', :status, 'alice')"
                ),
                {
                    "id": ver_id,
                    "t": tenant,
                    "d": doc_id,
                    "key": f"originals/{uuid4()}",
                    "sha": "0" * 64,
                    "status": version_status,
                },
            )
        job_id = self.add_job(tenant, doc_id, ver_id, attempts=attempts, max_attempts=max_attempts)
        return Seed(tenant, doc_id, ver_id, job_id)

    def add_job(
        self,
        tenant: str,
        doc_id: UUID,
        ver_id: UUID,
        *,
        kind: str = "INDEX_VERSION",
        status: str = "PENDING",
        attempts: int = 0,
        max_attempts: int = 3,
    ) -> UUID:
        job_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, "
                    "document_version_id, kind, pipeline_fingerprint, run_key, status, attempts, "
                    "max_attempts) VALUES (:id, :t, :d, :v, :kind, :fp, :rk, :status, :a, :m)"
                ),
                {
                    "id": job_id,
                    "t": tenant,
                    "d": doc_id,
                    "v": ver_id,
                    "kind": kind,
                    "fp": FINGERPRINT,
                    "rk": uuid4(),
                    "status": status,
                    "a": attempts,
                    "m": max_attempts,
                },
            )
        return job_id

    def seed_ready_generation(self, seed: Seed) -> None:
        """Make the version serve a READY active generation (same chain as migration tests)."""
        profile_id, gen_id = uuid4(), uuid4()
        params = {
            "t": seed.tenant,
            "d": seed.document_id,
            "v": seed.version_id,
            "profile": profile_id,
            "job": seed.job_id,
            "gen": gen_id,
            "fp": FINGERPRINT,
        }
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:profile, :t, 'BAAI/bge-m3', 'rev-0001', 1024, true, 'cosine', "
                    ":fp, true)"
                ),
                params,
            )
            # The version's initial job produced this generation, so it is SUCCEEDED (a version
            # has at most one non-terminal job, plan 5.1).
            conn.execute(
                text("UPDATE processing_jobs SET status = 'SUCCEEDED' WHERE id = :job"),
                params,
            )
            conn.execute(
                text(
                    "INSERT INTO index_generations (id, tenant_id, document_id, "
                    "document_version_id, job_id, claim_generation, pipeline_fingerprint, "
                    "embedding_profile_id, status) VALUES (:gen, :t, :d, :v, :job, 1, :fp, "
                    ":profile, 'BUILDING')"
                ),
                params,
            )
            conn.execute(
                text(
                    "UPDATE index_generations SET status = 'READY', chunk_count = 0, "
                    "ready_at = now() WHERE id = :gen"
                ),
                params,
            )
            conn.execute(
                text(
                    "UPDATE document_versions SET active_index_generation_id = :gen, "
                    "index_status = 'READY' WHERE tenant_id = :t AND id = :v"
                ),
                params,
            )

    # -- observation and clock moves ---------------------------------------------

    def db_now(self) -> datetime:
        with self.engine.connect() as conn:
            value: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
            return value

    def job(self, job_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT status, step, attempts, max_attempts, next_attempt_at, lease_owner, "
                    "lease_until, claim_generation, last_error_code, last_error_detail, "
                    "updated_at FROM processing_jobs WHERE id = :id"
                ),
                {"id": job_id},
            ).one()
            return dict(row._mapping)

    def version(self, version_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT index_status, active_index_generation_id, error_code, error_summary "
                    "FROM document_versions WHERE id = :id"
                ),
                {"id": version_id},
            ).one()
            return dict(row._mapping)

    def add_building_generation(self, seed: Seed, job_id: UUID, claim_generation: int) -> UUID:
        """A BUILDING generation for ``job_id`` (inactive profile; dkms_runtime may insert both)."""
        profile_id, gen_id = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:profile, :t, 'BAAI/bge-m3', 'rev-building', 1024, true, 'cosine', "
                    ":fp, false)"
                ),
                {"profile": profile_id, "t": seed.tenant, "fp": FINGERPRINT},
            )
            conn.execute(
                text(
                    "INSERT INTO index_generations (id, tenant_id, document_id, "
                    "document_version_id, job_id, claim_generation, pipeline_fingerprint, "
                    "embedding_profile_id, status) VALUES (:gen, :t, :d, :v, :job, :cg, :fp, "
                    ":profile, 'BUILDING')"
                ),
                {
                    "gen": gen_id,
                    "t": seed.tenant,
                    "d": seed.document_id,
                    "v": seed.version_id,
                    "job": job_id,
                    "cg": claim_generation,
                    "fp": FINGERPRINT,
                    "profile": profile_id,
                },
            )
        return gen_id

    def add_building_extraction(self, seed: Seed, gen_id: UUID) -> UUID:
        ext_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO extractions (id, tenant_id, index_generation_id, document_id, "
                    "document_version_id, parser_id, parser_version, options_hash, "
                    "structured_json_object_key, language_detected, status) VALUES (:id, :t, "
                    ":gen, :d, :v, 'text', '1', :oh, :key, 'en', 'BUILDING')"
                ),
                {
                    "id": ext_id,
                    "t": seed.tenant,
                    "gen": gen_id,
                    "d": seed.document_id,
                    "v": seed.version_id,
                    "oh": FINGERPRINT,
                    "key": f"structured/{uuid4()}.json",
                },
            )
        return ext_id

    def generation_status(self, gen_id: UUID) -> str:
        with self.engine.connect() as conn:
            value: str = conn.execute(
                text("SELECT status FROM index_generations WHERE id = :id"), {"id": gen_id}
            ).scalar_one()
            return value

    def extraction_status(self, ext_id: UUID) -> str:
        with self.engine.connect() as conn:
            value: str = conn.execute(
                text("SELECT status FROM extractions WHERE id = :id"), {"id": ext_id}
            ).scalar_one()
            return value

    def active_generation(self, version_id: UUID) -> UUID | None:
        with self.engine.connect() as conn:
            value: UUID | None = conn.execute(
                text("SELECT active_index_generation_id FROM document_versions WHERE id = :id"),
                {"id": version_id},
            ).scalar_one()
            return value

    def expire_lease(self, job_id: UUID) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": job_id},
            )

    def move_next_attempt(self, job_id: UUID, seconds: float) -> None:
        """Set next_attempt_at to DB now + seconds (negative moves it into the past)."""
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() + "
                    "make_interval(secs => :s) WHERE id = :id"
                ),
                {"id": job_id, "s": seconds},
            )

    def set_lease_until(self, job_id: UUID, seconds: float) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() + "
                    "make_interval(secs => :s) WHERE id = :id"
                ),
                {"id": job_id, "s": seconds},
            )


def _run_threads(fns: list[Callable[[], None]]) -> None:
    errors: list[BaseException] = []

    def wrap(fn: Callable[[], None]) -> Callable[[], None]:
        def target() -> None:
            try:
                fn()
            except BaseException as exc:  # re-raised by the asserting thread
                errors.append(exc)

        return target

    threads = [threading.Thread(target=wrap(fn), daemon=True) for fn in fns]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
        assert not thread.is_alive(), "queue thread did not finish"
    if errors:
        raise errors[0]


@pytest.fixture
def h(admin_dsn: str, runtime_base_dsn: str, migrated_db: Any) -> Iterator[Harness]:
    """Fresh database cloned from the migrated template (no shared due jobs between tests)."""
    name = f"dkms_t_{uuid4().hex[:16]}"
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(migrated_db.name)
            )
        )
    runtime_dsn = (
        make_url(runtime_base_dsn).set(database=name).render_as_string(hide_password=False)
    )
    engine = create_engine(_driver(runtime_dsn))
    try:
        yield Harness(engine)
    finally:
        engine.dispose()
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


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
    queue = h.queue(uniform=lambda a, b: b)  # maximum delay: min(300, 2**1) = 2 seconds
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
    assert t0 + timedelta(seconds=2) <= row["next_attempt_at"] <= t1 + timedelta(seconds=2)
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
