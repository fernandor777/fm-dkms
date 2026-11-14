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
import sys
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, fields, is_dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime
from typing import Any, BinaryIO, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.models import ChunkRow, ProcessingJobRow
from dkms.adapters.db.repositories import AuditRepository
from dkms.adapters.db.repositories.processing import ActiveEvidence, ProcessingRepository
from dkms.adapters.db.repositories.reads import DocumentPageRow, ReadRepository, VersionPageRow
from dkms.adapters.parsing.artifact import ArtifactError, CanonicalArtifact, load_artifact
from dkms.application.audit_recorder import AuditRecorder
from dkms.application.tenant_calendar import TenantCalendar
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.collections import CollectionStatus
from dkms.domain.currency import CurrencyBlock, document_currency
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
from dkms.domain.jobs import JobKind, JobStatus
from dkms.ports.object_store import (
    ObjectStore,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
)
from dkms.telemetry.metrics import AUDIT_WRITE_FAILURES_TOTAL

__all__ = [
    "ACCESS_DENIED_ACTION",
    "DOWNLOAD_FAILED_ACTION",
    "VERSION_DOWNLOADED_ACTION",
    "ChunkRecord",
    "DocumentFilters",
    "DocumentRecord",
    "DownloadTarget",
    "ExtractionBlockRecord",
    "ExtractionRecord",
    "JobRecord",
    "OriginalMismatchError",
    "PageResult",
    "ProcessingRecord",
    "ReadError",
    "ReadService",
    "VersionRecord",
]

logger = logging.getLogger("dkms.application.read")

ACCESS_DENIED_ACTION: Final = audit.ACCESS_DENIED
VERSION_DOWNLOADED_ACTION: Final = audit.VERSION_DOWNLOADED
DOWNLOAD_FAILED_ACTION: Final = audit.DOWNLOAD_FAILED
OUTCOME_SUCCESS: Final = audit.SUCCESS
OUTCOME_FAILURE: Final = audit.FAILURE
OUTCOME_DENIED: Final = audit.DENIED

REASON_OBJECT_MISSING: Final = "object_missing"
REASON_OBJECT_INVALID: Final = "object_invalid"
REASON_STORAGE_UNAVAILABLE: Final = "storage_unavailable"
REASON_TRUNCATED: Final = "truncated"
REASON_STREAM_ERROR: Final = "stream_error"

_COLLECTION_NOT_FOUND_DETAIL: Final = "One or more collections were not found."
_COLLECTION_ARCHIVED_DETAIL: Final = "A requested collection is archived."
_DOCUMENT_NOT_FOUND_DETAIL: Final = "Document not found."
_INDEX_NOT_READY_DETAIL: Final = "The version has no ready index."
_CURSOR_INVALID_DETAIL: Final = "cursor is invalid"
_EVIDENCE_STORAGE_DETAIL: Final = "Index storage is temporarily unavailable. Retry later."
_EVIDENCE_INTERNAL_DETAIL: Final = "The index evidence could not be read."
JOB_LIST_LIMIT: Final = 20
ARTIFACT_READ_CHUNK_BYTES: Final = 64 * 1024
# Canonical artifacts are bounded by the 1,000,000-character extraction cap; this is a safety net.
MAX_ARTIFACT_BYTES: Final = 64 * 1024 * 1024
ARTIFACT_CACHE_MAX_ENTRIES: Final = 4
ARTIFACT_CACHE_MAX_BYTES: Final = 32 * 1024 * 1024
ARTIFACT_CACHE_ENTRY_OVERHEAD_BYTES: Final = 1024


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
    # S11-015e: keep documents IN_FORCE or UNKNOWN on this date (off when None).
    valid_on: date | None = None


@dataclass(frozen=True)
class DocumentRecord:
    view: DocumentView
    references: tuple[ExternalReference, ...]
    # S11-015b: the currency block of the document's current version (design 6.5).
    currency: CurrencyBlock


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


@dataclass(frozen=True)
class JobRecord:
    """Processing job fields. ``last_error_detail`` is deliberately absent (never exposed)."""

    id: UUID
    document_version_id: UUID
    kind: JobKind
    status: JobStatus
    step: str | None
    attempts: int
    max_attempts: int
    last_error_code: str | None
    next_attempt_at: datetime | None
    updated_at: datetime


