"""Document visibility change: ``PATCH /v1/documents/{id}`` (S11-011c, design v0.3.0 section 5.2).

Authorization. Only the document WRITE rule may change visibility: same tenant AND (owner OR
same-tenant admin) AND ACTIVE, the same predicate as a new version (``lock_writable``). Anyone else,
including a TENANT reader who is not the owner, gets the uniform ``404 DOCUMENT_NOT_FOUND``.
TENANT visibility grants no write.

Sequence (one short transaction, committed once; no object IO):

1. ``lock_writable``: the document row ``FOR UPDATE`` with the write predicate and ACTIVE. Missing,
   unwritable and archived documents are the same 404.
2. The caller's ``If-Match`` revision must equal ``row_revision`` under the lock, else 412.
3. No effective change (same value) is a no-op: 200 with the same ETag, no revision bump, no audit.
4. Setting ``TENANT`` passes the sharing gate (``TenantSharingPolicy``, off by default), else 403.
5. One UPDATE of ``visibility`` with ``row_revision + 1``, then ``DOCUMENT_VISIBILITY_CHANGED`` with
   the old and new value only (no title) in the same transaction.

The new value is visible to every reader from the moment of COMMIT. Nothing is cached: the read
predicates in ``dkms.adapters.db.scope`` are evaluated on each request.
"""

from __future__ import annotations

import uuid
from typing import Final
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository, DocumentRepository
from dkms.adapters.db.repositories.reads import ReadRepository
from dkms.application.read_service import DocumentRecord, ReadService
from dkms.domain import audit
from dkms.domain.identity import IdentityContext
from dkms.domain.visibility import (
    SHARING_FORBIDDEN_CODE,
    SHARING_FORBIDDEN_DETAIL,
    SHARING_FORBIDDEN_STATUS,
    TenantSharingPolicy,
    is_tenant_value,
)

__all__ = [
    "DOCUMENT_VISIBILITY_CHANGED_ACTION",
    "DocumentVisibilityError",
    "DocumentVisibilityService",
]

DOCUMENT_VISIBILITY_CHANGED_ACTION: Final = audit.DOCUMENT_VISIBILITY_CHANGED
_OUTCOME_SUCCESS: Final = audit.SUCCESS
_NOT_FOUND_DETAIL: Final = "Document not found."
_STALE_DETAIL: Final = (
    "The document changed since it was read. Reload it and retry with its current ETag."
)


class DocumentVisibilityError(Exception):
    """Service failure with a stable code, HTTP status and sanitized detail."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def _not_found() -> DocumentVisibilityError:
    return DocumentVisibilityError("DOCUMENT_NOT_FOUND", 404, _NOT_FOUND_DETAIL)


class DocumentVisibilityService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        sharing: TenantSharingPolicy | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._sharing = sharing or TenantSharingPolicy()

    def set_visibility(
        self,
        identity: IdentityContext,
        document_id: UUID,
        *,
        expected_revision: int,
        visibility: str,
    ) -> DocumentRecord:
        """Set ``visibility`` (PRIVATE or TENANT) and return the document with its new revision.

        ``visibility`` is validated by the route (enum) before this call.
        """
        with self._session_factory.begin() as session:
            docs = DocumentRepository(session)
            row = docs.lock_writable(identity, document_id)
            if row is None:
                raise _not_found()
            if row.row_revision != expected_revision:
                raise DocumentVisibilityError("PRECONDITION_FAILED", 412, _STALE_DETAIL)
            current = row.visibility
            if visibility != current:
                if is_tenant_value(visibility) and not self._sharing.permits(identity):
                    raise DocumentVisibilityError(
                        SHARING_FORBIDDEN_CODE, SHARING_FORBIDDEN_STATUS, SHARING_FORBIDDEN_DETAIL
                    )
                row.visibility = visibility
                row.row_revision = row.row_revision + 1
                row.updated_at = func.clock_timestamp()
                session.flush()
                AuditRepository(session).insert(
                    event_id=uuid.uuid4(),
                    tenant_id=identity.tenant_id,
                    actor_user_id=identity.user_id,
                    request_id=identity.request_id,
                    action=DOCUMENT_VISIBILITY_CHANGED_ACTION,
                    outcome=_OUTCOME_SUCCESS,
                    document_id=document_id,
                    document_version_id=None,
                    collection_id=None,
                    metadata={"old": current, "new": visibility},
                )
            return _record(session, identity, document_id)


def _record(session: Session, identity: IdentityContext, document_id: UUID) -> DocumentRecord:
    """The same view ``GET /v1/documents/{id}`` returns, read inside the caller's transaction.

    No read audit is written here: the change itself is the audited event.
    """
    reads = ReadRepository(session)
    page_row = reads.document_detail(identity, document_id)
    if page_row is None:  # pragma: no cover - the locked row is writable, hence readable
        raise _not_found()
    refs = reads.references_for(tenant_id=identity.tenant_id, document_ids=[document_id])
    return ReadService._document_record(page_row, tuple(refs.get(document_id, ())))
