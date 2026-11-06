"""upload_operations access: reservation, locking, lease fencing and the committed result."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from dkms.adapters.db.models import UploadOperationRow


@dataclass(frozen=True)
class LeaseState:
    """Fencing token (``updated_at``) and expiry as written by the database clock."""

    updated_at: datetime
    lease_until: datetime


def database_now(session: Session) -> datetime:
    """The PostgreSQL wall clock (``clock_timestamp``). All lease decisions use it."""
    now: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
    return now


def _lease_expression(lease_seconds: int) -> Any:
    # clock_timestamp() + make_interval(secs => :lease_seconds), as in plan 8.2.
    return func.clock_timestamp() + func.make_interval(
        0, 0, 0, 0, 0, 0, literal(float(lease_seconds))
    )


class UploadOperationRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def insert_reservation(
        self,
        *,
        operation_id: uuid.UUID,
        tenant_id: str,
        actor_user_id: str,
        endpoint_scope: str,
        idempotency_key: str,
        request_hash: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        object_key: str,
        lease_seconds: int,
    ) -> bool:
        """Insert an IN_PROGRESS reservation unless the key exists. True when inserted.

        ``ON CONFLICT DO NOTHING`` waits for a concurrent uncommitted insert of the same key and
        then reports zero rows, so the caller re-selects the winning row under ``FOR UPDATE``.
        """
        stmt = (
            pg_insert(UploadOperationRow)
            .values(
                id=operation_id,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                endpoint_scope=endpoint_scope,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                status="IN_PROGRESS",
                lease_until=_lease_expression(lease_seconds),
                document_id=document_id,
                version_id=version_id,
                object_key=object_key,
                created_at=func.clock_timestamp(),
                updated_at=func.clock_timestamp(),
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "actor_user_id", "endpoint_scope", "idempotency_key"]
            )
        )
        # RETURNING makes "inserted" explicit: a row comes back only when this statement inserted.
        inserted_id = self._session.execute(
            stmt.returning(UploadOperationRow.id)
        ).scalar_one_or_none()
        return inserted_id is not None

    def lock_by_key(
        self, *, tenant_id: str, actor_user_id: str, endpoint_scope: str, idempotency_key: str
    ) -> UploadOperationRow | None:
        stmt = (
            select(UploadOperationRow)
            .where(
                UploadOperationRow.tenant_id == tenant_id,
                UploadOperationRow.actor_user_id == actor_user_id,
                UploadOperationRow.endpoint_scope == endpoint_scope,
                UploadOperationRow.idempotency_key == idempotency_key,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return self._session.scalars(stmt).first()

    def lock_by_id(self, *, tenant_id: str, operation_id: uuid.UUID) -> UploadOperationRow | None:
        stmt = (
            select(UploadOperationRow)
            .where(
                UploadOperationRow.id == operation_id,
                UploadOperationRow.tenant_id == tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return self._session.scalars(stmt).first()

    def find_status_and_hash(
        self, *, tenant_id: str, actor_user_id: str, endpoint_scope: str, idempotency_key: str
    ) -> tuple[str, str] | None:
        """(status, request_hash) without a lock, for the pre-check. None when no row exists."""
        stmt = select(UploadOperationRow.status, UploadOperationRow.request_hash).where(
            UploadOperationRow.tenant_id == tenant_id,
            UploadOperationRow.actor_user_id == actor_user_id,
            UploadOperationRow.endpoint_scope == endpoint_scope,
            UploadOperationRow.idempotency_key == idempotency_key,
        )
        row = self._session.execute(stmt).first()
        return None if row is None else (row.status, row.request_hash)

    def release_lease(self, *, operation_id: uuid.UUID, token: datetime) -> bool:
        """Compare-and-set release of this request's own reservation. True when it matched.

        Only an IN_PROGRESS row whose ``updated_at`` still equals ``token`` is touched, so a
        request never releases a lease that another request has since taken over or committed.
        Expiring the lease (lease_until = now) lets the next same-key request take it over.
        """
        stmt = (
            update(UploadOperationRow)
            .where(
                UploadOperationRow.id == operation_id,
                UploadOperationRow.status == "IN_PROGRESS",
                UploadOperationRow.updated_at == token,
            )
            .values(lease_until=func.clock_timestamp(), updated_at=func.clock_timestamp())
            .returning(UploadOperationRow.id)
        )
        return self._session.execute(stmt).scalar_one_or_none() is not None

    def set_lease(self, *, operation_id: uuid.UUID, lease_seconds: int) -> LeaseState:
        """Take over or extend an IN_PROGRESS reservation. Caller must hold the row lock."""
        stmt = (
            update(UploadOperationRow)
            .where(UploadOperationRow.id == operation_id)
            .values(
                status="IN_PROGRESS",
                lease_until=_lease_expression(lease_seconds),
                updated_at=func.clock_timestamp(),
            )
            .returning(UploadOperationRow.updated_at, UploadOperationRow.lease_until)
        )
        row = self._session.execute(stmt).one()
        return LeaseState(updated_at=row.updated_at, lease_until=row.lease_until)

    def mark_committed(
        self, *, operation_id: uuid.UUID, result_status: int, result_body: dict[str, Any]
    ) -> None:
        stmt = (
            update(UploadOperationRow)
            .where(UploadOperationRow.id == operation_id)
            .values(
                status="COMMITTED",
                result_status=result_status,
                result_body=result_body,
                updated_at=func.clock_timestamp(),
            )
        )
        self._session.execute(stmt)
