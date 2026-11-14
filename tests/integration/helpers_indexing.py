"""Shared helpers for indexing and publication integration tests (MVP-022, MVP-023a).

Builds real state through the real queue, staging (IndexingService) and publication
(PublicationService) code on a throwaway migrated PostgreSQL database. Fakes are limited to the
1024-dim deterministic embedder and the word tokenizer; they prove relational contracts only.
"""

from __future__ import annotations

import hashlib
import io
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
from dkms.adapters.storage.keys import original_object_key
from dkms.application.indexing_service import IndexingService
from dkms.application.job_queue import JobQueue
from dkms.application.publication_service import PublicationService
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.indexing import GenerationReceipt, ParsedDocument, PublicationResult
from dkms.domain.jobs import JobLease
from dkms.ports.object_store import ObjectStore
from fixtures.tokenizers import WordTokenizer

__all__ = [
    "PIPELINE_FINGERPRINT",
    "TENANT_TABLES",
    "Doc",
    "Env",
    "FakeEmbedder",
    "RealTextParsingStep",
    "Staged",
    "db_engine",
]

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

    def new_document(
        self, *, tenant: str | None = None, owner: str = "alice", title: str = "Permit"
    ) -> Doc:
        tenant = tenant or f"tenant-{uuid4().hex[:12]}"
        doc = Doc(tenant, uuid4(), uuid4(), [])
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, :o, :title, 'es', :o)"
                ),
                {"id": doc.document_id, "t": tenant, "o": owner, "title": title},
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