@dataclass(frozen=True)
class ProcessingRecord:
    document_id: UUID
    current_version_id: UUID | None
    search_version_id: UUID | None
    versions: PageResult[VersionRecord]
    jobs: tuple[JobRecord, ...]


@dataclass(frozen=True)
class ExtractionBlockRecord:
    ordinal: int
    text: str
    section_path: list[str]
    page_start: int | None
    page_end: int | None
    source_locator: dict[str, Any]


@dataclass(frozen=True)
class ExtractionRecord:
    version_id: UUID
    generation_id: UUID
    extraction_id: UUID
    parser_id: str
    parser_version: str
    page_count: int | None
    language_detected: str
    created_at: datetime
    blocks: PageResult[ExtractionBlockRecord]


@dataclass(frozen=True)
class ChunkRecord:
    id: UUID
    generation_id: UUID
    ordinal: int
    content: str
    content_hash: str
    page_start: int | None
    page_end: int | None
    section_path: list[str]
    char_start: int | None
    char_end: int | None
    token_count: int
    source_locator: dict[str, Any]


class ReadService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        store: ObjectStore,
        settings: Settings,
        *,
        calendar: TenantCalendar | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._store = store
        self._settings = settings
        self._artifact_cache = _ArtifactCache()
        self._recorder = AuditRecorder(session_factory)
        # "Today" for validity_status when a read gives no as_of (DKMS_TENANT_TIMEZONE).
        # The container always injects the settings calendar (DKMS_TENANT_TIMEZONE); UTC otherwise.
        self._calendar = calendar if calendar is not None else TenantCalendar.utc()

    # ------------------------------------------------------------------ helpers

    @contextmanager
    def _read_transaction(self) -> Generator[Session]:
        """One short READ ONLY transaction, committed (a no-op) on exit."""
        with self._session_factory.begin() as session:
            session.execute(text("SET TRANSACTION READ ONLY"))
            yield session

    @contextmanager
    def _write_transaction(self) -> Generator[Session]:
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
        """Every requested collection must be readable by the caller (else 404, identical body).

        Readable means owner, TENANT-visible or same-tenant admin (S11-011b). Only then is an
        archived one a 409 (a known, authorized resource). All IDs are checked before any document
        is read. Document read access is still checked per row by the document query.
        """
        if not collection_ids:
            return
        statuses = repo.readable_collection_statuses(identity, collection_ids)
        if any(collection_id not in statuses for collection_id in collection_ids):
            raise ReadError("COLLECTION_NOT_FOUND", 404, _COLLECTION_NOT_FOUND_DETAIL)
        if any(statuses[c] != CollectionStatus.ACTIVE.value for c in collection_ids):
            raise ReadError("COLLECTION_ARCHIVED", 409, _COLLECTION_ARCHIVED_DETAIL)

    @staticmethod
    def _document_record(
        row: DocumentPageRow, references: tuple[ExternalReference, ...], *, as_of: date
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
            valid_from=doc.valid_from,
            valid_to=doc.valid_to,
        )
        currency = document_currency(
            current_version_id=doc.current_version_id,
            current_version_number=row.current_version_number,
            valid_from=doc.valid_from,
            valid_to=doc.valid_to,
            as_of=as_of,
            legally_superseded=row.legally_superseded,
        )
        return DocumentRecord(view=view, references=references, currency=currency)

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
        as_of = self._calendar.today()  # list items carry no validity_status on the wire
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
                valid_on=filters.valid_on,
            )
            has_more = len(rows) > limit
            page = rows[:limit]
            refs = repo.references_for(
                tenant_id=identity.tenant_id, document_ids=[r.document.id for r in page]
            )
            items = tuple(
                self._document_record(row, tuple(refs.get(row.document.id, ())), as_of=as_of)
                for row in page
            )
        self._recorder.record_read(
            identity,
            action=audit.DOCUMENT_LISTED,
            metadata=_list_metadata(limit, len(items)),
        )
        return PageResult(items=items, has_more=has_more)

    def get_document(
        self, identity: IdentityContext, document_id: UUID, *, as_of: date | None = None
    ) -> DocumentRecord | None:
        """One readable document (archived included). None when missing or not readable.

        ``as_of`` (S11-015e) is the date of ``validity_status``. None means today in the tenant
        zone (``DKMS_TENANT_TIMEZONE``).
        """
        resolved = as_of if as_of is not None else self._calendar.today()
        with self._read_transaction() as session:
            repo = ReadRepository(session)
            row = repo.document_detail(identity, document_id)
            if row is None:
                denied = True
            else:
                denied = False
                refs = repo.references_for(tenant_id=identity.tenant_id, document_ids=[document_id])
                record = self._document_record(
                    row, tuple(refs.get(document_id, ())), as_of=resolved
                )
        if denied:
            self._record_denied(identity, document_id, None, action="document_read")
            return None
        self._recorder.record_read(
            identity,
            action=audit.DOCUMENT_READ,
            document_id=document_id,
            metadata={"result_count": "1"},
        )
        return record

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
            readable = repo.is_readable_document(identity, document_id)
            rows: list[VersionPageRow] = (
                repo.version_page(identity, document_id, after=after, limit=limit + 1)
                if readable
                else []
            )
        if not readable:
            self._record_denied(identity, document_id, None, action="version_list")
            return None
        has_more = len(rows) > limit
        items = tuple(_version_record(row) for row in rows[:limit])
        self._recorder.record_read(
            identity,
            action=audit.VERSION_LISTED,
            document_id=document_id,
            metadata=_list_metadata(limit, len(items)),
        )
        return PageResult(items=items, has_more=has_more)

    # ----------------------------------------------------- processing and evidence

    def processing(
        self,
        identity: IdentityContext,
        document_id: UUID,
        *,
        after: tuple[int, UUID] | None,
        limit: int,
    ) -> ProcessingRecord | None:
        """Pointers, version page and the newest jobs. None when missing or not readable.

        One READ ONLY transaction. Job rows are fetched only after the document is authorized.
        """
        with self._read_transaction() as session:
            repo = ReadRepository(session)
            row = repo.document_detail(identity, document_id)
            if row is None:
                readable = False
                record = None
            else:
                readable = True
                version_rows = repo.version_page(
                    identity, document_id, after=after, limit=limit + 1
                )
                jobs = ProcessingRepository(session).recent_jobs(
                    tenant_id=identity.tenant_id, document_id=document_id, limit=JOB_LIST_LIMIT
                )
                has_more = len(version_rows) > limit
                record = ProcessingRecord(
                    document_id=document_id,
                    current_version_id=row.document.current_version_id,
                    search_version_id=row.document.search_version_id,
                    versions=PageResult(
                        items=tuple(_version_record(v) for v in version_rows[:limit]),
                        has_more=has_more,
                    ),
                    jobs=tuple(_job_record(job) for job in jobs),
                )
        if not readable:
            self._record_denied(identity, document_id, None, action="processing")
        if record is None:
            return None
        self._recorder.record_read(
            identity,
            action=audit.PROCESSING_READ,
            document_id=document_id,
            metadata=_list_metadata(limit, len(record.versions.items)),
        )
        return record

    def extraction(
        self,
        identity: IdentityContext,
        document_id: UUID,
        version_id: UUID,
        *,
        after: tuple[UUID, int] | None,
        limit: int,
    ) -> ExtractionRecord:
        """Active READY extraction of a version with one page of blocks.

        ``DOCUMENT_NOT_FOUND`` (a ``ReadError``, denial audited) when the version is missing,
        belongs to another document, or is not readable. ``INDEX_NOT_READY`` when the version has
        no READY active generation. The artifact is read from the object store OUTSIDE any
        transaction. The object key never leaves this method.
        """
        evidence = self._active_evidence(identity, document_id, version_id, action="extraction")
        self._check_cursor_generation(after, evidence.generation_id)
        artifact = self._load_artifact(identity.tenant_id, document_id, evidence)
        start = 0 if after is None else after[1] + 1
        selected = artifact.document.blocks[start : start + limit + 1]
        blocks = tuple(
            ExtractionBlockRecord(
                ordinal=start + index,
                text=block.text,
                section_path=list(block.section_path),
                page_start=block.page_start,
                page_end=block.page_end,
                source_locator=dict(block.source_locator),
            )
            for index, block in enumerate(selected[:limit])
        )
        self._recorder.record_read(
            identity,
            action=audit.EXTRACTION_READ,
            document_id=document_id,
            version_id=version_id,
            metadata=_list_metadata(limit, len(blocks)),
        )
        return ExtractionRecord(
            version_id=evidence.version_id,
            generation_id=evidence.generation_id,
            extraction_id=evidence.extraction_id,
            parser_id=evidence.parser_id,
            parser_version=evidence.parser_version,
            page_count=evidence.page_count,
            language_detected=evidence.language_detected,
            created_at=evidence.created_at,
            blocks=PageResult(items=blocks, has_more=len(selected) > limit),
        )

    def chunks(
        self,
        identity: IdentityContext,
        document_id: UUID,
        version_id: UUID,
        *,
        after: tuple[UUID, int] | None,
        limit: int,
    ) -> PageResult[ChunkRecord] | None:
        """One ordinal-ordered page of the active READY generation's chunks (no embeddings).

        None when not readable (denial audited). ``INDEX_NOT_READY`` without a READY active
        generation. The generation and the page are read in the same READ ONLY transaction.
        """
        with self._read_transaction() as session:
            repo = ReadRepository(session)
            readable = repo.readable_version(identity, document_id, version_id) is not None
            evidence = None
            rows: list[Any] = []
            if readable:
                evidence = ProcessingRepository(session).active_evidence(
                    tenant_id=identity.tenant_id, document_id=document_id, version_id=version_id
                )
                if evidence is not None:
                    self._check_cursor_generation(after, evidence.generation_id)
                    rows = ProcessingRepository(session).chunk_page(
                        tenant_id=identity.tenant_id,
                        document_id=document_id,
                        version_id=version_id,
                        after=None if after is None else after[1],
                        limit=limit + 1,
                    )
        if not readable:
            self._record_denied(identity, document_id, version_id, action="chunks")
            return None
        if evidence is None:
            raise ReadError("INDEX_NOT_READY", 409, _INDEX_NOT_READY_DETAIL)
        has_more = len(rows) > limit
        items = tuple(_chunk_record(row) for row in rows[:limit])
        self._recorder.record_read(
            identity,
            action=audit.CHUNKS_READ,
            document_id=document_id,
            version_id=version_id,
            metadata=_list_metadata(limit, len(items)),
        )
        return PageResult(items=items, has_more=has_more)

    def _active_evidence(
        self,
        identity: IdentityContext,
        document_id: UUID,
        version_id: UUID,
        *,
        action: str,
    ) -> ActiveEvidence:
        """Authorize, then return the READY extraction of the active READY generation.

        Raises the uniform denial (via ``ReadError``) for missing or unreadable versions and 409
        ``INDEX_NOT_READY`` when there is no READY evidence.
        """
        with self._read_transaction() as session:
            readable = (
                ReadRepository(session).readable_version(identity, document_id, version_id)
                is not None
            )
            evidence = None
            if readable:
                evidence = ProcessingRepository(session).active_evidence(
                    tenant_id=identity.tenant_id, document_id=document_id, version_id=version_id
                )
        if not readable:
            self._record_denied(identity, document_id, version_id, action=action)
            raise ReadError("DOCUMENT_NOT_FOUND", 404, _DOCUMENT_NOT_FOUND_DETAIL)
        if evidence is None:
            raise ReadError("INDEX_NOT_READY", 409, _INDEX_NOT_READY_DETAIL)
        return evidence

    @staticmethod
    def _check_cursor_generation(after: tuple[UUID, int] | None, generation_id: UUID) -> None:
        """A cursor is bound to the generation it was issued for; a stale one is invalid."""
        if after is not None and after[0] != generation_id:
            raise ReadError("VALIDATION_ERROR", 422, _CURSOR_INVALID_DETAIL)

    def _load_artifact(
        self, tenant_id: str, document_id: UUID, evidence: ActiveEvidence
    ) -> CanonicalArtifact:
        """Read and validate the canonical artifact. Keys and parser text never reach a message.

        The cache key carries ``document_id`` (S11-016c, F-12), so :meth:`_ArtifactCache.invalidate`
        can drop every entry of one document.
        """
        key = (
            tenant_id,
            document_id,
            evidence.version_id,
            evidence.generation_id,
            evidence.extraction_id,
        )
        return self._artifact_cache.get_or_load(key, lambda: self._load_artifact_uncached(evidence))

    def invalidate_artifacts(self, document_id: UUID) -> int:
        """Drop every cached artifact of ``document_id`` in this process. Returns the count.

        Hook for the purge (S11-016c, F-12). Other API replicas keep their entries until eviction;
        the purge design relies on a short time to live for those.
        """
        return self._artifact_cache.invalidate(document_id)

    def _load_artifact_uncached(self, evidence: ActiveEvidence) -> CanonicalArtifact:
        """Read and validate the canonical artifact without consulting the process cache."""
        try:
            with self._store.open_stream(evidence.structured_json_object_key) as stream:
                data = _read_bounded(stream)
        except _ArtifactTooLargeError:
            logger.error(
                "evidence artifact exceeds the read limit version_id=%s", evidence.version_id
            )
            raise ReadError("INTERNAL_ERROR", 500, _EVIDENCE_INTERNAL_DETAIL) from None
        except Exception as exc:
            reason = self.classify_storage_error(exc)
            logger.error(
                "evidence read failed version_id=%s reason=%s",
                evidence.version_id,
                reason,
            )
            if reason == REASON_STORAGE_UNAVAILABLE:
                raise ReadError("STORAGE_UNAVAILABLE", 503, _EVIDENCE_STORAGE_DETAIL) from None
            raise ReadError("INTERNAL_ERROR", 500, _EVIDENCE_INTERNAL_DETAIL) from None
        try:
            artifact = load_artifact(data)
        except ArtifactError as exc:
            logger.error(
                "evidence artifact rejected version_id=%s code=%s", evidence.version_id, exc.code
            )
            raise ReadError("INTERNAL_ERROR", 500, _EVIDENCE_INTERNAL_DETAIL) from None
        identity_pair = (artifact.version_id, artifact.generation_id, artifact.extraction_id)
        if identity_pair != (evidence.version_id, evidence.generation_id, evidence.extraction_id):
            logger.error("evidence artifact identity mismatch version_id=%s", evidence.version_id)
            raise ReadError("INTERNAL_ERROR", 500, _EVIDENCE_INTERNAL_DETAIL)
        return artifact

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
        self,
        identity: IdentityContext,
        document_id: UUID,
        version_id: UUID | None,
        *,
        action: str = "download",
    ) -> None:
        """Audit a denied read (requested IDs only). An audit failure never changes the 404."""
        try:
            with self._write_transaction() as session:
                self._audit(
                    session,
                    identity,
                    action=ACCESS_DENIED_ACTION,
                    outcome=OUTCOME_DENIED,
                    document_id=document_id,
                    version_id=version_id,
                    metadata={"action": action},
                )
        except Exception as exc:
            AUDIT_WRITE_FAILURES_TOTAL.inc()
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


