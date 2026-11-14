"""``document_relations`` reads and writes (S11-015c, DKMS-015).

The repository never begins, commits or rolls back: the relation service owns the transaction.

Authorization is not decided here. The only read predicate used is ``document_read_predicate``
from ``dkms.adapters.db.scope``, applied to the OTHER end of each relation, so a relation whose
other end the caller cannot read is never returned. Writes are guarded by the caller, which locks
the source document with the write predicate first.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from dkms.adapters.db.models import DocumentRelationRow, DocumentRow
from dkms.adapters.db.scope import document_read_predicate
from dkms.domain.identity import IdentityContext
from dkms.domain.relations import RelationDirection, RelationType

__all__ = ["DocumentRelationRepository", "VisibleRelation"]


@dataclass(frozen=True)
class VisibleRelation:
    """One relation of the path document whose other end the caller can read."""

    other_document_id: uuid.UUID
    direction: RelationDirection
    relation_type: RelationType
    effective_date: date | None
    created_at: datetime


class DocumentRelationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def find(
        self,
        *,
        tenant_id: str,
        source_document_id: uuid.UUID,
        target_document_id: uuid.UUID,
        relation_type: RelationType,
    ) -> DocumentRelationRow | None:
        """The exact relation row (primary key lookup), or None. No lock is taken."""
        stmt = select(DocumentRelationRow).where(
            DocumentRelationRow.tenant_id == tenant_id,
            DocumentRelationRow.source_document_id == source_document_id,
            DocumentRelationRow.target_document_id == target_document_id,
            DocumentRelationRow.relation_type == relation_type.value,
        )
        return self._session.scalars(stmt).first()

    def insert(
        self,
        *,
        tenant_id: str,
        source_document_id: uuid.UUID,
        target_document_id: uuid.UUID,
        relation_type: RelationType,
        effective_date: date | None,
        created_by: str,
    ) -> DocumentRelationRow:
        """Insert one relation; flushed so that ``created_at`` is assigned by the database."""
        row = DocumentRelationRow(
            tenant_id=tenant_id,
            source_document_id=source_document_id,
            target_document_id=target_document_id,
            relation_type=relation_type.value,
            effective_date=effective_date,
            created_by=created_by,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def delete(self, row: DocumentRelationRow) -> None:
        """Remove one relation row (the runtime role has DELETE and no UPDATE on the table)."""
        self._session.delete(row)
        self._session.flush()

    def list_visible(
        self, identity: IdentityContext, document_id: uuid.UUID
    ) -> list[VisibleRelation]:
        """Relations of ``document_id`` in both directions, hidden other ends removed (SQL).

        Outgoing rows keep only a target the caller can read; incoming rows keep only a source the
        caller can read. The join reads the other end's row and the predicate is applied to it.
        """
        outgoing = (
            select(DocumentRelationRow)
            .join(
                DocumentRow,
                and_(
                    DocumentRow.id == DocumentRelationRow.target_document_id,
                    DocumentRow.tenant_id == DocumentRelationRow.tenant_id,
                ),
            )
            .where(
                DocumentRelationRow.tenant_id == identity.tenant_id,
                DocumentRelationRow.source_document_id == document_id,
                document_read_predicate(identity),
            )
        )
        incoming = (
            select(DocumentRelationRow)
            .join(
                DocumentRow,
                and_(
                    DocumentRow.id == DocumentRelationRow.source_document_id,
                    DocumentRow.tenant_id == DocumentRelationRow.tenant_id,
                ),
            )
            .where(
                DocumentRelationRow.tenant_id == identity.tenant_id,
                DocumentRelationRow.target_document_id == document_id,
                document_read_predicate(identity),
            )
        )
        result: list[VisibleRelation] = []
        for stmt, direction in (
            (outgoing, RelationDirection.OUTGOING),
            (incoming, RelationDirection.INCOMING),
        ):
            for row in self._session.scalars(stmt):
                other = (
                    row.target_document_id
                    if direction is RelationDirection.OUTGOING
                    else row.source_document_id
                )
                result.append(
                    VisibleRelation(
                        other_document_id=other,
                        direction=direction,
                        relation_type=RelationType(row.relation_type),
                        effective_date=row.effective_date,
                        created_at=row.created_at,
                    )
                )
        return result
