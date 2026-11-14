"""Collection authorization reads for upload attachment (plan 5.1, 8.1)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from dkms.adapters.db.models import CollectionDocumentRow, CollectionRow, DocumentRow
from dkms.adapters.db.scope import (
    collection_listing_predicate,
    collection_owner_predicate,
    document_read_predicate,
    get_readable_collection_stmt,
)
from dkms.domain.collections import CollectionListScope
from dkms.domain.identity import IdentityContext


def lock_order(collection_ids: Iterable[uuid.UUID]) -> tuple[uuid.UUID, ...]:
    """Distinct collection IDs in ascending UUID value order: the one lock order for upload.

    The sort is on ``UUID`` objects (their integer value), never on text. PostgreSQL's ``uuid``
    ordering compares the 16 bytes big-endian, which is the same order, so ``ORDER BY id FOR
    UPDATE`` locks rows in exactly this sequence.
    """
    return tuple(sorted(set(collection_ids)))


class CollectionRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def manageable_statuses(
        self,
        identity: IdentityContext,
        collection_ids: Sequence[uuid.UUID],
        *,
        lock: bool,
    ) -> dict[uuid.UUID, str]:
        """Map each requested ID that the caller may manage (owner or same-tenant admin) to its
        lifecycle status. Missing, foreign-tenant and not-owned IDs are simply absent.

        With ``lock=True`` the rows are locked ``FOR UPDATE`` in ascending UUID order, the one
        collection lock order used by the upload service.
        """
        if not collection_ids:
            return {}
        stmt = select(CollectionRow.id, CollectionRow.lifecycle_status).where(
            CollectionRow.id.in_(list(lock_order(collection_ids))),
            collection_owner_predicate(identity),
        )
        if lock:
            stmt = stmt.order_by(CollectionRow.id).with_for_update()
        return {row.id: row.lifecycle_status for row in self._session.execute(stmt)}

    def attach(
        self,
        *,
        tenant_id: str,
        document_id: uuid.UUID,
        collection_ids: Sequence[uuid.UUID],
        added_by: str,
    ) -> None:
        """Create memberships; an existing membership is left as it is (ON CONFLICT DO NOTHING)."""
        if not collection_ids:
            return
        stmt = (
            pg_insert(CollectionDocumentRow)
            .values(
                [
                    {
                        "tenant_id": tenant_id,
                        "collection_id": collection_id,
                        "document_id": document_id,
                        "added_by": added_by,
                    }
                    for collection_id in collection_ids
                ]
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "collection_id", "document_id"])
        )
        self._session.execute(stmt)


# ----------------------------------------------------------------------------- MVP-015
#
# Collection lifecycle and membership queries. Reads (by ID, listing, members) apply
# ``collection_read_predicate`` (owner, TENANT or same-tenant admin). Mutations (lock, update,
# archive, membership change) apply ``collection_owner_predicate`` (owner or same-tenant admin).
# Nothing here commits.


def _page_key_clause(after: tuple[datetime, uuid.UUID]) -> ColumnElement[bool]:
    after_at, after_id = after
    return or_(
        CollectionRow.created_at < after_at,
        and_(CollectionRow.created_at == after_at, CollectionRow.id < after_id),
    )


class CollectionLifecycleRepository:
    """Lock, read, insert, update and membership statements for the MVP-015 routes."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_managed(
        self, identity: IdentityContext, collection_id: uuid.UUID, *, lock: bool
    ) -> CollectionRow | None:
        """The row when the caller may manage it, in any lifecycle status.

        ``lock=True`` takes ``FOR UPDATE``. The row is then the current committed version, even
        when another transaction changed it while this one waited (READ COMMITTED).
        """
        stmt = select(CollectionRow).where(
            CollectionRow.id == collection_id,
            collection_owner_predicate(identity),
        )
        if lock:
            stmt = stmt.with_for_update()
        return self._session.scalars(stmt).first()

    def get_readable(
        self, identity: IdentityContext, collection_id: uuid.UUID
    ) -> CollectionRow | None:
        """The row when the caller may READ it (owner, TENANT or admin), in any lifecycle status.

        Read only: no lock, and no mutation right is implied.
        """
        stmt = get_readable_collection_stmt(identity, collection_id)
        return self._session.scalars(stmt).first()

    def add(self, row: CollectionRow) -> None:
        self._session.add(row)
        self._session.flush()

    def page(
        self,
        identity: IdentityContext,
        *,
        status: str,
        context: tuple[str, str, str | None] | None,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
        scope: CollectionListScope = CollectionListScope.ALL,
    ) -> list[CollectionRow]:
        """Collections of one status that the caller may read, newest first.

        ``scope`` selects the authorization term (``collection_listing_predicate``): ``all`` is the
        read predicate (own, TENANT-visible, admin), ``mine`` only owned, ``shared`` only TENANT
        collections of other owners. ``limit`` is the page size + 1.
        """
        stmt = select(CollectionRow).where(
            collection_listing_predicate(identity, scope),
            CollectionRow.lifecycle_status == status,
        )
        if context is not None:
            context_type, context_id, context_system = context
            stmt = stmt.where(
                CollectionRow.context_type == context_type,
                CollectionRow.context_id == context_id,
            )
            if context_system is not None:
                stmt = stmt.where(CollectionRow.context_system == context_system)
        if after is not None:
            stmt = stmt.where(_page_key_clause(after))
        stmt = stmt.order_by(CollectionRow.created_at.desc(), CollectionRow.id.desc()).limit(limit)
        return list(self._session.scalars(stmt))

    def lock_document_for_attach(
        self, identity: IdentityContext, document_id: uuid.UUID
    ) -> tuple[uuid.UUID, str] | None:
        """Document ID and lifecycle status under ``FOR SHARE`` when the caller may READ it.

        Association needs document READ only (owner, TENANT or same-tenant admin); document write
        is not required. A PRIVATE document of another user yields None. The collection side is
        checked separately by the caller (manage: owner or same-tenant admin).
        """
        stmt = (
            select(DocumentRow.id, DocumentRow.lifecycle_status)
            .where(DocumentRow.id == document_id, document_read_predicate(identity))
            .with_for_update(read=True)
        )
        row = self._session.execute(stmt).first()
        return None if row is None else (row[0], row[1])

    def insert_membership(
        self, *, tenant_id: str, collection_id: uuid.UUID, document_id: uuid.UUID, added_by: str
    ) -> datetime | None:
        """Insert one membership. Returns ``added_at`` when a row was created, else None."""
        stmt = (
            pg_insert(CollectionDocumentRow)
            .values(
                tenant_id=tenant_id,
                collection_id=collection_id,
                document_id=document_id,
                added_by=added_by,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "collection_id", "document_id"])
            .returning(CollectionDocumentRow.added_at)
        )
        return self._session.execute(stmt).scalar_one_or_none()

    def membership_added_at(
        self, *, tenant_id: str, collection_id: uuid.UUID, document_id: uuid.UUID
    ) -> datetime | None:
        stmt = select(CollectionDocumentRow.added_at).where(
            CollectionDocumentRow.tenant_id == tenant_id,
            CollectionDocumentRow.collection_id == collection_id,
            CollectionDocumentRow.document_id == document_id,
        )
        return self._session.scalars(stmt).first()

    def delete_membership(
        self, *, tenant_id: str, collection_id: uuid.UUID, document_id: uuid.UUID
    ) -> bool:
        stmt = (
            delete(CollectionDocumentRow)
            .where(
                CollectionDocumentRow.tenant_id == tenant_id,
                CollectionDocumentRow.collection_id == collection_id,
                CollectionDocumentRow.document_id == document_id,
            )
            .returning(CollectionDocumentRow.document_id)
        )
        return self._session.execute(stmt).first() is not None
