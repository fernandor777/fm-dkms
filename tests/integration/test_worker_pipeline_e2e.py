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
import io
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.adapters.storage.keys import derived_artifact_key, original_object_key
from dkms.application.document_service import DocumentService
from dkms.application.job_queue import JobQueue
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.documents import ValidatedUpload
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.ports.embeddings import EmbeddingUnavailable
from dkms.ports.object_store import ObjectStore
from dkms.worker.main import SelectedHandler
from dkms.worker.pipeline import publication_pending
from dkms.worker.scheduler import Scheduler
from dkms.worker.wiring import build_pipeline, build_service
from fixtures.tokenizers import WordTokenizer

pytestmark = pytest.mark.integration

PUBLICATION_PENDING = "PUBLICATION_PENDING"
UPLOAD_KEY = "upload-key-e2e-0001"
TXT_NAME = "guia-permiso.txt"
# 50 000 short paragraphs: about 295 chunks with the word fixture, so at least three staging groups
# (STAGE group = 100 chunks). Stays under the default max_extracted_chars of 1 000 000.
TXT = "".join(f"Art {i}.\n\n" for i in range(50_000)).encode("utf-8")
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


def _settings() -> Settings:
    return Settings(_env_file=None, environment="test", embedding_backend="fake")


class WorkerRun:
    """One tenant, one upload, and the real wiring against it."""

    def __init__(self, engine: Engine, store: ObjectStore, tmp_path: Path) -> None:
        self.engine = engine
        self.store = store
        self.tmp_path = tmp_path
        self.settings = _settings()
        self.tenant = f"tenant-{uuid4().hex[:12]}"
        self.identity = factories.make_identity(self.tenant, factories.USER_ALICE)
        self.uow = UnitOfWork(build_sessionmaker(engine))
        self.queue = JobQueue(self.uow)
        self.document_id: UUID | None = None
        self.version_id: UUID | None = None
        self.job_id: UUID | None = None

    # -- setup ----------------------------------------------------------------------

    def upload(self, payload: bytes = TXT, name: str = TXT_NAME) -> None:
        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        upload = ValidatedUpload(
            local_path=path,
            original_filename=name,
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        service = DocumentService(build_sessionmaker(self.engine), self.store, self.settings)
        service.accept_initial_upload(
            self.identity,
            factories.make_create_document_command(collection_ids=(), language="es"),
            upload,
            UPLOAD_KEY,
        )
        self._locate()

    def seed_version(self, payload: bytes) -> None:
        """Insert a version whose original is written directly (for content the upload rejects)."""
        doc_id, ver_id, job_id = uuid4(), uuid4(), uuid4()
        key = original_object_key(self.tenant, doc_id, ver_id)
        self.store.put_stream(
            key,
            io.BytesIO(payload),
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            content_type="text/plain",
        )
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, 'user-alice', 'Guía', 'es', 'user-alice')"
                ),
                {"id": doc_id, "t": self.tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                    "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                    "created_by) VALUES (:id, :t, :d, 1, :key, :sha, :size, 'text/plain', "
                    "'bad.txt', 'QUEUED', 'user-alice')"
                ),
                {
                    "id": ver_id,
                    "t": self.tenant,
                    "d": doc_id,
                    "key": key,
                    "sha": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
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
                    "t": self.tenant,
                    "d": doc_id,
                    "v": ver_id,
                    "fp": "f" * 64,
                    "rk": uuid4(),
                },
            )
        self.document_id, self.version_id, self.job_id = doc_id, ver_id, job_id
        self.activate_profile()

    def _locate(self) -> None:
        row = self.rows(
            "SELECT d.id, v.id, j.id FROM documents d "
            "JOIN document_versions v ON v.tenant_id = d.tenant_id AND v.document_id = d.id "
            "JOIN processing_jobs j ON j.tenant_id = v.tenant_id AND j.document_version_id = v.id "
            "WHERE d.tenant_id = :t",
            {"t": self.tenant},
        )[0]
        self.document_id, self.version_id, self.job_id = row[0], row[1], row[2]
        self.activate_profile()

    def activate_profile(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:p, :t, :m, :r, 1024, true, 'cosine', :fp, true)"
                ),
                {
                    "p": uuid4(),
                    "t": self.tenant,
                    "m": EMBEDDING_MODEL_ID,
                    "r": EMBEDDING_MODEL_REVISION,
                    "fp": preprocessing_hash(),
                },
            )

    # -- the real worker --------------------------------------------------------------

    def handler(
        self, *, embedder: Any = None, parsing: Any = None, published: bool = False
    ) -> SelectedHandler:
        """Real wiring, with only the tokenizer (and optionally the embedder) substituted.

        Default: the not-published path (``publication_pending``), which stages privately and
        never marks the job SUCCEEDED. ``published=True`` runs the real fenced publication.
        """
        components = build_pipeline(
            self.settings,
            unit_of_work=self.uow,
            queue=self.queue,
            object_store=self.store,
            tokenizer=WordTokenizer(),  # type: ignore[arg-type]
            embedder=embedder,
            parsing=parsing,
            publish=None if published else publication_pending,
        )
        return SelectedHandler(handler=components.handler, model=None)

    def scheduler(self, handler: SelectedHandler) -> Scheduler:
        return Scheduler(
            self.queue,
            handler.handler,
            worker_id=f"worker-{uuid4().hex[:8]}",
            lease_seconds=300,
            heartbeat_seconds=30.0,
            stop=threading.Event(),
            poll_seconds=0.01,
            supervise_tick_seconds=0.01,
        )

    def run_once(self, handler: SelectedHandler | None = None) -> bool:
        return self.scheduler(handler or self.handler()).run_once()

    def make_due(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": self.job_id},
            )

    # -- observations -----------------------------------------------------------------

    def rows(self, statement: str, params: dict[str, Any] | None = None) -> list[Any]:
        with self.engine.connect() as conn:
            return list(conn.execute(text(statement), params or {}).all())

    def scalar(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        return self.rows(statement, params)[0][0]

    def job(self) -> tuple[str, str | None]:
        row = self.rows(
            "SELECT status, last_error_code FROM processing_jobs WHERE tenant_id = :t AND id = :j",
            {"t": self.tenant, "j": self.job_id},
        )[0]
        return row[0], row[1]

    def generations(self) -> list[tuple[UUID, int, str]]:
        return [
            (row[0], row[1], row[2])
            for row in self.rows(
                "SELECT id, claim_generation, status FROM index_generations "
                "WHERE tenant_id = :t ORDER BY claim_generation",
                {"t": self.tenant},
            )
        ]

    def version_pointers(self) -> tuple[str, Any, Any]:
        row = self.rows(
            "SELECT v.index_status, v.active_index_generation_id, d.search_version_id "
            "FROM document_versions v JOIN documents d ON d.tenant_id = v.tenant_id "
            "AND d.id = v.document_id WHERE v.tenant_id = :t AND v.id = :v",
            {"t": self.tenant, "v": self.version_id},
        )[0]
        return row[0], row[1], row[2]

    def read_object(self, key: str) -> bytes:
        parts: list[bytes] = []
        with self.store.open_stream(key) as stream:
            while True:
                block = stream.read(1 << 20)
                if not block:
                    break
                parts.append(block)
        return b"".join(parts)

    def original_key(self) -> str:
        return str(
            self.scalar(
                "SELECT object_key FROM document_versions WHERE tenant_id = :t AND id = :v",
                {"t": self.tenant, "v": self.version_id},
            )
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
