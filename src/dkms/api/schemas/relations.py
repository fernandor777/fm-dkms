"""Document relation DTOs (S11-015c, design v0.3.0 section 5.2 and API table 6.2).

Only the other end's document ID is returned, never its title or any other field of that document.
``direction`` is seen from the document in the path: ``OUTGOING`` when that document is the source.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Self
from uuid import UUID

from pydantic import ConfigDict

from dkms.api.schemas.common import IsoDate, StrictModel, UtcDateTime
from dkms.application.document_relation_service import RelationRecord
from dkms.domain.relations import RelationDirection, RelationType

__all__ = ["RelationCreate", "RelationListView", "RelationView"]


class RelationCreate(StrictModel):
    """``POST /v1/documents/{id}/relations`` body. The path document is the source."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "target_document_id": "00000000-0000-0000-0000-000000000000",
                    "relation_type": "SUPERSEDES",
                    "effective_date": "2026-01-01",
                }
            ]
        }
    )

    target_document_id: UUID
    """Document the path document points to."""
    relation_type: RelationType
    """SUPERSEDES, AMENDS, REPEALS or RELATED."""
    effective_date: IsoDate | None = None
    """Date the relation takes effect (YYYY-MM-DD)."""


class RelationView(StrictModel):
    document_id: UUID
    """The document at the other end."""
    direction: RelationDirection
    """OUTGOING when the path document is the source."""
    relation_type: RelationType
    """SUPERSEDES, AMENDS, REPEALS or RELATED."""
    effective_date: date | None
    """Date the relation takes effect (YYYY-MM-DD)."""
    created_at: UtcDateTime
    """Creation time (UTC)."""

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
    """Visible relations in both directions."""
