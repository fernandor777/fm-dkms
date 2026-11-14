"""Document relation DTOs (S11-015c, design v0.3.0 section 5.2 and API table 6.2).

Only the other end's document ID is returned, never its title or any other field of that document.
``direction`` is seen from the document in the path: ``OUTGOING`` when that document is the source.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Self
from uuid import UUID

from dkms.api.schemas.common import IsoDate, StrictModel, UtcDateTime
from dkms.application.document_relation_service import RelationRecord
from dkms.domain.relations import RelationDirection, RelationType

__all__ = ["RelationCreate", "RelationListView", "RelationView"]


class RelationCreate(StrictModel):
    """``POST /v1/documents/{id}/relations`` body. The path document is the source."""

    target_document_id: UUID
    relation_type: RelationType
    effective_date: IsoDate | None = None


class RelationView(StrictModel):
    document_id: UUID
    direction: RelationDirection
    relation_type: RelationType
    effective_date: date | None
    created_at: UtcDateTime

    @classmethod
    def from_record(cls, record: RelationRecord) -> Self:
        created: datetime = record.created_at
        return cls(
            document_id=record.document_id,
            direction=record.direction,
            relation_type=record.relation_type,
            effective_date=record.effective_date,
            created_at=created,
        )


class RelationListView(StrictModel):
    """``GET /v1/documents/{id}/relations``: visible relations only, both directions."""

    items: list[RelationView]
