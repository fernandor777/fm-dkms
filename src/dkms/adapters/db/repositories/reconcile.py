"""Queries for the upload reconciliation sweep (MVP-029b).

The sweep is a trusted internal capability, so the candidate scan is cross-tenant and does not
lock. Every time decision uses the PostgreSQL clock (``clock_timestamp``). The row lock is taken
through ``UploadOperationRepository.lock_by_id``, the same lock ``fence()`` takes.

This repository never begins, commits or rolls back. The service owns the transaction boundary.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, literal, select, tuple_, update
from sqlalchemy.orm import Session

from dkms.adapters.db.models import DocumentVersionRow, ExtractionRow, UploadOperationRow

_IN_PROGRESS: Final = "IN_PROGRESS"
_ABANDONED: Final = "ABANDONED"


@dataclass(frozen=True)
class UploadCandidate:
    """An unlocked snapshot of an upload operation taken by the candidate scan."""

    operation_id: uuid.UUID
    tenant_id: str
    document_id: uuid.UUID
    version_id: uuid.UUID
    object_key: str
    status: str
    lease_until: datetime


class ReconcileRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def scan_page(
        self,
        *,
        status: str,
        grace: timedelta,
        after: tuple[datetime, uuid.UUID] | None,
        page_size: int,
    ) -> list[UploadCandidate]:
        """One keyset page of operations in ``status`` whose lease expired beyond ``grace``.

        Ordered by ``(lease_until, id)``. ``after`` is the last key of the previous page. The scan
        takes no row lock; each candidate is rechecked under its own lock by the service.
        """
        if status not in (_IN_PROGRESS, _ABANDONED):
            raise ValueError("status must be IN_PROGRESS or ABANDONED")
        if page_size < 1:
            raise ValueError("page_size must be positive")
        cutoff = _grace_cutoff(grace)
        stmt = select(
            UploadOperationRow.id,
            UploadOperationRow.tenant_id,
            UploadOperationRow.document_id,
            UploadOperationRow.version_id,
            UploadOperationRow.object_key,
            UploadOperationRow.status,
            UploadOperationRow.lease_until,
        ).where(
            UploadOperationRow.status == status,
            UploadOperationRow.lease_until < cutoff,
        )
        if after is not None:
            stmt = stmt.where(
                tuple_(UploadOperationRow.lease_until, UploadOperationRow.id)
                > tuple_(literal(after[0]), literal(after[1]))
            )
        stmt = stmt.order_by(UploadOperationRow.lease_until, UploadOperationRow.id).limit(page_size)
        rows = self._session.execute(stmt).all()
        return [
            UploadCandidate(
                operation_id=row.id,
                tenant_id=row.tenant_id,
                document_id=row.document_id,
                version_id=row.version_id,
                object_key=row.object_key,
                status=row.status,
                lease_until=row.lease_until,
            )
            for row in rows
        ]

    def key_referenced(self, object_key: str) -> bool:
        """True when a committed version or extraction row stores this object key.

        Object keys are unique, so the check is by key alone. Derived extraction keys live under
        ``derived/`` and never equal an original key, but they are checked for defence in depth.
        """
        referenced = select(DocumentVersionRow.id).where(
            DocumentVersionRow.object_key == object_key
        )
        extraction = select(ExtractionRow.id).where(
            (ExtractionRow.structured_json_object_key == object_key)
            | (ExtractionRow.extracted_text_object_key == object_key)
        )
        found: bool = self._session.execute(
            select(referenced.exists() | extraction.exists())
        ).scalar_one()
        return found

    def mark_abandoned(self, *, operation_id: uuid.UUID) -> bool:
        """IN_PROGRESS -> ABANDONED. Caller must hold the row lock. True when one row changed.

        Only status and updated_at change. ``lease_until`` is kept, so the row still shows when
        its lease expired. The identity, key and allocation fields are not touched.
        """
        stmt = (
            update(UploadOperationRow)
            .where(
                UploadOperationRow.id == operation_id,
                UploadOperationRow.status == _IN_PROGRESS,
            )
            .values(status=_ABANDONED, updated_at=func.clock_timestamp())
            .returning(UploadOperationRow.id)
        )
        return self._session.execute(stmt).scalar_one_or_none() is not None


def _grace_cutoff(grace: timedelta) -> Any:
    """``clock_timestamp() - grace`` as a SQL expression (DB clock, never the Python clock)."""
    return func.clock_timestamp() - func.make_interval(
        0, 0, 0, 0, 0, 0, literal(float(grace.total_seconds()))
    )
