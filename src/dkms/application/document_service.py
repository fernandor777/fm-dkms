"""Initial document acceptance: plan section 8.1 algorithm, MVP-012a service layer.

Sequence (no HTTP here; MVP-012b adds the route and maps ``UploadError`` to problem+json):

0. Read-only transaction: unless the key already holds a COMMITTED result, every requested
   collection must exist in the tenant, be manageable by the caller (owner or same-tenant admin)
   and be ACTIVE. Nothing is reserved or written before this passes. Visibility TENANT also passes
   the sharing gate first (S11-011c, off by default): refused as 403 before anything is reserved.
1-3. The shared protocol (``dkms.application.upload_protocol``): reservation transaction, object
   write with NO transaction open, optional lease refresh, release on any failure.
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
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import (
    AuditRepository,
    CollectionRepository,
    DocumentRepository,
    JobRepository,
    UploadOperationRepository,
)
from dkms.adapters.db.repositories.collections import lock_order
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.application.unit_of_work import UnitOfWork
from dkms.application.upload_protocol import (
    ACCEPTED_STATUS_CODE,
    CODE_COLLECTION_ARCHIVED,
    CODE_COLLECTION_NOT_FOUND,
    CODE_DOCUMENT_NOT_FOUND,
    CODE_IDEMPOTENCY_KEY_REUSED,
    CODE_INTERNAL_ERROR,
    CODE_STORAGE_UNAVAILABLE,
    CODE_UPLOAD_IN_PROGRESS,
    CODE_UPLOAD_KEY_ABANDONED,
    DEFAULT_LEASE_REFRESH_MARGIN,
    IDEMPOTENCY_KEY_HEADER,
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
from dkms.domain.collections import CollectionStatus
from dkms.domain.documents import (
    CreateDocumentCommand,
    UploadOperationStatus,
    ValidatedUpload,
    validate_create_document,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.visibility import (
    SHARING_FORBIDDEN_CODE,
    SHARING_FORBIDDEN_DETAIL,
    SHARING_FORBIDDEN_STATUS,
    is_tenant_value,
)
from dkms.ports.object_store import ObjectStore

__all__ = [
    "ACCEPTED_STATUS_CODE",
    "CODE_COLLECTION_ARCHIVED",
    "CODE_COLLECTION_NOT_FOUND",
    "CODE_DOCUMENT_NOT_FOUND",
    "CODE_IDEMPOTENCY_KEY_REUSED",
    "CODE_INTERNAL_ERROR",
    "CODE_STORAGE_UNAVAILABLE",
    "CODE_UPLOAD_IN_PROGRESS",
    "CODE_UPLOAD_KEY_ABANDONED",
    "ENDPOINT_SCOPE",
    "IDEMPOTENCY_KEY_HEADER",
    "AcceptedUpload",
    "DocumentService",
    "ServiceHooks",
    "UploadError",
    "compute_request_hash",
    "validate_idempotency_key",
]

ENDPOINT_SCOPE: Final = "POST /v1/documents"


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
    # Validity dates (S11-015c) join the payload only when the client sent them, so the hash of
    # every Stage 1 request (no validity fields) is unchanged.
    if command.valid_from is not None:
        payload["valid_from"] = command.valid_from.isoformat()
    if command.valid_to is not None:
        payload["valid_to"] = command.valid_to.isoformat()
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
        self._protocol = UploadProtocol(
            session_factory,
            store,
            lease_refresh_margin=lease_refresh_margin,
            idempotency_ttl_hours=settings.idempotency_ttl_hours,
        )
        self._settings = settings
        self._hooks = hooks or ServiceHooks()
        self._pipeline_fingerprint = compute_pipeline_fingerprint(settings)
        self._sharing = settings.tenant_sharing_policy()

    def accept_initial_upload(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload:
        """``claimed_sha256``: the Content-Digest sha-256 of the request, or None (S11-013c)."""
        validate_idempotency_key(idempotency_key)
        validate_create_document(command, metadata_max_bytes=self._settings.metadata_max_bytes)
        request_hash = compute_request_hash(command, upload)
        collection_ids = lock_order(command.collection_ids)

        self._precheck(identity, idempotency_key, request_hash, collection_ids, command.visibility)

        return self._protocol.run(
            identity,
            ENDPOINT_SCOPE,
            idempotency_key,
            request_hash,
            document_id=uuid4(),
            version_id=uuid4(),
            upload=upload,
            access=ReplayAccess.READ,
            hooks=self._hooks,
            finalize=lambda reserved: self._finalize(
                identity, command, upload, reserved, collection_ids
            ),
            claimed_sha256=claimed_sha256,
        )

    # ------------------------------------------------------------------ step 0

    def _precheck(
        self,
        identity: IdentityContext,
        idempotency_key: str,
        request_hash: str,
        collection_ids: tuple[UUID, ...],
        visibility: str,
    ) -> None:
        """Key reuse first. For a non-replay: the TENANT sharing gate, then the collections."""
        with self._uow.transaction() as session:
            existing = UploadOperationRepository(session).find_status_and_hash(
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                endpoint_scope=ENDPOINT_SCOPE,
                idempotency_key=idempotency_key,
            )
            if existing is not None and existing[1] != request_hash:
                raise key_reused_error()
            if existing is not None and existing[0] == UploadOperationStatus.COMMITTED.value:
                # A replay returns the stored result; neither the gate nor the collections are
                # re-evaluated.
                return
            if is_tenant_value(visibility) and not self._sharing.permits(identity):
                raise UploadError(
                    SHARING_FORBIDDEN_CODE, SHARING_FORBIDDEN_STATUS, SHARING_FORBIDDEN_DETAIL
                )
            if not collection_ids:
                return
            statuses = CollectionRepository(session).manageable_statuses(
                identity, collection_ids, lock=False
            )
            _require_usable_collections(collection_ids, statuses)

    # ------------------------------------------------------------------ step 4

    def _finalize(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        reserved: Reservation,
        collection_ids: tuple[UUID, ...],
    ) -> AcceptedUpload:
        job_id = uuid4()
        with self._protocol.transaction() as session:
            replay = self._protocol.fence(session, identity, reserved, ReplayAccess.READ)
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
                valid_from=command.valid_from,
                valid_to=command.valid_to,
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
                action=audit.DOCUMENT_CREATED,
                outcome=audit.SUCCESS,
                document_id=reserved.document_id,
                document_version_id=reserved.version_id,
                collection_id=None,
                metadata={
                    "version_id": str(reserved.version_id),
                    "job_id": str(job_id),
                    "collection_count": len(collection_ids),
                },
            )
            body = accepted_body(reserved.document_id, reserved.version_id, 1, job_id)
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
