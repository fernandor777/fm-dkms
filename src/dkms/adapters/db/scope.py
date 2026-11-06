"""SQLAlchemy authorization scope builders (plan sections 2, 8.4; MVP-009).

These predicates mirror ``dkms.domain.authorization``. Structure (fixed, tested):

    tenant_id = :tenant AND (owner_user_id = :user OR visibility = 'TENANT' OR <admin>)

The tenant comparison is always a top-level AND term outside the owner/admin/TENANT
disjunction. ``<admin>`` is a Python-evaluated ``true()``/``false()`` from ``identity.is_admin``,
never a SQL column. SQLAlchemy may simplify a constant term, so the admin read predicate can
compile to the tenant comparison alone; that is equivalent.

Callers pass only an ``IdentityContext``. Tenant and user values never come from request input.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Select, and_, false, or_, select, true
from sqlalchemy.sql.elements import ColumnElement

from dkms.adapters.db.models import CollectionRow, DocumentRow, DocumentVersionRow
from dkms.domain.documents import DocumentLifecycleStatus, DocumentVisibility
from dkms.domain.identity import IdentityContext


def _admin_term(identity: IdentityContext) -> ColumnElement[bool]:
    return true() if identity.is_admin else false()


def document_read_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND (owner OR visibility TENANT OR same-tenant admin)."""
    return and_(
        DocumentRow.tenant_id == identity.tenant_id,
        or_(
            DocumentRow.owner_user_id == identity.user_id,
            DocumentRow.visibility == DocumentVisibility.TENANT.value,
            _admin_term(identity),
        ),
    )


def document_write_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND (owner OR same-tenant admin). TENANT visibility grants no write."""
    return and_(
        DocumentRow.tenant_id == identity.tenant_id,
        or_(
            DocumentRow.owner_user_id == identity.user_id,
            _admin_term(identity),
        ),
    )


def collection_owner_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND (owner OR same-tenant admin) for collection management."""
    return and_(
        CollectionRow.tenant_id == identity.tenant_id,
        or_(
            CollectionRow.owner_user_id == identity.user_id,
            _admin_term(identity),
        ),
    )


def readable_documents_stmt(
    identity: IdentityContext,
    *,
    lifecycle_status: DocumentLifecycleStatus = DocumentLifecycleStatus.ACTIVE,
) -> Select[tuple[DocumentRow]]:
    return select(DocumentRow).where(
        document_read_predicate(identity),
        DocumentRow.lifecycle_status == lifecycle_status.value,
    )


def get_readable_document_stmt(
    identity: IdentityContext,
    document_id: uuid.UUID,
    *,
    lifecycle_status: DocumentLifecycleStatus | None = None,
) -> Select[tuple[DocumentRow]]:
    """Read one document by ID. Archived documents are returned unless a status filter is given.

    Returning archived documents by default is deliberate: metadata and history stay readable
    after archive (plan 7.1). Pass ``lifecycle_status=ACTIVE`` to exclude them.
    """
    stmt = select(DocumentRow).where(
        DocumentRow.id == document_id,
        document_read_predicate(identity),
    )
    if lifecycle_status is not None:
        stmt = stmt.where(DocumentRow.lifecycle_status == lifecycle_status.value)
    return stmt


def get_writable_document_stmt(
    identity: IdentityContext,
    document_id: uuid.UUID,
    *,
    include_archived: bool = False,
) -> Select[tuple[DocumentRow]]:
    """Write authorization by ID. Archived documents are excluded unless ``include_archived``.

    Lifecycle is a state gate, not part of the pure authorization policy: a writer of an
    archived document is still a writer, but mutations on ARCHIVED rows are refused by default.
    """
    stmt = select(DocumentRow).where(
        DocumentRow.id == document_id,
        document_write_predicate(identity),
    )
    if not include_archived:
        stmt = stmt.where(DocumentRow.lifecycle_status == DocumentLifecycleStatus.ACTIVE.value)
    return stmt


def get_owned_collection_stmt(
    identity: IdentityContext, collection_id: uuid.UUID
) -> Select[tuple[CollectionRow]]:
    return select(CollectionRow).where(
        CollectionRow.id == collection_id,
        collection_owner_predicate(identity),
    )


def readable_version_stmt(
    identity: IdentityContext,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
) -> Select[tuple[DocumentVersionRow]]:
    """One version, only when it belongs to ``document_id`` and that document is readable.

    A forged document/version pair (version of another document, or of another tenant) matches
    no row because the version must reference the path document in the same tenant.
    """
    return (
        select(DocumentVersionRow)
        .join(
            DocumentRow,
            and_(
                DocumentRow.id == DocumentVersionRow.document_id,
                DocumentRow.tenant_id == DocumentVersionRow.tenant_id,
            ),
        )
        .where(
            DocumentVersionRow.id == version_id,
            DocumentVersionRow.document_id == document_id,
            DocumentVersionRow.tenant_id == identity.tenant_id,
            document_read_predicate(identity),
        )
    )
