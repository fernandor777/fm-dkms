"""MVP-021b: IndexingService orchestration and the pipeline handler, with in-memory fakes.

The fakes model only the ports (object store, embedder, job queue) and the repository surface the
service calls. The repository fake snapshots and restores its state on a failing transaction, so
a failed batch rolls back like PostgreSQL would. The real text parser and token-aware chunker run
underneath; the tokenizer is the deterministic word fixture (never BGE-M3 in unit tests).
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

import pytest

from dkms.adapters.db.repositories.indexing import GenerationAlreadyStaged
from dkms.adapters.indexing.chunker import ChunkingError, ChunkingErrorCode, TokenAwareChunker
from dkms.adapters.parsing import text as text_parser
from dkms.adapters.parsing.artifact import load_artifact
from dkms.adapters.storage.keys import derived_artifact_key
from dkms.application.indexing_service import (
    EMBED_BATCH_SIZE,
    STAGE_BATCH_SIZE,
    IndexingService,
)
from dkms.application.job_queue import LeaseLost
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.config import Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.indexing import GenerationReceipt, ParsedDocument
from dkms.domain.jobs import JobKind, JobLease, JobStep
from dkms.ports.embeddings import (
    EmbeddingInputError,
    EmbeddingUnavailable,
    ProfileMismatchError,
)
from dkms.ports.object_store import StorageNotFound, StorageUnavailable, StoredObject
from dkms.worker.handlers import RetryableJobError, TerminalJobError
from dkms.worker.pipeline import (
    PUBLICATION_PENDING_CODE,
    IndexingPipelineHandler,
    publication_pending,
)
from fixtures.tokenizers import WordTokenizer

TENANT = "tenant-a"
MODEL_ID = "BAAI/bge-m3"
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
PREPROCESSING = preprocessing_hash()
FINGERPRINT = "d" * 64
TEXT_BYTES = (
    "# Requisitos para el permiso de construcción en zona húmeda.\n\n"
    + "\n\n".join(
        f"## Sección {i}\n\nPárrafo {i} con detalle normativo número {i}." for i in range(1, 260)
    )
).encode("utf-8")
SOURCE_SHA = hashlib.sha256(TEXT_BYTES).hexdigest()


# -- fakes -----------------------------------------------------------------------------


class FakeObjectStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.read_error: Exception | None = None
        self.put_error: Exception | None = None
        self.on_read: Callable[[], None] | None = None

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        *,
        size_bytes: int,
        sha256: str,
        content_type: str,
    ) -> StoredObject:
        if self.put_error is not None:
            raise self.put_error
        data = stream.read()
        assert len(data) == size_bytes and hashlib.sha256(data).hexdigest() == sha256
        self.objects[key] = data
        return StoredObject(
            key=key, checksum_sha256=sha256, size_bytes=size_bytes, content_type=content_type
        )

    @contextmanager
    def open_stream(self, key: str) -> Iterator[Any]:
        if self.read_error is not None:
            raise self.read_error
        if key not in self.objects:
            raise StorageNotFound("object not found")
        yield _Reader(self.objects[key], self)

    def stat(self, key: str) -> Any:  # pragma: no cover - not used by the service
        raise NotImplementedError

    def ping(self) -> None:  # pragma: no cover - not used by the service
        return None


class _Reader:
    def __init__(self, data: bytes, store: FakeObjectStore) -> None:
        self._buffer = io.BytesIO(data)
        self._store = store

    def read(self, size: int) -> bytes:
        if self._store.on_read is not None:
            self._store.on_read()
        return self._buffer.read(size)


class FakeEmbedder:
    model_id = MODEL_ID
    model_revision = MODEL_REVISION
    dimensions = 1024
    preprocessing_hash = PREPROCESSING

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.before_call: Callable[[int], None] | None = None
        self.error: Exception | None = None
        self.error_on_call: int | None = None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        index = len(self.calls)
        self.calls.append(list(texts))
        if self.before_call is not None:
            self.before_call(index)
        if self.error is not None and (self.error_on_call in (None, index)):
            raise self.error
        value = 1.0 / (1024**0.5)
        return [[value] * 1024 for _ in texts]

    def embed_query(self, query: str) -> list[float]:  # pragma: no cover - not used
        raise NotImplementedError


class FakeQueue:
    """Records fenced step writes and scripted heartbeats. No success or fail path exists."""

    def __init__(self, heartbeats: Callable[[int], bool] | None = None) -> None:
        self.steps: list[JobStep] = []
        self.heartbeat_calls = 0
        self._heartbeats = heartbeats or (lambda _n: True)

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool:
        assert lease_seconds > 0
        self.heartbeat_calls += 1
        return self._heartbeats(self.heartbeat_calls)

    def set_step(self, lease: JobLease, step: JobStep) -> None:
        self.steps.append(step)


class _Db:
    """Relational state shared by the fake repositories and the fake unit of work."""

    def __init__(self) -> None:
        self.versions: dict[tuple[str, UUID, UUID], dict[str, Any]] = {}
        self.profiles: list[dict[str, Any]] = []
        self.generations: dict[UUID, dict[str, Any]] = {}
        self.extractions: dict[UUID, dict[str, Any]] = {}
        self.chunks: dict[UUID, dict[str, Any]] = {}
        self.embeddings: dict[UUID, dict[str, Any]] = {}
        self.failed_marks: list[UUID] = []
        self.mark_error: Exception | None = None
        # S11-014c: reference IDs of the document, and the identifier inputs of every batch.
        self.reference_ids: tuple[str, ...] = ()
        self.batch_identifier_calls: list[dict[str, Any]] = []


class FakeUnitOfWork:
    def __init__(self, db: _Db) -> None:
        self._db = db
        self.commits = 0

    @contextmanager
    def transaction(self) -> Iterator[object]:
        snapshot = copy.deepcopy(
            (
                self._db.generations,
                self._db.extractions,
                self._db.chunks,
                self._db.embeddings,
                self._db.failed_marks,
            )
        )
        try:
            yield object()
        except BaseException:
            (
                self._db.generations,
                self._db.extractions,
                self._db.chunks,
                self._db.embeddings,
                self._db.failed_marks,
            ) = snapshot
            raise
        self.commits += 1


class FakeRepo:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def load_source_version(self, lease: JobLease) -> dict[str, Any] | None:
        return self._db.versions.get((lease.tenant_id, lease.document_id, lease.version_id))

    def load_reference_ids(self, lease: JobLease) -> tuple[str, ...]:
        return self._db.reference_ids

    def load_active_embedding_profile(self, tenant_id: str) -> dict[str, Any] | None:
        for row in self._db.profiles:
            if row["tenant_id"] == tenant_id and row["active"]:
                return row
        return None

    def create_generation_and_extraction(
        self,
        lease: JobLease,
        *,
        document_id: UUID,
        version_id: UUID,
        embedding_profile_id: UUID,
        pipeline_fingerprint: str,
        lexical_fingerprint: str,
        parser_id: str,
        parser_version: str,
        options_hash: str,
        structured_json_object_key: str,
        page_count: int | None,
        language_detected: str,
        generation_id: UUID | None = None,
        extraction_id: UUID | None = None,
    ) -> tuple[UUID, UUID]:
        gen = generation_id or uuid.uuid4()
        ext = extraction_id or uuid.uuid4()
        for row in self._db.generations.values():
            if row["job_id"] == lease.job_id and row["claim"] == lease.claim_generation:
                raise GenerationAlreadyStaged(lease.job_id, lease.claim_generation)
        assert pipeline_fingerprint == lease.pipeline_fingerprint
        self._db.generations[gen] = {
            "status": "BUILDING",
            "job_id": lease.job_id,
            "claim": lease.claim_generation,
            "version_id": version_id,
            "document_id": document_id,
            "embedding_profile_id": embedding_profile_id,
            "key": structured_json_object_key,
            "lexical_fingerprint": lexical_fingerprint,
        }
        self._db.extractions[ext] = {
            "generation_id": gen,
            "status": "BUILDING",
            "key": structured_json_object_key,
            "language": language_detected,
        }
        return gen, ext

    def _owned_building(self, lease: JobLease, generation_id: UUID) -> None:
        row = self._db.generations.get(generation_id)
        if row is None or row["job_id"] != lease.job_id or row["claim"] != lease.claim_generation:
            raise LeaseLost(lease.job_id)
        if row["status"] != "BUILDING":
            raise LeaseLost(lease.job_id)

    def insert_chunks_batch(
        self,
        lease: JobLease,
        *,
        generation_id: UUID,
        extraction_id: UUID,
        document_id: UUID,
        version_id: UUID,
        language: str,
        chunks: Sequence[Any],
        identifier_kinds: Collection[Any],
        document_title: str,
        reference_ids: Sequence[str],
    ) -> int:
        self._owned_building(lease, generation_id)
        self._db.batch_identifier_calls.append(
            {
                "kinds": frozenset(str(kind) for kind in identifier_kinds),
                "document_title": document_title,
                "reference_ids": tuple(reference_ids),
                "ordinals": [chunk.ordinal for chunk in chunks],
            }
        )
        for chunk in chunks:
            assert chunk.id not in self._db.chunks, "duplicate chunk id"
            self._db.chunks[chunk.id] = {
                "generation_id": generation_id,
                "ordinal": chunk.ordinal,
                "extraction_id": extraction_id,
                "content_hash": chunk.content_hash,
            }
        return len(chunks)

    def insert_embeddings_batch(
        self,
        lease: JobLease,
        *,
        embedding_profile_id: UUID,
        rows: Sequence[tuple[UUID, Sequence[float], str]],
    ) -> int:
        for chunk_id, vector, content_hash in rows:
            if len(vector) != 1024:
                raise ValueError("embedding has the wrong dimensions")
            chunk = self._db.chunks.get(chunk_id)
            if chunk is None or chunk["content_hash"] != content_hash:
                raise ValueError("embedding targets a chunk not staged by this attempt")
            self._db.embeddings[chunk_id] = {"profile": embedding_profile_id}
        return len(rows)

    def mark_generation_failed(self, lease: JobLease, generation_id: UUID) -> bool:
        if self._db.mark_error is not None:
            raise self._db.mark_error
        self._db.failed_marks.append(generation_id)
        row = self._db.generations.get(generation_id)
        if row is None or row["job_id"] != lease.job_id or row["claim"] != lease.claim_generation:
            return False
        if row["status"] != "BUILDING":
            return False
        row["status"] = "FAILED"
        for ext in self._db.extractions.values():
            if ext["generation_id"] == generation_id and ext["status"] == "BUILDING":
                ext["status"] = "FAILED"
        return True

    def count_chunks(self, *, tenant_id: str, generation_id: UUID) -> int:
        return sum(1 for c in self._db.chunks.values() if c["generation_id"] == generation_id)

    def count_embeddings(self, *, tenant_id: str, generation_id: UUID) -> int:
        staged = {cid for cid, c in self._db.chunks.items() if c["generation_id"] == generation_id}
        return sum(1 for cid in self._db.embeddings if cid in staged)


class TextParsingRunner:
    """Stands in for ParsingStep: runs the real TXT parser in-process (no child, no DB)."""

    def __init__(self) -> None:
        self.cancelled = 0
        self.error: Exception | None = None
        self.parser = text_parser.TextDocumentParser()

    def run(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        should_stop: Callable[[], bool],
    ) -> ParsedDocument:
        if self.error is not None:
            raise self.error
        return self.parser.parse(
            input_file, mime_type, language_hint=language_hint, timeout_seconds=60
        )

    def cancel(self) -> None:
        self.cancelled += 1


# -- harness ---------------------------------------------------------------------------


class Harness:
    def __init__(self, tmp_path: Path, *, max_chunks: int = 5000) -> None:
        self.db = _Db()
        self.uow = FakeUnitOfWork(self.db)
        self.store = FakeObjectStore()
        self.embedder = FakeEmbedder()
        self.parsing = TextParsingRunner()
        self.queue = FakeQueue()
        self.settings = Settings(_env_file=None, environment="test", max_chunks=max_chunks)
        self.temp_root = tmp_path / "temp"
        self.temp_root.mkdir()
        self.tenant = TENANT
        self.document_id = uuid.uuid4()
        self.version_id = uuid.uuid4()
        self.profile_id = uuid.uuid4()
        self.job_id = uuid.uuid4()
        self.lease = JobLease(
            job_id=self.job_id,
            kind=JobKind.INDEX_VERSION,
            tenant_id=TENANT,
            document_id=self.document_id,
            version_id=self.version_id,
            worker_id="worker-1",
            claim_generation=1,
            lease_until=datetime.now(UTC) + timedelta(seconds=120),
            pipeline_fingerprint=FINGERPRINT,
            attempt=1,
        )
        self.object_key = f"originals/{uuid.uuid4()}"
        self.store.objects[self.object_key] = TEXT_BYTES
        self.db.versions[(TENANT, self.document_id, self.version_id)] = {
            "version_id": self.version_id,
            "document_id": self.document_id,
            "object_key": self.object_key,
            "sha256": SOURCE_SHA,
            "size_bytes": len(TEXT_BYTES),
            "mime_type": "text/markdown",
            "language": "es",
            "title": "Permiso de construcción",
        }
        self.db.profiles.append(
            {
                "id": self.profile_id,
                "tenant_id": TENANT,
                "model_id": MODEL_ID,
                "model_revision": MODEL_REVISION,
                "dimensions": 1024,
                "preprocessing_hash": PREPROCESSING,
                "active": True,
            }
        )

    def service(
        self, *, batch: int = EMBED_BATCH_SIZE, retry: Sequence[float] = ()
    ) -> IndexingService:
        self.slept: list[float] = []
        return IndexingService(
            self.uow,  # type: ignore[arg-type]
            self.store,  # type: ignore[arg-type]
            self.parsing,
            TokenAwareChunker(WordTokenizer(), max_chunks=self.settings.max_chunks),
            self.embedder,  # type: ignore[arg-type]
            self.queue,
            self.settings,
            tokenizer_identity="fake-word-tokenizer-v1",
            embed_batch_size=batch,
            repository_factory=lambda _session: FakeRepo(self.db),  # type: ignore[arg-type,return-value]
            temp_root=self.temp_root,
            embed_retry_delays=retry,
            sleep=self.slept.append,
        )

    def stage(self, service: IndexingService | None = None) -> GenerationReceipt:
        return (service or self.service()).stage(self.lease, lambda: False)

    def generation_statuses(self) -> list[str]:
        return [row["status"] for row in self.db.generations.values()]


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def _fail_code(exc: BaseException) -> str:
    assert isinstance(exc, (RetryableJobError, TerminalJobError))
    return exc.code


# -- happy path ------------------------------------------------------------------------


def test_stage_creates_private_counts_and_artifact(h: Harness) -> None:
    receipt = h.stage()

    assert receipt.expected_chunk_count == len(h.db.chunks) > STAGE_BATCH_SIZE
    assert len(h.db.embeddings) == receipt.expected_chunk_count
    assert receipt.pipeline_fingerprint == FINGERPRINT
    assert receipt.embedding_profile_id == h.profile_id
    assert h.generation_statuses() == ["BUILDING"]
    assert h.db.extractions[receipt.extraction_id]["status"] == "BUILDING"
    assert h.db.failed_marks == []
    assert h.queue.steps == [
        JobStep.DOWNLOAD,
        JobStep.PARSE,
        JobStep.CHUNK,
        JobStep.EMBED,
        JobStep.STAGE,
    ]

    key = derived_artifact_key(TENANT, h.document_id, h.version_id, receipt.generation_id)
    assert h.db.generations[receipt.generation_id]["key"] == key
    # S11-014e1: every staged generation records the lexical identity of the settings it used.
    assert h.db.generations[receipt.generation_id]["lexical_fingerprint"] == (
        compute_lexical_fingerprint(h.settings)
    )
    artifact = load_artifact(h.store.objects[key])
    assert artifact.generation_id == receipt.generation_id
    assert artifact.extraction_id == receipt.extraction_id
    assert artifact.source_sha256 == SOURCE_SHA
    assert artifact.identity is not None
    identity = artifact.identity
    assert identity["source"] == {
        "sha256": SOURCE_SHA,
        "size_bytes": len(TEXT_BYTES),
        "mime_type": "text/markdown",
    }
    assert identity["pipeline_fingerprint"] == FINGERPRINT
    assert identity["tokenizer"] == {"identity": "fake-word-tokenizer-v1"}
    assert identity["embedding"]["model_id"] == MODEL_ID
    assert identity["embedding"]["preprocessing_hash"] == PREPROCESSING
    assert identity["embedding"]["profile_id"] == str(h.profile_id)
    assert identity["parser"]["id"] == "dkms-text"
    assert identity["schema_version"] == 1


def test_stage_never_publishes_or_touches_pointers(h: Harness) -> None:
    h.stage()
    version = h.db.versions[(TENANT, h.document_id, h.version_id)]
    assert "active_index_generation_id" not in version
    assert all(row["status"] != "READY" for row in h.db.generations.values())
    assert all(step is not JobStep.PUBLISH for step in h.queue.steps)
    assert not hasattr(h.queue, "succeed")


def test_artifact_bytes_are_deterministic_canonical_json(h: Harness) -> None:
    receipt = h.stage()
    key = derived_artifact_key(TENANT, h.document_id, h.version_id, receipt.generation_id)
    data = h.store.objects[key]
    mapping = json.loads(data.decode("utf-8"))
    canonical = json.dumps(
        mapping, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    assert data == canonical
    assert "ó".encode() in data  # UTF-8 bytes, not \\u escapes


def test_chunk_ordinals_are_contiguous_per_extraction(h: Harness) -> None:
    receipt = h.stage()
    ordinals = sorted(
        c["ordinal"] for c in h.db.chunks.values() if c["extraction_id"] == receipt.extraction_id
    )
    assert ordinals == list(range(len(ordinals)))


# -- error mapping ---------------------------------------------------------------------


def test_missing_version_is_source_unavailable(h: Harness) -> None:
    h.db.versions.clear()
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "SOURCE_UNAVAILABLE"


def test_missing_active_profile_is_terminal(h: Harness) -> None:
    h.db.profiles[0]["active"] = False
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "EMBEDDING_PROFILE_MISSING"


def test_profile_mismatch_is_rejected_before_any_download(h: Harness) -> None:
    h.db.profiles[0]["model_revision"] = "other-revision"
    h.store.read_error = AssertionError("must not download")
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "EMBEDDING_PROFILE_MISMATCH"
    assert h.db.generations == {}


def test_storage_not_found_is_source_unavailable(h: Harness) -> None:
    h.store.read_error = StorageNotFound("nope")
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "SOURCE_UNAVAILABLE"


def test_storage_unavailable_is_retryable(h: Harness) -> None:
    h.store.read_error = StorageUnavailable("down")
    with pytest.raises(RetryableJobError) as exc:
        h.stage()
    assert exc.value.retryable is True
    assert _fail_code(exc.value) == "STORAGE_UNAVAILABLE"


def test_same_size_different_bytes_is_hash_mismatch(h: Harness) -> None:
    corrupted = bytearray(TEXT_BYTES)
    corrupted[0] = ord("X") if corrupted[0] != ord("X") else ord("Y")
    h.store.objects[h.object_key] = bytes(corrupted)
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "SOURCE_HASH_MISMATCH"
    assert h.db.generations == {}
    assert list(h.temp_root.iterdir()) == []


def test_longer_object_is_hash_mismatch_without_full_write(h: Harness) -> None:
    h.store.objects[h.object_key] = TEXT_BYTES + b"extra"
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "SOURCE_HASH_MISMATCH"


def test_parse_failure_passes_through_with_its_code(h: Harness) -> None:
    h.parsing.error = TerminalJobError("ENCRYPTED_DOCUMENT")
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "ENCRYPTED_DOCUMENT"
    assert h.db.generations == {}


def test_chunking_error_code_is_verbatim(h: Harness) -> None:
    class Failing:
        def chunk(self, document: ParsedDocument, **kwargs: Any) -> tuple[()]:
            raise ChunkingError(ChunkingErrorCode.TOKEN_LIMIT_EXCEEDED)

    service = h.service()
    service._chunker = Failing()  # type: ignore[assignment]
    with pytest.raises(TerminalJobError) as exc:
        service.stage(h.lease, lambda: False)
    assert _fail_code(exc.value) == "TOKEN_LIMIT_EXCEEDED"
    assert h.db.generations == {}


def test_too_many_chunks_is_terminal_and_never_truncated(h: Harness) -> None:
    small_root = h.temp_root.parent / "small"
    small_root.mkdir()
    small = Harness(small_root, max_chunks=5)
    with pytest.raises(TerminalJobError) as exc:
        small.stage()
    assert _fail_code(exc.value) == "TOO_MANY_CHUNKS"
    assert small.db.chunks == {}


def test_embedding_unavailable_is_retryable_and_marks_failed(h: Harness) -> None:
    h.embedder.error = EmbeddingUnavailable("busy")
    with pytest.raises(RetryableJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "EMBEDDING_UNAVAILABLE"
    assert h.generation_statuses() == ["FAILED"]


def test_a_brief_embedder_outage_is_retried_within_the_job(h: Harness) -> None:
    def recover(call: int) -> None:
        h.embedder.error = EmbeddingUnavailable("restarting") if call < 2 else None

    h.embedder.before_call = recover
    h.stage(h.service(retry=(1.0, 2.0)))

    assert h.slept == [1.0, 1.0, 1.0]
    assert len(h.embedder.calls) >= 3
    assert "FAILED" not in h.generation_statuses()


def test_a_long_embedder_outage_still_fails_the_job(h: Harness) -> None:
    h.embedder.error = EmbeddingUnavailable("down")
    with pytest.raises(RetryableJobError) as exc:
        h.stage(h.service(retry=(1.0,)))
    assert _fail_code(exc.value) == "EMBEDDING_UNAVAILABLE"
    assert len(h.embedder.calls) == 2


def test_embedding_input_error_is_terminal(h: Harness) -> None:
    h.embedder.error = EmbeddingInputError("empty")
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "EMBEDDING_INPUT_INVALID"


def test_embedder_profile_mismatch_during_embed_is_terminal(h: Harness) -> None:
    h.embedder.error = ProfileMismatchError("changed")
    with pytest.raises(TerminalJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "EMBEDDING_PROFILE_MISMATCH"


# -- interruption and lease ---------------------------------------------------------------


def test_should_stop_during_download_is_retryable_interruption(h: Harness) -> None:
    calls = {"n": 0}

    def stop_after_first_read() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    # Three 64 KiB reads, so the poll between reads is exercised.
    big = b"x" * (3 * 64 * 1024)
    h.store.objects[h.object_key] = big
    version = h.db.versions[(TENANT, h.document_id, h.version_id)]
    version["size_bytes"] = len(big)
    version["sha256"] = hashlib.sha256(big).hexdigest()
    with pytest.raises(RetryableJobError) as exc:
        h.service().stage(h.lease, stop_after_first_read)
    assert _fail_code(exc.value) == "JOB_INTERRUPTED"
    assert h.db.generations == {}
    assert list(h.temp_root.iterdir()) == []


def test_should_stop_before_embedding_batch_stops_staging(h: Harness) -> None:
    stop = {"on": False}

    def before(index: int) -> None:
        if index == 1:
            stop["on"] = True

    h.embedder.before_call = before
    with pytest.raises(RetryableJobError) as exc:
        h.service().stage(h.lease, lambda: stop["on"])
    assert _fail_code(exc.value) == "JOB_INTERRUPTED"
    assert h.generation_statuses() == ["FAILED"]
    assert len(h.embedder.calls) == 2


def test_heartbeat_false_stops_before_next_batch_and_keeps_only_earlier_groups(h: Harness) -> None:
    # One heartbeat per embedding batch of 4. The 26th batch is the first of the second group
    # of 100 chunks: the first group is fully staged, then staging stops before any more work.
    batches_per_group = STAGE_BATCH_SIZE // EMBED_BATCH_SIZE
    h.queue._heartbeats = lambda n: n <= batches_per_group
    with pytest.raises(LeaseLost):
        h.stage()
    assert len(h.db.chunks) == STAGE_BATCH_SIZE
    assert len(h.db.embeddings) == STAGE_BATCH_SIZE
    assert h.generation_statuses() == ["FAILED"]
    assert len(h.embedder.calls) == batches_per_group
    assert h.db.failed_marks  # the lost attempt recorded its own failure, fence-free


def test_heartbeat_false_before_first_batch_stages_nothing(h: Harness) -> None:
    h.queue._heartbeats = lambda _n: False
    with pytest.raises(LeaseLost):
        h.stage()
    assert h.embedder.calls == []
    assert h.db.chunks == {}


# -- failure after generation exists -------------------------------------------------------


def test_failure_after_several_batches_marks_generation_failed(h: Harness) -> None:
    h.embedder.error = RuntimeError("boom")
    h.embedder.error_on_call = 3
    with pytest.raises(RuntimeError, match="boom"):
        h.stage()
    assert h.generation_statuses() == ["FAILED"]
    assert len(h.db.failed_marks) == 1
    assert all(row["status"] != "READY" for row in h.db.generations.values())


def test_secondary_failure_while_marking_is_swallowed_and_logged(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h.embedder.error = RuntimeError("primary")
    h.db.mark_error = RuntimeError("secondary")
    with caplog.at_level(logging.ERROR, logger="dkms.indexing"), pytest.raises(RuntimeError) as exc:
        h.stage()
    assert str(exc.value) == "primary"
    assert any("could not mark generation" in record.message for record in caplog.records)


def test_storage_failure_on_artifact_write_marks_generation_failed(h: Harness) -> None:
    h.store.put_error = StorageUnavailable("down")
    with pytest.raises(RetryableJobError) as exc:
        h.stage()
    assert _fail_code(exc.value) == "STORAGE_UNAVAILABLE"
    assert h.generation_statuses() == ["FAILED"]


def test_temp_directory_is_removed_after_success_and_failure(h: Harness) -> None:
    h.stage()
    assert list(h.temp_root.iterdir()) == []
    h.embedder.error = RuntimeError("late")
    h.embedder.error_on_call = 1
    with pytest.raises(RuntimeError):
        h.stage()
    assert list(h.temp_root.iterdir()) == []


def test_each_claim_gets_fresh_generation_and_extraction_ids(h: Harness) -> None:
    first = h.stage()
    h.lease = JobLease(
        job_id=h.job_id,
        kind=JobKind.INDEX_VERSION,
        tenant_id=TENANT,
        document_id=h.document_id,
        version_id=h.version_id,
        worker_id="worker-1",
        claim_generation=2,
        lease_until=h.lease.lease_until,
        pipeline_fingerprint=FINGERPRINT,
        attempt=2,
    )
    second = h.stage()
    assert second.generation_id != first.generation_id
    assert second.extraction_id != first.extraction_id
    assert len(h.db.generations) == 2


def test_embedding_batch_size_must_be_positive(h: Harness) -> None:
    with pytest.raises(ValueError):
        h.service(batch=0)


# -- handler -------------------------------------------------------------------------------


def test_handler_default_publish_is_pending_and_fails_generation(h: Harness) -> None:
    handler = IndexingPipelineHandler(h.service(), h.queue, publish=publication_pending)
    with pytest.raises(RetryableJobError) as exc:
        handler.handle(h.lease, lambda: False)
    assert _fail_code(exc.value) == PUBLICATION_PENDING_CODE
    assert h.queue.steps[-1] is JobStep.PUBLISH
    assert h.generation_statuses() == ["FAILED"]


def test_handler_passes_receipt_to_injected_publish(h: Harness) -> None:
    seen: list[GenerationReceipt] = []

    def publish(lease: JobLease, receipt: GenerationReceipt) -> None:
        assert lease.job_id == h.job_id
        seen.append(receipt)

    handler = IndexingPipelineHandler(h.service(), h.queue, publish=publish)
    handler.handle(h.lease, lambda: False)
    assert len(seen) == 1
    assert seen[0].expected_chunk_count == len(h.db.chunks)
    assert h.generation_statuses() == ["BUILDING"]  # publication (MVP-022) is not run here


def test_handler_maps_lease_lost_to_retryable_without_recording_success(h: Harness) -> None:
    h.queue._heartbeats = lambda _n: False
    handler = IndexingPipelineHandler(h.service(), h.queue, publish=publication_pending)
    with pytest.raises(RetryableJobError) as exc:
        handler.handle(h.lease, lambda: False)
    assert _fail_code(exc.value) == "LEASE_LOST"


def test_handler_cancel_forwards_to_parsing_step(h: Harness) -> None:
    handler = IndexingPipelineHandler(h.service(), h.queue, publish=publication_pending)
    handler.cancel()
    assert h.parsing.cancelled == 1


def test_handler_is_not_a_success_path() -> None:
    import dkms.worker.pipeline as module

    public = {name for name in dir(module) if not name.startswith("_")}
    assert not any("succeed" in name.lower() for name in public)
    assert not any("succeed" in name.lower() for name in dir(IndexingPipelineHandler))
    assert not any("succeed" in name.lower() for name in dir(IndexingService))


def test_every_batch_gets_enabled_kinds_title_and_references_from_settings(h: Harness) -> None:
    """S11-014c: the service passes the settings' kinds, the title and the references per batch."""
    h.settings = Settings(
        _env_file=None,
        environment="test",
        max_chunks=5000,
        identifier_patterns="BOE_ID,PERMIT_CASE",
    )
    h.db.reference_ids = ("GP-2026-0142",)
    h.stage()
    calls = h.db.batch_identifier_calls
    assert len(calls) >= 2  # the fixture yields more than one staging group (STAGE_BATCH_SIZE)
    assert all(call["kinds"] == frozenset({"BOE_ID", "PERMIT_CASE"}) for call in calls)
    assert all(call["document_title"] == "Permiso de construcción" for call in calls)
    assert all(call["reference_ids"] == ("GP-2026-0142",) for call in calls)
    assert calls[0]["ordinals"][0] == 0
    assert all(0 not in call["ordinals"] for call in calls[1:])
