"""Initial document acceptance: plan section 8.1 algorithm, MVP-012a service layer.

Sequence (no HTTP here; MVP-012b adds the route and maps ``UploadError`` to problem+json):

0. Read-only transaction: unless the key already holds a COMMITTED result, every requested
   collection must exist in the tenant, be manageable by the caller (owner or same-tenant admin)
   and be ACTIVE. Nothing is reserved or written before this passes.
1. Reservation transaction: ``INSERT .. ON CONFLICT DO NOTHING`` on the idempotency key, then
   ``SELECT .. FOR UPDATE`` of the winning row. Same key and different request hash is a 409.
   COMMITTED returns the stored result after re-checking current document read access. A live
   IN_PROGRESS lease is a 409 with Retry-After. An expired or ABANDONED reservation is taken over
   under the row lock, reusing its allocated IDs and object key.
2. Object write with NO transaction open: ``put_stream`` to the reserved, deterministic key.
3. Optional lease refresh (tiny transaction, fenced by the reservation token) when the write took
   close to the lease deadline.
4. Final transaction, committed once: fence on the locked operation row, lock the requested
   collections in ascending UUID order and re-check them, then insert the document, version 1,
   references, memberships, the PENDING index job, the audit event, move the current pointer and
   store the 202 body on the operation row.

Any failure before step 4 commits no metadata. A failure inside step 4 rolls the whole
transaction back and leaves the reserved IN_PROGRESS operation and its object for a retry with
the same key, which reuses the same IDs.

Imports: no boto3, botocore, FastAPI or ``dkms.api`` (the HTTP error mapping is in the route).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.models import UploadOperationRow
from dkms.adapters.db.repositories import (
    AuditRepository,
    CollectionRepository,
    DocumentRepository,
    JobRepository,
    LeaseState,
    UploadOperationRepository,
    database_now,
)
from dkms.adapters.db.repositories.collections import lock_order
from dkms.adapters.storage.keys import original_object_key
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.domain import ValidationError
from dkms.domain.collections import CollectionStatus
from dkms.domain.documents import (
    CreateDocumentCommand,
    UploadOperationStatus,
    ValidatedUpload,
    validate_create_document,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus
from dkms.ports.object_store import ObjectStore, StorageConflict, StorageError, StorageUnavailable

logger = logging.getLogger(__name__)

ENDPOINT_SCOPE: Final = "POST /v1/documents"
LEASE_SECONDS: Final = 15 * 60
DEFAULT_LEASE_REFRESH_MARGIN: Final = timedelta(seconds=60)
ACCEPTED_STATUS_CODE: Final = 202
IDEMPOTENCY_KEY_HEADER: Final = "Idempotency-Key"
_IDEMPOTENCY_KEY: Final = re.compile(r"[\x21-\x7e]{1,128}")

# Error codes as plain strings. They equal ``dkms.api.errors.ErrorCode`` values; the API layer
# maps them to ProblemError. Importing ErrorCode here would pull FastAPI into the service.
CODE_IDEMPOTENCY_KEY_REUSED: Final = "IDEMPOTENCY_KEY_REUSED"
CODE_UPLOAD_IN_PROGRESS: Final = "UPLOAD_IN_PROGRESS"
CODE_COLLECTION_NOT_FOUND: Final = "COLLECTION_NOT_FOUND"
CODE_COLLECTION_ARCHIVED: Final = "COLLECTION_ARCHIVED"
CODE_DOCUMENT_NOT_FOUND: Final = "DOCUMENT_NOT_FOUND"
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


@dataclass(frozen=True)
class _Reservation:
    operation_id: UUID
    document_id: UUID
    version_id: UUID
    object_key: str
    token: datetime  # the operation's updated_at as last written by this request's lease
    lease_until: datetime


def validate_idempotency_key(value: str) -> None:
    """1..128 printable ASCII characters with no spaces (0x21-0x7E)."""
    if _IDEMPOTENCY_KEY.fullmatch(value) is None:
        raise ValidationError(
            f"{IDEMPOTENCY_KEY_HEADER} must be 1-128 printable ASCII characters without spaces",
            field=IDEMPOTENCY_KEY_HEADER,
        )


def compute_request_hash(command: CreateDocumentCommand, upload: ValidatedUpload) -> str:
    """SHA-256 of canonical JSON for the create request (plan 8.1).

    Set-valued fields are normalized (sorted, unique). The caller identity is not hashed: it is
    part of the idempotency binding (tenant, actor, scope, key). Display filename is included;
    the server-generated object key is not a request input.
    """
    references = sorted(
        {(ref.ref_type, ref.ref_id, ref.relation_kind) for ref in command.references}
    )
    payload: dict[str, Any] = {
        "scope": ENDPOINT_SCOPE,
        "title": command.title,
        "description": command.description,
        "doc_type": command.doc_type,
        "language": command.language,
        "visibility": command.visibility,
        "metadata": command.metadata,
        "references": [
            {"ref_type": ref_type, "ref_id": ref_id, "relation_kind": relation_kind}
            for ref_type, ref_id, relation_kind in references
        ],
        "collection_ids": sorted({str(value) for value in command.collection_ids}),
        "source_client": command.source_client,
        "file": {
            "sha256": upload.sha256,
            "size_bytes": upload.size_bytes,
            "mime_type": upload.mime_type,
            "filename": upload.original_filename,
        },
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _require_usable_collections(requested: Sequence[UUID], statuses: Mapping[UUID, str]) -> None:
    """Missing, foreign and not-owned IDs share one body (no existence leak). Archived is 409."""
    if any(collection_id not in statuses for collection_id in requested):
        raise UploadError(CODE_COLLECTION_NOT_FOUND, 404, "One or more collections were not found.")
    if any(statuses[c] != CollectionStatus.ACTIVE.value for c in requested):
        raise UploadError(CODE_COLLECTION_ARCHIVED, 409, "A requested collection is archived.")


def _in_progress(remaining: timedelta) -> UploadError:
    seconds = max(1, math.ceil(remaining.total_seconds()))
    return UploadError(
        CODE_UPLOAD_IN_PROGRESS,
        409,
        "An upload with this Idempotency-Key is already in progress.",
        headers={"Retry-After": str(seconds)},
    )


def _accepted_body(document_id: UUID, version_id: UUID, job_id: UUID) -> dict[str, Any]:
    """202 body exactly as plan 7.3 (UploadAccepted)."""
    return {
        "document_id": str(document_id),
        "version_id": str(version_id),
        "version_number": 1,
        "job_id": str(job_id),
        "index_status": VersionIndexStatus.QUEUED.value,
        "links": {
            "document": f"/v1/documents/{document_id}",
            "processing": f"/v1/documents/{document_id}/processing",
        },
    }


class _FenceLost(UploadError):
    """Another request owns the reservation now. The loser must not release it."""


class DocumentService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ObjectStore,
        settings: Settings,
        *,
        hooks: ServiceHooks | None = None,
        lease_refresh_margin: timedelta = DEFAULT_LEASE_REFRESH_MARGIN,
    ) -> None:
        self._uow = UnitOfWork(session_factory)
        self._store = store
        self._settings = settings
        self._hooks = hooks or ServiceHooks()
        self._lease_refresh_margin = lease_refresh_margin
        self._pipeline_fingerprint = compute_pipeline_fingerprint(settings)

    def accept_initial_upload(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
    ) -> AcceptedUpload:
        validate_idempotency_key(idempotency_key)
        validate_create_document(command, metadata_max_bytes=self._settings.metadata_max_bytes)
        request_hash = compute_request_hash(command, upload)
        collection_ids = lock_order(command.collection_ids)

        self._precheck(identity, idempotency_key, request_hash, collection_ids)

        reserved = self._reserve(identity, idempotency_key, request_hash)
        if isinstance(reserved, AcceptedUpload):
            return reserved
        try:
            if self._hooks.after_reserve is not None:
                self._hooks.after_reserve()
            self._put_original(upload, reserved)
            if self._hooks.after_put is not None:
                self._hooks.after_put()
            current = self._refresh_lease_if_due(identity, reserved)
            if isinstance(current, AcceptedUpload):
                return current
            return self._finalize(identity, command, upload, current, collection_ids)
        except BaseException as exc:
            # Any failure after the reservation releases it so an immediate retry can take over.
            # A fence loss means another request owns the reservation: never touch it.
            if not isinstance(exc, _FenceLost):
                self._release_reservation(reserved)
            raise

    # ------------------------------------------------------------------ step 0

    def _precheck(
        self,
        identity: IdentityContext,
        idempotency_key: str,
        request_hash: str,
        collection_ids: tuple[UUID, ...],
    ) -> None:
        """Key reuse is decided first; collections are evaluated only for a non-replay."""
        with self._uow.transaction() as session:
            existing = UploadOperationRepository(session).find_status_and_hash(
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                endpoint_scope=ENDPOINT_SCOPE,
                idempotency_key=idempotency_key,
            )
            if existing is not None and existing[1] != request_hash:
                raise UploadError(
                    CODE_IDEMPOTENCY_KEY_REUSED,
                    409,
                    "The Idempotency-Key was already used with a different request.",
                )
            if not collection_ids:
                return
            if existing is not None and existing[0] == UploadOperationStatus.COMMITTED.value:
                # A replay returns the stored result; collections are not re-evaluated.
                return
            statuses = CollectionRepository(session).manageable_statuses(
                identity, collection_ids, lock=False
            )
            _require_usable_collections(collection_ids, statuses)

    # ------------------------------------------------------------------ step 1

    def _reserve(
        self,
        identity: IdentityContext,
        idempotency_key: str,
        request_hash: str,
    ) -> _Reservation | AcceptedUpload:
        operation_id = uuid4()
        document_id = uuid4()
        version_id = uuid4()
        object_key = original_object_key(identity.tenant_id, document_id, version_id)
        with self._uow.transaction() as session:
            ops = UploadOperationRepository(session)
            inserted = False
            row = None
            # One retry of insert+lock: each statement sees a fresh READ COMMITTED snapshot.
            for _attempt in range(2):
                inserted = ops.insert_reservation(
                    operation_id=operation_id,
                    tenant_id=identity.tenant_id,
                    actor_user_id=identity.user_id,
                    endpoint_scope=ENDPOINT_SCOPE,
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
                    endpoint_scope=ENDPOINT_SCOPE,
                    idempotency_key=idempotency_key,
                )
                if row is not None:
                    break
            if row is None:
                raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail())
            # The row is ours exactly when its ID is the one generated for this request.
            inserted = row.id == operation_id
            if row.request_hash != request_hash:
                raise UploadError(
                    CODE_IDEMPOTENCY_KEY_REUSED,
                    409,
                    "The Idempotency-Key was already used with a different request.",
                )
            if row.status == UploadOperationStatus.COMMITTED.value:
                return self._replay(session, identity, row)
            if inserted:
                return _Reservation(
                    operation_id=operation_id,
                    document_id=document_id,
                    version_id=version_id,
                    object_key=object_key,
                    token=row.updated_at,
                    lease_until=_lease_until(row),
                )
            if row.status not in (
                UploadOperationStatus.IN_PROGRESS.value,
                UploadOperationStatus.ABANDONED.value,
            ):
                raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail())
            now = database_now(session)
            lease_until = _lease_until(row)
            if row.status == UploadOperationStatus.IN_PROGRESS.value and lease_until > now:
                raise _in_progress(lease_until - now)
            # Expired lease or ABANDONED: take over under the row lock, same IDs and key.
            lease = ops.set_lease(operation_id=row.id, lease_seconds=LEASE_SECONDS)
            return _Reservation(
                operation_id=row.id,
                document_id=row.document_id,
                version_id=row.version_id,
                object_key=row.object_key,
                token=lease.updated_at,
                lease_until=lease.lease_until,
            )

    # ------------------------------------------------------------------ step 2

    def _put_original(self, upload: ValidatedUpload, reserved: _Reservation) -> None:
        """Object IO. Called with no database connection checked out by this service."""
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
            raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail()) from None
        except StorageConflict:
            # Same object key with different bytes is an invariant violation, not a client
            # replay. Never reported as a key conflict, and never logged with the key.
            logger.error("object conflict at reserved key operation_id=%s", reserved.operation_id)
            raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail()) from None
        except StorageUnavailable:
            raise UploadError(
                CODE_STORAGE_UNAVAILABLE,
                503,
                "Original storage is temporarily unavailable. Retry with the same Idempotency-Key.",
            ) from None
        except StorageError:
            raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail()) from None

    # ------------------------------------------------------------------ step 3

    def _refresh_lease_if_due(
        self, identity: IdentityContext, reserved: _Reservation
    ) -> _Reservation | AcceptedUpload:
        with self._uow.transaction() as session:
            if database_now(session) <= reserved.lease_until - self._lease_refresh_margin:
                return reserved
            replay = self._fence(session, identity, reserved)
            if replay is not None:
                return replay
            lease = UploadOperationRepository(session).set_lease(
                operation_id=reserved.operation_id, lease_seconds=LEASE_SECONDS
            )
            return _with_lease(reserved, lease)

    # ------------------------------------------------------------------ step 4

    def _finalize(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        reserved: _Reservation,
        collection_ids: tuple[UUID, ...],
    ) -> AcceptedUpload:
        job_id = uuid4()
        with self._uow.transaction() as session:
            replay = self._fence(session, identity, reserved)
            if replay is not None:
                return replay

            statuses = CollectionRepository(session).manageable_statuses(
                identity, collection_ids, lock=True
            )
            _require_usable_collections(collection_ids, statuses)

            DocumentRepository(session).insert_document(
                document_id=reserved.document_id,
                tenant_id=identity.tenant_id,
                owner_user_id=identity.user_id,
                title=command.title,
                description=command.description,
                doc_type=command.doc_type,
                language=command.language,
                metadata=command.metadata,
                visibility=command.visibility,
                created_by=identity.user_id,
            )
            DocumentRepository(session).insert_version(
                version_id=reserved.version_id,
                tenant_id=identity.tenant_id,
                document_id=reserved.document_id,
                version_number=1,
                object_key=reserved.object_key,
                sha256=upload.sha256,
                size_bytes=upload.size_bytes,
                mime_type=upload.mime_type,
                original_filename=upload.original_filename,
                source_client=command.source_client,
                index_status=VersionIndexStatus.QUEUED.value,
                created_by=identity.user_id,
            )
            DocumentRepository(session).set_current_version(
                tenant_id=identity.tenant_id,
                document_id=reserved.document_id,
                version_id=reserved.version_id,
            )
            DocumentRepository(session).insert_references(
                tenant_id=identity.tenant_id,
                document_id=reserved.document_id,
                references=command.references,
            )
            CollectionRepository(session).attach(
                tenant_id=identity.tenant_id,
                document_id=reserved.document_id,
                collection_ids=collection_ids,
                added_by=identity.user_id,
            )
            JobRepository(session).insert_pending_index_job(
                job_id=job_id,
                tenant_id=identity.tenant_id,
                document_id=reserved.document_id,
                version_id=reserved.version_id,
                pipeline_fingerprint=self._pipeline_fingerprint,
                run_key=reserved.operation_id,
                max_attempts=self._settings.worker_max_attempts,
            )
            AuditRepository(session).insert(
                event_id=uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action="DOCUMENT_CREATED",
                outcome="SUCCESS",
                document_id=reserved.document_id,
                document_version_id=reserved.version_id,
                collection_id=None,
                metadata={
                    "version_id": str(reserved.version_id),
                    "job_id": str(job_id),
                    "collection_count": len(collection_ids),
                },
            )
            body = _accepted_body(reserved.document_id, reserved.version_id, job_id)
            UploadOperationRepository(session).mark_committed(
                operation_id=reserved.operation_id,
                result_status=ACCEPTED_STATUS_CODE,
                result_body=body,
            )
        return AcceptedUpload(
            document_id=reserved.document_id,
            version_id=reserved.version_id,
            version_number=1,
            job_id=job_id,
            index_status="QUEUED",
            replayed=False,
        )

    # ------------------------------------------------------------------ helpers

    def _fence(
        self,
        session: Session,
        identity: IdentityContext,
        reserved: _Reservation,
    ) -> AcceptedUpload | None:
        """Lock the operation row and decide. None means this request still owns the reservation.

        COMMITTED (another request finished) returns the stored replay. A takeover or a changed
        token by another request raises UPLOAD_IN_PROGRESS; this request must not publish.
        """
        row = UploadOperationRepository(session).lock_by_id(
            tenant_id=identity.tenant_id, operation_id=reserved.operation_id
        )
        if row is None:
            raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail())
        if row.status == UploadOperationStatus.COMMITTED.value:
            return self._replay(session, identity, row)
        if (
            row.status != UploadOperationStatus.IN_PROGRESS.value
            or row.updated_at != reserved.token
        ):
            now = database_now(session)
            remaining = max(timedelta(0), _lease_until(row) - now)
            lost = _in_progress(remaining)
            raise _FenceLost(lost.code, lost.status, lost.detail, headers=lost.headers)
        return None

    def _release_reservation(self, reserved: _Reservation) -> None:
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

    def _replay(
        self,
        session: Session,
        identity: IdentityContext,
        row: UploadOperationRow,
    ) -> AcceptedUpload:
        """Return the stored 202 after re-checking that the caller can still read the document."""
        body = row.result_body
        if body is None or row.result_status is None:
            raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail())
        document_id = UUID(str(body["document_id"]))
        if document_id != row.document_id:
            raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail())
        if not DocumentRepository(session).is_readable(identity, document_id):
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
        raise UploadError(CODE_INTERNAL_ERROR, 500, _internal_detail())
    return row.lease_until


def _with_lease(reserved: _Reservation, lease: LeaseState) -> _Reservation:
    return replace(reserved, token=lease.updated_at, lease_until=lease.lease_until)


def _internal_detail() -> str:
    return "An internal error occurred. Contact the operator with the request_id."
