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

from sqlalchemy import func, literal, select, text, tuple_, update
from sqlalchemy.orm import Session

from dkms.adapters.db.models import (
    DocumentVersionRow,
    ExtractionRow,
    IndexGenerationRow,
    UploadOperationRow,
)

_IN_PROGRESS: Final = "IN_PROGRESS"
_ABANDONED: Final = "ABANDONED"
_BUILDING: Final = "BUILDING"
_FAILED: Final = "FAILED"

# Lock order for one BUILDING generation (same as the job reaper and publication):
# job (FOR UPDATE) -> version (FOR UPDATE) -> generation (FOR UPDATE) -> extraction (FOR UPDATE).
_LOCK_JOB_SQL: Final = """
SELECT status,
       (status = 'LEASED' AND lease_until > clock_timestamp()) AS lease_live
FROM processing_jobs
WHERE tenant_id = :tenant_id AND id = :job_id
FOR UPDATE
"""

_LOCK_VERSION_SQL: Final = """
SELECT active_index_generation_id
FROM document_versions
WHERE tenant_id = :tenant_id AND document_id = :document_id AND id = :version_id
FOR UPDATE
"""

_LOCK_GENERATION_SQL: Final = """
SELECT status,
       document_id,
       document_version_id,
       job_id,
       (created_at < clock_timestamp() - make_interval(secs => :grace_seconds)) AS aged
FROM index_generations
WHERE tenant_id = :tenant_id AND id = :generation_id
FOR UPDATE
"""

# Same statements as IndexingRepository.mark_generation_failed, keyed by generation only: the
# sweep holds the job, version and generation locks instead of a claim fence.
_FAIL_GENERATION_SQL: Final = """
UPDATE index_generations
SET status = 'FAILED'
WHERE tenant_id = :tenant_id AND id = :generation_id AND status = 'BUILDING'
RETURNING id
"""

_FAIL_EXTRACTIONS_SQL: Final = """
UPDATE extractions
SET status = 'FAILED'
WHERE tenant_id = :tenant_id AND index_generation_id = :generation_id AND status = 'BUILDING'
"""

# Unlocked, read-only. The join proves that the generation, its document and its version belong
# together (the composite lineage foreign key guarantees the same, the join makes it explicit).
_READ_SCOPE_SQL: Final = """
SELECT g.status,
       g.document_id,
       g.document_version_id,
       (v.active_index_generation_id IS NOT DISTINCT FROM g.id) AS is_active
FROM index_generations g
JOIN document_versions v
  ON v.tenant_id = g.tenant_id
 AND v.document_id = g.document_id
 AND v.id = g.document_version_id
WHERE g.tenant_id = :tenant_id AND g.id = :generation_id
"""

_READ_EXTRACTION_KEYS_SQL: Final = """
SELECT structured_json_object_key, extracted_text_object_key
FROM extractions
WHERE tenant_id = :tenant_id AND index_generation_id = :generation_id
"""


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


@dataclass(frozen=True)
class GenerationCandidate:
    """An unlocked snapshot of an index generation taken by the generation scan."""

    generation_id: uuid.UUID
    tenant_id: str
    document_id: uuid.UUID
    version_id: uuid.UUID
    job_id: uuid.UUID
    status: str
    created_at: datetime


@dataclass(frozen=True)
class JobLock:
    """A locked job row. ``lease_live``: LEASED with a lease that has not expired (DB clock)."""

    status: str
    lease_live: bool


@dataclass(frozen=True)
class GenerationLock:
    """A locked generation row. ``aged``: created before the grace cutoff (DB clock)."""

    status: str
    document_id: uuid.UUID
    version_id: uuid.UUID
    job_id: uuid.UUID
    aged: bool


