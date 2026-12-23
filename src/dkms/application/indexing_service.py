"""Pipeline orchestration that stages one PRIVATE index generation (plan 5.3, 8.2, 8.3; MVP-021b).

``IndexingService.stage`` turns one leased ``INDEX_VERSION``/``REINDEX_VERSION`` job into complete
BUILDING rows: generation, extraction, chunks and one vector per chunk, plus the canonical
extraction JSON in the object store. It never publishes anything. It never marks a job SUCCEEDED,
never sets a version's active generation or the document search pointer, and never marks a
generation READY. Publication is MVP-022.

Stages, in order (each step names its ``JobStep``):

1. DOWNLOAD: one short read transaction loads the version lineage and the tenant's ACTIVE
   embedding profile. The provider identity is checked against the profile. The original is then
   streamed to a private temporary directory while its SHA-256 and size are computed. No DB
   session is open during IO, parsing or embedding.
2. PARSE: ``ParsingStep.run`` (the isolated child process) returns a ``ParsedDocument``.
3. CHUNK: the injected chunker produces contiguous chunks. Ordinals and chunk IDs use the
   extraction ID, which is generated here so that chunk IDs exist before the rows do.
4. Generation rows: one fenced transaction creates the BUILDING generation and extraction with the
   caller-supplied IDs, so the structured key ``derived_artifact_key`` is known. The canonical
   JSON artifact (with an identity block) is then written to that key. The extraction stays
   BUILDING and unpublished, so writing after the row is safe.
5. EMBED/STAGE: chunks are processed in groups of at most ``STAGE_BATCH_SIZE`` (100). Each group is
   embedded in batches of ``embed_batch_size`` (default 4) with no transaction open, and then
   staged in one short fenced transaction (chunks, their identifier rows and vectors together;
   S11-014c). Before each embedding batch the lease is renewed; a failed renewal (lease lost)
   stops further staging.
6. STAGE verification: a final short transaction checks that the chunk and embedding counts equal
   the number of chunks produced.

Any exception after the generation rows are attempted calls ``mark_generation_failed`` in its own
short transaction (secondary errors are logged and swallowed) and then re-raises. Only this
claim's BUILDING generation is touched.

Failure mapping is public and typed: ``RetryableJobError`` for transient storage or model outages
and interruption, ``TerminalJobError`` for input, identity or limit problems. A lost lease raises
``LeaseLost`` unchanged so that nothing is recorded for a stale attempt.
"""

from __future__ import annotations

import hashlib
import io
import logging
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from dkms.adapters.db.repositories.indexing import IndexingRepository
from dkms.adapters.indexing.chunker import ChunkingError
from dkms.adapters.parsing.artifact import serialize_artifact
from dkms.adapters.storage.errors import StorageIntegrityError, StorageObjectError
from dkms.adapters.storage.keys import derived_artifact_key
from dkms.application.job_queue import LeaseLost
from dkms.application.pipeline import (
    CHUNK_MAX_TOKENS,
    CHUNK_OVERLAP_TOKENS,
    compute_lexical_fingerprint,
)
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.domain import JsonValue
from dkms.domain.identifiers import IdentifierKind, parse_identifier_kinds
from dkms.domain.indexing import (
    CHUNK_SPECIAL_TOKEN_OVERHEAD,
    CHUNKER_ALGORITHM_VERSION,
    GenerationReceipt,
    IndexedChunk,
    ParsedDocument,
)
from dkms.domain.jobs import JobLease, JobStep
from dkms.ports.chunker import Chunker
from dkms.ports.embeddings import (
    EmbeddingError,
    EmbeddingInputError,
    EmbeddingProvider,
    EmbeddingUnavailable,
    ProfileMismatchError,
    ProfileValues,
    check_profile_matches,
    profile_values_from_mapping,
)
from dkms.ports.object_store import (
    ObjectStore,
    StorageConflict,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
)
from dkms.worker.handlers import RetryableJobError, TerminalJobError
from dkms.worker.pause_seam import NoPause, PauseHook

__all__ = [
    "EMBED_BATCH_SIZE",
    "STAGE_BATCH_SIZE",
    "IndexingService",
    "LeaseProgress",
    "ParsingRunner",
    "RepositoryFactory",
]

logger = logging.getLogger("dkms.indexing")

