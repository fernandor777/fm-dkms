"""Document PATCH: visibility and legal validity (S11-011c, S11-015c; design v0.3.0 5.2 and 6.3).

Authorization. Only the document WRITE rule may change a document: same tenant AND (owner OR
same-tenant admin) AND ACTIVE, the same predicate as a new version (``lock_writable``). Anyone else,
including a TENANT reader who is not the owner, gets the uniform ``404 DOCUMENT_NOT_FOUND``.
TENANT visibility grants no write.

Sequence (one short transaction, committed once; no object IO):

1. ``lock_writable``: the document row ``FOR UPDATE`` with the write predicate and ACTIVE. Missing,
   unwritable and archived documents are the same 404.
2. The caller's ``If-Match`` revision must equal ``row_revision`` under the lock, else 412.
3. The new values are the request's fields, or the stored ones for fields the request did not name.
   The resulting range is checked against the STORED values under the lock: ``valid_to`` before
   ``valid_from`` is 422 ``VALIDATION_ERROR``.
4. Setting ``TENANT`` passes the sharing gate (``TenantSharingPolicy``, off by default), else 403.
5. No effective change (every named field equals the stored value) is a no-op: 200 with the same
   ETag, no revision bump, no audit.
6. One UPDATE of the changed columns with ``row_revision + 1``, then one audit event per kind of
   change in the same transaction: ``DOCUMENT_VISIBILITY_CHANGED`` (old and new value) and/or
   ``DOCUMENT_VALIDITY_CHANGED`` (old and new dates). Neither carries a title.

The new values are visible to every reader from the moment of COMMIT. Nothing is cached: the read
predicates in ``dkms.adapters.db.scope`` are evaluated on each request.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Final, TypeVar
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository, DocumentRepository
from dkms.adapters.db.repositories.reads import ReadRepository
from dkms.application.read_service import DocumentRecord, ReadService
from dkms.application.tenant_calendar import TenantCalendar
from dkms.domain import ValidationError, audit
from dkms.domain.documents import DocumentPatchCommand
from dkms.domain.identity import IdentityContext
from dkms.domain.validity import validate_validity_range
from dkms.domain.visibility import (
    SHARING_FORBIDDEN_CODE,
    SHARING_FORBIDDEN_DETAIL,
    SHARING_FORBIDDEN_STATUS,
    TenantSharingPolicy,
    is_tenant_value,
)

__all__ = [
    "DOCUMENT_VALIDITY_CHANGED_ACTION",
    "DOCUMENT_VISIBILITY_CHANGED_ACTION",
    "DocumentVisibilityError",
    "DocumentVisibilityService",
]

DOCUMENT_VISIBILITY_CHANGED_ACTION: Final = audit.DOCUMENT_VISIBILITY_CHANGED
DOCUMENT_VALIDITY_CHANGED_ACTION: Final = audit.DOCUMENT_VALIDITY_CHANGED
_OUTCOME_SUCCESS: Final = audit.SUCCESS
_NOT_FOUND_DETAIL: Final = "Document not found."
_STALE_DETAIL: Final = (
    "The document changed since it was read. Reload it and retry with its current ETag."
)
_VALIDATION_CODE: Final = "VALIDATION_ERROR"
_T = TypeVar("_T")


class DocumentVisibilityError(Exception):
    """Service failure with a stable code, HTTP status and sanitized detail."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def _not_found() -> DocumentVisibilityError:
    return DocumentVisibilityError("DOCUMENT_NOT_FOUND", 404, _NOT_FOUND_DETAIL)


def _dates(valid_from: date | None, valid_to: date | None) -> dict[str, str | None]:
    """The validity pair for audit metadata: ISO dates or null, never a title."""
    return {
        "valid_from": valid_from.isoformat() if valid_from is not None else None,
        "valid_to": valid_to.isoformat() if valid_to is not None else None,
    }


