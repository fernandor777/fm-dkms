"""Leased job queue use cases: claim, heartbeat and fail (plan 5.3, 8.2; MVP-016a).

Transaction ownership (plan 6 exception): each public method owns exactly one short transaction
through ``UnitOfWork``. The repositories still never commit. No object IO, parsing or model call
happens inside a transaction. Lock order is job row first, then the version row; the document row
is never locked here.

Clock: every lease decision uses the PostgreSQL clock (``clock_timestamp()``), so tests move
database time explicitly. Only the jitter source is injected (``uniform``).

Index-state rule (plan 5.3): the version's ``index_status`` follows the job only while the version
has no active READY generation. A failed reindex never changes a version that already serves a
READY generation, and an active generation is never invalidated by a job failure.
"""

from __future__ import annotations

import random
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from sqlalchemy.orm import Session

from dkms.adapters.db.repositories import AuditRepository, JobRepository
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain import ValidationError, audit, validate_opaque_id
from dkms.domain.identity import SYSTEM_WORKER_USER_ID
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobKind, JobLease, JobStatus, JobStep
from dkms.telemetry.metrics import count_dead_job

__all__ = [
    "LEASE_EXPIRED_CODE",
    "RETRY_DELAY_BASE_SECONDS",
    "WORKER_CRASH_LOOP_CODE",
    "RETRY_DELAY_CAP_SECONDS",
    "FailureDecision",
    "JobQueue",
    "LeaseLost",
    "decide_failure",
    "retry_delay_seconds",
    "retry_delay_upper_bound",
]

# Retry backoff (ADR-016): the upper bound is 30 s, 2 min, 8 min, then capped at 15 min.
RETRY_DELAY_BASE_SECONDS: Final = 30
RETRY_DELAY_FACTOR: Final = 4
RETRY_DELAY_CAP_SECONDS: Final = 900
# Typed code the reaper records for an expired lease at the attempt cap (Stage 1.1, ADR-014
# decision 4): job last_error_code, the JOB_DEAD audit metadata and the version error_code.
WORKER_CRASH_LOOP_CODE: Final = "WORKER_CRASH_LOOP"
# Legacy code the Stage 1 reaper wrote for the same event (MVP-016b). Still a recognised value on
# read; historical rows are never rewritten.
LEASE_EXPIRED_CODE: Final = "LEASE_EXPIRED"
_MAX_EXPONENT: Final = 16
_ERROR_CODE: Final = re.compile(r"[A-Z][A-Z0-9_]{0,127}")

UniformFn = Callable[[float, float], float]


class LeaseLost(Exception):
    """The fence no longer matches: the lease expired, was reclaimed, or the job is terminal."""

    def __init__(self, job_id: UUID) -> None:
        super().__init__(f"lease lost for job {job_id}")
        self.job_id = job_id


