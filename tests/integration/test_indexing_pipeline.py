"""MVP-021b: pipeline orchestration on real PostgreSQL and the S3 emulator.

What is real: the migrated schema (as dkms_runtime), the fenced JobQueue claim and step writes,
IndexingRepository, UnitOfWork transactions, the S3 adapter for the original and the derived
artifact, the real text parser (adapters/parsing/text.py) and the real token-aware chunker over a
deterministic word tokenizer fixture.

What is fake: the 1024-dim embedder (deterministic, unit-norm). It is allowed here for relational
contract tests only and proves nothing about retrieval quality. BGE-M3 is not loaded.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.adapters.parsing import text as text_parser
from dkms.adapters.parsing.artifact import load_artifact
from dkms.adapters.storage.keys import derived_artifact_key, original_object_key
from dkms.application.indexing_service import IndexingService
from dkms.application.job_queue import JobQueue, LeaseLost
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.indexing import ParsedDocument
from dkms.domain.jobs import JobLease
from dkms.ports.object_store import ObjectStore
from dkms.worker.handlers import RetryableJobError
from dkms.worker.pipeline import (
    PUBLICATION_PENDING_CODE,
    IndexingPipelineHandler,
    publication_pending,
)
from fixtures.tokenizers import WordTokenizer

pytestmark = pytest.mark.integration

FINGERPRINT = "e" * 64
MARKDOWN = (
    "# Requisitos para el permiso de construcción en zona húmeda.\n\n"
    + "\n\n".join(
        f"## Sección {i}\n\nPárrafo {i} con detalle normativo número {i} sobre humedales."
        for i in range(1, 231)
    )
).encode("utf-8")


class RealTextParsingStep:
    """Real TXT/Markdown parser in-process. Stands in for the isolated child (no OCR here)."""

    def __init__(self) -> None:
        self.parser = text_parser.TextDocumentParser()
        self.cancelled = 0

    def run(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        should_stop: Callable[[], bool],
    ) -> ParsedDocument:
        return self.parser.parse(
            input_file, mime_type, language_hint=language_hint, timeout_seconds=60
        )

    def cancel(self) -> None:
        self.cancelled += 1


class FakeEmbedder:
    """Deterministic 1024-dim unit vectors. Relational contract only; never retrieval quality."""

    model_id = EMBEDDING_MODEL_ID
    model_revision = EMBEDDING_MODEL_REVISION
    dimensions = 1024
    preprocessing_hash = preprocessing_hash()

    def __init__(self) -> None:
        self.calls = 0
        self.before_call: Callable[[int], None] | None = None
        self.error: Exception | None = None
        self.error_on_call: int | None = None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        index = self.calls
        self.calls += 1
        if self.before_call is not None:
            self.before_call(index)
        if self.error is not None and self.error_on_call in (None, index):
            raise self.error
        value = 1.0 / (1024**0.5)
        return [[value] * 1024 for _ in texts]

    def embed_query(self, query: str) -> list[float]:  # pragma: no cover - not used here
        raise NotImplementedError


@dataclass(frozen=True)
class Seed:
    tenant: str
    document_id: UUID
    version_id: UUID
    job_id: UUID
    profile_id: UUID


class Harness:
    def __init__(self, engine: Engine, store: ObjectStore) -> None:
        self.engine = engine
        self.store = store
        self.uow = UnitOfWork(build_sessionmaker(engine))
        self.queue = JobQueue(self.uow)
        self.settings = Settings(_env_file=None, environment="test")
        self.parsing = RealTextParsingStep()
        self.embedder = FakeEmbedder()

    def seed(self, data: bytes = MARKDOWN) -> Seed:
        tenant = f"tenant-{uuid4().hex[:12]}"
        doc_id, ver_id, job_id, profile_id = uuid4(), uuid4(), uuid4(), uuid4()
        key = original_object_key(tenant, doc_id, ver_id)
        self.store.put_stream(
            key,
            io.BytesIO(data),
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            content_type="text/markdown",
        )
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, 'alice', 'Permit', 'es', 'alice')"
                ),
                {"id": doc_id, "t": tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                    "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                    "created_by) VALUES (:id, :t, :d, 1, :key, :sha, :size, 'text/markdown', "
                    "'guide.md', 'QUEUED', 'alice')"
                ),
                {
                    "id": ver_id,
                    "t": tenant,
                    "d": doc_id,
                    "key": key,
                    "sha": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:p, :t, :m, :r, 1024, true, 'cosine', :fp, true)"
                ),
                {
                    "p": profile_id,
                    "t": tenant,
                    "m": EMBEDDING_MODEL_ID,
                    "r": EMBEDDING_MODEL_REVISION,
                    "fp": preprocessing_hash(),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, "
                    "kind, pipeline_fingerprint, run_key, status, attempts, max_attempts) "
                    "VALUES (:id, :t, :d, :v, 'INDEX_VERSION', :fp, :rk, 'PENDING', 0, 5)"
                ),
                {
                    "id": job_id,
                    "t": tenant,
                    "d": doc_id,
                    "v": ver_id,
                    "fp": FINGERPRINT,
                    "rk": uuid4(),
                },
            )
        return Seed(tenant, doc_id, ver_id, job_id, profile_id)

    def claim(self, seed: Seed, worker: str = "worker-1") -> JobLease:
        lease = self.queue.claim(worker, lease_seconds=300)
        assert lease is not None and lease.job_id == seed.job_id
        return lease

    def service(self) -> IndexingService:
        return IndexingService(
            self.uow,
            self.store,
            self.parsing,
            TokenAwareChunker(WordTokenizer(), max_chunks=self.settings.max_chunks),
            self.embedder,  # type: ignore[arg-type]
            self.queue,
            self.settings,
            tokenizer_identity="fake-word-tokenizer-v1",
        )

    def scalar(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(statement), params or {}).scalar_one()

    def rows(self, statement: str, params: dict[str, Any] | None = None) -> list[Any]:
        with self.engine.connect() as conn:
            return list(conn.execute(text(statement), params or {}).all())

    def generations(self, tenant: str) -> list[tuple[UUID, int, str]]:
        return [
            (row[0], row[1], row[2])
            for row in self.rows(
                "SELECT id, claim_generation, status FROM index_generations "
                "WHERE tenant_id = :t ORDER BY claim_generation",
                {"t": tenant},
            )
        ]

    def job_status(self, job_id: UUID) -> str:
        return str(self.scalar("SELECT status FROM processing_jobs WHERE id = :id", {"id": job_id}))

    def expire_lease(self, job_id: UUID) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": job_id},
            )

    def make_due(self, job_id: UUID) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": job_id},
            )


@pytest.fixture
def db_engine(admin_dsn: str, runtime_base_dsn: str, migrated_db: Any) -> Iterator[Engine]:
    """A clone of the migrated template, owned by dkms_runtime; dropped after the test."""
    name = f"dkms_t_{uuid4().hex[:16]}"
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(migrated_db.name)
            )
        )
    runtime_dsn = (
        make_url(runtime_base_dsn).set(database=name).render_as_string(hide_password=False)
    )
    engine = create_engine(make_url(runtime_dsn).set(drivername="postgresql+psycopg"))
    try:
        yield engine
    finally:
        engine.dispose()
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def read_object(store: ObjectStore, key: str) -> bytes:
    parts: list[bytes] = []
    with store.open_stream(key) as stream:
        while True:
            block = stream.read(1 << 20)
            if not block:
                break
            parts.append(block)
    return b"".join(parts)


@pytest.fixture
def h(db_engine: Engine, s3_store: ObjectStore) -> Harness:
    return Harness(db_engine, s3_store)


# -- happy path --------------------------------------------------------------------------


def test_queued_upload_yields_private_generation_and_artifact(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    receipt = h.service().stage(lease, lambda: False)

    tenant = seed.tenant
    gen = receipt.generation_id
    chunk_count = h.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g",
        {"t": tenant, "g": gen},
    )
    embedding_count = h.scalar(
        "SELECT count(*) FROM chunk_embeddings e JOIN chunks c "
        "ON c.tenant_id = e.tenant_id AND c.id = e.chunk_id "
        "WHERE e.tenant_id = :t AND c.index_generation_id = :g",
        {"t": tenant, "g": gen},
    )
    assert chunk_count == embedding_count == receipt.expected_chunk_count > 100
    assert h.generations(tenant) == [(gen, 1, "BUILDING")]
    assert (
        h.scalar("SELECT status FROM extractions WHERE index_generation_id = :g", {"g": gen})
        == "BUILDING"
    )
    assert h.scalar(
        "SELECT embedding_profile_id::text FROM index_generations WHERE id = :g", {"g": gen}
    ) == str(seed.profile_id)

    # Searchable state is untouched: no pointer, no READY, job not successful.
    version = h.rows(
        "SELECT index_status, active_index_generation_id FROM document_versions "
        "WHERE tenant_id = :t AND id = :v",
        {"t": tenant, "v": seed.version_id},
    )[0]
    assert version[0] == "PROCESSING"
    assert version[1] is None
    document = h.rows(
        "SELECT current_version_id, search_version_id FROM documents "
        "WHERE tenant_id = :t AND id = :d",
        {"t": tenant, "d": seed.document_id},
    )[0]
    assert document[0] is None and document[1] is None
    assert h.job_status(seed.job_id) == "LEASED"

    # Artifact at the derived key, with the identity block.
    key = derived_artifact_key(tenant, seed.document_id, seed.version_id, gen)
    data = read_object(h.store, key)
    artifact = load_artifact(data)
    assert artifact.generation_id == gen
    assert artifact.extraction_id == receipt.extraction_id
    assert artifact.source_sha256 == hashlib.sha256(MARKDOWN).hexdigest()
    assert artifact.identity is not None
    assert artifact.identity["source"] == {
        "sha256": hashlib.sha256(MARKDOWN).hexdigest(),
        "size_bytes": len(MARKDOWN),
        "mime_type": "text/markdown",
    }
    assert artifact.identity["pipeline_fingerprint"] == FINGERPRINT
    assert artifact.identity["embedding"]["model_revision"] == EMBEDDING_MODEL_REVISION
    assert artifact.identity["embedding"]["preprocessing_hash"] == preprocessing_hash()
    assert artifact.identity["tokenizer"] == {"identity": "fake-word-tokenizer-v1"}
    assert json.loads(data.decode("utf-8"))["schema_version"] == 1


def test_handler_default_publish_is_pending_not_success(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    handler = IndexingPipelineHandler(h.service(), h.queue, publish=publication_pending)
    try:
        handler.handle(lease, lambda: False)
    except RetryableJobError as exc:
        assert exc.code == PUBLICATION_PENDING_CODE
    else:  # pragma: no cover - the default publish must never return normally
        pytest.fail("default publish returned normally")
    assert h.job_status(seed.job_id) == "LEASED"
    statuses = [row[2] for row in h.generations(seed.tenant)]
    assert statuses == ["FAILED"]  # the unpublished output of this attempt is not left BUILDING
    assert (
        h.scalar(
            "SELECT count(*) FROM documents WHERE tenant_id = :t AND search_version_id IS NOT NULL",
            {"t": seed.tenant},
        )
        == 0
    )


def test_embedding_calls_hold_no_database_transaction(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    observed: list[int] = []

    def inspect(index: int) -> None:
        if index % 10 != 0:
            return
        with h.engine.connect() as conn:
            count = conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                )
            ).scalar_one()
        observed.append(int(count))

    h.embedder.before_call = inspect
    h.service().stage(lease, lambda: False)
    assert observed, "the embedder callback never ran"
    assert all(count == 0 for count in observed)


# -- failure and lease ---------------------------------------------------------------------


def test_failure_after_several_batches_leaves_generation_failed_and_unpublished(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    h.embedder.error = RuntimeError("injected failure")
    h.embedder.error_on_call = 30  # after the first staged group of 100 chunks
    with pytest.raises(RuntimeError, match="injected failure"):
        h.service().stage(lease, lambda: False)

    gens = h.generations(seed.tenant)
    assert [status for _, _, status in gens] == ["FAILED"]
    gen_id = gens[0][0]
    assert (
        h.scalar("SELECT status FROM extractions WHERE index_generation_id = :g", {"g": gen_id})
        == "FAILED"
    )
    # Partial rows of the failed generation exist but no version or document points at them.
    assert (
        h.scalar(
            "SELECT count(*) FROM document_versions WHERE tenant_id = :t "
            "AND active_index_generation_id IS NOT NULL",
            {"t": seed.tenant},
        )
        == 0
    )
    assert (
        h.scalar(
            "SELECT count(*) FROM index_generations WHERE tenant_id = :t AND status = 'READY'",
            {"t": seed.tenant},
        )
        == 0
    )


def test_lost_lease_mid_batches_stops_staging_and_records_nothing_for_others(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    # Expire the lease while the 25th embedding call (the last of the first group) is in flight.
    h.embedder.before_call = lambda index: h.expire_lease(seed.job_id) if index == 24 else None
    with pytest.raises(LeaseLost):
        h.service().stage(lease, lambda: False)

    # The in-flight group is never staged (its fenced write sees the expired lease), and the
    # next heartbeat stops further embedding: exactly 25 embedding calls ran.
    assert h.embedder.calls == 25
    assert h.scalar("SELECT count(*) FROM chunks WHERE tenant_id = :t", {"t": seed.tenant}) == 0
    gens = h.generations(seed.tenant)
    assert [status for _, _, status in gens] == ["FAILED"]
    assert [claim for _, claim, _ in gens] == [lease.claim_generation]


def test_retry_uses_fresh_ids_and_no_duplicate_ordinals(h: Harness) -> None:
    seed = h.seed()
    first_lease = h.claim(seed)
    h.embedder.error = RuntimeError("first attempt fails")
    h.embedder.error_on_call = 3
    with pytest.raises(RuntimeError):
        h.service().stage(first_lease, lambda: False)
    h.queue.fail(first_lease, code="EMBEDDING_UNAVAILABLE", retryable=True)

    h.make_due(seed.job_id)
    h.embedder.error = None
    second_lease = h.claim(seed, worker="worker-2")
    assert second_lease.claim_generation == first_lease.claim_generation + 1
    receipt = h.service().stage(second_lease, lambda: False)

    gens = h.generations(seed.tenant)
    assert [status for _, _, status in gens] == ["FAILED", "BUILDING"]
    assert gens[0][0] != receipt.generation_id
    extraction_ids = [
        row[0]
        for row in h.rows(
            "SELECT id FROM extractions WHERE tenant_id = :t ORDER BY created_at, id",
            {"t": seed.tenant},
        )
    ]
    assert len(set(extraction_ids)) == 2 == len(extraction_ids)
    assert receipt.extraction_id in extraction_ids
    dupes = h.scalar(
        "SELECT count(*) FROM (SELECT extraction_id, ordinal FROM chunks WHERE tenant_id = :t "
        "GROUP BY extraction_id, ordinal HAVING count(*) > 1) d",
        {"t": seed.tenant},
    )
    assert dupes == 0
    assert (
        h.scalar(
            "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g",
            {"t": seed.tenant, "g": receipt.generation_id},
        )
        == receipt.expected_chunk_count
    )
    assert h.job_status(seed.job_id) == "LEASED"


def test_pipeline_cancel_is_forwarded_to_parsing(h: Harness) -> None:
    seed = h.seed()
    handler = IndexingPipelineHandler(h.service(), h.queue, publish=publication_pending)
    handler.cancel()
    assert h.parsing.cancelled == 1
    assert h.job_status(seed.job_id) == "PENDING"
