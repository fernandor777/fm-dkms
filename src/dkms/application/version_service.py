"""Immutable version append: plan section 8.1 for ``POST /v1/documents/{id}/versions`` (MVP-013).

Sequence (no HTTP here; the route maps ``UploadError`` to problem+json):

0. Pre-check, one short read transaction, before anything is reserved:
   - a different request hash under the same key is ``IDEMPOTENCY_KEY_REUSED`` 409;
   - a COMMITTED operation skips every other check and goes to the replay (step 1), which still
     re-authorizes the caller's current write access. The expected version is NOT evaluated here,
     so an idempotent replay wins over a now-stale precondition;
   - otherwise the document must be writable by the caller (owner or same-tenant admin, ACTIVE),
     else the uniform 404 ``DOCUMENT_NOT_FOUND``. Nothing is reserved for it.
1-3. The shared protocol (``dkms.application.upload_protocol``): reservation, object write with NO
   transaction open, optional lease refresh, release on any failure.
4. Final transaction, committed once, lock order fixed:
   (a) the ``upload_operations`` row ``FOR UPDATE`` (fence / replay);
   (b) the document row ``FOR UPDATE`` with the write predicate and ACTIVE (re-authorized inside
       the lock; missing or denied is the uniform 404);
   (c) ``documents.current_version_id == expected_current_version_id`` else ``VERSION_CONFLICT``
       409. The lease is released like any other pre-commit failure, and the object remains for
       reconciliation;
   (d) next version number = max(version_number) + 1 for the document, computed under the lock
       (the unique ``(document_id, version_number)`` constraint is only a backstop);
   (e) insert ``document_versions`` (QUEUED, created_by = caller, source_client);
   (f) ``documents.current_version_id`` moves, ``row_revision`` increments. ``search_version_id``
       is never touched;
   (g) insert the PENDING ``INDEX_VERSION`` job (run_key = operation ID);
   (h) audit ``VERSION_APPENDED``;
   (i) mark the operation COMMITTED with the 202 body.

Existing versions, the previous object, collection memberships and the search pointer are never
written. No document lock is held during object IO.

Imports: no boto3, botocore, FastAPI or ``dkms.api``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import (
    AuditRepository,
    DocumentRepository,
    JobRepository,
    UploadOperationRepository,
)
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.application.upload_protocol import (
    ACCEPTED_STATUS_CODE,
    CODE_DOCUMENT_NOT_FOUND,
    CODE_VERSION_CONFLICT,
    DEFAULT_LEASE_REFRESH_MARGIN,
    AcceptedUpload,
    ReplayAccess,
    Reservation,
    ServiceHooks,
    UploadError,
    UploadProtocol,
    accepted_body,
    key_reused_error,
    validate_idempotency_key,
)
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.documents import (
    NewVersionCommand,
    UploadOperationStatus,
    ValidatedUpload,
    validate_new_version,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus
from dkms.ports.object_store import ObjectStore

__all__ = [
    "VersionService",
    "compute_version_request_hash",
    "version_endpoint_scope",
]

_SCOPE_TEMPLATE: Final = "POST /v1/documents/{document_id}/versions"
_CONFLICT_DETAIL: Final = (
    "The document's current version is not the expected version. Reload the document and retry."
)


def version_endpoint_scope(document_id: UUID) -> str:
    """Idempotency scope for one target document: the document is part of the key binding."""
    return _SCOPE_TEMPLATE.format(document_id=document_id)


def compute_version_request_hash(
    document_id: UUID, command: NewVersionCommand, upload: ValidatedUpload
) -> str:
    """SHA-256 of canonical JSON for an append (plan 8.1).

    Covers the scope (which carries the target document), the expected current version, the
    source client and the file ``{sha256, size_bytes, mime_type, filename}``. Identity is not
    hashed; it is part of the key binding (tenant, actor, scope, key).
    """
    payload = {
        "scope": version_endpoint_scope(document_id),
        "expected_current_version_id": str(command.expected_current_version_id),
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


def _document_not_found() -> UploadError:
    """The one body for missing, foreign-tenant, not-writable and archived documents."""
    return UploadError(CODE_DOCUMENT_NOT_FOUND, 404, "The requested document was not found.")


class VersionService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ObjectStore,
        settings: Settings,
        *,
        hooks: ServiceHooks | None = None,
        lease_refresh_margin: timedelta = DEFAULT_LEASE_REFRESH_MARGIN,
    ) -> None:
        self._protocol = UploadProtocol(
            session_factory,
            store,
            lease_refresh_margin=lease_refresh_margin,
            idempotency_ttl_hours=settings.idempotency_ttl_hours,
        )
        self._settings = settings
        self._hooks = hooks or ServiceHooks()
        self._pipeline_fingerprint = compute_pipeline_fingerprint(settings)

    def append_version(
        self,
        identity: IdentityContext,
        document_id: UUID,
        command: NewVersionCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload:
        """``claimed_sha256``: the Content-Digest sha-256 of the request, or None (S11-013c)."""
        validate_idempotency_key(idempotency_key)
        validate_new_version(command)
        scope = version_endpoint_scope(document_id)
        request_hash = compute_version_request_hash(document_id, command, upload)

        self._precheck(identity, document_id, command, scope, idempotency_key, request_hash)

        return self._protocol.run(
            identity,
            scope,
            idempotency_key,
            request_hash,
            document_id=document_id,
            version_id=uuid4(),
            upload=upload,
            access=ReplayAccess.WRITE,
            hooks=self._hooks,
            finalize=lambda reserved: self._finalize(
                identity, document_id, command, upload, reserved
            ),
            claimed_sha256=claimed_sha256,
        )

    # ------------------------------------------------------------------ step 0

    def authorize_target(
        self, identity: IdentityContext, document_id: UUID, idempotency_key: str
    ) -> None:
        """Route-level check before the body is read: the uniform 404 for an unwritable document.

        A key whose operation is already COMMITTED for this document skips the check here, because
        the replay itself re-checks write access before it returns the stored result (so a
        replayed request is never answered 404 by mistake, and never answered 202 without access).
        """
        scope = version_endpoint_scope(document_id)
        with self._protocol.transaction() as session:
            existing = UploadOperationRepository(session).find_status_and_hash(
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                endpoint_scope=scope,
                idempotency_key=idempotency_key,
            )
            if existing is not None and existing[0] == UploadOperationStatus.COMMITTED.value:
                return
            if not DocumentRepository(session).is_writable(identity, document_id):
                raise _document_not_found()

    # ------------------------------------------------------------------ step 0

    def _precheck(
        self,
        identity: IdentityContext,
        document_id: UUID,
        command: NewVersionCommand,
        scope: str,
        idempotency_key: str,
        request_hash: str,
    ) -> None:
        """Fail-fast checks before any reservation. The final transaction stays authoritative."""
        with self._protocol.transaction() as session:
            existing = UploadOperationRepository(session).find_status_and_hash(
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                endpoint_scope=scope,
                idempotency_key=idempotency_key,
            )
            if existing is not None and existing[1] != request_hash:
                raise key_reused_error()
            if existing is not None and existing[0] == UploadOperationStatus.COMMITTED.value:
                # Replay: reserve() returns the stored result after re-checking write access.
                return
            document = DocumentRepository(session).find_writable(identity, document_id)
            if document is None:
                raise _document_not_found()
            # Cheap stale-pointer check: no object is written and no lease is reserved for a
            # request that the current pointer already contradicts. A race that moves the
            # pointer after this read is still caught by the locked check in the final tx.
            if document.current_version_id != command.expected_current_version_id:
                raise UploadError(CODE_VERSION_CONFLICT, 409, _CONFLICT_DETAIL)

    # ------------------------------------------------------------------ step 4

    def _finalize(
        self,
        identity: IdentityContext,
        document_id: UUID,
        command: NewVersionCommand,
        upload: ValidatedUpload,
        reserved: Reservation,
    ) -> AcceptedUpload:
        job_id = uuid4()
        with self._protocol.transaction() as session:
            # (a) operation row first: fence, or replay a result another request committed.
            replay = self._protocol.fence(session, identity, reserved, ReplayAccess.WRITE)
            if replay is not None:
                return replay

            # (b) document row, with the write predicate and ACTIVE, locked and re-read.
            docs = DocumentRepository(session)
            document = docs.lock_writable(identity, document_id)
            if document is None:
                raise _document_not_found()

            # (c) optimistic precondition, evaluated only now, under the lock.
            if document.current_version_id != command.expected_current_version_id:
                raise UploadError(CODE_VERSION_CONFLICT, 409, _CONFLICT_DETAIL)

            # (d) next number under the document lock.
            version_number = docs.next_version_number(
                tenant_id=identity.tenant_id, document_id=document_id
            )
            # (e) immutable original metadata.
            docs.insert_version(
                version_id=reserved.version_id,
                tenant_id=identity.tenant_id,
                document_id=document_id,
                version_number=version_number,
                object_key=reserved.object_key,
                sha256=upload.sha256,
                size_bytes=upload.size_bytes,
                mime_type=upload.mime_type,
                original_filename=upload.original_filename,
                source_client=command.source_client,
                index_status=VersionIndexStatus.QUEUED.value,
                created_by=identity.user_id,
            )
            # (f) upload pointer and metadata revision only; search_version_id is untouched.
            docs.set_current_version(
                tenant_id=identity.tenant_id,
                document_id=document_id,
                version_id=reserved.version_id,
            )
            # (g) the indexing job for the new version.
            JobRepository(session).insert_pending_index_job(
                job_id=job_id,
                tenant_id=identity.tenant_id,
                document_id=document_id,
                version_id=reserved.version_id,
                pipeline_fingerprint=self._pipeline_fingerprint,
                run_key=reserved.operation_id,
                max_attempts=self._settings.worker_max_attempts,
            )
            # (h) audit.
            AuditRepository(session).insert(
                event_id=uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action=audit.VERSION_APPENDED,
                outcome=audit.SUCCESS,
                document_id=document_id,
                document_version_id=reserved.version_id,
                collection_id=None,
                metadata={
                    "version_id": str(reserved.version_id),
                    "version_number": version_number,
                    "job_id": str(job_id),
                },
            )
            # (i) stored 202 body on the operation row; the commit happens when this block exits.
            UploadOperationRepository(session).mark_committed(
                operation_id=reserved.operation_id,
                result_status=ACCEPTED_STATUS_CODE,
                result_body=accepted_body(document_id, reserved.version_id, version_number, job_id),
            )
        return AcceptedUpload(
            document_id=document_id,
            version_id=reserved.version_id,
            version_number=version_number,
            job_id=job_id,
            index_status="QUEUED",
            replayed=False,
        )
