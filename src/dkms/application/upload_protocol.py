"""Shared upload acceptance protocol (plan section 8.1), used by initial upload and version append.

``DocumentService`` (MVP-012, ``POST /v1/documents``) and ``VersionService`` (MVP-013,
``POST /v1/documents/{id}/versions``) both run the same idempotent reservation, object write,
lease refresh and fenced release. This module holds that machinery once. Each caller supplies the
endpoint scope, the allocated document and version IDs, the replay access level and its own final
transaction (``finalize``). The protocol decides no business rule beyond the reservation state.

Transactions, in order:

1. ``reserve``: one transaction. ``INSERT .. ON CONFLICT DO NOTHING`` on the idempotency key, then
   ``SELECT .. FOR UPDATE`` of the winning row. Same key and different request hash is a 409.
   COMMITTED returns the stored result after re-checking current access (``ReplayAccess``). A live
   IN_PROGRESS lease is a 409 with Retry-After. An ABANDONED reservation is a terminal 409
   ``UPLOAD_KEY_ABANDONED`` (ADR 012): the key is never re-allocated. An expired IN_PROGRESS
   reservation is taken over under the row lock, reusing its allocated IDs and object key.
2. ``put_original``: object IO with NO transaction open.
3. ``refresh_lease_if_due``: optional tiny transaction, fenced by the reservation token.
4. ``finalize``: the caller's final transaction, committed once. It starts with ``fence``.

Any failure after step 1 releases the reservation (compare-and-set on the token). A fence loss
(another request owns the reservation now) never releases it.

Imports: no boto3, botocore, FastAPI or ``dkms.api`` (the HTTP mapping lives in the routes).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Literal
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.models import UploadOperationRow
from dkms.adapters.db.repositories import (
    DocumentRepository,
    LeaseState,
    UploadOperationRepository,
    database_now,
)
from dkms.adapters.storage.keys import original_object_key
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain import ValidationError
from dkms.domain.documents import UploadOperationStatus, ValidatedUpload
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus
from dkms.ports.object_store import ObjectStore, StorageConflict, StorageError, StorageUnavailable

LEASE_SECONDS: Final = 15 * 60
DEFAULT_LEASE_REFRESH_MARGIN: Final = timedelta(seconds=60)
logger = logging.getLogger(__name__)

ACCEPTED_STATUS_CODE: Final = 202
IDEMPOTENCY_KEY_HEADER: Final = "Idempotency-Key"
_IDEMPOTENCY_KEY: Final = re.compile(r"[\x21-\x7e]{1,128}")

# Error codes as plain strings. They equal ``dkms.api.errors.ErrorCode`` values; the API layer
# maps them to ProblemError. Importing ErrorCode here would pull FastAPI into the service.
CODE_IDEMPOTENCY_KEY_REUSED: Final = "IDEMPOTENCY_KEY_REUSED"
CODE_UPLOAD_IN_PROGRESS: Final = "UPLOAD_IN_PROGRESS"
CODE_UPLOAD_KEY_ABANDONED: Final = "UPLOAD_KEY_ABANDONED"
CODE_COLLECTION_NOT_FOUND: Final = "COLLECTION_NOT_FOUND"
CODE_COLLECTION_ARCHIVED: Final = "COLLECTION_ARCHIVED"
CODE_DOCUMENT_NOT_FOUND: Final = "DOCUMENT_NOT_FOUND"
CODE_VERSION_CONFLICT: Final = "VERSION_CONFLICT"
CODE_STORAGE_UNAVAILABLE: Final = "STORAGE_UNAVAILABLE"
CODE_INTERNAL_ERROR: Final = "INTERNAL_ERROR"


class UploadError(Exception):
    """Service-level failure with a stable code, HTTP status and sanitized detail."""

    def __init__(
        self,
        code: str,
        status: int,
        detail: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail
        self.headers: dict[str, str] = dict(headers or {})


@dataclass(frozen=True)
class AcceptedUpload:
    """UploadAccepted values plus replay information. ``status_code`` is 202 for every outcome."""

    document_id: UUID
    version_id: UUID
    version_number: int
    job_id: UUID
    index_status: Literal["QUEUED"]
    replayed: bool
    status_code: int = ACCEPTED_STATUS_CODE


@dataclass(frozen=True)
class ServiceHooks:
    """Optional synchronization points. Production leaves them None; tests use them to force
    deterministic interleavings between two requests."""

    after_reserve: Callable[[], None] | None = None
    after_put: Callable[[], None] | None = None


class ReplayAccess(StrEnum):
    """Authorization re-checked when a COMMITTED operation is replayed (plan 8.1)."""

    READ = "READ"  # initial upload: the document must be readable
    WRITE = "WRITE"  # version append: the document must be writable and ACTIVE


@dataclass(frozen=True)
class Reservation:
    operation_id: UUID
    document_id: UUID
    version_id: UUID
    object_key: str
    token: datetime  # the operation's updated_at as last written by this request's lease
    lease_until: datetime


class FenceLost(UploadError):
    """Another request owns the reservation now. The loser must not release it."""


def validate_idempotency_key(value: str) -> None:
    """1..128 printable ASCII characters with no spaces (0x21-0x7E)."""
    if _IDEMPOTENCY_KEY.fullmatch(value) is None:
        raise ValidationError(
            f"{IDEMPOTENCY_KEY_HEADER} must be 1-128 printable ASCII characters without spaces",
            field=IDEMPOTENCY_KEY_HEADER,
        )


def accepted_body(
    document_id: UUID, version_id: UUID, version_number: int, job_id: UUID
) -> dict[str, Any]:
    """202 body exactly as plan 7.3 (UploadAccepted). Stored on the operation row for replay."""
    return {
        "document_id": str(document_id),
        "version_id": str(version_id),
        "version_number": version_number,
        "job_id": str(job_id),
        "index_status": VersionIndexStatus.QUEUED.value,
        "links": {
            "document": f"/v1/documents/{document_id}",
            "processing": f"/v1/documents/{document_id}/processing",
        },
    }


def in_progress_error(remaining: timedelta) -> UploadError:
    seconds = max(1, math.ceil(remaining.total_seconds()))
    return UploadError(
        CODE_UPLOAD_IN_PROGRESS,
        409,
        "An upload with this Idempotency-Key is already in progress.",
        headers={"Retry-After": str(seconds)},
    )


def key_abandoned_error() -> UploadError:
    """Terminal for the key: the reservation was abandoned by reconciliation (ADR 012).

    No Retry-After: retrying the same key can never succeed, so the client must use a new key.
    """
    return UploadError(
        CODE_UPLOAD_KEY_ABANDONED,
        409,
        "This Idempotency-Key belongs to an abandoned upload and cannot be reused. "
        "Use a new Idempotency-Key.",
    )


def key_reused_error() -> UploadError:
    return UploadError(
        CODE_IDEMPOTENCY_KEY_REUSED,
        409,
        "The Idempotency-Key was already used with a different request.",
    )


def internal_error() -> UploadError:
    return UploadError(
        CODE_INTERNAL_ERROR,
        500,
        "An internal error occurred. Contact the operator with the request_id.",
    )


class UploadProtocol:
    """Reservation, object write, lease refresh, fence and release for one service instance."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ObjectStore,
        *,
        lease_refresh_margin: timedelta = DEFAULT_LEASE_REFRESH_MARGIN,
    ) -> None:
        self._uow = UnitOfWork(session_factory)
        self._store = store
        self._lease_refresh_margin = lease_refresh_margin

    def transaction(self) -> AbstractContextManager[Session]:
        """A short ``Session.begin()`` block for the caller's pre-check or final transaction."""
        return self._uow.transaction()

    def run(
        self,
        identity: IdentityContext,
        endpoint_scope: str,
        idempotency_key: str,
        request_hash: str,
        *,
        document_id: UUID,
        version_id: UUID,
        upload: ValidatedUpload,
        access: ReplayAccess,
        hooks: ServiceHooks,
        finalize: Callable[[Reservation], AcceptedUpload],
    ) -> AcceptedUpload:
        """Steps 1-4 of plan 8.1. ``finalize`` runs the caller's final transaction."""
        reserved = self.reserve(
            identity,
            endpoint_scope,
            idempotency_key,
            request_hash,
            document_id=document_id,
            version_id=version_id,
            access=access,
        )
        if isinstance(reserved, AcceptedUpload):
            return reserved
        # The latest reservation carries the token in force; a refresh issues a new one.
        latest = reserved
        try:
            if hooks.after_reserve is not None:
                hooks.after_reserve()
            self.put_original(upload, reserved)
            if hooks.after_put is not None:
                hooks.after_put()
            current = self.refresh_lease_if_due(identity, reserved, access)
            if isinstance(current, AcceptedUpload):
                return current
            latest = current
            return finalize(current)
        except BaseException as exc:
            # Any failure after the reservation releases it so an immediate retry can take over.
            # A fence loss means another request owns the reservation: never touch it.
            if not isinstance(exc, FenceLost):
                self.release_reservation(latest)
            raise

    # ------------------------------------------------------------------ step 1

    def reserve(
        self,
        identity: IdentityContext,
        endpoint_scope: str,
        idempotency_key: str,
        request_hash: str,
        *,
        document_id: UUID,
        version_id: UUID,
        access: ReplayAccess,
    ) -> Reservation | AcceptedUpload:
        operation_id = uuid4()
        object_key = original_object_key(identity.tenant_id, document_id, version_id)
        with self._uow.transaction() as session:
            ops = UploadOperationRepository(session)
            row = None
            # One retry of insert+lock: each statement sees a fresh READ COMMITTED snapshot.
            for _attempt in range(2):
                # The insert's own result is not used: the row ID comparison below decides
                # ownership, which is also correct when a concurrent insert won the race.
                ops.insert_reservation(
                    operation_id=operation_id,
                    tenant_id=identity.tenant_id,
                    actor_user_id=identity.user_id,
                    endpoint_scope=endpoint_scope,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    document_id=document_id,
                    version_id=version_id,
                    object_key=object_key,
                    lease_seconds=LEASE_SECONDS,
                )
                row = ops.lock_by_key(
                    tenant_id=identity.tenant_id,
                    actor_user_id=identity.user_id,
                    endpoint_scope=endpoint_scope,
                    idempotency_key=idempotency_key,
                )
                if row is not None:
                    break
            if row is None:
                raise internal_error()
            # The row is ours exactly when its ID is the one generated for this request.
            inserted = row.id == operation_id
            if row.request_hash != request_hash:
                raise key_reused_error()
            if row.status == UploadOperationStatus.COMMITTED.value:
                return self.replay(session, identity, row, access)
            if inserted:
                return Reservation(
                    operation_id=operation_id,
                    document_id=row.document_id,
                    version_id=row.version_id,
                    object_key=row.object_key,
                    token=row.updated_at,
                    lease_until=_lease_until(row),
                )
            if row.status == UploadOperationStatus.ABANDONED.value:
                # Terminal for this key (ADR 012). Decided after the hash check above, so a
                # different request still gets IDEMPOTENCY_KEY_REUSED. Never re-allocated.
                raise key_abandoned_error()
            if row.status != UploadOperationStatus.IN_PROGRESS.value:
                raise internal_error()
            now = database_now(session)
            lease_until = _lease_until(row)
            if lease_until > now:
                raise in_progress_error(lease_until - now)
            # Expired IN_PROGRESS lease: take over under the row lock, same IDs and key.
            lease = ops.set_lease(operation_id=row.id, lease_seconds=LEASE_SECONDS)
            return Reservation(
                operation_id=row.id,
                document_id=row.document_id,
                version_id=row.version_id,
                object_key=row.object_key,
                token=lease.updated_at,
                lease_until=lease.lease_until,
            )

    # ------------------------------------------------------------------ step 2

    def put_original(self, upload: ValidatedUpload, reserved: Reservation) -> None:
        """Object IO. Called with no database connection checked out by this request."""
        try:
            with upload.local_path.open("rb") as stream:
                self._store.put_stream(
                    reserved.object_key,
                    stream,
                    size_bytes=upload.size_bytes,
                    sha256=upload.sha256,
                    content_type=upload.mime_type,
                )
        except OSError:
            logger.error("upload source unreadable operation_id=%s", reserved.operation_id)
            raise internal_error() from None
        except StorageConflict:
            # Same object key with different bytes is an invariant violation, not a client
            # replay. Never reported as a key conflict, and never logged with the key.
            logger.error("object conflict at reserved key operation_id=%s", reserved.operation_id)
            raise internal_error() from None
        except StorageUnavailable:
            raise UploadError(
                CODE_STORAGE_UNAVAILABLE,
                503,
                "Original storage is temporarily unavailable. Retry with the same Idempotency-Key.",
            ) from None
        except StorageError:
            raise internal_error() from None

    # ------------------------------------------------------------------ step 3

    def refresh_lease_if_due(
        self, identity: IdentityContext, reserved: Reservation, access: ReplayAccess
    ) -> Reservation | AcceptedUpload:
        with self._uow.transaction() as session:
            if database_now(session) <= reserved.lease_until - self._lease_refresh_margin:
                return reserved
            replay = self.fence(session, identity, reserved, access)
            if replay is not None:
                return replay
            lease = UploadOperationRepository(session).set_lease(
                operation_id=reserved.operation_id, lease_seconds=LEASE_SECONDS
            )
            return _with_lease(reserved, lease)

    # ------------------------------------------------------------------ helpers

    def fence(
        self,
        session: Session,
        identity: IdentityContext,
        reserved: Reservation,
        access: ReplayAccess,
    ) -> AcceptedUpload | None:
        """Lock the operation row (first lock of every final transaction) and decide.

        None means this request still owns the reservation. COMMITTED (another request finished)
        returns the stored replay. A takeover or a changed token by another request raises
        UPLOAD_IN_PROGRESS; an ABANDONED row raises UPLOAD_KEY_ABANDONED. Either way this request
        must not publish.
        """
        row = UploadOperationRepository(session).lock_by_id(
            tenant_id=identity.tenant_id, operation_id=reserved.operation_id
        )
        if row is None:
            raise internal_error()
        if row.status == UploadOperationStatus.COMMITTED.value:
            return self.replay(session, identity, row, access)
        if row.status == UploadOperationStatus.ABANDONED.value:
            # Reconciliation abandoned this reservation (ADR 012): terminal, never a retry hint.
            abandoned = key_abandoned_error()
            raise FenceLost(abandoned.code, abandoned.status, abandoned.detail)
        if (
            row.status != UploadOperationStatus.IN_PROGRESS.value
            or row.updated_at != reserved.token
        ):
            now = database_now(session)
            remaining = max(timedelta(0), _lease_until(row) - now)
            lost = in_progress_error(remaining)
            raise FenceLost(lost.code, lost.status, lost.detail, headers=lost.headers)
        return None

    def release_reservation(self, reserved: Reservation) -> None:
        """Expire this request's own reservation so a retry takes it over. Never raises.

        Compare-and-set on the status and the fencing token. A failure is logged by exception
        type only, and the original error is what the caller sees.
        """
        try:
            with self._uow.transaction() as session:
                released = UploadOperationRepository(session).release_lease(
                    operation_id=reserved.operation_id, token=reserved.token
                )
            if not released:
                logger.info(
                    "reservation not released: owned by another request or committed "
                    "operation_id=%s",
                    reserved.operation_id,
                )
        except Exception as exc:
            logger.error(
                "could not release reservation operation_id=%s error=%s",
                reserved.operation_id,
                type(exc).__name__,
            )

    def replay(
        self,
        session: Session,
        identity: IdentityContext,
        row: UploadOperationRow,
        access: ReplayAccess,
    ) -> AcceptedUpload:
        """Return the stored 202 after re-checking the caller's current access to the document.

        A document the caller can no longer access (or, for WRITE, that is archived) is the same
        uniform 404 as a missing one. The stored body is never returned to an unauthorized caller.
        """
        body = row.result_body
        if body is None or row.result_status is None:
            raise internal_error()
        document_id = UUID(str(body["document_id"]))
        if document_id != row.document_id:
            raise internal_error()
        docs = DocumentRepository(session)
        allowed = (
            docs.is_writable(identity, document_id)
            if access is ReplayAccess.WRITE
            else docs.is_readable(identity, document_id)
        )
        if not allowed:
            raise UploadError(CODE_DOCUMENT_NOT_FOUND, 404, "The requested document was not found.")
        return AcceptedUpload(
            document_id=document_id,
            version_id=UUID(str(body["version_id"])),
            version_number=int(str(body["version_number"])),
            job_id=UUID(str(body["job_id"])),
            index_status="QUEUED",
            replayed=True,
            status_code=row.result_status,
        )


def _lease_until(row: UploadOperationRow) -> datetime:
    if row.lease_until is None:
        raise internal_error()
    return row.lease_until


def _with_lease(reserved: Reservation, lease: LeaseState) -> Reservation:
    return replace(reserved, token=lease.updated_at, lease_until=lease.lease_until)
