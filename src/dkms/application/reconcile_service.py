"""Upload reconciliation sweep (MVP-029b, plan 8.1 step 2, MVP-029 acceptance).

``UploadReconciler.sweep_uploads(apply)`` recovers orphaned upload reservations. It is a trusted
internal capability, like the worker: it is cross-tenant and never impersonates a user. The
actor recorded in the audit trail is ``system:reconcile``.

An operation is a candidate when it is ``IN_PROGRESS`` with a lease that expired beyond the grace
period. The DB clock decides every time question. Each sweep has one phase per state, scanned in
order, and each phase has its own ``limit`` budget (see the end of this docstring).

Per candidate, in order:

1. One short transaction. Lock the operation row ``FOR UPDATE`` (the lock ``fence()`` takes),
   recheck ``IN_PROGRESS`` and the expired lease, and check that no committed version or extraction
   stores the key. In apply mode, set ``ABANDONED`` and write ``UPLOAD_ABANDONED`` in the same
   transaction. Commit. A final upload commit that waits on the same row lock is fenced and cannot
   publish a version for the key. Dry-run performs the same reads and writes nothing.
2. Apply mode only, with no transaction open. Delete the original only when its key is the exact
   builder output for the row's tenant, document and version, and a fresh read still shows no
   committed reference. A missing object is ``abandoned_no_object``. Then write
   ``ORIGINAL_ORPHAN_DELETED`` in its own transaction. An audit failure is counted as an error and
   nothing is undone.

Abandoned rows left behind by an earlier crash between steps 1 and 2 are swept first. They are
processed with the same reference and key checks. The object listing is never used: only keys
from the database are touched. Committed operation rows are retained. ``limit`` applies per phase:
each phase (ABANDONED, then IN_PROGRESS) scans at most ``limit`` rows, so one run scans at most
``2 * limit``. Settled ABANDONED rows still cost one object check per run until a retirement
marker exists (not implemented).

Generation sweep (MVP-029c): ``GenerationReconciler.sweep_generations(apply)`` uses the same
report model and the same actor. Candidates are ``FAILED`` and ``BUILDING`` generations created
before the grace cutoff (``index_generations`` has no update timestamp, so ``created_at`` is the
age). A just-failed generation waits out grace too, in case its worker is still writing
output. Per ``BUILDING`` candidate, one short transaction locks
job, version and generation in that order (the order used by the job reaper and publication),
rechecks the generation, skips a job whose lease is live (``live_job``) or a version whose active
pointer names the generation (``active_pointer``), and in apply mode sets ``FAILED`` (with the
extraction) and writes ``GENERATION_ABANDONED``. Apply mode then deletes the derived objects of
any ``FAILED`` generation that is not active, with no transaction open. Only objects listed under
the ``derived_generation_prefix`` of that generation's own row are deleted.
``GENERATION_OUTPUT_DELETED`` is written in its own transaction. No database row is ever deleted.
READY and historical data are never candidates.

``limit`` applies per phase here too: FAILED and BUILDING each scan at most ``limit`` rows, so one
run scans at most ``2 * limit``. Settled FAILED rows still cost one listing per run until a
retirement marker exists (not implemented).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import (
    AuditRepository,
    UploadOperationRepository,
    database_now,
)
from dkms.adapters.db.repositories.reconcile import (
    GenerationCandidate,
    GenerationScope,
    ReconcileRepository,
    UploadCandidate,
)
from dkms.adapters.storage.errors import StorageObjectError
from dkms.adapters.storage.keys import (
    derived_generation_prefix,
    original_key_matches,
    parse_original_key,
)
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain import audit
from dkms.domain.documents import UploadOperationStatus
from dkms.domain.identity import SYSTEM_RECONCILE_USER_ID
from dkms.ports.object_store import ObjectStore, StorageNotFound

__all__ = [
    "SCHEMA_VERSION",
    "SUBJECT_GENERATION",
    "SUBJECT_UPLOAD",
    "CODE_GENERATION_ABANDONED",
    "MODE_APPLY",
    "MODE_DRY_RUN",
    "GenerationReconciler",
    "ReconcileHooks",
    "SweepAction",
    "SweepCounts",
    "SweepReport",
    "UploadReconciler",
    "UploadSweepReport",
]

logger = logging.getLogger(__name__)

SCHEMA_VERSION: Final = 1
MODE_DRY_RUN: Final = "dry-run"
MODE_APPLY: Final = "apply"
SUBJECT_UPLOAD: Final = "upload"
SUBJECT_GENERATION: Final = "generation"

# skipped_by_reason vocabulary (closed set)
REASON_RENEWED_OR_CHANGED: Final = "renewed_or_changed"
REASON_KEY_REFERENCED: Final = "key_referenced"
REASON_MALFORMED_KEY: Final = "malformed_key"
REASON_NO_OBJECT: Final = "no_object"
REASON_LIVE_JOB: Final = "live_job"
REASON_ACTIVE_POINTER: Final = "active_pointer"
REASON_KEY_OUTSIDE_PREFIX: Final = "key_outside_prefix"

# action kinds and results (closed sets)
KIND_ABANDON_UPLOAD: Final = "abandon_upload"
KIND_DELETE_ORIGINAL: Final = "delete_original"
KIND_FAIL_GENERATION: Final = "fail_generation"
KIND_DELETE_GENERATION_OUTPUT: Final = "delete_generation_output"
RESULT_PLANNED: Final = "planned"
RESULT_ABANDONED: Final = "abandoned"
RESULT_ABANDONED_NO_OBJECT: Final = "abandoned_no_object"
RESULT_ORIGINAL_DELETED: Final = "original_deleted"
RESULT_FAILED: Final = "failed"
RESULT_OUTPUT_DELETED: Final = "output_deleted"
RESULT_AUDIT_FAILED: Final = "audit_failed"
RESULT_ERROR: Final = "error"

# Error code stored in the GENERATION_ABANDONED audit metadata (index_generations has no error
# column). Same shape as the job error codes: uppercase letters, digits and underscores.
CODE_GENERATION_ABANDONED: Final = "GENERATION_ABANDONED"

_IN_PROGRESS: Final = UploadOperationStatus.IN_PROGRESS.value
_ABANDONED: Final = UploadOperationStatus.ABANDONED.value
_BUILDING: Final = "BUILDING"
_FAILED: Final = "FAILED"

# Listing bound for generation output. The S3 adapter skips objects modified at or after this
# instant, so every object under the prefix is listed. It is a listing filter, not a time decision.
_LIST_ALL_BEFORE: Final = datetime(9999, 12, 31, tzinfo=UTC)


@dataclass(frozen=True)
class ReconcileHooks:
    """Optional synchronization point for race tests. Production leaves it None.

    ``before_lock`` runs with no transaction open, after a candidate was scanned and before its
    row lock is taken. It receives the operation ID (upload sweep) or the generation ID
    (generation sweep).
    """

    before_lock: Callable[[UUID], None] | None = None


@dataclass(frozen=True)
class SweepAction:
    """One applied or planned action. No content, no raw filenames, no object keys."""

    kind: str
    operation_id: str
    tenant_id: str
    result: str
    reason: str | None


@dataclass(frozen=True)
class SweepCounts:
    """``scanned``: candidates read by the scans. ``eligible``: rows with an action that passed
    every recheck (planned or applied). ``applied``: actions performed in apply mode. ``errors``:
    per-row failures (reason class only in the action list)."""

    scanned: int
    eligible: int
    applied: int
    errors: int
    skipped_by_reason: dict[str, int]


@dataclass(frozen=True)
class UploadSweepReport:
    """Sweep report, ``schema_version`` 1. ``subject`` names what each action's ID refers to.

    ``upload``: ``operation_id`` is ``upload_operations.id``. ``generation``: the same action field
    holds ``index_generations.id`` and is serialised under the key ``generation_id``. The
    dataclass field stays ``operation_id``; only the JSON key changes, so the schema version does
    not.
    """

    mode: str
    grace_seconds: int
    counts: SweepCounts
    actions: list[SweepAction]
    subject: str = SUBJECT_UPLOAD
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.subject not in (SUBJECT_UPLOAD, SUBJECT_GENERATION):
            raise ValueError("unknown report subject")

    def to_dict(self) -> dict[str, Any]:
        id_key = "generation_id" if self.subject == SUBJECT_GENERATION else "operation_id"
        return {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "grace_seconds": self.grace_seconds,
            "counts": {
                "scanned": self.counts.scanned,
                "eligible": self.counts.eligible,
                "applied": self.counts.applied,
                "errors": self.counts.errors,
                "skipped_by_reason": dict(self.counts.skipped_by_reason),
            },
            "actions": [
                {
                    "kind": action.kind,
                    id_key: action.operation_id,
                    "tenant_id": action.tenant_id,
                    "result": action.result,
                    "reason": action.reason,
                }
                for action in self.actions
            ],
        }

    def to_json(self) -> str:
        """Stable serialisation: sorted keys, so the same report always yields the same text."""
        return json.dumps(self.to_dict(), sort_keys=True, indent=2)


# One report model for every sweep (schema_version 1). For generation actions the
# ``operation_id`` field carries the generation ID; ``subject`` selects the JSON key.
SweepReport = UploadSweepReport


@dataclass(frozen=True)
class _Snapshot:
    operation_id: UUID
    tenant_id: str
    document_id: UUID
    version_id: UUID
    object_key: str
    lease_until: datetime


@dataclass(frozen=True)
class _Settlement:
    kind: str  # skipped | no_object | planned | deleted | audit_failed
    result: str | None = None
    reason: str | None = None


_SKIPPED: Final = "skipped"
_NO_OBJECT: Final = "no_object"
_PLANNED: Final = "planned"
_DELETED: Final = "deleted"
_AUDIT_FAILED: Final = "audit_failed"


@dataclass
class _Tally:
    scanned: int = 0
    eligible: int = 0
    applied: int = 0
    errors: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    actions: list[SweepAction] = field(default_factory=list)

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def act(
        self, kind: str, operation_id: UUID, tenant_id: str, result: str, reason: str | None = None
    ) -> None:
        self.actions.append(
            SweepAction(
                kind=kind,
                operation_id=str(operation_id),
                tenant_id=tenant_id,
                result=result,
                reason=reason,
            )
        )


@dataclass
class _Budget:
    remaining: int | None  # None: unlimited

    def allowance(self, page_size: int) -> int:
        return page_size if self.remaining is None else min(page_size, self.remaining)

    def charge(self, count: int) -> None:
        if self.remaining is not None:
            self.remaining -= count


def _request_id(operation_id: UUID) -> str:
    return f"reconcile-{operation_id}"


def _age_seconds(now: datetime, lease_until: datetime) -> int:
    return max(0, int((now - lease_until).total_seconds()))


class UploadReconciler:
    """Sweeps expired upload reservations. One instance per process; holds no transaction."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore,
        *,
        grace: timedelta = timedelta(hours=24),
        page_size: int = 100,
        limit: int | None = None,
        hooks: ReconcileHooks | None = None,
    ) -> None:
        if grace <= timedelta(0):
            raise ValueError("grace must be positive")
        if page_size < 1:
            raise ValueError("page_size must be positive")
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive when given")
        self._uow = UnitOfWork(session_factory)
        self._store = object_store
        self._grace = grace
        self._page_size = page_size
        self._limit = limit
        self._hooks = hooks or ReconcileHooks()

    def sweep_uploads(self, apply: bool) -> UploadSweepReport:
        """Dry-run by default; ``apply=True`` performs the actions. Never raises for a row."""
        tally = _Tally()
        # Each phase has its own budget, so settled ABANDONED rows cannot starve IN_PROGRESS rows.
        # Leftovers from an earlier crash first: their keys are settled before new abandons.
        for candidate in self._candidates(_ABANDONED, _Budget(self._limit)):
            tally.scanned += 1
            self._process_abandoned(candidate, apply, tally)
        for candidate in self._candidates(_IN_PROGRESS, _Budget(self._limit)):
            tally.scanned += 1
            self._process_in_progress(candidate, apply, tally)
        return UploadSweepReport(
            mode=MODE_APPLY if apply else MODE_DRY_RUN,
            grace_seconds=int(self._grace.total_seconds()),
            counts=SweepCounts(
                scanned=tally.scanned,
                eligible=tally.eligible,
                applied=tally.applied,
                errors=tally.errors,
                skipped_by_reason=dict(sorted(tally.skipped.items())),
            ),
            actions=tally.actions,
        )

    # ------------------------------------------------------------------ scan

    def _candidates(self, status: str, budget: _Budget) -> Iterator[UploadCandidate]:
        """Keyset pages ``(lease_until, id)``. Each page is its own short read transaction."""
        after: tuple[datetime, UUID] | None = None
        while True:
            allowance = budget.allowance(self._page_size)
            if allowance <= 0:
                return
            with self._uow.transaction() as session:
                page = ReconcileRepository(session).scan_page(
                    status=status, grace=self._grace, after=after, page_size=allowance
                )
            budget.charge(len(page))
            yield from page
            if len(page) < allowance:
                return
            last = page[-1]
            after = (last.lease_until, last.operation_id)

    # ------------------------------------------------------------------ IN_PROGRESS

    def _process_in_progress(self, cand: UploadCandidate, apply: bool, tally: _Tally) -> None:
        try:
            snapshot, skip_reason = self._abandon_if_still_expired(cand, apply)
        except Exception as exc:
            self._row_error(tally, KIND_ABANDON_UPLOAD, cand, exc)
            return
        if snapshot is None:
            if skip_reason is not None:
                tally.skip(skip_reason)
            return
        tally.eligible += 1
        if not apply:
            tally.act(KIND_ABANDON_UPLOAD, cand.operation_id, cand.tenant_id, RESULT_PLANNED)
            return
        tally.applied += 1
        try:
            settled = self._settle_original(snapshot, apply=True, tally=tally)
        except Exception as exc:
            # The abandon is committed. The row stays ABANDONED and the next run retries the
            # object.
            tally.act(KIND_ABANDON_UPLOAD, cand.operation_id, cand.tenant_id, RESULT_ABANDONED)
            self._row_error(tally, KIND_DELETE_ORIGINAL, cand, exc)
            return
        abandon_result = (
            RESULT_ABANDONED_NO_OBJECT if settled.kind == _NO_OBJECT else RESULT_ABANDONED
        )
        tally.act(KIND_ABANDON_UPLOAD, cand.operation_id, cand.tenant_id, abandon_result)
        if settled.kind in (_DELETED, _AUDIT_FAILED):
            assert settled.result is not None
            tally.act(
                KIND_DELETE_ORIGINAL,
                cand.operation_id,
                cand.tenant_id,
                settled.result,
                settled.reason,
            )

    def _abandon_if_still_expired(
        self, cand: UploadCandidate, apply: bool
    ) -> tuple[_Snapshot | None, str | None]:
        """Step 1: one short transaction under the operation row lock."""
        if self._hooks.before_lock is not None:
            self._hooks.before_lock(cand.operation_id)
        with self._uow.transaction() as session:
            row = UploadOperationRepository(session).lock_by_id(
                tenant_id=cand.tenant_id, operation_id=cand.operation_id
            )
            now = database_now(session)
            if (
                row is None
                or row.status != _IN_PROGRESS
                or row.lease_until is None
                or row.lease_until >= now - self._grace
            ):
                return None, REASON_RENEWED_OR_CHANGED
            repo = ReconcileRepository(session)
            if repo.key_referenced(row.object_key):
                return None, REASON_KEY_REFERENCED
            snapshot = _Snapshot(
                operation_id=row.id,
                tenant_id=row.tenant_id,
                document_id=row.document_id,
                version_id=row.version_id,
                object_key=row.object_key,
                lease_until=row.lease_until,
            )
            if apply:
                repo.mark_abandoned(operation_id=row.id)
                AuditRepository(session).insert(
                    event_id=uuid4(),
                    tenant_id=row.tenant_id,
                    actor_user_id=SYSTEM_RECONCILE_USER_ID,
                    request_id=_request_id(row.id),
                    action=audit.UPLOAD_ABANDONED,
                    outcome=audit.SUCCESS,
                    document_id=row.document_id,
                    document_version_id=row.version_id,
                    collection_id=None,
                    metadata={"age_seconds": _age_seconds(now, row.lease_until)},
                )
        return snapshot, None

    # ------------------------------------------------------------------ ABANDONED leftovers

    def _process_abandoned(self, cand: UploadCandidate, apply: bool, tally: _Tally) -> None:
        snapshot = _Snapshot(
            operation_id=cand.operation_id,
            tenant_id=cand.tenant_id,
            document_id=cand.document_id,
            version_id=cand.version_id,
            object_key=cand.object_key,
            lease_until=cand.lease_until,
        )
        try:
            settled = self._settle_original(snapshot, apply=apply, tally=tally)
        except Exception as exc:
            self._row_error(tally, KIND_DELETE_ORIGINAL, cand, exc)
            return
        if settled.kind == _NO_OBJECT:
            tally.skip(REASON_NO_OBJECT)
            return
        if settled.kind == _SKIPPED:
            return
        assert settled.result is not None
        tally.eligible += 1
        tally.act(
            KIND_DELETE_ORIGINAL, cand.operation_id, cand.tenant_id, settled.result, settled.reason
        )

    # ------------------------------------------------------------------ original object

    def _settle_original(self, snap: _Snapshot, *, apply: bool, tally: _Tally) -> _Settlement:
        """Steps 2 (checks, read-only) and the delete plus its audit (apply only).

        Raises storage errors to the caller. An audit failure after a successful delete is counted
        here and reported as ``audit_failed``; the delete is never undone.
        """
        if parse_original_key(snap.object_key) is None or not original_key_matches(
            snap.object_key, snap.tenant_id, snap.document_id, snap.version_id
        ):
            tally.skip(REASON_MALFORMED_KEY)
            return _Settlement(_SKIPPED)
        if not self._object_exists(snap.object_key):
            return _Settlement(_NO_OBJECT)
        if self._referenced_now(snap.object_key):
            tally.skip(REASON_KEY_REFERENCED)
            return _Settlement(_SKIPPED)
        if not apply:
            return _Settlement(_PLANNED, RESULT_PLANNED)
        self._store.delete(snap.object_key)
        tally.applied += 1
        try:
            self._record_orphan_deleted(snap)
        except Exception as exc:
            tally.errors += 1
            logger.error(
                "orphan delete audit failed operation_id=%s error=%s",
                snap.operation_id,
                type(exc).__name__,
            )
            return _Settlement(_AUDIT_FAILED, RESULT_AUDIT_FAILED, type(exc).__name__)
        return _Settlement(_DELETED, RESULT_ORIGINAL_DELETED)

    def _object_exists(self, key: str) -> bool:
        try:
            self._store.stat(key)
        except StorageNotFound:
            return False
        except StorageObjectError:
            # Present but without valid DKMS checksum metadata: it still occupies the key.
            return True
        return True

    def _referenced_now(self, key: str) -> bool:
        """Fresh short read: is any committed version or extraction still using this key?"""
        with self._uow.transaction() as session:
            return ReconcileRepository(session).key_referenced(key)

    def _record_orphan_deleted(self, snap: _Snapshot) -> None:
        with self._uow.transaction() as session:
            now = database_now(session)
            AuditRepository(session).insert(
                event_id=uuid4(),
                tenant_id=snap.tenant_id,
                actor_user_id=SYSTEM_RECONCILE_USER_ID,
                request_id=_request_id(snap.operation_id),
                action=audit.ORIGINAL_ORPHAN_DELETED,
                outcome=audit.SUCCESS,
                document_id=snap.document_id,
                document_version_id=snap.version_id,
                collection_id=None,
                metadata={"age_seconds": _age_seconds(now, snap.lease_until)},
            )

    # ------------------------------------------------------------------ helpers

    def _row_error(
        self, tally: _Tally, kind: str, cand: UploadCandidate, exc: BaseException
    ) -> None:
        tally.errors += 1
        tally.act(kind, cand.operation_id, cand.tenant_id, RESULT_ERROR, type(exc).__name__)
        logger.warning(
            "upload reconcile row failed kind=%s operation_id=%s error=%s",
            kind,
            cand.operation_id,
            type(exc).__name__,
        )