def _list_metadata(limit: int, result_count: int) -> dict[str, str]:
    """Allowlisted read metadata: page size and result count only."""
    return {"page_size": str(limit), "result_count": str(result_count)}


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


class _ArtifactTooLargeError(Exception):
    """The stored artifact is larger than ``MAX_ARTIFACT_BYTES``. Never a message to a client."""


def _read_bounded(stream: BinaryIO) -> bytes:
    """Read the whole artifact in bounded pieces (the stream refuses unbounded reads)."""
    parts: list[bytes] = []
    total = 0
    while True:
        piece = stream.read(ARTIFACT_READ_CHUNK_BYTES)
        if not piece:
            return b"".join(parts)
        total += len(piece)
        if total > MAX_ARTIFACT_BYTES:
            raise _ArtifactTooLargeError
        parts.append(piece)


def _job_record(row: ProcessingJobRow) -> JobRecord:
    return JobRecord(
        id=row.id,
        document_version_id=row.document_version_id,
        kind=JobKind(row.kind),
        status=JobStatus(row.status),
        step=row.step,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        last_error_code=row.last_error_code,
        next_attempt_at=row.next_attempt_at,
        updated_at=row.updated_at,
    )


def _chunk_record(row: ChunkRow) -> ChunkRecord:
    return ChunkRecord(
        id=row.id,
        generation_id=row.index_generation_id,
        ordinal=row.ordinal,
        content=row.content,
        content_hash=row.content_hash,
        page_start=row.page_start,
        page_end=row.page_end,
        section_path=list(row.section_path),
        char_start=row.char_start,
        char_end=row.char_end,
        token_count=row.token_count,
        source_locator=dict(row.source_locator),
    )