def retry_delay_upper_bound(attempts: int) -> int:
    """``min(900, 30 * 4**(attempts-1))`` seconds (ADR-016); ``attempts`` counts this claim."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1 for a claimed job")
    exponent = min(attempts, _MAX_EXPONENT) - 1
    upper = RETRY_DELAY_BASE_SECONDS * int(RETRY_DELAY_FACTOR**exponent)
    return min(RETRY_DELAY_CAP_SECONDS, upper)


def retry_delay_seconds(attempts: int, *, uniform: UniformFn) -> float:
    """``uniform(upper/2, upper)`` with the injected random source, clamped to that range."""
    upper = float(retry_delay_upper_bound(attempts))
    lower = upper / 2
    value = uniform(lower, upper)
    return min(max(value, lower), upper)


@dataclass(frozen=True)
class FailureDecision:
    job_status: JobStatus
    delay_seconds: float | None
    # None: the version row is left untouched (it already serves a READY generation).
    version_status: VersionIndexStatus | None


def decide_failure(
    *,
    attempts: int,
    max_attempts: int,
    retryable: bool,
    has_active_generation: bool,
    uniform: UniformFn,
) -> FailureDecision:
    """Pure fence-free decision: retry only when retryable and attempts remain."""
    if retryable and attempts < max_attempts:
        delay = retry_delay_seconds(attempts, uniform=uniform)
        version = None if has_active_generation else VersionIndexStatus.RETRY_WAIT
        return FailureDecision(JobStatus.RETRY_WAIT, delay, version)
    version = None if has_active_generation else VersionIndexStatus.FAILED
    return FailureDecision(JobStatus.DEAD, None, version)


def record_job_dead(
    session: Session,
    *,
    job_id: UUID,
    tenant_id: str,
    document_id: UUID,
    version_id: UUID,
    code: str,
    attempts: int,
) -> None:
    """JOB_DEAD audit, written in the caller's transaction (MVP-028b2).

    The actor is the reserved ``system:worker`` identity and the request ID names the job. The row
    commits or rolls back together with the DEAD transition. Metadata is the public code and the
    attempt count only.
    """
    AuditRepository(session).insert(
        event_id=uuid.uuid4(),
        tenant_id=tenant_id,
        actor_user_id=SYSTEM_WORKER_USER_ID,
        request_id=f"job-{job_id}",
        action=audit.JOB_DEAD,
        outcome=audit.FAILURE,
        document_id=document_id,
        document_version_id=version_id,
        collection_id=None,
        metadata={"code": code, "attempts": int(attempts)},
    )


def _validate_code(code: str) -> str:
    if _ERROR_CODE.fullmatch(code) is None:
        raise ValidationError("error code must be an upper-case typed identifier", field="code")
    return code


def _validate_lease_seconds(lease_seconds: int) -> None:
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")


def _validate_reap_limit(limit: int) -> None:
    if limit < 1:
        raise ValueError("limit must be positive")


class JobQueue:
    """Claim, heartbeat and fail for ``processing_jobs``. Each method is one short transaction.

    ``refresh_lexical_max_leased`` (``DKMS_REFRESH_LEXICAL_MAX_LEASED``, S11-014e2) caps the live
    REFRESH_LEXICAL leases of the whole database. 0 disables REFRESH_LEXICAL claims.
    """

    def __init__(
        self,
        unit_of_work: UnitOfWork,
        *,
        uniform: UniformFn = random.uniform,
        refresh_lexical_max_leased: int = 1,
    ) -> None:
        if refresh_lexical_max_leased < 0:
            raise ValueError("refresh_lexical_max_leased must be >= 0")
        self._uow = unit_of_work
        self._uniform = uniform
        self._refresh_max_leased = refresh_lexical_max_leased

    def claim(self, worker_id: str, *, lease_seconds: int) -> JobLease | None:
        """Claim one due job: index jobs first (unchanged), then REFRESH_LEXICAL under the cap.

        Both phases run in the same transaction. The refresh phase takes the advisory lock and
        respects the cap; see ``JobRepository.claim_next_refresh``.
        """
        validate_opaque_id(worker_id, field="worker_id", max_chars=128)
        _validate_lease_seconds(lease_seconds)
        with self._uow.transaction() as session:
            repo = JobRepository(session)
            row = repo.claim_next(worker_id=worker_id, lease_seconds=lease_seconds)
            if row is None and self._refresh_max_leased > 0:
                row = repo.claim_next_refresh(
                    worker_id=worker_id,
                    lease_seconds=lease_seconds,
                    max_leased=self._refresh_max_leased,
                )
            if row is None:
                return None
            repo.mark_version_processing(
                tenant_id=row["tenant_id"], version_id=row["document_version_id"]
            )
            return JobLease(
                job_id=row["id"],
                kind=JobKind(row["kind"]),
                tenant_id=row["tenant_id"],
                document_id=row["document_id"],
                version_id=row["document_version_id"],
                worker_id=row["lease_owner"],
                claim_generation=row["claim_generation"],
                lease_until=row["lease_until"],
                pipeline_fingerprint=row["pipeline_fingerprint"],
                attempt=row["attempts"],
            )

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool:
        """Extend the lease from the DB clock. False when the fence no longer matches."""
        _validate_lease_seconds(lease_seconds)
        with self._uow.transaction() as session:
            changed = JobRepository(session).extend_lease(lease, lease_seconds=lease_seconds)
            return changed == 1

    def is_succeeded(self, lease: JobLease) -> bool:
        """True when the job is SUCCEEDED for this claim (published by MVP-022). Read-only."""
        with self._uow.transaction() as session:
            return JobRepository(session).is_succeeded(lease)

    def set_step(self, lease: JobLease, step: JobStep) -> None:
        """Record the current pipeline step under the fence (MVP-021a).

        Raises ``LeaseLost`` and changes nothing when the fence no longer matches.
        """
        label = JobStep(step).value
        with self._uow.transaction() as session:
            changed = JobRepository(session).set_step(lease, step=label)
            if changed != 1:
                raise LeaseLost(lease.job_id)

    def fail(self, lease: JobLease, *, code: str, retryable: bool) -> None:
        """Record a typed failure. Raises ``LeaseLost`` and changes nothing for a stale worker."""
        _validate_code(code)
        dead = False
        with self._uow.transaction() as session:
            repo = JobRepository(session)
            job = repo.lock_fenced_job(lease)
            if job is None:
                raise LeaseLost(lease.job_id)
            has_active = repo.lock_version_has_active(
                tenant_id=lease.tenant_id, version_id=job["document_version_id"]
            )
            decision = decide_failure(
                attempts=job["attempts"],
                max_attempts=job["max_attempts"],
                retryable=retryable,
                has_active_generation=has_active,
                uniform=self._uniform,
            )
            if decision.job_status is JobStatus.RETRY_WAIT:
                assert decision.delay_seconds is not None
                changed = repo.schedule_retry(
                    lease, code=code, delay_seconds=decision.delay_seconds
                )
            else:
                changed = repo.mark_dead(lease, code=code)
            if changed != 1:
                raise LeaseLost(lease.job_id)
            if decision.job_status is JobStatus.DEAD:
                record_job_dead(
                    session,
                    job_id=lease.job_id,
                    tenant_id=lease.tenant_id,
                    document_id=job["document_id"],
                    version_id=job["document_version_id"],
                    code=code,
                    attempts=job["attempts"],
                )
                dead = True
            if decision.version_status is not None:
                repo.set_version_failure(
                    tenant_id=lease.tenant_id,
                    version_id=job["document_version_id"],
                    index_status=decision.version_status.value,
                    code=code,
                )
        if dead:
            # Counted after the DEAD transition committed (S11-013e).
            count_dead_job(code)

    def release(self, lease: JobLease, *, code: str) -> None:
        """Hand back a job that a clean shutdown interrupted: the claim does not count (ADR-017).

        The job is due at once. Raises ``LeaseLost`` and changes nothing for a stale worker.
        """
        _validate_code(code)
        with self._uow.transaction() as session:
            repo = JobRepository(session)
            job = repo.lock_fenced_job(lease)
            if job is None:
                raise LeaseLost(lease.job_id)
            has_active = repo.lock_version_has_active(
                tenant_id=lease.tenant_id, version_id=job["document_version_id"]
            )
            if repo.release(lease, code=code) != 1:
                raise LeaseLost(lease.job_id)
            if not has_active:
                repo.set_version_failure(
                    tenant_id=lease.tenant_id,
                    version_id=job["document_version_id"],
                    index_status=VersionIndexStatus.RETRY_WAIT.value,
                    code=code,
                )

    def reap(self, *, limit: int = 10) -> int:
        """Terminalize up to ``limit`` expired LEASED jobs at their attempt cap (plan 8.2).

        One short transaction per job. Each one locks the job row (SKIP LOCKED), then the version
        row, re-checks status, lease expiry and the attempt cap under that lock, and marks the job
        DEAD. The version becomes FAILED/WORKER_CRASH_LOOP only while no READY generation is active,
        and the job's BUILDING generations (and their BUILDING extractions) become FAILED. Jobs
        below the cap are left to claim. Returns the number of jobs terminalized.
        """
        _validate_reap_limit(limit)
        reaped = 0
        for _ in range(limit):
            if not self._reap_one():
                break
            reaped += 1
        return reaped

    def _reap_one(self) -> bool:
        with self._uow.transaction() as session:
            repo = JobRepository(session)
            job = repo.lock_reapable_job()
            if job is None:
                return False
            job_id: UUID = job["id"]
            tenant_id: str = job["tenant_id"]
            version_id: UUID = job["document_version_id"]
            has_active = repo.lock_version_has_active(tenant_id=tenant_id, version_id=version_id)
            changed = repo.reap_job(job_id=job_id, tenant_id=tenant_id, code=WORKER_CRASH_LOOP_CODE)
            if changed != 1:
                raise LeaseLost(job_id)
            record_job_dead(
                session,
                job_id=job_id,
                tenant_id=tenant_id,
                document_id=job["document_id"],
                version_id=version_id,
                code=WORKER_CRASH_LOOP_CODE,
                attempts=job["attempts"],
            )
            repo.fail_building_generations(tenant_id=tenant_id, job_id=job_id)
            repo.fail_building_extractions(tenant_id=tenant_id, job_id=job_id)
            if not has_active:
                repo.set_version_failure(
                    tenant_id=tenant_id,
                    version_id=version_id,
                    index_status=VersionIndexStatus.FAILED.value,
                    code=WORKER_CRASH_LOOP_CODE,
                )
        # Reached only after the reaper transaction committed: a rolled-back pass never counts
        # (S11-013e).
        count_dead_job(WORKER_CRASH_LOOP_CODE)
        return True
