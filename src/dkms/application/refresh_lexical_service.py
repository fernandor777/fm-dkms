"""REFRESH_LEXICAL copy-generation path (S11-014e3, ADR-014 decision 5 and the S11-014e addendum).

``RefreshLexicalService.stage`` rebuilds the lexical artifacts of one version's ACTIVE generation
without parsing, chunking or embedding. It stages a new BUILDING generation and extraction for the
SAME embedding profile, and copies the source chunks by ordinal. Content, hash, locators, offsets
and page range are identical. The lexical vectors and the identifier rows are written again with the
current configuration. The embedding vectors are copied in SQL, so they are byte-identical and no
model is called. The handler (``dkms.worker.refresh_lexical``) then publishes the receipt with the
source generation as the expected active generation. The source stays READY and is no longer active.

Object IO (ADR-014 S11-014e3 addendum, driver decision a). The copy makes exactly two object calls:
one read of the source canonical artifact and one write of a rebound copy of it under the NEW
generation's own derived key. The rebound copy carries the new generation and extraction IDs, so
the read path's identity check holds for the refreshed version. No other object is read or written,
and no embedding or parsing takes place. No transaction is open during either call.

The service holds no database session between steps. Every write is one fenced short transaction
and every read a short read transaction. No transaction spans a batch. The source is read with the
tenant, document and version predicates.

Steps, in order (each names its ``JobStep`` where the queue records one):

1. PREFLIGHT (one fenced transaction): lock the job, then read the version's active generation. It
   must be READY, with a READY extraction, a COMPLETE embedding status row and the job's pipeline
   fingerprint. If its lexical fingerprint already equals the current one, the job is recorded
   SUCCEEDED in this transaction and no generation is created (the service returns None). Otherwise
   the source language (one config) and the title and reference IDs are read.
2. REBIND (no transaction): the new generation and extraction IDs are generated. The source
   artifact is read once (bounded) and rebound to the new IDs through the indexing writer. A missing
   or corrupt source is ``REFRESH_SOURCE_INVALID``; a store outage is retryable
   ``STORAGE_UNAVAILABLE``. Nothing is written yet, so a refusal here leaves no row and no object.
3. CREATE (one fenced transaction): the BUILDING generation and its extraction, whose
   ``structured_json_object_key`` is the new generation's own derived key.
4. WRITE (no transaction): the rebound artifact is written once to that key, as indexing does after
   its own row exists. A failed claim therefore leaves an object only under a generation row, which
   the reconciler finds and cleans (its FAILED sweep deletes the generation's own prefix).
5. COPY (per batch of at most ``batch_size`` chunks, in ordinal order): a short read of one page of
   source chunks, then the new chunk objects are built outside any transaction with the indexing
   chunk-ID scheme ``uuid5(extraction_id, ordinal)``, then one fenced transaction inserts the chunks
   with their identifier rows and copies their embeddings.
6. VERIFY (one short transaction): the chunk and embedding counts equal the source count.

Any failure after step 3 marks this claim's BUILDING generation FAILED in its own transaction and
re-raises. The ACTIVE generation is never written by this service.

Logging carries job IDs and counts only. No content, title, identifier value or object key is
logged.
"""

from __future__ import annotations

import hashlib
import io
import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO, Final, Protocol
from uuid import UUID, uuid4, uuid5

from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from dkms.adapters.db.repositories.indexing import (
    MAX_BATCH_ROWS,
    IndexingRepository,
    language_config_for,
)
from dkms.adapters.parsing.artifact import ArtifactError, rebind_artifact
from dkms.adapters.storage.keys import derived_artifact_key
from dkms.application.job_queue import LeaseLost
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.application.read_service import ARTIFACT_READ_CHUNK_BYTES, MAX_ARTIFACT_BYTES
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.domain import ValidationError
from dkms.domain.identifiers import IdentifierKind, parse_identifier_kinds
from dkms.domain.indexing import GenerationReceipt, IndexedChunk
from dkms.domain.jobs import JobLease, JobStep
from dkms.ports.object_store import (
    ObjectStore,
    StorageConflict,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
)
from dkms.worker.handlers import RetryableJobError, TerminalJobError

__all__ = [
    "ARTIFACT_CONTENT_TYPE",
    "JOB_INTERRUPTED_CODE",
    "REFRESH_BATCH_SIZE",
    "REFRESH_DATABASE_ERROR",
    "REFRESH_SOURCE_CHANGED",
    "REFRESH_SOURCE_INVALID",
    "STAGING_COUNT_MISMATCH_CODE",
    "LeaseProgress",
    "RefreshLexicalService",
    "RefreshedGeneration",
    "RepositoryFactory",
    "chunk_from_source_row",
    "language_for_config",
    "refresh_language",
    "require_copyable_source",
]

