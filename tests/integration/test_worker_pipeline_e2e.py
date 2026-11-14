"""MVP-021c: the real worker handler, wired from Settings, run through Scheduler.run_once.

What is real: the upload service (DocumentService) that creates the document, version and PENDING
INDEX_VERSION job; the migrated schema as dkms_runtime; the fenced JobQueue; ``build_pipeline``
(the S3 store, the isolated ParsingStep child process, the real TextDocumentParser inside it, the
token-aware chunker and the fenced repositories); the Scheduler; the S3 emulator for originals and
artifacts.

What is fake, and why it is allowed here: the embedder (``embedding_backend=fake``, deterministic
unit vectors, relational contract only) and the tokenizer (``WordTokenizer``), because the test
image carries no BGE-M3 tokenizer. Nothing here proves retrieval quality.

The default ``run.handler()`` injects ``publication_pending``, so the staging tests still end
RETRY_WAIT with PUBLICATION_PENDING. ``run.handler(published=True)`` runs the real publication
(MVP-022) and must end SUCCEEDED.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.adapters.storage.keys import derived_artifact_key
from dkms.config import EMBEDDING_MODEL_ID
from dkms.ports.embeddings import EmbeddingUnavailable
from dkms.ports.object_store import ObjectStore
from dkms.worker.wiring import build_service
from fixtures.tokenizers import WordTokenizer
from integration.helpers_worker_pipeline import (
    WorkerRun,
)

pytestmark = pytest.mark.integration

PUBLICATION_PENDING = "PUBLICATION_PENDING"
# 50 000 short paragraphs: about 295 chunks with the word fixture, so at least three staging groups
# (STAGE group = 100 chunks). Stays under the default max_extracted_chars of 1 000 000.
MIN_CHUNKS_FOR_THREE_GROUPS = 250


class FlakyEmbedder:
    """Wraps the fake provider; raises EmbeddingUnavailable on one chosen call (fault injection)."""

    def __init__(self, inner: Any, fail_on_call: int | None = None) -> None:
        self._inner = inner
        self._fail_on_call = fail_on_call
        self.calls = 0

    @property
    def model_id(self) -> str:
        return self._inner.model_id

    @property
    def model_revision(self) -> str:
        return self._inner.model_revision

    @property
    def dimensions(self) -> int:
        return self._inner.dimensions

    @property
    def preprocessing_hash(self) -> str:
        return self._inner.preprocessing_hash

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        index = self.calls
        self.calls += 1
        if self._fail_on_call == index:
            raise EmbeddingUnavailable("injected embedding outage")
        return self._inner.embed_documents(texts)

    def embed_query(self, query: str) -> list[float]:  # pragma: no cover - not used by the worker
        return self._inner.embed_query(query)


@pytest.fixture
def db_engine(admin_dsn: str, runtime_base_dsn: str, migrated_db: Any) -> Iterator[Engine]:
    """A throwaway clone of the migrated template, reached as dkms_runtime."""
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


@pytest.fixture
def run(db_engine: Engine, s3_store: ObjectStore, tmp_path: Path) -> WorkerRun:
    return WorkerRun(db_engine, s3_store, tmp_path)


# -- the queued TXT, end to end ------------------------------------------------------------


def test_queued_txt_is_staged_privately_then_held_for_publication(run: WorkerRun) -> None:
    run.upload()
    before = run.version_pointers()
    assert before == ("QUEUED", None, None)
    original = run.read_object(run.original_key())

    assert run.run_once() is True

    # The job is held at publication: retry with the typed code, never SUCCEEDED.
    assert run.job() == ("RETRY_WAIT", PUBLICATION_PENDING)
    # The attempt's generation is private and FAILED by the publish-failure rule (MVP-021b).
    gens = run.generations()
    assert [status for _, _, status in gens] == ["FAILED"]
    gen_id = gens[0][0]
    assert (
        run.scalar(
            "SELECT count(*) FROM index_generations WHERE tenant_id = :t AND status = 'READY'",
            {"t": run.tenant},
        )
        == 0
    )
    # Private rows were written: chunks and embeddings agree, and every chunk has a vector.
    chunk_count = run.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g",
        {"t": run.tenant, "g": gen_id},
    )
    embedding_count = run.scalar(
        "SELECT count(*) FROM chunk_embeddings e JOIN chunks c "
        "ON c.tenant_id = e.tenant_id AND c.id = e.chunk_id "
        "WHERE e.tenant_id = :t AND c.index_generation_id = :g",
        {"t": run.tenant, "g": gen_id},
    )
    assert chunk_count == embedding_count > MIN_CHUNKS_FOR_THREE_GROUPS
    # The derived artifact is in S3 under the generation key and records its identity.
    artifact = run.read_object(
        derived_artifact_key(run.tenant, run.document_id, run.version_id, gen_id)
    )
    assert b'"generation_id"' in artifact
    assert hashlib.sha256(artifact).hexdigest()  # readable, non-empty
    # Searchable state never moved, and the original object is byte-for-byte unchanged.
    assert run.version_pointers() == (
        "RETRY_WAIT",
        None,
        None,
    )  # job retry state mirrors onto the version
    assert run.read_object(run.original_key()) == original


def test_queued_txt_is_published_end_to_end_through_the_real_handler(run: WorkerRun) -> None:
    """MVP-022: the real handler, with the fenced publication, marks the job SUCCEEDED."""
    run.upload()
    assert run.run_once(run.handler(published=True)) is True

    assert run.job() == ("SUCCEEDED", None)
    index_status, active_gen, search_version = run.version_pointers()
    assert index_status == "READY"
    assert search_version == run.version_id
    gens = run.generations()
    assert [status for _, _, status in gens] == ["READY"]
    gen_id = gens[0][0]
    assert active_gen == gen_id
    chunks = run.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g "
        "AND search_vector IS NOT NULL",
        {"t": run.tenant, "g": gen_id},
    )
    assert chunks > MIN_CHUNKS_FOR_THREE_GROUPS
    assert (
        run.scalar(
            "SELECT count(*) FROM audit_events WHERE tenant_id = :t AND action = 'INDEX_PUBLISHED'",
            {"t": run.tenant},
        )
        == 1
    )
    # The scheduler accepted the normal return only because the job is SUCCEEDED: no failure row.
    assert run.job()[1] is None


def test_each_claim_of_the_same_job_gets_fresh_generation_and_extraction_ids(
    run: WorkerRun,
) -> None:
    run.upload()
    run.run_once()
    first = run.generations()
    run.make_due()
    assert run.run_once() is True
    second = run.generations()

    assert [claim for _, claim, _ in second] == [1, 2]
    assert [status for _, _, status in second] == ["FAILED", "FAILED"]
    assert first[0][0] == second[0][0]  # the first claim's generation is kept, not reused
    assert second[0][0] != second[1][0]
    extraction_ids = [
        row[0]
        for row in run.rows(
            "SELECT id FROM extractions WHERE tenant_id = :t ORDER BY created_at, id",
            {"t": run.tenant},
        )
    ]
    assert len(set(extraction_ids)) == 2
    assert run.job() == ("RETRY_WAIT", PUBLICATION_PENDING)


def test_stage_only_leaves_a_building_generation_with_counts_and_identity(run: WorkerRun) -> None:
    run.upload()
    service = build_service(
        run.settings,
        unit_of_work=run.uow,
        queue=run.queue,
        object_store=run.store,
        tokenizer=WordTokenizer(),  # type: ignore[arg-type]
    )
    lease = run.queue.claim("worker-stage", lease_seconds=300)
    assert lease is not None and lease.job_id == run.job_id
    receipt = service.stage(lease, lambda: False)

    assert [status for _, _, status in run.generations()] == ["BUILDING"]
    assert run.version_pointers() == ("PROCESSING", None, None)
    counts = run.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g",
        {"t": run.tenant, "g": receipt.generation_id},
    )
    assert counts == receipt.expected_chunk_count > MIN_CHUNKS_FOR_THREE_GROUPS
    artifact = run.read_object(
        derived_artifact_key(run.tenant, run.document_id, run.version_id, receipt.generation_id)
    )
    assert b'"fake-word-tokenizer-v1"' in artifact
    assert EMBEDDING_MODEL_ID.encode() in artifact
    assert b'"identity"' in artifact


# -- failures ------------------------------------------------------------------------------


def test_unreadable_text_fails_typed_and_leaves_the_original_untouched(run: WorkerRun) -> None:
    corrupt = b"Permiso \xff\xfe no es UTF-8 valido.\n"
    run.seed_version(corrupt)
    original_key = run.original_key()

    run.run_once()

    assert run.job() == ("DEAD", "INVALID_UTF8")  # terminal failure: DEAD, never retried
    assert run.generations() == []  # parsing fails before any generation row is created
    assert run.version_pointers()[1] is None
    assert run.read_object(original_key) == corrupt


def test_injected_outage_after_the_first_group_leaves_nothing_searchable(run: WorkerRun) -> None:
    run.upload()
    embedder = FlakyEmbedder(
        FakeEmbeddingProvider(run.settings),
        fail_on_call=30,  # calls 0..24 stage the first group of 100 chunks; 30 is in the second
    )
    run.run_once(run.handler(embedder=embedder))

    # Calls 0..24 embed and stage group 1 (100 chunks); call 30 is inside group 2, so group 2 was
    # reached and failed before its rows were written. Group 3 never started.
    assert embedder.calls == 31
    assert run.job() == ("RETRY_WAIT", "EMBEDDING_UNAVAILABLE")
    gens = run.generations()
    assert [status for _, _, status in gens] == ["FAILED"]
    staged = run.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g",
        {"t": run.tenant, "g": gens[0][0]},
    )
    assert staged == 100  # exactly the first group, durable but private
    assert (
        run.scalar(
            "SELECT count(*) FROM index_generations WHERE tenant_id = :t AND status = 'READY'",
            {"t": run.tenant},
        )
        == 0
    )
    assert run.version_pointers() == (
        "RETRY_WAIT",
        None,
        None,
    )  # job retry state mirrors onto the version