# ---------------------------------------------------------------------- generations (MVP-029c)

_DECISION_SKIP: Final = "skip"
_DECISION_PLANNED: Final = "planned"
_DECISION_FAILED: Final = "failed"


@dataclass(frozen=True)
class _Decision:
    """Outcome of the locked transaction for one BUILDING candidate. Tallied after commit."""

    kind: str  # skip | planned | failed
    reason: str | None = None


class GenerationReconciler:
    """Sweeps FAILED and BUILDING index generations (MVP-029c). One instance per process.

    Holds no transaction. Trusted and cross-tenant, like ``UploadReconciler``. Only the derived
    prefix of each generation's own row is ever deleted; no database row is deleted.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        object_store: ObjectStore,
        *,
        grace: timedelta = timedelta(hours=24),
        page_size: int = 100,
        limit: int | None = None,
        hooks: ReconcileHooks | None = None,
    ) -> None:
        if grace <= timedelta(0):
            raise ValueError("grace must be positive")
        if page_size < 1:
            raise ValueError("page_size must be positive")
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive when given")
        self._uow = UnitOfWork(session_factory)
        self._store = object_store
        self._grace = grace
        self._page_size = page_size
        self._limit = limit
        self._hooks = hooks or ReconcileHooks()

    def sweep_generations(self, apply: bool) -> SweepReport:
        """Dry-run by default; ``apply=True`` performs the actions. Never raises for a row."""
        tally = _Tally()
        # Each phase has its own budget, so settled FAILED rows cannot starve BUILDING rows.
        # FAILED first: their output is cleaned before any BUILDING row is failed in this run.
        for candidate in self._candidates(_FAILED, _Budget(self._limit)):
            tally.scanned += 1
            self._process_failed(candidate, apply, tally)
        for candidate in self._candidates(_BUILDING, _Budget(self._limit)):
            tally.scanned += 1
            self._process_building(candidate, apply, tally)
        return SweepReport(
            mode=MODE_APPLY if apply else MODE_DRY_RUN,
            grace_seconds=int(self._grace.total_seconds()),
            counts=SweepCounts(
                scanned=tally.scanned,
                eligible=tally.eligible,
                applied=tally.applied,
                errors=tally.errors,
                skipped_by_reason=dict(sorted(tally.skipped.items())),
            ),
            actions=tally.actions,
            subject=SUBJECT_GENERATION,
        )

    # ------------------------------------------------------------------ scan

    def _candidates(self, status: str, budget: _Budget) -> Iterator[GenerationCandidate]:
        """Keyset pages ``(created_at, id)``. Each page is its own short read transaction."""
        after: tuple[datetime, UUID] | None = None
        while True:
            allowance = budget.allowance(self._page_size)
            if allowance <= 0:
                return
            with self._uow.transaction() as session:
                page = ReconcileRepository(session).scan_generation_page(
                    status=status, grace=self._grace, after=after, page_size=allowance
                )
            budget.charge(len(page))
            yield from page
            if len(page) < allowance:
                return
            last = page[-1]
            after = (last.created_at, last.generation_id)

    # ------------------------------------------------------------------ BUILDING

    def _process_building(self, cand: GenerationCandidate, apply: bool, tally: _Tally) -> None:
        try:
            decision = self._abandon_if_still_building(cand, apply)
        except Exception as exc:
            self._row_error(tally, KIND_FAIL_GENERATION, cand, exc)
            return
        if decision.kind == _DECISION_SKIP:
            assert decision.reason is not None
            tally.skip(decision.reason)
            return
        tally.eligible += 1
        if decision.kind == _DECISION_PLANNED:
            tally.act(KIND_FAIL_GENERATION, cand.generation_id, cand.tenant_id, RESULT_PLANNED)
            return
        # The FAILED transition is committed. Its output is settled next, with no transaction open.
        # The row was already counted as eligible above, so the output step does not count it again.
        tally.applied += 1
        tally.act(KIND_FAIL_GENERATION, cand.generation_id, cand.tenant_id, RESULT_FAILED)
        try:
            self._settle_output(cand, apply=True, tally=tally, count_eligible=False)
        except Exception as exc:
            self._row_error(tally, KIND_DELETE_GENERATION_OUTPUT, cand, exc)

    def _abandon_if_still_building(self, cand: GenerationCandidate, apply: bool) -> _Decision:
        """One short transaction: lock job, version, generation (in that order), then recheck."""
        if self._hooks.before_lock is not None:
            self._hooks.before_lock(cand.generation_id)
        with self._uow.transaction() as session:
            repo = ReconcileRepository(session)
            job = repo.lock_job(tenant_id=cand.tenant_id, job_id=cand.job_id)
            found, active_id = repo.lock_version_active(
                tenant_id=cand.tenant_id, document_id=cand.document_id, version_id=cand.version_id
            )
            gen = repo.lock_generation(
                tenant_id=cand.tenant_id, generation_id=cand.generation_id, grace=self._grace
            )
            if (
                gen is None
                or gen.status != _BUILDING
                or not gen.aged
                or gen.job_id != cand.job_id
                or gen.document_id != cand.document_id
                or gen.version_id != cand.version_id
            ):
                return _Decision(_DECISION_SKIP, REASON_RENEWED_OR_CHANGED)
            if job is None or not found:
                return _Decision(_DECISION_SKIP, REASON_RENEWED_OR_CHANGED)
            if job.lease_live:
                return _Decision(_DECISION_SKIP, REASON_LIVE_JOB)
            if active_id == cand.generation_id:
                return _Decision(_DECISION_SKIP, REASON_ACTIVE_POINTER)
            if not apply:
                return _Decision(_DECISION_PLANNED)
            if not repo.fail_generation(tenant_id=cand.tenant_id, generation_id=cand.generation_id):
                raise RuntimeError("generation changed under lock")
            repo.fail_generation_extractions(
                tenant_id=cand.tenant_id, generation_id=cand.generation_id
            )
            now = database_now(session)
            AuditRepository(session).insert(
                event_id=uuid4(),
                tenant_id=cand.tenant_id,
                actor_user_id=SYSTEM_RECONCILE_USER_ID,
                request_id=_request_id(cand.generation_id),
                action=audit.GENERATION_ABANDONED,
                outcome=audit.SUCCESS,
                document_id=cand.document_id,
                document_version_id=cand.version_id,
                collection_id=None,
                metadata={
                    "error_code": CODE_GENERATION_ABANDONED,
                    "age_seconds": _age_seconds(now, cand.created_at),
                },
            )
            return _Decision(_DECISION_FAILED)

    # ------------------------------------------------------------------ FAILED output

    def _process_failed(self, cand: GenerationCandidate, apply: bool, tally: _Tally) -> None:
        try:
            self._settle_output(cand, apply=apply, tally=tally, count_eligible=True)
        except Exception as exc:
            self._row_error(tally, KIND_DELETE_GENERATION_OUTPUT, cand, exc)

    def _settle_output(
        self,
        cand: GenerationCandidate,
        *,
        apply: bool,
        tally: _Tally,
        count_eligible: bool,
    ) -> None:
        """Delete the derived objects of a FAILED, non-active generation (apply only).

        The scope is read again here, so the decision never relies on the scan snapshot. Objects
        are listed under the prefix built from the generation's own row. Nothing is deleted when
        the listing is empty, which is what makes a second run a no-op.
        """
        scope = self._read_scope(cand)
        if (
            scope is None
            or scope.status != _FAILED
            or scope.document_id != cand.document_id
            or scope.version_id != cand.version_id
        ):
            tally.skip(REASON_RENEWED_OR_CHANGED)
            return
        if scope.is_active:
            tally.skip(REASON_ACTIVE_POINTER)
            return
        prefix = derived_generation_prefix(
            cand.tenant_id, scope.document_id, scope.version_id, cand.generation_id
        )
        for key in scope.extraction_keys:
            if not key.startswith(prefix):
                tally.skip(REASON_KEY_OUTSIDE_PREFIX)
        keys = self._list_output(prefix, tally)
        if not keys:
            return
        if count_eligible:
            tally.eligible += 1
        if not apply:
            tally.act(
                KIND_DELETE_GENERATION_OUTPUT, cand.generation_id, cand.tenant_id, RESULT_PLANNED
            )
            return
        self._delete_output(cand, keys, tally)

    def _list_output(self, prefix: str, tally: _Tally) -> list[str]:
        """Every object under the exact prefix. Keys outside it are skipped, never returned."""
        keys: list[str] = []
        for obj in self._store.iter_objects(prefix, older_than=_LIST_ALL_BEFORE):
            if not obj.key.startswith(prefix):
                tally.skip(REASON_KEY_OUTSIDE_PREFIX)
                continue
            keys.append(obj.key)
        return keys

    def _delete_output(self, cand: GenerationCandidate, keys: list[str], tally: _Tally) -> None:
        """Delete the listed keys, then write ``GENERATION_OUTPUT_DELETED`` in its own transaction.

        A failure part-way keeps the deletes already made: they are audited with their count and
        the row is counted as an error. The next run lists and deletes what is left.
        """
        deleted = 0
        try:
            for key in keys:
                self._store.delete(key)
                deleted += 1
        except Exception as exc:
            if deleted:
                tally.applied += 1
                self._audit_output_or_count(cand, deleted, tally)
            self._row_error(tally, KIND_DELETE_GENERATION_OUTPUT, cand, exc)
            return
        tally.applied += 1
        try:
            self._record_output_deleted(cand, deleted)
        except Exception as exc:
            tally.errors += 1
            logger.error(
                "generation output audit failed generation_id=%s error=%s",
                cand.generation_id,
                type(exc).__name__,
            )
            tally.act(
                KIND_DELETE_GENERATION_OUTPUT,
                cand.generation_id,
                cand.tenant_id,
                RESULT_AUDIT_FAILED,
                type(exc).__name__,
            )
            return
        tally.act(
            KIND_DELETE_GENERATION_OUTPUT, cand.generation_id, cand.tenant_id, RESULT_OUTPUT_DELETED
        )

    def _audit_output_or_count(
        self, cand: GenerationCandidate, deleted: int, tally: _Tally
    ) -> None:
        try:
            self._record_output_deleted(cand, deleted)
        except Exception as exc:
            tally.errors += 1
            logger.error(
                "generation output audit failed generation_id=%s error=%s",
                cand.generation_id,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------ helpers

    def _read_scope(self, cand: GenerationCandidate) -> GenerationScope | None:
        with self._uow.transaction() as session:
            return ReconcileRepository(session).read_generation_scope(
                tenant_id=cand.tenant_id, generation_id=cand.generation_id
            )

    def _record_output_deleted(self, cand: GenerationCandidate, objects: int) -> None:
        with self._uow.transaction() as session:
            AuditRepository(session).insert(
                event_id=uuid4(),
                tenant_id=cand.tenant_id,
                actor_user_id=SYSTEM_RECONCILE_USER_ID,
                request_id=_request_id(cand.generation_id),
                action=audit.GENERATION_OUTPUT_DELETED,
                outcome=audit.SUCCESS,
                document_id=cand.document_id,
                document_version_id=cand.version_id,
                collection_id=None,
                metadata={"objects": objects},
            )

    def _row_error(
        self, tally: _Tally, kind: str, cand: GenerationCandidate, exc: BaseException
    ) -> None:
        tally.errors += 1
        tally.act(kind, cand.generation_id, cand.tenant_id, RESULT_ERROR, type(exc).__name__)
        logger.warning(
            "generation reconcile row failed kind=%s generation_id=%s error=%s",
            kind,
            cand.generation_id,
            type(exc).__name__,
        )
