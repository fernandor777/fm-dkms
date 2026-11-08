"""Upload reconciliation sweep (MVP-029b, plan 8.1 step 2, MVP-029 acceptance).

``UploadReconciler.sweep_uploads(apply)`` recovers orphaned upload reservations. It is a trusted
internal capability, like the worker: it is cross-tenant and never impersonates a user. The
actor recorded in the audit trail is ``system:reconcile``.

An operation is a candidate when it is ``IN_PROGRESS`` with a lease that expired beyond the grace
period. The DB clock decides every time question.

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
from the database are touched. Committed operation rows are retained.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import (
    AuditRepository,
    UploadOperationRepository,
    database_now,
)
from dkms.adapters.db.repositories.reconcile import ReconcileRepository, UploadCandidate
from dkms.adapters.storage.errors import StorageObjectError
from dkms.adapters.storage.keys import original_key_matches, parse_original_key
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain import audit
from dkms.domain.documents import UploadOperationStatus
from dkms.domain.identity import SYSTEM_RECONCILE_USER_ID
from dkms.ports.object_store import ObjectStore, StorageNotFound

__all__ = [
    "SCHEMA_VERSION",
    "MODE_APPLY",
    "MODE_DRY_RUN",
    "ReconcileHooks",
    "SweepAction",
    "SweepCounts",
    "UploadReconciler",
    "UploadSweepReport",
]

logger = logging.getLogger(__name__)

SCHEMA_VERSION: Final = 1
MODE_DRY_RUN: Final = "dry-run"
MODE_APPLY: Final = "apply"

# skipped_by_reason vocabulary (closed set)
REASON_RENEWED_OR_CHANGED: Final = "renewed_or_changed"
REASON_KEY_REFERENCED: Final = "key_referenced"
REASON_MALFORMED_KEY: Final = "malformed_key"
REASON_NO_OBJECT: Final = "no_object"

# action kinds and results (closed sets)
KIND_ABANDON_UPLOAD: Final = "abandon_upload"
KIND_DELETE_ORIGINAL: Final = "delete_original"
RESULT_PLANNED: Final = "planned"
RESULT_ABANDONED: Final = "abandoned"
RESULT_ABANDONED_NO_OBJECT: Final = "abandoned_no_object"
RESULT_ORIGINAL_DELETED: Final = "original_deleted"
RESULT_AUDIT_FAILED: Final = "audit_failed"
RESULT_ERROR: Final = "error"

_IN_PROGRESS: Final = UploadOperationStatus.IN_PROGRESS.value
_ABANDONED: Final = UploadOperationStatus.ABANDONED.value


@dataclass(frozen=True)
class ReconcileHooks:
    """Optional synchronization point for race tests. Production leaves it None.

    ``before_lock`` runs with no transaction open, after a candidate was scanned and before its
    row lock is taken. It receives the operation ID.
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
    mode: str
    grace_seconds: int
    counts: SweepCounts
    actions: list[SweepAction]
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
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
                    "operation_id": action.operation_id,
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
        budget = _Budget(self._limit)
        # Leftovers from an earlier crash first: their keys are settled before new abandons.
        for candidate in self._candidates(_ABANDONED, budget):
            tally.scanned += 1
            self._process_abandoned(candidate, apply, tally)
        for candidate in self._candidates(_IN_PROGRESS, budget):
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
