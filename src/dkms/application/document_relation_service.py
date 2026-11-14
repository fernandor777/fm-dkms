"""Document relations: ``/v1/documents/{id}/relations`` (S11-015c, DKMS-015; design v0.3.0 5.2).

Authorization (scope.py predicates only; relations never grant access):

- Create and remove need WRITE on the source (owner or same-tenant admin, ACTIVE) AND READ on the
  target. Each failure is the uniform ``404 DOCUMENT_NOT_FOUND``, never 403, so the existence of a
  document the caller cannot read does not leak.
- List needs READ on the path document. It returns only relations whose OTHER end the caller can
  read, in both directions. A hidden end contributes no row, no count and no hint.

Sequence of a write (one short transaction, committed once; no object IO):

1. ``lock_writable(no_key_update=True)`` on the source: the row is locked ``FOR NO KEY UPDATE``.
   That serializes every other relation write from the same source (so the duplicate pre-check
   below is race-free), excludes a concurrent PATCH or append of the source, and does not conflict
   with the foreign-key key-share locks of other relation writes (no deadlock between
   reverse-direction creates). The source row's ``row_revision`` is NOT bumped: relations are not
   part of the document's own fields.
2. The target must be readable (scope predicate), else 404.
3. Create: a duplicate is 409 (``HTTP_ERROR`` with status 409; no new error code is added).
   Remove: no matching row is 404 ``NOT_FOUND``.
4. One audit row (``DOCUMENT_RELATION_ADDED`` or ``DOCUMENT_RELATION_REMOVED``) with the target
   ID and the type only, in the same transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository, DocumentRepository
from dkms.adapters.db.repositories.relations import DocumentRelationRepository
from dkms.domain import ValidationError, audit
from dkms.domain.identity import IdentityContext
from dkms.domain.relations import RelationDirection, RelationType, validate_relation_ends

__all__ = [
    "DOCUMENT_RELATION_ADDED_ACTION",
    "DOCUMENT_RELATION_REMOVED_ACTION",
    "DocumentRelationError",
    "DocumentRelationService",
    "RelationRecord",
]

DOCUMENT_RELATION_ADDED_ACTION: Final = audit.DOCUMENT_RELATION_ADDED
DOCUMENT_RELATION_REMOVED_ACTION: Final = audit.DOCUMENT_RELATION_REMOVED
_OUTCOME_SUCCESS: Final = audit.SUCCESS
_NOT_FOUND_DETAIL: Final = "Document not found."
_VALIDATION_CODE: Final = "VALIDATION_ERROR"
_DUPLICATE_CODE: Final = "HTTP_ERROR"
_DUPLICATE_STATUS: Final = 409
_DUPLICATE_DETAIL: Final = "The relation already exists."
_RELATION_NOT_FOUND_CODE: Final = "NOT_FOUND"
_RELATION_NOT_FOUND_DETAIL: Final = "Relation not found."


class DocumentRelationError(Exception):
    """Service failure with a stable code, HTTP status and sanitized detail."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def _not_found() -> DocumentRelationError:
    return DocumentRelationError("DOCUMENT_NOT_FOUND", 404, _NOT_FOUND_DETAIL)


@dataclass(frozen=True)
class RelationRecord:
    """One relation as the path document sees it: the other end's ID, the direction and fields."""

    document_id: UUID
    direction: RelationDirection
    relation_type: RelationType
    effective_date: date | None
    created_at: datetime


class DocumentRelationService:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def add(
        self,
        identity: IdentityContext,
        source_document_id: UUID,
        *,
        target_document_id: UUID,
        relation_type: RelationType,
        effective_date: date | None,
    ) -> RelationRecord:
        """Create ``source --relation_type--> target``. Returns the new row as OUTGOING."""
        try:
            validate_relation_ends(source_document_id, target_document_id)
        except ValidationError as exc:
            raise DocumentRelationError(_VALIDATION_CODE, 422, exc.message) from None
        with self._session_factory.begin() as session:
            docs = DocumentRepository(session)
            if docs.lock_writable(identity, source_document_id, no_key_update=True) is None:
                raise _not_found()
            if not docs.is_readable(identity, target_document_id):
                raise _not_found()
            relations = DocumentRelationRepository(session)
            existing = relations.find(
                tenant_id=identity.tenant_id,
                source_document_id=source_document_id,
                target_document_id=target_document_id,
                relation_type=relation_type,
            )
            if existing is not None:
                raise DocumentRelationError(_DUPLICATE_CODE, _DUPLICATE_STATUS, _DUPLICATE_DETAIL)
            row = relations.insert(
                tenant_id=identity.tenant_id,
                source_document_id=source_document_id,
                target_document_id=target_document_id,
                relation_type=relation_type,
                effective_date=effective_date,
                created_by=identity.user_id,
            )
            AuditRepository(session).insert(
                event_id=uuid.uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action=DOCUMENT_RELATION_ADDED_ACTION,
                outcome=_OUTCOME_SUCCESS,
                document_id=source_document_id,
                document_version_id=None,
                collection_id=None,
                metadata=_audit_metadata(target_document_id, relation_type),
            )
            return RelationRecord(
                document_id=target_document_id,
                direction=RelationDirection.OUTGOING,
                relation_type=relation_type,
                effective_date=row.effective_date,
                created_at=row.created_at,
            )

    def remove(
        self,
        identity: IdentityContext,
        source_document_id: UUID,
        *,
        target_document_id: UUID,
        relation_type: RelationType,
    ) -> None:
        """Delete ``source --relation_type--> target``. Missing or unreadable target: 404."""
        with self._session_factory.begin() as session:
            docs = DocumentRepository(session)
            if docs.lock_writable(identity, source_document_id, no_key_update=True) is None:
                raise _not_found()
            if not docs.is_readable(identity, target_document_id):
                raise _not_found()
            relations = DocumentRelationRepository(session)
            row = relations.find(
                tenant_id=identity.tenant_id,
                source_document_id=source_document_id,
                target_document_id=target_document_id,
                relation_type=relation_type,
            )
            if row is None:
                raise DocumentRelationError(
                    _RELATION_NOT_FOUND_CODE, 404, _RELATION_NOT_FOUND_DETAIL
                )
            relations.delete(row)
            AuditRepository(session).insert(
                event_id=uuid.uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action=DOCUMENT_RELATION_REMOVED_ACTION,
                outcome=_OUTCOME_SUCCESS,
                document_id=source_document_id,
                document_version_id=None,
                collection_id=None,
                metadata=_audit_metadata(target_document_id, relation_type),
            )

    def list_relations(self, identity: IdentityContext, document_id: UUID) -> list[RelationRecord]:
        """Visible relations of ``document_id`` (both directions), oldest first. Read only."""
        with self._session_factory.begin() as session:
            session.execute(text("SET TRANSACTION READ ONLY"))
            if not DocumentRepository(session).is_readable(identity, document_id):
                raise _not_found()
            visible = DocumentRelationRepository(session).list_visible(identity, document_id)
        records = [
            RelationRecord(
                document_id=item.other_document_id,
                direction=item.direction,
                relation_type=item.relation_type,
                effective_date=item.effective_date,
                created_at=item.created_at,
            )
            for item in visible
        ]
        records.sort(
            key=lambda r: (r.created_at, str(r.document_id), r.direction, r.relation_type.value)
        )
        return records


def _audit_metadata(target_document_id: UUID, relation_type: RelationType) -> dict[str, str]:
    return {"target_document_id": str(target_document_id), "relation_type": relation_type.value}
