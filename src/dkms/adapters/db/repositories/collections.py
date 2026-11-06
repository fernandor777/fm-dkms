"""Collection authorization reads for upload attachment (plan 5.1, 8.1)."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from dkms.adapters.db.models import CollectionDocumentRow, CollectionRow
from dkms.adapters.db.scope import collection_owner_predicate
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