@dataclass(frozen=True)
class GenerationScope:
    """Unlocked read of a generation's lineage, status and active pointer, for output cleanup."""

    status: str
    document_id: uuid.UUID
    version_id: uuid.UUID
    is_active: bool
    extraction_keys: tuple[str, ...]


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

    # ------------------------------------------------------------------ generations (MVP-029c)

    def scan_generation_page(
        self,
        *,
        status: str,
        grace: timedelta,
        after: tuple[datetime, uuid.UUID] | None,
        page_size: int,
    ) -> list[GenerationCandidate]:
        """One keyset page of generations, ordered by ``(created_at, id)``.

        ``FAILED`` and ``BUILDING`` rows are candidates only when created before the grace cutoff
        (``index_generations`` has no update timestamp, so ``created_at`` is the age). No row lock
        is taken; the service rechecks under lock.
        """
        if status not in (_BUILDING, _FAILED):
            raise ValueError("status must be BUILDING or FAILED")
        if page_size < 1:
            raise ValueError("page_size must be positive")
        stmt = select(
            IndexGenerationRow.id,
            IndexGenerationRow.tenant_id,
            IndexGenerationRow.document_id,
            IndexGenerationRow.document_version_id,
            IndexGenerationRow.job_id,
            IndexGenerationRow.status,
            IndexGenerationRow.created_at,
        ).where(IndexGenerationRow.status == status)
        # Both statuses wait out the grace period: a just-failed generation may still have a
        # zombie worker writing its derived output, and created_at is the only age available.
        stmt = stmt.where(IndexGenerationRow.created_at < _grace_cutoff(grace))
        if after is not None:
            stmt = stmt.where(
                tuple_(IndexGenerationRow.created_at, IndexGenerationRow.id)
                > tuple_(literal(after[0]), literal(after[1]))
            )
        stmt = stmt.order_by(IndexGenerationRow.created_at, IndexGenerationRow.id).limit(page_size)
        rows = self._session.execute(stmt).all()
        return [
            GenerationCandidate(
                generation_id=row.id,
                tenant_id=row.tenant_id,
                document_id=row.document_id,
                version_id=row.document_version_id,
                job_id=row.job_id,
                status=row.status,
                created_at=row.created_at,
            )
            for row in rows
        ]

    def lock_job(self, *, tenant_id: str, job_id: uuid.UUID) -> JobLock | None:
        """Lock the owning job (first in the lock order). Caller holds the transaction."""
        row = (
            self._session.execute(text(_LOCK_JOB_SQL), {"tenant_id": tenant_id, "job_id": job_id})
            .mappings()
            .first()
        )
        if row is None:
            return None
        return JobLock(status=str(row["status"]), lease_live=bool(row["lease_live"]))

    def lock_version_active(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> tuple[bool, uuid.UUID | None]:
        """Lock the version (second in the lock order).

        Returns ``(found, active_index_generation_id)``.
        """
        result = self._session.execute(
            text(_LOCK_VERSION_SQL),
            {"tenant_id": tenant_id, "document_id": document_id, "version_id": version_id},
        )
        found = result.first()
        if found is None:
            return False, None
        active: uuid.UUID | None = found[0]
        return True, active

    def lock_generation(
        self, *, tenant_id: str, generation_id: uuid.UUID, grace: timedelta
    ) -> GenerationLock | None:
        """Lock the generation (third in the lock order) and report whether it is past grace."""
        row = (
            self._session.execute(
                text(_LOCK_GENERATION_SQL),
                {
                    "tenant_id": tenant_id,
                    "generation_id": generation_id,
                    "grace_seconds": float(grace.total_seconds()),
                },
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        return GenerationLock(
            status=str(row["status"]),
            document_id=row["document_id"],
            version_id=row["document_version_id"],
            job_id=row["job_id"],
            aged=bool(row["aged"]),
        )

    def fail_generation(self, *, tenant_id: str, generation_id: uuid.UUID) -> bool:
        """BUILDING -> FAILED for this generation. Caller holds the locks. True if one row changed.

        READY and FAILED rows are never matched. The generation row is not deleted.
        """
        row = self._session.execute(
            text(_FAIL_GENERATION_SQL),
            {"tenant_id": tenant_id, "generation_id": generation_id},
        ).first()
        return row is not None

    def fail_generation_extractions(self, *, tenant_id: str, generation_id: uuid.UUID) -> None:
        """BUILDING extractions of a generation that was just failed (plan 5.1)."""
        self._session.execute(
            text(_FAIL_EXTRACTIONS_SQL),
            {"tenant_id": tenant_id, "generation_id": generation_id},
        )

    def read_generation_scope(
        self, *, tenant_id: str, generation_id: uuid.UUID
    ) -> GenerationScope | None:
        """Unlocked read for output cleanup: status, lineage, active pointer and object keys."""
        row = (
            self._session.execute(
                text(_READ_SCOPE_SQL),
                {"tenant_id": tenant_id, "generation_id": generation_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        keys = self._session.execute(
            text(_READ_EXTRACTION_KEYS_SQL),
            {"tenant_id": tenant_id, "generation_id": generation_id},
        ).all()
        extraction_keys = tuple(
            str(value) for key_row in keys for value in key_row if value is not None
        )
        return GenerationScope(
            status=str(row["status"]),
            document_id=row["document_id"],
            version_id=row["document_version_id"],
            is_active=bool(row["is_active"]),
            extraction_keys=extraction_keys,
        )


def _grace_cutoff(grace: timedelta) -> Any:
    """``clock_timestamp() - grace`` as a SQL expression (DB clock, never the Python clock)."""
    return func.clock_timestamp() - func.make_interval(
        0, 0, 0, 0, 0, 0, literal(float(grace.total_seconds()))
    )
