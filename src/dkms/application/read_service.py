"""Authorized reads and original downloads (plan 7.1-7.2, MVP-014).

Transactions: every metadata read runs in one short ``READ ONLY`` transaction. Each download
audit event is its own tiny write transaction. No transaction is open while the object store is
used (``verify_original``, ``open_original`` and the streaming read happen outside any DB
transaction).

Download sequence (the HTTP route drives it):

1. ``resolve_download``: read transaction. The version must belong to the path document, the
   tenant, and the document must be readable (SQL). Otherwise an ``ACCESS_DENIED`` audit event
   records the REQUESTED IDs and the caller gets ``None`` (the route returns the uniform 404).
2. ``verify_original``: HEAD only (no object handle). Size and SHA-256 metadata are compared
   with the version row before any header is sent. This is the authoritative pre-header gate.
3. ``open_original``: GET, entered by the route before any header is sent. A failed open is
   audited as a failure and returned as a sanitized error, with no success audit.
4. ``record_download_started``: ``VERSION_DOWNLOADED`` / ``SUCCESS`` audit, after the object is
   open and before the response is returned. If it fails, the handle is closed and nothing is
   streamed.
5. The route streams the bytes and closes the handle on every path, including a response that
   is never iterated. Mid-stream failures call ``record_download_failed``. A mismatch
   found only at the end of the body is detected and audited, but cannot be signalled to the
   client after the bytes are sent.

Audit metadata carries reason classes only. Never titles, keys, URLs or storage errors text.

Imports: no FastAPI, no ``dkms.api``, no boto3.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository
from dkms.adapters.db.repositories.reads import DocumentPageRow, ReadRepository, VersionPageRow
from dkms.config import Settings
from dkms.domain.collections import CollectionStatus
from dkms.domain.documents import (
    DocumentLifecycleStatus,
    DocumentView,
    DocumentVisibility,
    ExternalReference,
    Language,
    ProcessingSummary,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobStatus
from dkms.ports.object_store import (
    ObjectStore,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
)

__all__ = [
    "ACCESS_DENIED_ACTION",
    "DOWNLOAD_FAILED_ACTION",
    "VERSION_DOWNLOADED_ACTION",
    "DocumentFilters",
    "DocumentRecord",
    "DownloadTarget",
    "OriginalMismatchError",
    "PageResult",
    "ReadError",
    "ReadService",
    "VersionRecord",
]

logger = logging.getLogger("dkms.application.read")

ACCESS_DENIED_ACTION: Final = "ACCESS_DENIED"
VERSION_DOWNLOADED_ACTION: Final = "VERSION_DOWNLOADED"
DOWNLOAD_FAILED_ACTION: Final = "DOWNLOAD_FAILED"
OUTCOME_SUCCESS: Final = "SUCCESS"
OUTCOME_FAILURE: Final = "FAILURE"
OUTCOME_DENIED: Final = "DENIED"

REASON_OBJECT_MISSING: Final = "object_missing"
REASON_OBJECT_INVALID: Final = "object_invalid"
REASON_STORAGE_UNAVAILABLE: Final = "storage_unavailable"
REASON_TRUNCATED: Final = "truncated"
REASON_STREAM_ERROR: Final = "stream_error"

_COLLECTION_NOT_FOUND_DETAIL: Final = "One or more collections were not found."
_COLLECTION_ARCHIVED_DETAIL: Final = "A requested collection is archived."


class ReadError(Exception):
    """Service-level failure with a stable code, HTTP status and sanitized detail."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


class OriginalMismatchError(StorageError):
    """The stored object disagrees with the version row (size or SHA-256). Never served."""


@dataclass(frozen=True)
class DocumentFilters:
    doc_type: str | None = None
    reference: tuple[str, str] | None = None
    collection_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class DocumentRecord:
    view: DocumentView
    references: tuple[ExternalReference, ...]


@dataclass(frozen=True)
class VersionRecord:
    """Immutable version fields plus the caller-visible pointer roles."""

    id: UUID
    document_id: UUID
    version_number: int
    sha256: str
    size_bytes: int
    mime_type: str
    original_filename: str
    source_client: str | None
    created_by: str
    index_status: VersionIndexStatus
    active_index_generation_id: UUID | None
    error_code: str | None
    error_summary: str | None
    created_at: datetime
    is_current: bool
    is_search: bool


@dataclass(frozen=True)
class DownloadTarget:
    """What the route needs to stream one version. ``object_key`` never leaves the service."""

    document_id: UUID
    version_id: UUID
    object_key: str
    sha256: str
    size_bytes: int
    mime_type: str
    original_filename: str


@dataclass(frozen=True)
class PageResult[T]:
    items: tuple[T, ...]
    has_more: bool