# Plan 8.3: batches of 4 documents on CPU. There is no Settings field for this (benchmark first).
EMBED_BATCH_SIZE: Final = 4
# Staging transaction unit (plan 8.3 suggests about 100; the repository hard cap is 200).
STAGE_BATCH_SIZE: Final = 100
_READ_BYTES: Final = 64 * 1024
_ARTIFACT_CONTENT_TYPE: Final = "application/json"
# Private per-job directory holding the staged original (removed in finally; swept after a crash by
# the worker startup, S11-016c F-07). Public so the sweep and this module share one spelling.
STAGE_DIR_PREFIX: Final = "dkms-stage-"


class ParsingRunner(Protocol):
    """The part of ``worker.parsing_step.ParsingStep`` this service uses."""

    def run(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        should_stop: Callable[[], bool],
    ) -> ParsedDocument: ...

    def cancel(self) -> None: ...


class LeaseProgress(Protocol):
    """The part of ``application.job_queue.JobQueue`` this service uses (fenced, short txns)."""

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool: ...

    def set_step(self, lease: JobLease, step: JobStep) -> None: ...


RepositoryFactory = Callable[[Session], IndexingRepository]


@dataclass(frozen=True)
class _Source:
    document_id: UUID
    version_id: UUID
    object_key: str
    sha256: str
    size_bytes: int
    mime_type: str
    language: str
    title: str
    reference_ids: tuple[str, ...]


