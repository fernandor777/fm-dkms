"""MVP-022: fenced atomic publication on real PostgreSQL and the S3 emulator.

What is real: the migrated schema (as dkms_runtime) with its deferred triggers and the 0004
advisory locks, the fenced JobQueue claim, IndexingService staging, PublicationService, the
audit table, and concurrent connections (threading.Barrier). Nothing sleeps: lease expiry is an
explicit UPDATE of ``lease_until``.

What is fake, and why it is allowed here: the 1024-dim embedder (deterministic unit vectors) and
the word tokenizer. They prove relational contracts only, not retrieval quality.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import threading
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

from dkms.adapters.db.repositories.audit import AuditRepository
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.adapters.parsing import text as text_parser
from dkms.adapters.storage.keys import original_object_key
from dkms.application.indexing_service import IndexingService
from dkms.application.job_queue import JobQueue
from dkms.application.publication_service import (
    COUNT_MISMATCH,
    FINGERPRINT_MISMATCH,
    GENERATION_MISMATCH,
    HASH_MISMATCH,
    LEASE_LOST,
    PROFILE_MISMATCH,
    VERSION_STATE,
    PublicationDenied,
    PublicationService,
)
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.indexing import GenerationReceipt, ParsedDocument, PublicationResult
from dkms.domain.jobs import JobLease
from dkms.ports.object_store import ObjectStore
from fixtures.tokenizers import WordTokenizer

pytestmark = pytest.mark.integration

PIPELINE_FINGERPRINT = "e" * 64
TENANT_TABLES = (
    "documents",
    "document_versions",
    "processing_jobs",
    "index_generations",
    "extractions",
    "audit_events",
)


class RealTextParsingStep:
    """The real TXT/Markdown parser in-process (no OCR, no child process)."""

    def __init__(self) -> None:
        self.parser = text_parser.TextDocumentParser()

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
        return None


class FakeEmbedder:
    """Deterministic 1024-dim unit vectors. Relational contract only."""

    model_id = EMBEDDING_MODEL_ID
    model_revision = EMBEDDING_MODEL_REVISION
    dimensions = 1024
    preprocessing_hash = preprocessing_hash()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        value = 1.0 / (1024**0.5)
        return [[value] * 1024 for _ in texts]

    def embed_query(self, query: str) -> list[float]:  # pragma: no cover - not used here
        raise NotImplementedError


def _body(n: int) -> bytes:
    """Distinct Spanish Markdown per version number (about 40 short sections)."""
    text_body = f"# Permiso número {n}\n\n" + "\n\n".join(
        f"## Sección {i}\n\nPárrafo {i} de la versión {n} con detalle normativo."
        for i in range(1, 41)
    )
    return text_body.encode("utf-8")


@dataclass
class Doc:
    tenant: str
    document_id: UUID
    profile_id: UUID
    versions: list[UUID]  # index 0 is version_number 1


@dataclass
class Staged:
    """One claimed and staged job: its lease and the receipt the publisher must present."""

    job_id: UUID
    lease: JobLease
    receipt: GenerationReceipt


class Env:
    def __init__(self, engine: Engine, store: ObjectStore) -> None:
        self.engine = engine
        self.store = store
        self.uow = UnitOfWork(build_sessionmaker(engine))
        self.queue = JobQueue(self.uow)
        self.settings = Settings(_env_file=None, environment="test")
        self.service_under_test = PublicationService(self.uow)

    # -- seeding ---------------------------------------------------------------------------

    def new_document(self, *, tenant: str | None = None) -> Doc:
        tenant = tenant or f"tenant-{uuid4().hex[:12]}"
        doc = Doc(tenant, uuid4(), uuid4(), [])
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, 'alice', 'Permit', 'es', 'alice')"
                ),
                {"id": doc.document_id, "t": tenant},
            )
            existing = conn.execute(
                text("SELECT id FROM embedding_profiles WHERE tenant_id = :t AND active"),
                {"t": tenant},
            ).scalar_one_or_none()
            if existing is not None:  # one active profile per tenant (uq index)
                doc.profile_id = existing
                return doc
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:p, :t, :m, :r, 1024, true, 'cosine', :fp, true)"
                ),
                {
                    "p": doc.profile_id,
                    "t": tenant,
                    "m": EMBEDDING_MODEL_ID,
                    "r": EMBEDDING_MODEL_REVISION,
                    "fp": preprocessing_hash(),
                },
            )
        return doc

    def add_version(self, doc: Doc, *, data: bytes | None = None) -> UUID:
        """Insert the next version (QUEUED) with its original object in the store."""
        number = len(doc.versions) + 1
        version_id = uuid4()
        payload = data if data is not None else _body(number)
        key = original_object_key(doc.tenant, doc.document_id, version_id)
        self.store.put_stream(
            key,
            io.BytesIO(payload),
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            content_type="text/markdown",
        )
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                    "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                    "created_by) VALUES (:id, :t, :d, :n, :key, :sha, :size, 'text/markdown', "
                    "'guide.md', 'QUEUED', 'alice')"
                ),
                {
                    "id": version_id,
                    "t": doc.tenant,
                    "d": doc.document_id,
                    "n": number,
                    "key": key,
                    "sha": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                },
            )
        doc.versions.append(version_id)
        return version_id

    def add_job(
        self, doc: Doc, version_id: UUID, *, kind: str = "INDEX_VERSION", due: bool = True
    ) -> UUID:
        """A PENDING job for the version. ``due=False`` keeps it out of the claim queue."""
        job_id = uuid4()
        when = "now() - interval '1 second'" if due else "now() + interval '1 day'"
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, "
                    "document_version_id, kind, pipeline_fingerprint, run_key, status, attempts, "
                    f"max_attempts, next_attempt_at) VALUES (:id, :t, :d, :v, :k, :fp, :rk, "
                    f"'PENDING', 0, 5, {when})"
                ),
                {
                    "id": job_id,
                    "t": doc.tenant,
                    "d": doc.document_id,
                    "v": version_id,
                    "k": kind,
                    "fp": PIPELINE_FINGERPRINT,
                    "rk": uuid4(),
                },
            )
        return job_id

    def stage_version(
        self, doc: Doc, version_id: UUID, *, kind: str = "INDEX_VERSION", worker: str = "w-1"
    ) -> Staged:
        """Create a due job for ``version_id``, claim it and stage its generation."""
        job_id = self.add_job(doc, version_id, kind=kind)
        lease = self.queue.claim(worker, lease_seconds=300)
        assert lease is not None and lease.job_id == job_id
        receipt = self.service().stage(lease, lambda: False)
        return Staged(job_id, lease, receipt)

    def service(self) -> IndexingService:
        return IndexingService(
            self.uow,
            self.store,
            RealTextParsingStep(),
            TokenAwareChunker(WordTokenizer(), max_chunks=self.settings.max_chunks),
            FakeEmbedder(),  # type: ignore[arg-type]
            self.queue,
            self.settings,
            tokenizer_identity="fake-word-tokenizer-v1",
        )

    def publish(self, staged: Staged) -> PublicationResult:
        return self.service_under_test.publish(staged.lease, staged.receipt)

    # -- inspection --------------------------------------------------------------------------

    def scalar(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(statement), params or {}).scalar_one()

    def rows(self, statement: str, params: dict[str, Any] | None = None) -> list[Any]:
        with self.engine.connect() as conn:
            return list(conn.execute(text(statement), params or {}).all())

    def snapshot(self, tenant: str) -> dict[str, list[tuple[Any, ...]]]:
        """Every row of the publication-relevant tables for one tenant, plus staged row counts."""
        result: dict[str, list[tuple[Any, ...]]] = {}
        with self.engine.connect() as conn:
            for table in TENANT_TABLES:
                rows = conn.execute(
                    text(f"SELECT * FROM {table} WHERE tenant_id = :t ORDER BY 1"),
                    {"t": tenant},
                ).all()
                result[table] = [tuple(row) for row in rows]
            result["chunk_embeddings"] = [
                tuple(
                    conn.execute(
                        text(
                            "SELECT count(*), coalesce(sum(length(content_hash)), 0) "
                            "FROM chunk_embeddings WHERE tenant_id = :t"
                        ),
                        {"t": tenant},
                    ).one()
                )
            ]
            result["chunks"] = [
                tuple(
                    conn.execute(
                        text("SELECT count(*) FROM chunks WHERE tenant_id = :t"), {"t": tenant}
                    ).one()
                )
            ]
        return result

    def version(self, version_id: UUID) -> tuple[str, UUID | None, str | None]:
        row = self.rows(
            "SELECT index_status, active_index_generation_id, error_code "
            "FROM document_versions WHERE id = :v",
            {"v": version_id},
        )[0]
        return (row[0], row[1], row[2])

    def pointers(self, doc: Doc) -> tuple[UUID | None, int]:
        row = self.rows(
            "SELECT search_version_id, row_revision FROM documents WHERE id = :d",
            {"d": doc.document_id},
        )[0]
        return (row[0], int(row[1]))

    def generation(self, generation_id: UUID) -> tuple[str, int | None, bool]:
        row = self.rows(
            "SELECT status, chunk_count, ready_at IS NOT NULL FROM index_generations WHERE id = :g",
            {"g": generation_id},
        )[0]
        return (row[0], row[1], bool(row[2]))

    def job(self, job_id: UUID) -> tuple[str, str | None, str | None]:
        row = self.rows(
            "SELECT status, lease_owner, last_error_code FROM processing_jobs WHERE id = :j",
            {"j": job_id},
        )[0]
        return (row[0], row[1], row[2])

    def audit_count(self, tenant: str, action: str = "INDEX_PUBLISHED") -> int:
        return int(
            self.scalar(
                "SELECT count(*) FROM audit_events WHERE tenant_id = :t AND action = :a",
                {"t": tenant, "a": action},
            )
        )

    def expire_lease(self, job_id: UUID) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() - interval "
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


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:
    return Env(db_engine, s3_store)


# -- happy path and pointer rules ------------------------------------------------------------


def test_first_publication_makes_the_generation_searchable(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    staged = env.stage_version(doc, v1)
    before = env.snapshot(doc.tenant)
    assert env.pointers(doc) == (None, 1)

    result = env.publish(staged)

    gen = staged.receipt.generation_id
    assert result == PublicationResult(version_id=v1, generation_id=gen, promoted=True)
    assert env.generation(gen) == ("READY", staged.receipt.expected_chunk_count, True)
    assert env.rows(
        "SELECT status FROM extractions WHERE index_generation_id = :g", {"g": gen}
    ) == [("READY",)]
    assert env.version(v1) == ("READY", gen, None)
    assert env.pointers(doc) == (v1, 2)  # pointer set, row_revision bumped once
    assert env.job(staged.job_id) == ("SUCCEEDED", None, None)
    # Staged rows of this generation and every other row are unchanged apart from the lifecycle.
    after = env.snapshot(doc.tenant)
    assert (
        after["chunks"] == before["chunks"]
        and after["chunk_embeddings"] == (before["chunk_embeddings"])
    )
    assert (
        env.scalar(
            "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g "
            "AND search_vector IS NOT NULL",
            {"t": doc.tenant, "g": gen},
        )
        == staged.receipt.expected_chunk_count
    )
    # Audit: one publication event, system actor, no content and no object keys.
    audit = env.rows(
        "SELECT actor_user_id, request_id, outcome, document_id, document_version_id, metadata "
        "FROM audit_events WHERE tenant_id = :t AND action = 'INDEX_PUBLISHED'",
        {"t": doc.tenant},
    )
    assert len(audit) == 1
    actor, request_id, outcome, document_id, version_id, metadata = audit[0]
    assert (actor, outcome, document_id, version_id) == (
        "system:worker",
        "SUCCESS",
        doc.document_id,
        v1,
    )
    assert request_id == f"job:{staged.job_id}"
    assert metadata["generation_id"] == str(gen)
    assert metadata["promoted"] is True
    assert set(metadata) == {
        "generation_id",
        "job_id",
        "claim_generation",
        "promoted",
        "chunk_count",
    }


def test_v2_published_before_v1_keeps_the_pointer_and_never_regresses(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    v2 = env.add_version(doc)
    s1 = env.stage_version(doc, v1)
    s2 = env.stage_version(doc, v2)

    r2 = env.publish(s2)
    assert r2.promoted is True
    assert env.pointers(doc)[0] == v2

    r1 = env.publish(s1)
    assert r1.promoted is False
    assert env.pointers(doc)[0] == v2  # never regresses to v1
    assert env.version(v1) == ("SUPERSEDED", s1.receipt.generation_id, None)
    assert env.generation(s1.receipt.generation_id)[0] == "READY"  # readable for history
    assert env.version(v2) == ("READY", s2.receipt.generation_id, None)


def test_pending_or_failed_newer_version_leaves_the_searchable_version_as_is(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    s1 = env.stage_version(doc, v1)
    env.publish(s1)
    v2 = env.add_version(doc)
    pending_job = env.add_job(doc, v2, due=False)  # uploaded, not yet claimed
    assert env.pointers(doc)[0] == v1
    assert env.version(v1) == ("READY", s1.receipt.generation_id, None)
    assert env.job(pending_job)[0] == "PENDING"

    # A failed v2 indexing (claimed, then a terminal failure) keeps v1 as searchable.
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE processing_jobs SET next_attempt_at = now() - interval '1 second' "
                "WHERE id = :j"
            ),
            {"j": pending_job},
        )
    lease = env.queue.claim("w-2", lease_seconds=300)
    assert lease is not None and lease.job_id == pending_job
    env.queue.fail(lease, code="PARSE_FAILED_TEST", retryable=False)
    assert env.job(pending_job)[0] == "DEAD"
    assert env.pointers(doc)[0] == v1
    assert env.version(v1) == ("READY", s1.receipt.generation_id, None)
    assert env.version(v2) == ("FAILED", None, "PARSE_FAILED_TEST")


def test_reindex_of_the_searchable_version_switches_the_active_generation(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    first = env.stage_version(doc, v1)
    env.publish(first)
    pointer_before = env.pointers(doc)

    second = env.stage_version(doc, v1, kind="REINDEX_VERSION")
    result = env.publish(second)

    assert result.promoted is False
    assert env.version(v1) == ("READY", second.receipt.generation_id, None)
    assert env.generation(second.receipt.generation_id)[0] == "READY"
    assert env.generation(first.receipt.generation_id)[0] == "READY"  # older stays READY
    assert env.pointers(doc) == pointer_before  # pointer and row_revision unchanged


def test_reindex_of_a_historical_version_never_promotes(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    v2 = env.add_version(doc)
    env.publish(env.stage_version(doc, v1))
    s2 = env.stage_version(doc, v2)
    env.publish(s2)
    assert env.pointers(doc)[0] == v2

    again = env.stage_version(doc, v1, kind="REINDEX_VERSION")
    result = env.publish(again)

    assert result.promoted is False
    assert env.pointers(doc)[0] == v2
    assert env.version(v1) == ("SUPERSEDED", again.receipt.generation_id, None)
    assert env.version(v2) == ("READY", s2.receipt.generation_id, None)


# -- rollback, idempotency and denials ---------------------------------------------------------


def test_failure_before_commit_rolls_everything_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    staged = env.stage_version(doc, v1)
    before = env.snapshot(doc.tenant)

    def boom(self: AuditRepository, **kwargs: Any) -> None:
        raise RuntimeError("injected failure after the writes")

    monkeypatch.setattr(AuditRepository, "insert", boom)
    with pytest.raises(RuntimeError, match="injected failure"):
        env.publish(staged)
    monkeypatch.undo()

    assert env.snapshot(doc.tenant) == before
    assert env.generation(staged.receipt.generation_id) == ("BUILDING", None, False)
    assert env.job(staged.job_id)[0] == "LEASED"
    assert env.pointers(doc) == (None, 1)
    # The lease is still ours, so the same publication succeeds on retry.
    assert env.publish(staged).promoted is True


def test_publish_after_commit_returns_the_committed_result_without_writes(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    staged = env.stage_version(doc, v1)
    first = env.publish(staged)
    before = env.snapshot(doc.tenant)

    second = env.publish(staged)  # the caller lost the reply after COMMIT and retries

    assert second == first
    assert env.snapshot(doc.tenant) == before  # no extra audit row, no changed state
    assert env.audit_count(doc.tenant) == 1


def _corrupt_one_embedding_hash(env: Env, generation_id: UUID) -> None:
    """One staged vector gets a wrong content_hash, through the runtime role while BUILDING.

    The runtime role may delete and insert staged embeddings of a BUILDING generation (0003
    grants and guards). The replacement row goes through the real INSERT trigger, so only the
    stored hash is wrong; the publication must then refuse it with HASH_MISMATCH.
    """
    with env.engine.begin() as conn:
        conn.execute(
            text(
                """
                WITH victim AS (
                  DELETE FROM chunk_embeddings e
                  USING chunks c
                  WHERE c.tenant_id = e.tenant_id
                    AND c.id = e.chunk_id
                    AND c.index_generation_id = :g
                    AND c.ordinal = 0
                  RETURNING e.tenant_id, e.chunk_id, e.embedding_profile_id, e.embedding
                )
                INSERT INTO chunk_embeddings
                  (tenant_id, chunk_id, embedding_profile_id, embedding, content_hash)
                SELECT tenant_id, chunk_id, embedding_profile_id, embedding, repeat('0', 64)
                FROM victim
                """
            ),
            {"g": generation_id},
        )


def _other_document_receipt(env: Env, doc: Doc) -> Staged:
    other = env.new_document(tenant=doc.tenant)
    version = env.add_version(other)
    return env.stage_version(other, version, worker="w-other")


@pytest.mark.parametrize(
    "case, expected",
    [
        ("wrong_worker", LEASE_LOST),
        ("expired_lease", LEASE_LOST),
        ("stale_claim", LEASE_LOST),
        ("wrong_chunk_count", COUNT_MISMATCH),
        ("wrong_profile", PROFILE_MISMATCH),
        ("wrong_fingerprint", FINGERPRINT_MISMATCH),
        ("hash_mismatch", HASH_MISMATCH),
        ("other_document_generation", GENERATION_MISMATCH),
        ("unknown_document", VERSION_STATE),
    ],
)
def test_each_denial_raises_its_code_and_changes_nothing(
    env: Env, case: str, expected: str
) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    staged = env.stage_version(doc, v1)
    lease, receipt = staged.lease, staged.receipt

    if case == "wrong_worker":
        lease = dataclasses.replace(lease, worker_id="intruder-worker")
    elif case == "expired_lease":
        env.expire_lease(staged.job_id)
    elif case == "stale_claim":
        env.expire_lease(staged.job_id)
        newer = env.queue.claim("w-2", lease_seconds=300)  # reclaimed: claim_generation 2
        assert newer is not None and newer.claim_generation == lease.claim_generation + 1
    elif case == "wrong_chunk_count":
        receipt = dataclasses.replace(
            receipt, expected_chunk_count=receipt.expected_chunk_count + 1
        )
    elif case == "wrong_profile":
        receipt = dataclasses.replace(receipt, embedding_profile_id=uuid4())
    elif case == "wrong_fingerprint":
        receipt = dataclasses.replace(receipt, pipeline_fingerprint="f" * 64)
    elif case == "hash_mismatch":
        _corrupt_one_embedding_hash(env, receipt.generation_id)
    elif case == "other_document_generation":
        receipt = _other_document_receipt(env, doc).receipt
    elif case == "unknown_document":
        lease = dataclasses.replace(lease, document_id=uuid4())
    before = env.snapshot(doc.tenant)

    with pytest.raises(PublicationDenied) as exc:
        env.service_under_test.publish(lease, receipt)

    assert exc.value.code == expected
    assert env.snapshot(doc.tenant) == before


# -- concurrency -----------------------------------------------------------------------------


@pytest.mark.parametrize("round_index", range(3))
def test_two_versions_publish_concurrently_and_the_higher_version_wins(
    env: Env, round_index: int
) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    v2 = env.add_version(doc)
    s1 = env.stage_version(doc, v1, worker="w-a")
    s2 = env.stage_version(doc, v2, worker="w-b")

    barrier = threading.Barrier(2)
    results: dict[int, PublicationResult] = {}
    errors: list[BaseException] = []
    service = PublicationService(env.uow)

    def run(index: int, staged: Staged) -> None:
        try:
            barrier.wait(timeout=30)
            results[index] = service.publish(staged.lease, staged.receipt)
        except BaseException as exc:  # reported below, never masked
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(0, s1), daemon=True),
        threading.Thread(target=run, args=(1, s2), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(thread.is_alive() for thread in threads), "a publisher did not finish"
    assert errors == []
    assert set(results) == {0, 1}
    assert env.pointers(doc)[0] == v2
    assert env.version(v2) == ("READY", s2.receipt.generation_id, None)
    assert env.version(v1) == ("SUPERSEDED", s1.receipt.generation_id, None)
    assert env.job(s1.job_id)[0] == "SUCCEEDED" and env.job(s2.job_id)[0] == "SUCCEEDED"
    assert env.audit_count(doc.tenant) == 2