logger = logging.getLogger("dkms.refresh")

# Chunks per copy batch: the staging unit of plan 8.3 (STAGE_BATCH_SIZE of the indexing path). It
# is always at most the repository cap (MAX_BATCH_ROWS).
REFRESH_BATCH_SIZE: Final = 100
# Terminal codes of this path. REFRESH_SOURCE_CHANGED is set by the handler (publication denied).
REFRESH_SOURCE_INVALID: Final = "REFRESH_SOURCE_INVALID"
REFRESH_SOURCE_CHANGED: Final = "REFRESH_SOURCE_CHANGED"
STAGING_COUNT_MISMATCH_CODE: Final = "STAGING_COUNT_MISMATCH"
# Shutdown interrupt between batches (same code as the indexing pipeline).
JOB_INTERRUPTED_CODE: Final = "JOB_INTERRUPTED"
# A database error inside a copy transaction. Retryable. Driver text is never kept: a database error
# message can echo bound parameters, and those include chunk content.
REFRESH_DATABASE_ERROR: Final = "DATABASE_ERROR"
# The same media type the indexing pipeline gives its canonical artifact.
ARTIFACT_CONTENT_TYPE: Final = "application/json"
_STORAGE_UNAVAILABLE: Final = "STORAGE_UNAVAILABLE"
_ARTIFACT_WRITE_FAILED: Final = "ARTIFACT_WRITE_FAILED"

# The inverse of language_config_for (english -> en, spanish -> es, simple -> und). Derived from the
# repository mapping, so the two cannot drift apart.
_LANGUAGE_BY_CONFIG: Final = {
    language_config_for(language): language for language in ("en", "es", "und")
}


class LeaseProgress(Protocol):
    """The part of ``application.job_queue.JobQueue`` this service uses (fenced, short txns)."""

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool: ...

    def set_step(self, lease: JobLease, step: JobStep) -> None: ...


RepositoryFactory = Callable[[Session], IndexingRepository]


@dataclass(frozen=True)
class RefreshedGeneration:
    """A staged copy: the source it was copied from, and the receipt the publisher presents."""

    source_generation_id: UUID
    receipt: GenerationReceipt


@dataclass(frozen=True)
class _Plan:
    source_generation_id: UUID
    source_extraction_id: UUID
    embedding_profile_id: UUID
    chunk_count: int
    language: str
    parser_id: str
    parser_version: str
    options_hash: str
    structured_json_object_key: str
    page_count: int | None
    language_detected: str
    title: str
    reference_ids: tuple[str, ...]


class _ArtifactTooLargeError(Exception):
    """The source artifact is larger than ``MAX_ARTIFACT_BYTES``. Never a message to a client."""


# -- pure helpers (no database, no logging of values) -----------------------------------------


def language_for_config(language_config: str) -> str:
    """The extraction language of a ``chunks.language_config`` value. ValueError when unknown."""
    if language_config not in _LANGUAGE_BY_CONFIG:
        raise ValueError("unknown language_config")
    return _LANGUAGE_BY_CONFIG[language_config]


def refresh_language(
    *,
    chunk_count: int,
    config_count: int,
    language_config: str | None,
    expected_chunks: int,
) -> str:
    """The one language a copy is staged with. A source that is empty, mixed or inconsistent with
    its recorded chunk count is refused with ``REFRESH_SOURCE_INVALID``.
    """
    if (
        chunk_count < 1
        or chunk_count != expected_chunks
        or config_count != 1
        or language_config is None
    ):
        raise TerminalJobError(REFRESH_SOURCE_INVALID)
    try:
        return language_for_config(language_config)
    except ValueError:
        raise TerminalJobError(REFRESH_SOURCE_INVALID) from None


def require_copyable_source(
    *,
    generation_status: str | None,
    extraction_status: str | None,
    embedding_state: str | None,
    source_pipeline_fingerprint: str,
    job_pipeline_fingerprint: str,
) -> None:
    """Refuse a source that cannot be copied. Missing rows arrive as None and are refused too."""
    if (
        generation_status != "READY"
        or extraction_status != "READY"
        or embedding_state != "COMPLETE"
        or source_pipeline_fingerprint != job_pipeline_fingerprint
    ):
        raise TerminalJobError(REFRESH_SOURCE_INVALID)


