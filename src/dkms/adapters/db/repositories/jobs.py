"""processing_jobs access: upload-path inserts (plan 5.3) and the leased queue (plan 8.2, MVP-016a).

Upload never takes job locks. Queue methods are fenced: every write names the job ID, tenant,
lease owner, claim generation and status, and checks the database clock for lease expiry.
Repositories never begin, commit or roll back; ``dkms.application.job_queue`` owns the transaction.
"""

from __future__ import annotations

import uuid
from typing import Any, Final, cast

from sqlalchemy import CursorResult, func, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from dkms.adapters.db.models import ProcessingJobRow
from dkms.domain.jobs import JobKind, JobLease, JobStatus

# Plan 8.2 reference claim SQL, verbatim apart from the bound parameter placeholders. It claims the
# index kinds only. REFRESH_LEXICAL is claimed by REFRESH_CLAIM_SQL (S11-014e2), after this one.
CLAIM_SQL: Final = """
WITH candidate AS (
    SELECT id
    FROM processing_jobs
    WHERE attempts < max_attempts
      -- Only the index kinds here. REFRESH_LEXICAL is claimed under the cap by REFRESH_CLAIM_SQL.
      AND kind IN ('INDEX_VERSION', 'REINDEX_VERSION')
      AND (
        (status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= clock_timestamp())
        OR (status = 'LEASED' AND lease_until < clock_timestamp())
      )
    ORDER BY next_attempt_at, created_at, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE processing_jobs AS j
SET status = 'LEASED',
    lease_owner = :worker_id,
    lease_until = clock_timestamp() + make_interval(secs => :lease_seconds),
    attempts = j.attempts + 1,
    claim_generation = j.claim_generation + 1,
    updated_at = clock_timestamp()
FROM candidate c
WHERE j.id = c.id
RETURNING j.*
"""

# S11-014e2 (ADR-014): REFRESH_LEXICAL claims. Two statements in one transaction. First the
# transaction-scoped advisory lock below serializes every refresh claim of the database, then
# REFRESH_CLAIM_SQL counts the live refresh leases and claims one job in its own statement. The
# count must run after the lock, in a later statement, so that its snapshot sees the commit of the
# claim that held the lock before it. The lock key is a fixed 64-bit constant ("DKMSRFL1").
REFRESH_CLAIM_LOCK_KEY: Final = 0x444B4D5352464C31

_LOCK_REFRESH_CLAIMS_SQL: Final = "SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"

REFRESH_CLAIM_SQL: Final = """
WITH candidate AS (
    SELECT id
    FROM processing_jobs
    WHERE kind = 'REFRESH_LEXICAL'
      AND attempts < max_attempts
      AND (
        (status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= clock_timestamp())
        OR (status = 'LEASED' AND lease_until < clock_timestamp())
      )
      -- Index work wins: no refresh is claimed while an index job is due. A due index job that
      -- another claim holds locked is still due here, so it blocks the refresh too.
      AND NOT EXISTS (
        SELECT 1
        FROM processing_jobs AS i
        WHERE i.kind IN ('INDEX_VERSION', 'REINDEX_VERSION')
          AND i.attempts < i.max_attempts
          AND (
            (i.status IN ('PENDING', 'RETRY_WAIT') AND i.next_attempt_at <= clock_timestamp())
            OR (i.status = 'LEASED' AND i.lease_until < clock_timestamp())
          )
      )
      -- The cap: live refresh leases (lease_until in the future) must stay below :max_leased.
      AND (
        SELECT count(*)
        FROM processing_jobs AS r
        WHERE r.kind = 'REFRESH_LEXICAL'
          AND r.status = 'LEASED'
          AND r.lease_until > clock_timestamp()
      ) < :max_leased
    ORDER BY next_attempt_at, created_at, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE processing_jobs AS j
SET status = 'LEASED',
    lease_owner = :worker_id,
    lease_until = clock_timestamp() + make_interval(secs => :lease_seconds),
    attempts = j.attempts + 1,
    claim_generation = j.claim_generation + 1,
    updated_at = clock_timestamp()
FROM candidate c
WHERE j.id = c.id
RETURNING j.*
"""

_COUNT_JOBS_BY_STATE_SQL: Final = """
SELECT status, count(*)
FROM processing_jobs
WHERE status IN ('PENDING', 'RETRY_WAIT', 'DEAD')
GROUP BY status
"""

_HEARTBEAT_SQL: Final = """
UPDATE processing_jobs
SET lease_until = clock_timestamp() + make_interval(secs => :lease_seconds),
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""

_LOCK_FENCED_JOB_SQL: Final = """
SELECT id, tenant_id, document_id, document_version_id, attempts, max_attempts
FROM processing_jobs
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
FOR UPDATE
"""

_IS_SUCCEEDED_SQL: Final = """
SELECT 1
FROM processing_jobs
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND claim_generation = :claim_generation
  AND status = 'SUCCEEDED'
