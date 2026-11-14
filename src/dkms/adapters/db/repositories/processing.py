"""Read queries for processing status and active evidence (MVP-023a).

Every query takes the tenant from the caller's ``IdentityContext`` and filters the document and
version explicitly. Evidence is reachable only through the version's ``active_index_generation_id``
joined to a READY generation and a READY extraction. Staging, BUILDING and FAILED rows never match.

Repositories never begin, commit or roll back; the read service owns the transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from dkms.adapters.db.models import (
    ChunkRow,
    DocumentRow,
    DocumentVersionRow,
    ExtractionRow,
    IndexGenerationRow,
    ProcessingJobRow,
)
from dkms.domain.indexing import GenerationStatus

__all__ = ["ActiveEvidence", "ProcessingRepository"]


@dataclass(frozen=True)
class ActiveEvidence:
    """The READY extraction of a version's active READY generation (values copied out)."""

    version_id: uuid.UUID
    generation_id: uuid.UUID
    extraction_id: uuid.UUID
    parser_id: str
    parser_version: str
    page_count: int | None
    language_detected: str
    created_at: datetime
    structured_json_object_key: str


class ProcessingRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def recent_jobs(
        self, *, tenant_id: str, document_id: uuid.UUID, limit: int
    ) -> list[ProcessingJobRow]:
        """The newest jobs of one document (creation order, newest first)."""
        stmt = (
            select(ProcessingJobRow)
            .where(
                ProcessingJobRow.tenant_id == tenant_id,
                ProcessingJobRow.document_id == document_id,
            )
            .order_by(ProcessingJobRow.created_at.desc(), ProcessingJobRow.id.desc())
            .limit(limit)
        )
        return list(self._session.scalars(stmt))

    def active_evidence(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> ActiveEvidence | None:
        """READY extraction of the version's active READY generation, or None.

        Both generation and extraction must be READY; a version without an active generation
        yields None (the caller answers INDEX_NOT_READY).
        """
        stmt = (
            select(
                DocumentVersionRow.id,
                IndexGenerationRow.id,
                ExtractionRow.id,
                ExtractionRow.parser_id,
                ExtractionRow.parser_version,
                ExtractionRow.page_count,
                ExtractionRow.language_detected,
                ExtractionRow.created_at,
                ExtractionRow.structured_json_object_key,
            )
            .join(
                IndexGenerationRow,
                and_(
                    IndexGenerationRow.tenant_id == DocumentVersionRow.tenant_id,
                    IndexGenerationRow.document_id == DocumentVersionRow.document_id,
                    IndexGenerationRow.document_version_id == DocumentVersionRow.id,
                    IndexGenerationRow.id == DocumentVersionRow.active_index_generation_id,
                ),
            )
            .join(
                ExtractionRow,
                and_(
                    ExtractionRow.tenant_id == IndexGenerationRow.tenant_id,
                    ExtractionRow.index_generation_id == IndexGenerationRow.id,
                    ExtractionRow.document_id == IndexGenerationRow.document_id,
                    ExtractionRow.document_version_id == IndexGenerationRow.document_version_id,
                ),
            )
            .join(
                DocumentRow,
                and_(
                    DocumentRow.tenant_id == DocumentVersionRow.tenant_id,
                    DocumentRow.id == DocumentVersionRow.document_id,
                ),
            )
            .where(
                DocumentVersionRow.tenant_id == tenant_id,
                DocumentVersionRow.document_id == document_id,
                DocumentVersionRow.id == version_id,
                IndexGenerationRow.status == GenerationStatus.READY.value,
                ExtractionRow.status == GenerationStatus.READY.value,
                # S11-016b: a purged document has no evidence. A purge gate, not authorization.
                DocumentRow.purge_state.is_(None),
            )
        )
        row = self._session.execute(stmt).first()
        if row is None:
            return None
        return ActiveEvidence(
            version_id=row[0],
            generation_id=row[1],
            extraction_id=row[2],
            parser_id=row[3],
            parser_version=row[4],
            page_count=row[5],
            language_detected=row[6],
            created_at=row[7],
            structured_json_object_key=row[8],
        )

    def chunk_page(
        self,
        *,
        tenant_id: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        after: int | None,
        limit: int,
    ) -> list[ChunkRow]:
        """Chunks of the version's active READY generation, ordinal ascending.

        The join pins each chunk to ``document_versions.active_index_generation_id`` and to a READY
        generation, so staging rows of other generations never appear.
        """
        stmt = (
            select(ChunkRow)
            .join(
                DocumentVersionRow,
                and_(
                    DocumentVersionRow.tenant_id == ChunkRow.tenant_id,
                    DocumentVersionRow.document_id == ChunkRow.document_id,
                    DocumentVersionRow.id == ChunkRow.document_version_id,
                    DocumentVersionRow.active_index_generation_id == ChunkRow.index_generation_id,
                ),
            )
            .join(
                IndexGenerationRow,
                and_(
                    IndexGenerationRow.tenant_id == ChunkRow.tenant_id,
                    IndexGenerationRow.document_id == ChunkRow.document_id,
                    IndexGenerationRow.document_version_id == ChunkRow.document_version_id,
                    IndexGenerationRow.id == ChunkRow.index_generation_id,
                ),
            )
            .join(
                DocumentRow,
                and_(
                    DocumentRow.tenant_id == ChunkRow.tenant_id,
                    DocumentRow.id == ChunkRow.document_id,
                ),
            )
            .where(
                ChunkRow.tenant_id == tenant_id,
                ChunkRow.document_id == document_id,
                ChunkRow.document_version_id == version_id,
                IndexGenerationRow.status == GenerationStatus.READY.value,
                # S11-016b: a purged document has no chunks served. Purge gate, not authorization.
                DocumentRow.purge_state.is_(None),
            )
        )
        if after is not None:
            stmt = stmt.where(ChunkRow.ordinal > after)
        stmt = stmt.order_by(ChunkRow.ordinal.asc()).limit(limit)
        return list(self._session.scalars(stmt))