class IndexingService:
    """Stages one private generation for one leased job. Holds no DB session between calls."""

    def __init__(
        self,
        unit_of_work: UnitOfWork,
        object_store: ObjectStore,
        parsing_step: ParsingRunner,
        chunker: Chunker,
        embedder: EmbeddingProvider,
        job_queue: LeaseProgress,
        settings: Settings,
        *,
        tokenizer_identity: str,
        embed_batch_size: int = EMBED_BATCH_SIZE,
        repository_factory: RepositoryFactory = IndexingRepository,
        temp_root: Path | None = None,
        pause: PauseHook | None = None,
        embed_retry_delays: Sequence[float] = (),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if embed_batch_size < 1:
            raise ValueError("embed_batch_size must be at least 1")
        if not tokenizer_identity:
            raise ValueError("tokenizer_identity must be non-empty")
        self._uow = unit_of_work
        self._store = object_store
        self._parsing = parsing_step
        self._chunker = chunker
        self._embedder = embedder
        self._queue = job_queue
        self._settings = settings
        self._tokenizer_identity = tokenizer_identity
        self._embed_batch_size = embed_batch_size
        # Waits before retrying one batch when the provider is unavailable (ADR 019), so that a
        # brief outage does not throw away the parse.
        self._embed_retry_delays = tuple(embed_retry_delays)
        self._sleep = sleep
        self._repository_factory = repository_factory
        self._temp_root = temp_root
        self._pause: PauseHook = pause if pause is not None else NoPause()
        # Enabled identifier kinds (DKMS_IDENTIFIER_PATTERNS). Settings validation has already
        # parsed the same value, so this cannot fail here.
        self._identifier_kinds: frozenset[IdentifierKind] = parse_identifier_kinds(
            settings.identifier_patterns
        )
        # Lexical identity written to every generation this service stages (S11-014e1).
        self._lexical_fingerprint: str = compute_lexical_fingerprint(settings)

    # -- public surface --------------------------------------------------------------

    def cancel(self) -> None:
        """Forward the shutdown hook to the parsing child (permanent for this process)."""
        self._parsing.cancel()

    def stage(self, lease: JobLease, should_stop: Callable[[], bool]) -> GenerationReceipt:
        """Stage one private generation for ``lease``. Returns the receipt; publishes nothing."""
        self._queue.set_step(lease, JobStep.DOWNLOAD)
        source, profile = self._load_inputs(lease)
        with tempfile.TemporaryDirectory(prefix=STAGE_DIR_PREFIX, dir=self._temp_root) as tmp:
            local = Path(tmp) / "source.bin"
            self._download(source, local, should_stop)
            return self._parse_chunk_and_stage(lease, source, profile, local, should_stop)

    def abandon_generation(self, lease: JobLease, generation_id: UUID) -> None:
        """Mark this claim's BUILDING generation FAILED in its own short transaction.

        Secondary errors are logged and swallowed; the caller re-raises its original failure.
        Never touches another claim's generation, a READY generation or the version pointer.
        """
        try:
            with self._uow.transaction() as session:
                self._repository_factory(session).mark_generation_failed(lease, generation_id)
        except Exception:
            logger.exception(
                "job %s: could not mark generation %s failed; it stays BUILDING and unpublished",
                lease.job_id,
                generation_id,
            )

    # -- step 1: inputs and DOWNLOAD ---------------------------------------------------

    def _load_inputs(self, lease: JobLease) -> tuple[_Source, _ProfileRecord]:
        with self._uow.transaction() as session:
            repo = self._repository_factory(session)
            version = repo.load_source_version(lease)
            profile_row = repo.load_active_embedding_profile(lease.tenant_id)
            reference_ids = repo.load_reference_ids(lease) if version is not None else ()
        if version is None:
            raise TerminalJobError("SOURCE_UNAVAILABLE")
        if profile_row is None:
            raise TerminalJobError("EMBEDDING_PROFILE_MISSING")
        try:
            values = profile_values_from_mapping(dict(profile_row))
            check_profile_matches(self._embedder, values)
        except ProfileMismatchError:
            raise TerminalJobError("EMBEDDING_PROFILE_MISMATCH") from None
        source = _Source(
            document_id=version["document_id"],
            version_id=version["version_id"],
            object_key=version["object_key"],
            sha256=str(version["sha256"]).strip(),
            size_bytes=int(version["size_bytes"]),
            mime_type=version["mime_type"],
            language=version["language"],
            title=version["title"],
            reference_ids=reference_ids,
        )
        return source, _ProfileRecord(id=profile_row["id"], values=values)

    def _download(
        self, source: _Source, destination: Path, should_stop: Callable[[], bool]
    ) -> None:
        digest = hashlib.sha256()
        written = 0
        try:
            with (
                self._store.open_stream(source.object_key) as stream,
                destination.open("wb") as out,
            ):
                while True:
                    if should_stop():
                        raise RetryableJobError("JOB_INTERRUPTED")
                    block = stream.read(_READ_BYTES)
                    if not block:
                        break
                    written += len(block)
                    if written > source.size_bytes:
                        # Longer than the recorded original: stop before writing more.
                        raise TerminalJobError("SOURCE_HASH_MISMATCH")
                    digest.update(block)
                    out.write(block)
        except StorageNotFound:
            raise TerminalJobError("SOURCE_UNAVAILABLE") from None
        except (StorageIntegrityError, StorageObjectError):
            raise TerminalJobError("SOURCE_HASH_MISMATCH") from None
        except StorageUnavailable:
            raise RetryableJobError("STORAGE_UNAVAILABLE") from None
        except StorageError:
            raise RetryableJobError("STORAGE_UNAVAILABLE") from None
        if written != source.size_bytes or digest.hexdigest() != source.sha256:
            raise TerminalJobError("SOURCE_HASH_MISMATCH")

    # -- steps 2 to 6 ----------------------------------------------------------------

    def _parse_chunk_and_stage(
        self,
        lease: JobLease,
        source: _Source,
        profile: _ProfileRecord,
        local: Path,
        should_stop: Callable[[], bool],
    ) -> GenerationReceipt:
        extraction_id = uuid4()
        generation_id = uuid4()

        self._queue.set_step(lease, JobStep.PARSE)
        self._pause.reached("before_parse", should_stop)  # test-only seam (ADR 013)
        parsed = self._parsing.run(
            local,
            source.mime_type,
            language_hint=source.language,
            should_stop=should_stop,
        )
        self._pause.reached("after_extraction", should_stop)  # test-only seam (ADR 013)

        self._queue.set_step(lease, JobStep.CHUNK)
        chunks = self._chunk(parsed, extraction_id)

        artifact_key = _artifact_key(lease, source, generation_id)
        artifact = self._artifact_bytes(
            lease, source, profile, parsed, generation_id, extraction_id
        )

        try:
            self._create_rows(
                lease,
                source,
                profile,
                parsed,
                generation_id=generation_id,
                extraction_id=extraction_id,
                structured_key=artifact_key,
            )
            self._write_artifact(artifact_key, artifact)
            self._embed_and_stage(
                lease, source, profile, generation_id, extraction_id, chunks, should_stop
            )
            self._verify_counts(lease, generation_id, len(chunks))
        except BaseException:
            # Covers failures after the generation exists (and a create that never committed,
            # where the fenced UPDATE matches nothing). Re-raised unchanged.
            self.abandon_generation(lease, generation_id)
            raise

        return GenerationReceipt(
            generation_id=generation_id,
            extraction_id=extraction_id,
            embedding_profile_id=profile.id,
            expected_chunk_count=len(chunks),
            pipeline_fingerprint=lease.pipeline_fingerprint,
        )

    def _chunk(self, parsed: ParsedDocument, extraction_id: UUID) -> list[IndexedChunk]:
        try:
            chunks = list(
                self._chunker.chunk(
                    parsed,
                    extraction_id=extraction_id,
                    max_tokens=CHUNK_MAX_TOKENS,
                    overlap_tokens=CHUNK_OVERLAP_TOKENS,
                )
            )
        except ChunkingError as exc:
            raise TerminalJobError(exc.code.value) from None
        if not chunks:
            raise TerminalJobError("NO_EXTRACTABLE_TEXT")
        if len(chunks) > self._settings.max_chunks:
            raise TerminalJobError("TOO_MANY_CHUNKS")
        return chunks

    def _artifact_bytes(
        self,
        lease: JobLease,
        source: _Source,
        profile: _ProfileRecord,
        parsed: ParsedDocument,
        generation_id: UUID,
        extraction_id: UUID,
    ) -> bytes:
        identity: dict[str, JsonValue] = {
            "schema_version": 1,
            "generation_id": str(generation_id),
            "extraction_id": str(extraction_id),
            "pipeline_fingerprint": lease.pipeline_fingerprint,
            "source": {
                "sha256": source.sha256,
                "size_bytes": source.size_bytes,
                "mime_type": source.mime_type,
            },
            "parser": {
                "id": parsed.parser_id,
                "version": parsed.parser_version,
                "options_hash": parsed.options_hash,
            },
            "tokenizer": {"identity": self._tokenizer_identity},
            "chunking": {
                "algorithm_version": CHUNKER_ALGORITHM_VERSION,
                "max_tokens": CHUNK_MAX_TOKENS,
                "overlap_tokens": CHUNK_OVERLAP_TOKENS,
                "special_token_overhead": CHUNK_SPECIAL_TOKEN_OVERHEAD,
            },
            "embedding": {
                "profile_id": str(profile.id),
                "model_id": profile.values.model_id,
                "model_revision": profile.values.model_revision,
                "dimensions": profile.values.dimensions,
                "preprocessing_hash": profile.values.preprocessing_hash,
            },
        }
        return serialize_artifact(
            parsed,
            version_id=source.version_id,
            source_sha256=source.sha256,
            generation_id=generation_id,
            extraction_id=extraction_id,
            identity=identity,
        )

    def _create_rows(
        self,
        lease: JobLease,
        source: _Source,
        profile: _ProfileRecord,
        parsed: ParsedDocument,
        *,
        generation_id: UUID,
        extraction_id: UUID,
        structured_key: str,
    ) -> None:
        with self._uow.transaction() as session:
            self._repository_factory(session).create_generation_and_extraction(
                lease,
                document_id=source.document_id,
                version_id=source.version_id,
                embedding_profile_id=profile.id,
                pipeline_fingerprint=lease.pipeline_fingerprint,
                lexical_fingerprint=self._lexical_fingerprint,
                parser_id=parsed.parser_id,
                parser_version=parsed.parser_version,
                options_hash=parsed.options_hash,
                structured_json_object_key=structured_key,
                page_count=parsed.page_count,
                language_detected=parsed.language,
                generation_id=generation_id,
                extraction_id=extraction_id,
            )

    def _write_artifact(self, key: str, artifact: bytes) -> None:
        digest = hashlib.sha256(artifact).hexdigest()
        try:
            self._store.put_stream(
                key,
                io.BytesIO(artifact),
                size_bytes=len(artifact),
                sha256=digest,
                content_type=_ARTIFACT_CONTENT_TYPE,
            )
        except StorageUnavailable:
            raise RetryableJobError("STORAGE_UNAVAILABLE") from None
        except StorageConflict:
            raise TerminalJobError("ARTIFACT_WRITE_FAILED") from None
        except StorageError:
            raise RetryableJobError("STORAGE_UNAVAILABLE") from None

    def _embed_and_stage(
        self,
        lease: JobLease,
        source: _Source,
        profile: _ProfileRecord,
        generation_id: UUID,
        extraction_id: UUID,
        chunks: Sequence[IndexedChunk],
        should_stop: Callable[[], bool],
    ) -> None:
        self._queue.set_step(lease, JobStep.EMBED)
        for start in range(0, len(chunks), STAGE_BATCH_SIZE):
            group = chunks[start : start + STAGE_BATCH_SIZE]
            vectors = self._embed_group(lease, group, should_stop)
            self._stage_group(
                lease,
                source,
                profile,
                generation_id,
                extraction_id,
                group,
                vectors,
                should_stop,
            )

    def _embed_group(
        self,
        lease: JobLease,
        group: Sequence[IndexedChunk],
        should_stop: Callable[[], bool],
    ) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(group), self._embed_batch_size):
            texts = [chunk.content for chunk in group[start : start + self._embed_batch_size]]
            vectors.extend(self._embed_with_retry(lease, texts, should_stop))
        return vectors

    def _embed_with_retry(
        self, lease: JobLease, texts: Sequence[str], should_stop: Callable[[], bool]
    ) -> list[list[float]]:
        delays = iter(self._embed_retry_delays)
        while True:
            self._before_batch(lease, should_stop)
            try:
                return self._embed(texts)
            except RetryableJobError:
                delay = next(delays, None)
                if delay is None:
                    raise
            while delay > 0 and not should_stop():  # short steps, so shutdown stays prompt
                self._sleep(min(delay, 1.0))
                delay -= 1.0

    def _before_batch(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        """Stop before the next batch if shutdown was requested or the lease cannot be renewed."""
        if should_stop():
            raise RetryableJobError("JOB_INTERRUPTED")
        if not self._queue.heartbeat(lease, lease_seconds=self._settings.worker_lease_seconds):
            raise LeaseLost(lease.job_id)

    def _embed(self, texts: Sequence[str]) -> list[list[float]]:
        try:
            vectors = self._embedder.embed_documents(list(texts))
        except EmbeddingUnavailable:
            raise RetryableJobError("EMBEDDING_UNAVAILABLE") from None
        except EmbeddingInputError:
            raise TerminalJobError("EMBEDDING_INPUT_INVALID") from None
        except ProfileMismatchError:
            raise TerminalJobError("EMBEDDING_PROFILE_MISMATCH") from None
        except EmbeddingError:
            raise TerminalJobError("EMBEDDING_OUTPUT_INVALID") from None
        if len(vectors) != len(texts):
            raise TerminalJobError("EMBEDDING_OUTPUT_INVALID")
        return [list(vector) for vector in vectors]

    def _stage_group(
        self,
        lease: JobLease,
        source: _Source,
        profile: _ProfileRecord,
        generation_id: UUID,
        extraction_id: UUID,
        group: Sequence[IndexedChunk],
        vectors: Sequence[Sequence[float]],
        should_stop: Callable[[], bool],
    ) -> None:
        if should_stop():
            raise RetryableJobError("JOB_INTERRUPTED")
        rows = [
            (chunk.id, vector, chunk.content_hash)
            for chunk, vector in zip(group, vectors, strict=True)
        ]
        with self._uow.transaction() as session:
            repo = self._repository_factory(session)
            repo.insert_chunks_batch(
                lease,
                generation_id=generation_id,
                extraction_id=extraction_id,
                document_id=source.document_id,
                version_id=source.version_id,
                language=source.language,
                chunks=group,
                identifier_kinds=self._identifier_kinds,
                document_title=source.title,
                reference_ids=source.reference_ids,
            )
            try:
                repo.insert_embeddings_batch(
                    lease,
                    embedding_profile_id=profile.id,
                    rows=rows,
                )
            except ValueError:
                # Vector contract violated by the provider output (never repaired).
                raise TerminalJobError("EMBEDDING_OUTPUT_INVALID") from None

    def _verify_counts(self, lease: JobLease, generation_id: UUID, expected: int) -> None:
        self._queue.set_step(lease, JobStep.STAGE)
        with self._uow.transaction() as session:
            repo = self._repository_factory(session)
            chunks = repo.count_chunks(tenant_id=lease.tenant_id, generation_id=generation_id)
            vectors = repo.count_embeddings(tenant_id=lease.tenant_id, generation_id=generation_id)
        if chunks != expected or vectors != expected:
            raise TerminalJobError("STAGING_COUNT_MISMATCH")


@dataclass(frozen=True)
class _ProfileRecord:
    id: UUID
    values: ProfileValues


def _artifact_key(lease: JobLease, source: _Source, generation_id: UUID) -> str:
    return derived_artifact_key(
        lease.tenant_id, source.document_id, source.version_id, generation_id
    )