"""

_SET_STEP_SQL: Final = """
UPDATE processing_jobs
SET step = :step,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""

# Fenced LEASED -> SUCCEEDED without a publication (S11-014e3: a REFRESH_LEXICAL job whose version
# already serves a generation with the current lexical fingerprint). The caller locks the job row
# first with lock_fenced_job. The step label is left as it was.
_SUCCEED_FENCED_SQL: Final = """
UPDATE processing_jobs
SET status = 'SUCCEEDED',
    lease_owner = NULL,
    lease_until = NULL,
    last_error_code = NULL,
    last_error_detail = NULL,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""

_SCHEDULE_RETRY_SQL: Final = """
UPDATE processing_jobs
SET status = 'RETRY_WAIT',
    next_attempt_at = clock_timestamp() + make_interval(secs => :delay_seconds),
    lease_owner = NULL,
    lease_until = NULL,
    last_error_code = :code,
    last_error_detail = NULL,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""

# Fenced LEASED -> RETRY_WAIT that gives the claim's attempt back and is due at once (ADR-017:
# clean worker shutdown). claim_generation is not touched, so the fence stays monotonic.
_RELEASE_SQL: Final = """
UPDATE processing_jobs
SET status = 'RETRY_WAIT',
    attempts = attempts - 1,
    next_attempt_at = clock_timestamp(),
    lease_owner = NULL,
    lease_until = NULL,
    last_error_code = :code,
    last_error_detail = NULL,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""

_MARK_DEAD_SQL: Final = """
UPDATE processing_jobs
SET status = 'DEAD',
    lease_owner = NULL,
    lease_until = NULL,
    last_error_code = :code,
    last_error_detail = NULL,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""

# Version index state moves only while no READY generation is published (plan 5.3): a failed
# reindex must never change the state of a version that already serves a READY generation.
_LOCK_VERSION_SQL: Final = """
SELECT (active_index_generation_id IS NOT NULL) AS has_active
FROM document_versions
WHERE tenant_id = :tenant_id AND id = :version_id
FOR UPDATE
"""

_VERSION_PROCESSING_SQL: Final = """
UPDATE document_versions
SET index_status = 'PROCESSING'
WHERE tenant_id = :tenant_id
  AND id = :version_id
  AND active_index_generation_id IS NULL
"""

_VERSION_FAILURE_SQL: Final = """
UPDATE document_versions
SET index_status = :index_status,
    error_code = :code
WHERE tenant_id = :tenant_id
  AND id = :version_id
  AND active_index_generation_id IS NULL
"""


# Reaper (MVP-016b, plan 8.2): an expired LEASED job at its attempt cap is not claimable, so it is
# terminalized here. The candidate is locked first (job row), with the same predicates re-checked
# by the UPDATE under that lock.
_LOCK_REAPABLE_JOB_SQL: Final = """
SELECT id, tenant_id, document_id, document_version_id, attempts
FROM processing_jobs
WHERE status = 'LEASED'
  AND lease_until < clock_timestamp()
  AND attempts >= max_attempts
ORDER BY lease_until, id
FOR UPDATE SKIP LOCKED
LIMIT 1
"""

_REAP_JOB_SQL: Final = """
UPDATE processing_jobs
SET status = 'DEAD',
    lease_owner = NULL,
    lease_until = NULL,
    last_error_code = :code,
    last_error_detail = NULL,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND status = 'LEASED'
  AND lease_until < clock_timestamp()
  AND attempts >= max_attempts
"""

# Only BUILDING generations of the reaped job are touched. READY and FAILED are terminal (trigger),
# and a READY generation is never part of the job's unfinished work.
_FAIL_BUILDING_GENERATIONS_SQL: Final = """
UPDATE index_generations
SET status = 'FAILED'
WHERE tenant_id = :tenant_id
  AND job_id = :job_id
  AND status = 'BUILDING'
"""

_FAIL_BUILDING_EXTRACTIONS_SQL: Final = """
UPDATE extractions
SET status = 'FAILED'
WHERE tenant_id = :tenant_id
  AND status = 'BUILDING'
  AND index_generation_id IN (
    SELECT g.id
    FROM index_generations g
    WHERE g.tenant_id = :tenant_id
      AND g.job_id = :job_id
      AND g.status = 'FAILED'
  )
"""


# Partial unique index: at most one PENDING/LEASED/RETRY_WAIT job per document version (plan 5.3).
ACTIVE_JOB_CONSTRAINT: Final = "uq_processing_jobs_one_active_per_version"


