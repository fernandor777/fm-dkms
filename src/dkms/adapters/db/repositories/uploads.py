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


def _expiry_expression(ttl_hours: int) -> Any:
    # clock_timestamp() + make_interval(hours => :ttl_hours): the replay window end (design 5.2).
    return func.clock_timestamp() + func.make_interval(0, 0, 0, 0, literal(int(ttl_hours)))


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
        key_epoch: int,
        request_hash: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        object_key: str,
        lease_seconds: int,
        content_sha256: str,
        request_body_sha256: str | None,
        ttl_hours: int,
    ) -> LeaseState | None:
        """Insert an IN_PROGRESS reservation for one key epoch unless that epoch exists.

        Returns the new row's token and lease when this statement inserted it, else None. The
        conflict target is the epoch-aware unique key, so a concurrent insert of the same epoch
        makes this return None after it commits. The caller then re-reads the newest row under
        ``FOR UPDATE``. The row records the file digest, the body digest and the replay window end.
        """
        stmt = (
            pg_insert(UploadOperationRow)
            .values(
                id=operation_id,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                endpoint_scope=endpoint_scope,
                idempotency_key=idempotency_key,
                key_epoch=key_epoch,
                request_hash=request_hash,
                status="IN_PROGRESS",
                lease_until=_lease_expression(lease_seconds),
                document_id=document_id,
                version_id=version_id,
                object_key=object_key,
                content_sha256=content_sha256,
                request_body_sha256=request_body_sha256,
                expires_at=_expiry_expression(ttl_hours),
                created_at=func.clock_timestamp(),
                updated_at=func.clock_timestamp(),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    "tenant_id",
                    "actor_user_id",
                    "endpoint_scope",
                    "idempotency_key",
                    "key_epoch",
                ]
            )
        )
        # RETURNING makes "inserted" explicit: a row comes back only when this statement inserted.
        row = self._session.execute(
            stmt.returning(UploadOperationRow.updated_at, UploadOperationRow.lease_until)
        ).first()
        if row is None:
            return None
        return LeaseState(updated_at=row.updated_at, lease_until=row.lease_until)

    def lock_newest_by_key(
        self, *, tenant_id: str, actor_user_id: str, endpoint_scope: str, idempotency_key: str
    ) -> UploadOperationRow | None:
        """The row with the highest key epoch for the key, locked FOR UPDATE (ADR-012 addendum)."""
        stmt = (
            select(UploadOperationRow)
            .where(
                UploadOperationRow.tenant_id == tenant_id,
                UploadOperationRow.actor_user_id == actor_user_id,
                UploadOperationRow.endpoint_scope == endpoint_scope,
                UploadOperationRow.idempotency_key == idempotency_key,
            )
            .order_by(UploadOperationRow.key_epoch.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return self._session.scalars(stmt).first()

    def mark_abandoned(self, *, operation_id: uuid.UUID) -> bool:
        """IN_PROGRESS -> ABANDONED for an epoch whose replay window ended. Caller holds the lock.

        Used only by the epoch rollover in ``UploadProtocol.reserve`` (ADR-012 addendum). The
        identity, key and allocation fields are not touched.
        """
        stmt = (
            update(UploadOperationRow)
            .where(
                UploadOperationRow.id == operation_id,
                UploadOperationRow.status == "IN_PROGRESS",
            )
            .values(status="ABANDONED", updated_at=func.clock_timestamp())
            .returning(UploadOperationRow.id)
        )
        return self._session.execute(stmt).scalar_one_or_none() is not None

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
        """(status, request_hash) of the newest epoch, without a lock, for the pre-checks.

        None when no row exists or the newest row's replay window has ended: an expired key is
        treated as unused, so the request is a fresh one (ADR-012 addendum).
        """
        stmt = select(
            UploadOperationRow.status,
            UploadOperationRow.request_hash,
            UploadOperationRow.expires_at,
        ).where(
            UploadOperationRow.tenant_id == tenant_id,
            UploadOperationRow.actor_user_id == actor_user_id,
            UploadOperationRow.endpoint_scope == endpoint_scope,
            UploadOperationRow.idempotency_key == idempotency_key,
        )
        rows = self._session.execute(
            stmt.order_by(UploadOperationRow.key_epoch.desc()).limit(1)
        ).first()
        if rows is None:
            return None
        if rows.expires_at <= database_now(self._session):
            return None
        return (rows.status, rows.request_hash)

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