def chunk_from_source_row(row: RowMapping, *, chunk_id: UUID) -> IndexedChunk:
    """The new chunk object for one source row, with the given ID. Source content is never changed.

    ``IndexedChunk`` re-checks the offsets and the content hash, so a source row that violates the
    chunk contract (for example a NULL offset) is refused with ``REFRESH_SOURCE_INVALID``.
    """
    if row["char_start"] is None or row["char_end"] is None:
        raise TerminalJobError(REFRESH_SOURCE_INVALID)
    try:
        return IndexedChunk(
            id=chunk_id,
            ordinal=int(row["ordinal"]),
            content=str(row["content"]),
            content_hash=str(row["content_hash"]),
            section_path=tuple(str(item) for item in row["section_path"]),
            page_start=row["page_start"],
            page_end=row["page_end"],
            char_start=int(row["char_start"]),
            char_end=int(row["char_end"]),
            token_count=int(row["token_count"]),
            source_locator=dict(row["source_locator"]),
        )
    except (ValidationError, TypeError, ValueError):
        raise TerminalJobError(REFRESH_SOURCE_INVALID) from None


def _read_bounded(stream: BinaryIO) -> bytes:
    """Read a whole artifact in pieces, refusing anything over ``MAX_ARTIFACT_BYTES``."""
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


# -- service ----------------------------------------------------------------------------------