class DocumentVisibilityService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        sharing: TenantSharingPolicy | None = None,
        calendar: TenantCalendar | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._sharing = sharing or TenantSharingPolicy()
        self._calendar = calendar if calendar is not None else TenantCalendar.utc()

    def update(
        self,
        identity: IdentityContext,
        document_id: UUID,
        *,
        expected_revision: int,
        command: DocumentPatchCommand,
    ) -> DocumentRecord:
        """Apply the named fields of a PATCH and return the document with its new revision.

        The route validates the body shape (at least one field, no null visibility, ISO dates).
        This method decides everything that depends on stored values: the range, the sharing gate
        and the no-op rule.
        """
        with self._session_factory.begin() as session:
            docs = DocumentRepository(session)
            row = docs.lock_writable(identity, document_id)
            if row is None:
                raise _not_found()
            if row.row_revision != expected_revision:
                raise DocumentVisibilityError("PRECONDITION_FAILED", 412, _STALE_DETAIL)

            current_visibility = row.visibility
            new_visibility = self._named(command, "visibility", current_visibility)
            new_from = self._named(command, "valid_from", row.valid_from)
            new_to = self._named(command, "valid_to", row.valid_to)
            try:
                validate_validity_range(new_from, new_to)
            except ValidationError as exc:
                raise DocumentVisibilityError(_VALIDATION_CODE, 422, exc.message) from None

            visibility_changed = new_visibility != current_visibility
            validity_changed = (new_from, new_to) != (row.valid_from, row.valid_to)
            if visibility_changed or validity_changed:
                if (
                    visibility_changed
                    and is_tenant_value(new_visibility)
                    and not self._sharing.permits(identity)
                ):
                    raise DocumentVisibilityError(
                        SHARING_FORBIDDEN_CODE, SHARING_FORBIDDEN_STATUS, SHARING_FORBIDDEN_DETAIL
                    )
                old_dates = _dates(row.valid_from, row.valid_to)
                row.visibility = new_visibility
                row.valid_from = new_from
                row.valid_to = new_to
                row.row_revision = row.row_revision + 1
                row.updated_at = func.clock_timestamp()
                session.flush()
                self._audit_changes(
                    session,
                    identity,
                    document_id,
                    visibility=(current_visibility, new_visibility) if visibility_changed else None,
                    validity=(old_dates, _dates(new_from, new_to)) if validity_changed else None,
                )
            return _record(session, identity, document_id, self._calendar.today())

    @staticmethod
    def _named(command: DocumentPatchCommand, field: str, stored: _T) -> _T:
        """The request's value for a named field, else the stored one (never a guess)."""
        if field not in command.present:
            return stored
        value: _T = getattr(command, field)
        return value

    @staticmethod
    def _audit_changes(
        session: Session,
        identity: IdentityContext,
        document_id: UUID,
        *,
        visibility: tuple[str, str] | None,
        validity: tuple[dict[str, str | None], dict[str, str | None]] | None,
    ) -> None:
        audits = AuditRepository(session)
        if visibility is not None:
            old, new = visibility
            audits.insert(
                event_id=uuid.uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action=DOCUMENT_VISIBILITY_CHANGED_ACTION,
                outcome=_OUTCOME_SUCCESS,
                document_id=document_id,
                document_version_id=None,
                collection_id=None,
                metadata={"old": old, "new": new},
            )
        if validity is not None:
            old_pair, new_pair = validity
            audits.insert(
                event_id=uuid.uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action=DOCUMENT_VALIDITY_CHANGED_ACTION,
                outcome=_OUTCOME_SUCCESS,
                document_id=document_id,
                document_version_id=None,
                collection_id=None,
                metadata={"old": old_pair, "new": new_pair},
            )


def _record(
    session: Session, identity: IdentityContext, document_id: UUID, as_of: date
) -> DocumentRecord:
    """The same view ``GET /v1/documents/{id}`` returns, read inside the caller's transaction.

    No read audit is written here: the change itself is the audited event. ``as_of`` is the date of
    the currency block, which this PATCH response does not send.
    """
    reads = ReadRepository(session)
    page_row = reads.document_detail(identity, document_id)
    if page_row is None:  # pragma: no cover - the locked row is writable, hence readable
        raise _not_found()
    refs = reads.references_for(tenant_id=identity.tenant_id, document_ids=[document_id])
    return ReadService._document_record(page_row, tuple(refs.get(document_id, ())), as_of=as_of)