def is_active_job_conflict(exc: BaseException) -> bool:
    """True when an IntegrityError is the one-active-job-per-version violation."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None) == ACTIVE_JOB_CONSTRAINT


def _rowcount(result: object) -> int:
    return int(cast(CursorResult[Any], result).rowcount)


def _fence(lease: JobLease) -> dict[str, object]:
    return {
        "job_id": lease.job_id,
        "tenant_id": lease.tenant_id,
        "worker_id": lease.worker_id,
        "claim_generation": lease.claim_generation,
    }


class JobRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    # -- leased queue (MVP-016a) ----------------------------------------------

    def claim_next(self, *, worker_id: str, lease_seconds: int) -> RowMapping | None:
        """Run the plan 8.2 claim statement; the returned row is the claimed job (or None)."""
        result = self._session.execute(
            text(CLAIM_SQL), {"worker_id": worker_id, "lease_seconds": lease_seconds}
        )
        return result.mappings().first()

    def claim_next_refresh(
        self, *, worker_id: str, lease_seconds: int, max_leased: int
    ) -> RowMapping | None:
        """Claim one due REFRESH_LEXICAL job under the cap (S11-014e2), in the caller's transaction.

        Takes the refresh advisory lock first, then runs the claim in a second statement. The caller
        calls this only when :meth:`claim_next` returned no index job and ``max_leased`` is
        positive.
        """
        self._session.execute(text(_LOCK_REFRESH_CLAIMS_SQL), {"key": REFRESH_CLAIM_LOCK_KEY})
        result = self._session.execute(
            text(REFRESH_CLAIM_SQL),
            {"worker_id": worker_id, "lease_seconds": lease_seconds, "max_leased": max_leased},
        )
        return result.mappings().first()

    def mark_version_processing(self, *, tenant_id: str, version_id: uuid.UUID) -> None:
        self._session.execute(
            text(_VERSION_PROCESSING_SQL), {"tenant_id": tenant_id, "version_id": version_id}
        )

    def extend_lease(self, lease: JobLease, *, lease_seconds: int) -> int:
        """Fenced heartbeat. Returns the number of rows changed (0 means the lease is lost)."""
        result = self._session.execute(
            text(_HEARTBEAT_SQL), {**_fence(lease), "lease_seconds": lease_seconds}
        )
        return _rowcount(result)

    def lock_fenced_job(self, lease: JobLease) -> RowMapping | None:
        """Lock the job row (first in the lock order) if the fence still matches."""
        result = self._session.execute(text(_LOCK_FENCED_JOB_SQL), _fence(lease))
        return result.mappings().first()

    def lock_version_has_active(self, *, tenant_id: str, version_id: uuid.UUID) -> bool:
        """Lock the version row (second in the lock order); True when a generation is active."""
        has_active: bool = self._session.execute(
            text(_LOCK_VERSION_SQL), {"tenant_id": tenant_id, "version_id": version_id}
        ).scalar_one()
        return has_active

    def is_succeeded(self, lease: JobLease) -> bool:
        """Unlocked read: the job is SUCCEEDED for this exact claim (MVP-022 publication)."""
        row = self._session.execute(
            text(_IS_SUCCEEDED_SQL),
            {
                "job_id": lease.job_id,
                "tenant_id": lease.tenant_id,
                "claim_generation": lease.claim_generation,
            },
        ).first()
        return row is not None

    def succeed_fenced(self, lease: JobLease) -> int:
        """Fenced LEASED -> SUCCEEDED with no publication (S11-014e3). Returns rows changed."""
        result = self._session.execute(text(_SUCCEED_FENCED_SQL), _fence(lease))
        return _rowcount(result)

    def set_step(self, lease: JobLease, *, step: str) -> int:
        """Fenced update of the pipeline step label. Returns rows changed (0 means lease lost)."""
        result = self._session.execute(text(_SET_STEP_SQL), {**_fence(lease), "step": step})
        return _rowcount(result)

    def schedule_retry(self, lease: JobLease, *, code: str, delay_seconds: float) -> int:
        """Fenced RETRY_WAIT; ``next_attempt_at`` is the DB clock plus the delay."""
        result = self._session.execute(
            text(_SCHEDULE_RETRY_SQL),
            {**_fence(lease), "code": code, "delay_seconds": delay_seconds},
        )
        return _rowcount(result)

    def release(self, lease: JobLease, *, code: str) -> int:
        """Fenced RETRY_WAIT, due now, without counting this claim. Returns rows changed."""
        result = self._session.execute(text(_RELEASE_SQL), {**_fence(lease), "code": code})
        return _rowcount(result)

    def mark_dead(self, lease: JobLease, *, code: str) -> int:
        """Fenced terminal DEAD state."""
        result = self._session.execute(text(_MARK_DEAD_SQL), {**_fence(lease), "code": code})
        return _rowcount(result)

    def set_version_failure(
        self, *, tenant_id: str, version_id: uuid.UUID, index_status: str, code: str
    ) -> None:
        self._session.execute(
            text(_VERSION_FAILURE_SQL),
            {
                "tenant_id": tenant_id,
                "version_id": version_id,
                "index_status": index_status,
                "code": code,
            },
        )

    def count_by_state(self) -> dict[str, int]:
        """Job counts for the queued (PENDING, RETRY_WAIT) and dead (DEAD) states (MVP-028b2).

        Aggregate only: no tenant, document or job identifiers are returned.
        """
        rows = self._session.execute(text(_COUNT_JOBS_BY_STATE_SQL)).all()
        return {str(state): int(count) for state, count in rows}

    # -- reaper (MVP-016b) -------------------------------------------------------

    def lock_reapable_job(self) -> RowMapping | None:
        """Lock one expired LEASED job at its attempt cap (first lock); skips locked rows."""
        result = self._session.execute(text(_LOCK_REAPABLE_JOB_SQL))
        return result.mappings().first()

    def reap_job(self, *, job_id: uuid.UUID, tenant_id: str, code: str) -> int:
        """Terminal DEAD for a locked, still-expired job at its cap. Returns rows changed."""
        result = self._session.execute(
            text(_REAP_JOB_SQL), {"job_id": job_id, "tenant_id": tenant_id, "code": code}
        )
        return _rowcount(result)

    def fail_building_generations(self, *, tenant_id: str, job_id: uuid.UUID) -> None:
        """Mark the job's BUILDING generations FAILED; READY/FAILED rows are never touched."""
        self._session.execute(
            text(_FAIL_BUILDING_GENERATIONS_SQL), {"tenant_id": tenant_id, "job_id": job_id}
        )

    def fail_building_extractions(self, *, tenant_id: str, job_id: uuid.UUID) -> None:
        """Mark BUILDING extractions of the job's now-FAILED generations FAILED (plan 5.1)."""
        self._session.execute(
            text(_FAIL_BUILDING_EXTRACTIONS_SQL), {"tenant_id": tenant_id, "job_id": job_id}
        )

    # -- upload path ------------------------------------------------------------

    def insert_pending_index_job(
        self,
        *,
        job_id: uuid.UUID,
        tenant_id: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        pipeline_fingerprint: str,
        run_key: uuid.UUID,
        max_attempts: int,
    ) -> None:
        """Insert the initial PENDING job. ``run_key`` is the upload operation ID (plan 6)."""
        self._insert_pending(
            kind=JobKind.INDEX_VERSION,
            job_id=job_id,
            tenant_id=tenant_id,
            document_id=document_id,
            version_id=version_id,
            pipeline_fingerprint=pipeline_fingerprint,
            run_key=run_key,
            max_attempts=max_attempts,
        )

    def insert_pending_reindex_job(
        self,
        *,
        job_id: uuid.UUID,
        tenant_id: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        pipeline_fingerprint: str,
        run_key: uuid.UUID,
        max_attempts: int,
    ) -> None:
        """Insert a PENDING REINDEX_VERSION job (MVP-023b).

        The caller holds the document row lock. A second active job for the same version violates
        ``ACTIVE_JOB_CONSTRAINT`` at flush; the caller maps that to a 409 (see
        :func:`is_active_job_conflict`). No existing job row is locked here.
        """
        self._insert_pending(
            kind=JobKind.REINDEX_VERSION,
            job_id=job_id,
            tenant_id=tenant_id,
            document_id=document_id,
            version_id=version_id,
            pipeline_fingerprint=pipeline_fingerprint,
            run_key=run_key,
            max_attempts=max_attempts,
        )

    def _insert_pending(
        self,
        *,
        kind: JobKind,
        job_id: uuid.UUID,
        tenant_id: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        pipeline_fingerprint: str,
        run_key: uuid.UUID,
        max_attempts: int,
    ) -> None:
        self._session.add(
            ProcessingJobRow(
                id=job_id,
                tenant_id=tenant_id,
                document_id=document_id,
                document_version_id=version_id,
                kind=kind.value,
                pipeline_fingerprint=pipeline_fingerprint,
                run_key=run_key,
                status=JobStatus.PENDING.value,
                step=None,
                attempts=0,
                max_attempts=max_attempts,
                next_attempt_at=func.clock_timestamp(),
                lease_owner=None,
                lease_until=None,
                claim_generation=0,
                last_error_code=None,
                last_error_detail=None,
            )
        )
        self._session.flush()