class RefreshLexicalService:
    """Stages a copy of a version's active generation with the current lexical artifacts.

    Holds no database session between calls. ``stage`` publishes nothing: the caller presents the
    receipt to ``PublicationService.publish`` with ``expected_active_generation_id`` set to the
    source. The object store is used for exactly one read and one write per call, and no embedding
    provider or parser is accepted. ``batch_size`` is a parameter so that tests can use several
    batches.
    """

    def __init__(
        self,
        unit_of_work: UnitOfWork,
        job_queue: LeaseProgress,
        settings: Settings,
        object_store: ObjectStore,
        *,
        repository_factory: RepositoryFactory = IndexingRepository,
        batch_size: int = REFRESH_BATCH_SIZE,
    ) -> None:
        if not 1 <= batch_size <= MAX_BATCH_ROWS:
            raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_ROWS}")
        self._uow = unit_of_work
        self._queue = job_queue
        self._store = object_store
        self._repository_factory = repository_factory
        self._batch_size = batch_size
        self._lease_seconds = settings.worker_lease_seconds
        # The same identity inputs as IndexingService (S11-014c, S11-014e1).
        self._identifier_kinds: frozenset[IdentifierKind] = parse_identifier_kinds(
            settings.identifier_patterns
        )
        self._lexical_fingerprint: str = compute_lexical_fingerprint(settings)

    # -- transactions ----------------------------------------------------------------

    @contextmanager
    def _short_transaction(self) -> Iterator[Session]:
        """One short transaction, rolled back on any exception. A database error becomes a
        retryable typed failure, so driver text (which can echo chunk content) is never logged."""
        try:
            with self._uow.transaction() as session:
                yield session
        except SQLAlchemyError:
            raise RetryableJobError(REFRESH_DATABASE_ERROR) from None

    # -- public surface --------------------------------------------------------------

    def stage(self, lease: JobLease, should_stop: Callable[[], bool]) -> RefreshedGeneration | None:
        """Stage the copy for ``lease``. None when already current (the job is SUCCEEDED)."""
        plan = self._preflight(lease)
        if plan is None:
            logger.info(
                "refresh job %s: active generation already has the current lexical fingerprint",
                lease.job_id,
            )
            return None
        generation_id = uuid4()
        extraction_id = uuid4()
        artifact_key = derived_artifact_key(
            lease.tenant_id, lease.document_id, lease.version_id, generation_id
        )
        # One object read and the rebind, before any row exists: a refusal leaves nothing behind.
        artifact = self._rebound_artifact(
            lease, plan, generation_id=generation_id, extraction_id=extraction_id
        )
        try:
            self._create_rows(
                lease,
                plan,
                generation_id=generation_id,
                extraction_id=extraction_id,
                structured_key=artifact_key,
            )
            # One object write, after the row exists (as indexing does); see the module docstring.
            self._write_artifact(artifact_key, artifact)
            copied, batches = self._copy_batches(
                lease,
                plan,
                generation_id=generation_id,
                extraction_id=extraction_id,
                should_stop=should_stop,
            )
            self._verify_counts(lease, generation_id, plan.chunk_count)
        except BaseException:
            # Covers every failure after the generation row may exist. Re-raised unchanged.
            self.abandon_generation(lease, generation_id)
            raise
        logger.info("refresh job %s: staged %d chunks in %d batches", lease.job_id, copied, batches)
        receipt = GenerationReceipt(
            generation_id=generation_id,
            extraction_id=extraction_id,
            embedding_profile_id=plan.embedding_profile_id,
            expected_chunk_count=plan.chunk_count,
            pipeline_fingerprint=lease.pipeline_fingerprint,
        )
        return RefreshedGeneration(source_generation_id=plan.source_generation_id, receipt=receipt)

    def abandon_generation(self, lease: JobLease, generation_id: UUID) -> None:
        """Mark this claim's BUILDING generation FAILED in its own short transaction.

        Secondary errors are logged and swallowed; the caller re-raises its own failure. Never
        touches another claim's generation, a READY generation or the version pointer.
        """
        try:
            with self._uow.transaction() as session:
                self._repository_factory(session).mark_generation_failed(lease, generation_id)
        except Exception:
            logger.exception(
                "refresh job %s: could not mark generation failed; it stays BUILDING",
                lease.job_id,
            )

    # -- steps -------------------------------------------------------------------------

    def _preflight(self, lease: JobLease) -> _Plan | None:
        with self._short_transaction() as session:
            repo = self._repository_factory(session)
            repo.lock_refresh_job(lease)
            source = repo.read_refresh_source(lease)
            if source is None:
                raise TerminalJobError(REFRESH_SOURCE_INVALID)
            require_copyable_source(
                generation_status=source["generation_status"],
                extraction_status=source["extraction_status"],
                embedding_state=source["embedding_state"],
                source_pipeline_fingerprint=str(source["pipeline_fingerprint"]),
                job_pipeline_fingerprint=lease.pipeline_fingerprint,
            )
            if str(source["lexical_fingerprint"] or "") == self._lexical_fingerprint:
                repo.complete_without_publication(lease)
                return None
            source_generation_id: UUID = source["generation_id"]
            summary = repo.summarize_source_chunks(lease, generation_id=source_generation_id)
            language = refresh_language(
                chunk_count=int(summary["chunk_count"]),
                config_count=int(summary["config_count"]),
                language_config=summary["language_config"],
                expected_chunks=int(source["chunk_count"] or 0),
            )
            document = repo.load_source_version(lease)
            if document is None:
                raise TerminalJobError(REFRESH_SOURCE_INVALID)
            reference_ids = repo.load_reference_ids(lease)
            return _Plan(
                source_generation_id=source_generation_id,
                source_extraction_id=source["extraction_id"],
                embedding_profile_id=source["embedding_profile_id"],
                chunk_count=int(summary["chunk_count"]),
                language=language,
                parser_id=str(source["parser_id"]),
                parser_version=str(source["parser_version"]),
                options_hash=str(source["options_hash"]),
                structured_json_object_key=str(source["structured_json_object_key"]),
                page_count=source["page_count"],
                language_detected=str(source["language_detected"]),
                title=str(document["title"]),
                reference_ids=reference_ids,
            )

    def _rebound_artifact(
        self,
        lease: JobLease,
        plan: _Plan,
        *,
        generation_id: UUID,
        extraction_id: UUID,
    ) -> bytes:
        """The source artifact rebound to the new IDs. One object read; no transaction is open."""
        source = self._read_source_object(plan.structured_json_object_key)
        try:
            return rebind_artifact(
                source,
                expected_version_id=lease.version_id,
                expected_generation_id=plan.source_generation_id,
                expected_extraction_id=plan.source_extraction_id,
                generation_id=generation_id,
                extraction_id=extraction_id,
            )
        except (ArtifactError, ValidationError):
            raise TerminalJobError(REFRESH_SOURCE_INVALID) from None

    def _read_source_object(self, key: str) -> bytes:
        try:
            with self._store.open_stream(key) as stream:
                return _read_bounded(stream)
        except StorageNotFound:
            raise TerminalJobError(REFRESH_SOURCE_INVALID) from None
        except (StorageUnavailable, OSError):
            raise RetryableJobError(_STORAGE_UNAVAILABLE) from None
        except StorageError:
            raise TerminalJobError(REFRESH_SOURCE_INVALID) from None
        except _ArtifactTooLargeError:
            raise TerminalJobError(REFRESH_SOURCE_INVALID) from None

    def _create_rows(
        self,
        lease: JobLease,
        plan: _Plan,
        *,
        generation_id: UUID,
        extraction_id: UUID,
        structured_key: str,
    ) -> None:
        with self._short_transaction() as session:
            self._repository_factory(session).create_generation_and_extraction(
                lease,
                document_id=lease.document_id,
                version_id=lease.version_id,
                embedding_profile_id=plan.embedding_profile_id,
                pipeline_fingerprint=lease.pipeline_fingerprint,
                lexical_fingerprint=self._lexical_fingerprint,
                parser_id=plan.parser_id,
                parser_version=plan.parser_version,
                options_hash=plan.options_hash,
                structured_json_object_key=structured_key,
                page_count=plan.page_count,
                language_detected=plan.language_detected,
                generation_id=generation_id,
                extraction_id=extraction_id,
            )

    def _write_artifact(self, key: str, artifact: bytes) -> None:
        """The one object write of the copy. No transaction is open."""
        digest = hashlib.sha256(artifact).hexdigest()
        try:
            self._store.put_stream(
                key,
                io.BytesIO(artifact),
                size_bytes=len(artifact),
                sha256=digest,
                content_type=ARTIFACT_CONTENT_TYPE,
            )
        except StorageUnavailable:
            raise RetryableJobError(_STORAGE_UNAVAILABLE) from None
        except StorageConflict:
            raise TerminalJobError(_ARTIFACT_WRITE_FAILED) from None
        except StorageError:
            raise RetryableJobError(_STORAGE_UNAVAILABLE) from None

    def _copy_batches(
        self,
        lease: JobLease,
        plan: _Plan,
        *,
        generation_id: UUID,
        extraction_id: UUID,
        should_stop: Callable[[], bool],
    ) -> tuple[int, int]:
        """Copy every source chunk in ordinal order. Returns (chunks copied, batches)."""
        self._queue.set_step(lease, JobStep.STAGE)
        after = -1
        copied = 0
        batches = 0
        while True:
            self._before_batch(lease, should_stop)
            rows = self._read_page(lease, plan, after_ordinal=after)
            if not rows:
                return copied, batches
            # Built outside any transaction, with the indexing chunk-ID scheme (uuid5 of the
            # extraction and the ordinal), so chunk IDs of a refresh match those of an index.
            chunks = [
                chunk_from_source_row(
                    row,
                    chunk_id=uuid5(extraction_id, str(int(row["ordinal"]))),
                )
                for row in rows
            ]
            after = int(rows[-1]["ordinal"])
            self._write_batch(
                lease,
                plan,
                generation_id=generation_id,
                extraction_id=extraction_id,
                chunks=chunks,
            )
            copied += len(chunks)
            batches += 1

    def _read_page(
        self, lease: JobLease, plan: _Plan, *, after_ordinal: int
    ) -> Sequence[RowMapping]:
        with self._short_transaction() as session:
            return self._repository_factory(session).read_source_chunks(
                lease,
                generation_id=plan.source_generation_id,
                after_ordinal=after_ordinal,
                limit=self._batch_size,
            )

    def _write_batch(
        self,
        lease: JobLease,
        plan: _Plan,
        *,
        generation_id: UUID,
        extraction_id: UUID,
        chunks: Sequence[IndexedChunk],
    ) -> None:
        """Chunks, identifier rows and copied embeddings, in one fenced transaction."""
        with self._short_transaction() as session:
            repo = self._repository_factory(session)
            repo.insert_chunks_batch(
                lease,
                generation_id=generation_id,
                extraction_id=extraction_id,
                document_id=lease.document_id,
                version_id=lease.version_id,
                language=plan.language,
                chunks=chunks,
                identifier_kinds=self._identifier_kinds,
                document_title=plan.title,
                reference_ids=plan.reference_ids,
            )
            copied_vectors = repo.copy_embeddings_batch(
                lease,
                embedding_profile_id=plan.embedding_profile_id,
                source_generation_id=plan.source_generation_id,
                chunk_ids=[chunk.id for chunk in chunks],
            )
            if copied_vectors != len(chunks):
                # The source lacks an embedding or a matching hash for a chunk: keep nothing.
                raise TerminalJobError(REFRESH_SOURCE_INVALID)

    def _before_batch(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        """Stop before the next batch on shutdown, or when the lease cannot be renewed."""
        if should_stop():
            raise RetryableJobError(JOB_INTERRUPTED_CODE)
        if not self._queue.heartbeat(lease, lease_seconds=self._lease_seconds):
            raise LeaseLost(lease.job_id)

    def _verify_counts(self, lease: JobLease, generation_id: UUID, expected: int) -> None:
        with self._short_transaction() as session:
            repo = self._repository_factory(session)
            chunks = repo.count_chunks(tenant_id=lease.tenant_id, generation_id=generation_id)
            vectors = repo.count_embeddings(tenant_id=lease.tenant_id, generation_id=generation_id)
        if chunks != expected or vectors != expected:
            raise TerminalJobError(STAGING_COUNT_MISMATCH_CODE)