class ReadService:
    def __init__(
        self, session_factory: sessionmaker[Session], store: ObjectStore, settings: Settings
    ) -> None:
        self._session_factory = session_factory
        self._store = store
        self._settings = settings

    # ------------------------------------------------------------------ helpers

    @contextmanager
    def _read_transaction(self) -> Iterator[Session]:
        """One short READ ONLY transaction, committed (a no-op) on exit."""
        with self._session_factory.begin() as session:
            session.execute(text("SET TRANSACTION READ ONLY"))
            yield session

    @contextmanager
    def _write_transaction(self) -> Iterator[Session]:
        with self._session_factory.begin() as session:
            yield session

    @staticmethod
    def _audit(
        session: Session,
        identity: IdentityContext,
        *,
        action: str,
        outcome: str,
        document_id: uuid.UUID | None,
        version_id: uuid.UUID | None,
        metadata: dict[str, str],
    ) -> None:
        AuditRepository(session).insert(
            event_id=uuid.uuid4(),
            tenant_id=identity.tenant_id,
            actor_user_id=identity.user_id,
            request_id=identity.request_id,
            action=action,
            outcome=outcome,
            document_id=document_id,
            document_version_id=version_id,
            collection_id=None,
            metadata=dict(metadata),
        )

    @staticmethod
    def _check_collections(
        repo: ReadRepository, identity: IdentityContext, collection_ids: Sequence[UUID]
    ) -> None:
        """Every requested collection must be manageable by the caller (else 404, identical body).

        Only then is an archived one a 409 (a known, authorized resource). All IDs are checked
        before any document is read.
        """
        if not collection_ids:
            return
        statuses = repo.manageable_collection_statuses(identity, collection_ids)
        if any(collection_id not in statuses for collection_id in collection_ids):
            raise ReadError("COLLECTION_NOT_FOUND", 404, _COLLECTION_NOT_FOUND_DETAIL)
        if any(statuses[c] != CollectionStatus.ACTIVE.value for c in collection_ids):
            raise ReadError("COLLECTION_ARCHIVED", 409, _COLLECTION_ARCHIVED_DETAIL)

    @staticmethod
    def _document_record(
        row: DocumentPageRow, references: tuple[ExternalReference, ...]
    ) -> DocumentRecord:
        doc = row.document
        current = row.current_index_status
        active = row.active_job_status
        view = DocumentView(
            id=doc.id,
            owner_user_id=doc.owner_user_id,
            title=doc.title,
            description=doc.description,
            doc_type=doc.doc_type,
            language=Language(doc.language),
            metadata=doc.metadata_json,
            visibility=DocumentVisibility(doc.visibility),
            lifecycle_status=DocumentLifecycleStatus(doc.lifecycle_status),
            current_version_id=doc.current_version_id,
            search_version_id=doc.search_version_id,
            row_revision=doc.row_revision,
            created_at=doc.created_at,
            updated_at=doc.updated_at,
            processing=ProcessingSummary(
                current_version_index_status=(
                    VersionIndexStatus(current) if current is not None else None
                ),
                active_job_status=JobStatus(active) if active is not None else None,
            ),
        )
        return DocumentRecord(view=view, references=references)

    # ------------------------------------------------------------------- reads

    def list_documents(
        self,
        identity: IdentityContext,
        filters: DocumentFilters,
        *,
        after: tuple[datetime, UUID] | None,
        limit: int,
    ) -> PageResult[DocumentRecord]:
        """Readable ACTIVE documents, newest first. ``limit`` is 1..100 (validated by the route)."""
        with self._read_transaction() as session:
            repo = ReadRepository(session)
            self._check_collections(repo, identity, filters.collection_ids)
            rows = repo.document_page(
                identity,
                doc_type=filters.doc_type,
                reference=filters.reference,
                collection_ids=filters.collection_ids,
                after=after,
                limit=limit + 1,
            )
            has_more = len(rows) > limit
            page = rows[:limit]
            refs = repo.references_for(
                tenant_id=identity.tenant_id, document_ids=[r.document.id for r in page]
            )
            items = tuple(
                self._document_record(row, tuple(refs.get(row.document.id, ()))) for row in page
            )
        return PageResult(items=items, has_more=has_more)

    def get_document(self, identity: IdentityContext, document_id: UUID) -> DocumentRecord | None:
        """One readable document (archived included). None when missing or not readable."""
        with self._read_transaction() as session:
            repo = ReadRepository(session)
            row = repo.document_detail(identity, document_id)
            if row is None:
                return None
            refs = repo.references_for(tenant_id=identity.tenant_id, document_ids=[document_id])
            return self._document_record(row, tuple(refs.get(document_id, ())))

    def list_versions(
        self,
        identity: IdentityContext,
        document_id: UUID,
        *,
        after: tuple[int, UUID] | None,
        limit: int,
    ) -> PageResult[VersionRecord] | None:
        """Version history, newest first. None when the document is missing or not readable."""
        with self._read_transaction() as session:
            repo = ReadRepository(session)
            if not repo.is_readable_document(identity, document_id):
                return None
            rows: list[VersionPageRow] = repo.version_page(
                identity, document_id, after=after, limit=limit + 1
            )
        has_more = len(rows) > limit
        items = tuple(_version_record(row) for row in rows[:limit])
        return PageResult(items=items, has_more=has_more)

    # --------------------------------------------------------------- downloads

    def resolve_download(
        self, identity: IdentityContext, document_id: UUID, version_id: UUID
    ) -> DownloadTarget | None:
        """Authorize one version download.

        A denial is audited (requested IDs only) and returns None.
        """
        with self._read_transaction() as session:
            row = ReadRepository(session).readable_version(identity, document_id, version_id)
            target = None
            if row is not None:
                target = DownloadTarget(
                    document_id=row.document_id,
                    version_id=row.id,
                    object_key=row.object_key,
                    sha256=row.sha256,
                    size_bytes=row.size_bytes,
                    mime_type=row.mime_type,
                    original_filename=row.original_filename,
                )
        if target is None:
            self._record_denied(identity, document_id, version_id)
        return target

    def _record_denied(
        self, identity: IdentityContext, document_id: UUID, version_id: UUID
    ) -> None:
        """Audit a denied download. An audit failure is logged and never changes the 404."""
        try:
            with self._write_transaction() as session:
                self._audit(
                    session,
                    identity,
                    action=ACCESS_DENIED_ACTION,
                    outcome=OUTCOME_DENIED,
                    document_id=document_id,
                    version_id=version_id,
                    metadata={"action": "download"},
                )
        except Exception as exc:
            logger.error(
                "denied-download audit failed request_id=%s error=%s",
                identity.request_id,
                type(exc).__name__,
            )

    def verify_original(self, target: DownloadTarget) -> None:
        """HEAD the object; its recorded size and SHA-256 must match the version row."""
        stored = self._store.stat(target.object_key)
        if stored.size_bytes != target.size_bytes or stored.checksum_sha256 != target.sha256:
            logger.error(
                "original does not match version metadata version_id=%s", target.version_id
            )
            raise OriginalMismatchError("stored original disagrees with its version record")

    def open_original(self, target: DownloadTarget) -> AbstractContextManager[BinaryIO]:
        """Context manager yielding a ``read(n)``/``close()`` stream of the original bytes."""
        return self._store.open_stream(target.object_key)

    def record_download_started(self, identity: IdentityContext, target: DownloadTarget) -> None:
        """``VERSION_DOWNLOADED`` / ``SUCCESS``. Raises on failure: the caller fails closed."""
        with self._write_transaction() as session:
            self._audit(
                session,
                identity,
                action=VERSION_DOWNLOADED_ACTION,
                outcome=OUTCOME_SUCCESS,
                document_id=target.document_id,
                version_id=target.version_id,
                metadata={"action": "download"},
            )

    def record_download_failed(
        self, identity: IdentityContext, target: DownloadTarget, reason: str
    ) -> None:
        """``DOWNLOAD_FAILED`` / ``FAILURE`` with a reason class. Never raises."""
        logger.error(
            "download failed version_id=%s reason=%s request_id=%s",
            target.version_id,
            reason,
            identity.request_id,
        )
        try:
            with self._write_transaction() as session:
                self._audit(
                    session,
                    identity,
                    action=DOWNLOAD_FAILED_ACTION,
                    outcome=OUTCOME_FAILURE,
                    document_id=target.document_id,
                    version_id=target.version_id,
                    metadata={"action": "download", "reason": reason},
                )
        except Exception as exc:
            logger.error(
                "download-failure audit failed version_id=%s error=%s",
                target.version_id,
                type(exc).__name__,
            )

    @staticmethod
    def classify_storage_error(exc: BaseException) -> str:
        """Map a failure while reading an original to a reason class (no message text is kept).

        Port errors map by type. OSError (socket, TLS, reset) counts as unavailable. Other
        ``StorageError`` values mean the stored object is wrong. Anything else is ``stream_error``.
        """
        if isinstance(exc, StorageNotFound):
            return REASON_OBJECT_MISSING
        if isinstance(exc, StorageUnavailable | OSError):
            return REASON_STORAGE_UNAVAILABLE
        if isinstance(exc, StorageError):
            return REASON_OBJECT_INVALID
        return REASON_STREAM_ERROR


def _version_record(row: VersionPageRow) -> VersionRecord:
    v = row.version
    return VersionRecord(
        id=v.id,
        document_id=v.document_id,
        version_number=v.version_number,
        sha256=v.sha256,
        size_bytes=v.size_bytes,
        mime_type=v.mime_type,
        original_filename=v.original_filename,
        source_client=v.source_client,
        created_by=v.created_by,
        index_status=VersionIndexStatus(v.index_status),
        active_index_generation_id=v.active_index_generation_id,
        error_code=v.error_code,
        error_summary=v.error_summary,
        created_at=v.created_at,
        is_current=row.is_current,
        is_search=row.is_search,
    )