# Key layout: (tenant_id, document_id, version_id, generation_id, extraction_id) (S11-016c, F-12).
_DOCUMENT_KEY_INDEX: Final = 1


class _ArtifactCache:
    """Small process-local LRU of validated immutable-generation artifacts.

    A per-key event coalesces concurrent cold reads without serializing unrelated keys. Entries
    are limited by a recursive ``sys.getsizeof`` estimate, not serialized object bytes.

    :meth:`invalidate` drops the entries of one document. A load that was in flight during any
    invalidation returns its result to its caller but does not retain it (the epoch check), which
    is conservative: it may cost one extra read of another document, never a retained stale one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[object, ...], tuple[CanonicalArtifact, int]] = (
            OrderedDict()
        )
        self._inflight: dict[tuple[object, ...], _ArtifactLoad] = {}
        self._size = 0
        self._epoch = 0

    def invalidate(self, document_id: UUID) -> int:
        """Remove every entry of ``document_id``; return how many were removed."""
        with self._lock:
            self._epoch += 1
            doomed = [key for key in self._entries if key[_DOCUMENT_KEY_INDEX] == document_id]
            for key in doomed:
                _, size = self._entries.pop(key)
                self._size -= size
            return len(doomed)

    def get_or_load(
        self, key: tuple[object, ...], loader: Callable[[], CanonicalArtifact]
    ) -> CanonicalArtifact:
        while True:
            with self._lock:
                cached = self._entries.get(key)
                if cached is not None:
                    self._entries.move_to_end(key)
                    return cached[0]
                flight = self._inflight.get(key)
                if flight is None:
                    flight = _ArtifactLoad(epoch=self._epoch)
                    self._inflight[key] = flight
                    owner = True
                else:
                    owner = False
            if owner:
                break
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            if flight.result is not None:
                return flight.result

        try:
            artifact = loader()
            flight.result = artifact
            # Include the key and a conservative allowance for OrderedDict/tuple bookkeeping.
            size = _deep_size((key, artifact)) + ARTIFACT_CACHE_ENTRY_OVERHEAD_BYTES
            if size <= ARTIFACT_CACHE_MAX_BYTES:
                with self._lock:
                    if flight.epoch == self._epoch:
                        while self._entries and (
                            len(self._entries) >= ARTIFACT_CACHE_MAX_ENTRIES
                            or self._size + size > ARTIFACT_CACHE_MAX_BYTES
                        ):
                            _, (_, evicted_size) = self._entries.popitem(last=False)
                            self._size -= evicted_size
                        self._entries[key] = (artifact, size)
                        self._size += size
            return artifact
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(key).event.set()


@dataclass
class _ArtifactLoad:
    event: threading.Event = dataclass_field(default_factory=threading.Event)
    result: CanonicalArtifact | None = None
    error: BaseException | None = None
    # The cache epoch when the load started; a later invalidate() changes it (S11-016c, F-12).
    epoch: int = 0


def _deep_size(value: Any, seen: set[int] | None = None) -> int:
    """Estimate retained Python object size, counting shared objects once."""
    if seen is None:
        seen = set()
    identity = id(value)
    if identity in seen:
        return 0
    seen.add(identity)
    total = sys.getsizeof(value)
    if is_dataclass(value) and not isinstance(value, type):
        attributes = getattr(value, "__dict__", None)
        if attributes is not None:
            return total + _deep_size(attributes, seen)
        return total + sum(_deep_size(getattr(value, item.name), seen) for item in fields(value))
    if isinstance(value, dict):
        return total + sum(_deep_size(k, seen) + _deep_size(v, seen) for k, v in value.items())
    if isinstance(value, (tuple, list, set, frozenset)):
        return total + sum(_deep_size(item, seen) for item in value)
    return total
