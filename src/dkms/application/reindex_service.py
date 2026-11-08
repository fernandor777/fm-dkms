"""Reindex request for one existing version: ``POST .../versions/{vid}/reindex`` (MVP-023b).

One short transaction, lock order fixed:

1. The document row ``FOR UPDATE`` with the write predicate (owner or same-tenant admin) and
   ACTIVE. A read-only caller, another tenant, a missing document and an archived document all get
   the same ``DOCUMENT_NOT_FOUND`` 404. Archived documents are treated as not found for writes,
   consistent with the attach rule.
2. The version must belong to that document, else the same 404.
3. ``INSERT`` of one PENDING ``REINDEX_VERSION`` job with the CURRENT pipeline fingerprint, a fresh
   ``run_key`` and ``claim_generation`` 0. No existing job row is locked. The partial unique index
   ``uq_processing_jobs_one_active_per_version`` is the authority for "one active job per version":
   its violation is ``REINDEX_ALREADY_RUNNING`` 409. A previous SUCCEEDED or DEAD job does not
   block a new request.
4. Audit ``REINDEX_REQUESTED`` (SUCCESS, job ID in metadata).

The request never creates a document version, never moves a pointer and never touches
``index_status``, ``error_code`` or the active generation. The old searchable generation keeps
serving until a worker publishes a new one. Denied requests are not audited (the write-denial
convention of the version and collection services); the 404 body names no resource. No object IO,
parsing or model call runs here.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository, DocumentRepository, JobRepository
from dkms.adapters.db.repositories.jobs import is_active_job_conflict
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.identity import IdentityContext

__all__ = [
    "REINDEX_REQUESTED_ACTION",
    "ReindexError",
    "ReindexResult",
    "ReindexService",
]

REINDEX_REQUESTED_ACTION: Final = audit.REINDEX_REQUESTED
OUTCOME_SUCCESS: Final = audit.SUCCESS
CODE_DOCUMENT_NOT_FOUND: Final = "DOCUMENT_NOT_FOUND"
CODE_REINDEX_ALREADY_RUNNING: Final = "REINDEX_ALREADY_RUNNING"

_NOT_FOUND_DETAIL: Final = "The requested document was not found."
_ALREADY_RUNNING_DETAIL: Final = (
    "A processing job is already active for this version. Wait for it to finish and retry."
)


class ReindexError(Exception):
    """Service failure with a stable code, HTTP status and sanitized detail."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class ReindexResult:
    job_id: UUID
    document_id: UUID
    version_id: UUID


def _document_not_found() -> ReindexError:
    return ReindexError(CODE_DOCUMENT_NOT_FOUND, 404, _NOT_FOUND_DETAIL)


class ReindexService:
    def __init__(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._pipeline_fingerprint = compute_pipeline_fingerprint(settings)

    def request_reindex(
        self, identity: IdentityContext, document_id: UUID, version_id: UUID
    ) -> ReindexResult:
        job_id = uuid.uuid4()
        with self._session_factory.begin() as session:
            # (1) document row: write predicate, ACTIVE, locked (publication takes the same lock).
            if DocumentRepository(session).lock_writable(identity, document_id) is None:
                raise _document_not_found()
            # (2) the version must belong to this document.
            if not DocumentRepository(session).version_belongs_to_document(
                tenant_id=identity.tenant_id, document_id=document_id, version_id=version_id
            ):
                raise _document_not_found()
            # (3) one PENDING job; the partial unique index decides a concurrent active job.
            try:
                JobRepository(session).insert_pending_reindex_job(
                    job_id=job_id,
                    tenant_id=identity.tenant_id,
                    document_id=document_id,
                    version_id=version_id,
                    pipeline_fingerprint=self._pipeline_fingerprint,
                    run_key=uuid.uuid4(),
                    max_attempts=self._settings.worker_max_attempts,
                )
            except IntegrityError as exc:
                if is_active_job_conflict(exc):
                    raise ReindexError(
                        CODE_REINDEX_ALREADY_RUNNING, 409, _ALREADY_RUNNING_DETAIL
                    ) from None
                raise
            # (4) audit: requested IDs and the job ID only.
            AuditRepository(session).insert(
                event_id=uuid.uuid4(),
                tenant_id=identity.tenant_id,
                actor_user_id=identity.user_id,
                request_id=identity.request_id,
                action=REINDEX_REQUESTED_ACTION,
                outcome=OUTCOME_SUCCESS,
                document_id=document_id,
                document_version_id=version_id,
                collection_id=None,
                metadata={"job_id": str(job_id), "version_id": str(version_id)},
            )
        return ReindexResult(job_id=job_id, document_id=document_id, version_id=version_id)
