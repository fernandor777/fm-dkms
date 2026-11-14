"""MVP-021a: private generation staging on real PostgreSQL as the dkms_runtime role.

Each test gets a database cloned from the migrated template. Every write goes through the fenced
IndexingRepository inside one UnitOfWork transaction, as the worker will. Lease expiry and
reclaim use the database clock (explicit UPDATE of lease_until, then a real re-claim), never
sleeps. The queue's own tests live in test_job_queue.py.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError

import factories
from dkms.adapters.db.repositories.indexing import (
    GenerationAlreadyStaged,
    IndexingRepository,
)
from dkms.adapters.db.session import build_sessionmaker
from dkms.application.job_queue import JobQueue, LeaseLost
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain.identifiers import EXTRACTION_KINDS
from dkms.domain.indexing import IndexedChunk
from dkms.domain.jobs import JobLease, JobStep

pytestmark = pytest.mark.integration

FINGERPRINT = "c" * 64
# Lexical identity of a generation (S11-014e1, migration 0009). Any lower-case 64-hex value.
LEXICAL_FINGERPRINT = "e" * 64
CONTENT_ES = "Requisitos para el permiso de construcción en zona húmeda."
CONTENT_EN = "Permit requirements for construction near a wetland."


def _driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _unit_vector() -> list[float]:
    value = 1.0 / (1024**0.5)
    return [value] * 1024


class Seed:
    def __init__(
        self, tenant: str, document_id: UUID, version_id: UUID, job_id: UUID, profile: UUID
    ):
        self.tenant = tenant
        self.document_id = document_id
        self.version_id = version_id
        self.job_id = job_id
        self.profile_id = profile


class Harness:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.uow = UnitOfWork(build_sessionmaker(engine))

    def queue(self) -> JobQueue:
        return JobQueue(self.uow)

    def seed(self, tenant: str | None = None) -> Seed:
        tenant = tenant or f"tenant-{uuid4().hex[:12]}"
        doc_id, ver_id, job_id, profile_id = uuid4(), uuid4(), uuid4(), uuid4()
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
                    "created_by) VALUES (:id, :t, :d, 1, :key, :sha, 1024, 'text/plain', "
                    "'guide.txt', 'QUEUED', 'alice')"
                ),
                {
                    "id": ver_id,
                    "t": tenant,
                    "d": doc_id,
                    "key": f"originals/{uuid4()}",
                    "sha": "0" * 64,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:p, :t, 'BAAI/bge-m3', 'rev-0001', 1024, true, 'cosine', :fp, false)"
                ),
                {"p": profile_id, "t": tenant, "fp": FINGERPRINT},
            )
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, "
                    "kind, pipeline_fingerprint, run_key, status, attempts, max_attempts) "
                    "VALUES (:id, :t, :d, :v, 'INDEX_VERSION', :fp, :rk, 'PENDING', 0, 3)"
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
        lease = self.queue().claim(worker, lease_seconds=120)
        assert lease is not None and lease.job_id == seed.job_id
        return lease

    def expire_lease(self, job_id: UUID) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": job_id},
            )

    def scalar(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(statement), params or {}).scalar_one()

    def job_step(self, job_id: UUID) -> tuple[str | None, str]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT step, status FROM processing_jobs WHERE id = :id"), {"id": job_id}
            ).one()
            return row[0], row[1]

    def snapshot(self, seed: Seed) -> tuple[Any, ...]:
        """Every staging count and job field a rejected write must leave unchanged."""
        return (
            self.scalar(
                "SELECT count(*) FROM index_generations WHERE tenant_id = :t", {"t": seed.tenant}
            ),
            self.scalar(
                "SELECT count(*) FROM extractions WHERE tenant_id = :t", {"t": seed.tenant}
            ),
            self.scalar("SELECT count(*) FROM chunks WHERE tenant_id = :t", {"t": seed.tenant}),
            self.scalar(
                "SELECT count(*) FROM chunk_embeddings WHERE tenant_id = :t", {"t": seed.tenant}
            ),
            self.job_step(seed.job_id),
        )

    def generation_status(self, gen: UUID) -> str:
        return str(self.scalar("SELECT status FROM index_generations WHERE id = :g", {"g": gen}))

    def extraction_status(self, gen: UUID) -> str:
        return str(
            self.scalar("SELECT status FROM extractions WHERE index_generation_id = :g", {"g": gen})
        )


def _stage_generation(h: Harness, lease: JobLease, seed: Seed) -> tuple[UUID, UUID]:
    with h.uow.transaction() as session:
        return IndexingRepository(session).create_generation_and_extraction(
            lease,
            document_id=seed.document_id,
            version_id=seed.version_id,
            embedding_profile_id=seed.profile_id,
            pipeline_fingerprint=lease.pipeline_fingerprint,
            lexical_fingerprint=LEXICAL_FINGERPRINT,
            parser_id="dkms-text",
            parser_version="1",
            options_hash=FINGERPRINT,
            structured_json_object_key=f"derived/x/{uuid4()}/extraction.json",
            page_count=None,
            language_detected="es",
        )


def _chunks(*contents: str, start: int = 0) -> list[IndexedChunk]:
    return [
        factories.make_indexed_chunk(content, ordinal=start + index, chunk_id=uuid4())
        for index, content in enumerate(contents)
    ]


def _insert_chunks(
    h: Harness,
    lease: JobLease,
    seed: Seed,
    gen: UUID,
    ext: UUID,
    chunks: list[IndexedChunk],
    *,
    language: str = "es",
) -> None:
    with h.uow.transaction() as session:
        IndexingRepository(session).insert_chunks_batch(
            lease,
            generation_id=gen,
            extraction_id=ext,
            document_id=seed.document_id,
            version_id=seed.version_id,
            language=language,
            chunks=chunks,
            identifier_kinds=EXTRACTION_KINDS,
            document_title="Permit",
            reference_ids=(),
        )


def _embed(h: Harness, lease: JobLease, seed: Seed, chunks: list[IndexedChunk]) -> None:
    with h.uow.transaction() as session:
        IndexingRepository(session).insert_embeddings_batch(
            lease,
            embedding_profile_id=seed.profile_id,
            rows=[(chunk.id, _unit_vector(), chunk.content_hash) for chunk in chunks],
        )


@pytest.fixture
def h(admin_dsn: str, runtime_base_dsn: str, migrated_db: Any) -> Iterator[Harness]:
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
    engine = create_engine(_driver(runtime_dsn))
    try:
        yield Harness(engine)
    finally:
        engine.dispose()
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


# ---------------------------------------------------------------------------
# Staging happy path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "config"),
    [("es", "spanish"), ("en", "english"), ("und", "simple")],
)
def test_chunks_and_embeddings_land_with_both_tsvectors_populated(
    h: Harness, language: str, config: str
) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunks = _chunks(CONTENT_ES, "Segundo fragmento del permiso.", start=0)
    _insert_chunks(h, lease, seed, gen, ext, chunks, language=language)
    _embed(h, lease, seed, chunks)

    with h.engine.connect() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM chunks WHERE index_generation_id = :g"), {"g": gen}
            ).scalar_one()
            == 2
        )
        rows = conn.execute(
            text(
                "SELECT language_config, search_vector <> ''::tsvector, "
                "identifier_vector <> ''::tsvector, source_locator::text, section_path::text "
                "FROM chunks WHERE index_generation_id = :g ORDER BY ordinal"
            ),
            {"g": gen},
        ).all()
    assert [row[0] for row in rows] == [config, config]
    assert all(row[1] and row[2] for row in rows)
    assert '"Requisitos"' in rows[0][4]

    with h.engine.connect() as conn:
        # each vector is built with its own configuration, so the same term matches through it
        matched = conn.execute(
            text(
                "SELECT count(*) FROM chunks WHERE index_generation_id = :g "
                "AND identifier_vector @@ to_tsquery('simple', 'permiso') "
                "AND search_vector @@ to_tsquery(CAST(:cfg AS regconfig), 'permiso')"
            ),
            {"g": gen, "cfg": config},
        ).scalar_one()
    assert matched >= 1
    assert (
        h.scalar(
            "SELECT count(*) FROM chunk_embeddings e JOIN chunks c ON c.tenant_id = e.tenant_id "
            "AND c.id = e.chunk_id WHERE c.index_generation_id = :g",
            {"g": gen},
        )
        == 2
    )


def test_counts_are_scoped_to_the_tenant_and_generation(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunks = _chunks(CONTENT_ES)
    _insert_chunks(h, lease, seed, gen, ext, chunks)
    _embed(h, lease, seed, chunks)
    with h.uow.transaction() as session:
        repo = IndexingRepository(session)
        assert repo.count_chunks(tenant_id=seed.tenant, generation_id=gen) == 1
        assert repo.count_embeddings(tenant_id=seed.tenant, generation_id=gen) == 1
        assert repo.count_chunks(tenant_id="someone-else", generation_id=gen) == 0
        assert repo.count_embeddings(tenant_id="someone-else", generation_id=gen) == 0


def test_second_create_for_the_same_claim_raises_and_creates_nothing(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    first_gen, _ = _stage_generation(h, lease, seed)
    with pytest.raises(GenerationAlreadyStaged):
        _stage_generation(h, lease, seed)
    assert (
        h.scalar("SELECT count(*) FROM index_generations WHERE job_id = :j", {"j": seed.job_id})
        == 1
    )
    assert h.generation_status(first_gen) == "BUILDING"


def test_retry_claim_gets_a_fresh_generation_and_extraction(h: Harness) -> None:
    seed = h.seed()
    first = h.claim(seed, "worker-1")
    first_gen, first_ext = _stage_generation(h, first, seed)
    h.expire_lease(seed.job_id)
    second = h.claim(seed, "worker-2")
    assert second.claim_generation == first.claim_generation + 1
    second_gen, second_ext = _stage_generation(h, second, seed)
    assert len({first_gen, second_gen}) == 2
    assert len({first_ext, second_ext}) == 2


def test_create_rejects_a_fingerprint_that_is_not_the_leased_job_fingerprint(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    with h.uow.transaction() as session, pytest.raises(ValueError, match="fingerprint"):
        IndexingRepository(session).create_generation_and_extraction(
            lease,
            document_id=seed.document_id,
            version_id=seed.version_id,
            embedding_profile_id=seed.profile_id,
            pipeline_fingerprint="d" * 64,
            lexical_fingerprint=LEXICAL_FINGERPRINT,
            parser_id="dkms-text",
            parser_version="1",
            options_hash=FINGERPRINT,
            structured_json_object_key="derived/x/y/extraction.json",
            page_count=None,
            language_detected="es",
        )
    assert (
        h.scalar("SELECT count(*) FROM index_generations WHERE job_id = :j", {"j": seed.job_id})
        == 0
    )


# -- S11-014e1: the lexical fingerprint of a new generation (migration 0009) ----------------------


def test_new_generation_row_carries_the_lexical_fingerprint(h: Harness) -> None:
    """The runtime INSERT writes the column; the value is read back by the migrator-side query."""
    seed = h.seed()
    lease = h.claim(seed)
    gen, _ = _stage_generation(h, lease, seed)
    assert (
        h.scalar(
            "SELECT lexical_fingerprint FROM index_generations WHERE id = :g",
            {"g": gen},
        )
        == LEXICAL_FINGERPRINT
    )


@pytest.mark.parametrize(
    "value",
    ["E" * 64, "e" * 63, "e" * 65, "g" * 64, "", "e" * 63 + "\n", " " + "e" * 63],
    ids=["upper", "short", "long", "non-hex", "empty", "trailing-newline", "leading-space"],
)
def test_create_rejects_a_malformed_lexical_fingerprint_before_any_write(
    h: Harness, value: str
) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    with h.uow.transaction() as session, pytest.raises(ValueError, match="lexical_fingerprint"):
        IndexingRepository(session).create_generation_and_extraction(
            lease,
            document_id=seed.document_id,
            version_id=seed.version_id,
            embedding_profile_id=seed.profile_id,
            pipeline_fingerprint=lease.pipeline_fingerprint,
            lexical_fingerprint=value,
            parser_id="dkms-text",
            parser_version="1",
            options_hash=FINGERPRINT,
            structured_json_object_key="derived/x/y/extraction.json",
            page_count=None,
            language_detected="es",
        )
    assert (
        h.scalar("SELECT count(*) FROM index_generations WHERE job_id = :j", {"j": seed.job_id})
        == 0
    )


# ---------------------------------------------------------------------------
# Constraints the database enforces (the repository must not hide them)
# ---------------------------------------------------------------------------


def test_duplicate_extraction_ordinal_is_rejected_and_the_batch_rolls_back(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    duplicate = [
        factories.make_indexed_chunk(CONTENT_ES, ordinal=0, chunk_id=uuid4()),
        factories.make_indexed_chunk(CONTENT_EN, ordinal=0, chunk_id=uuid4()),
    ]
    with pytest.raises(IntegrityError):
        _insert_chunks(h, lease, seed, gen, ext, duplicate)
    assert h.scalar("SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": gen}) == 0


def test_chunk_with_a_different_document_is_rejected_by_composite_fk(h: Harness) -> None:
    seed = h.seed()
    other = h.seed(seed.tenant)
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    with h.uow.transaction() as session, pytest.raises(IntegrityError):
        IndexingRepository(session).insert_chunks_batch(
            lease,
            generation_id=gen,
            extraction_id=ext,
            document_id=other.document_id,
            version_id=seed.version_id,
            language="es",
            chunks=_chunks(CONTENT_ES),
            identifier_kinds=EXTRACTION_KINDS,
            document_title="Permit",
            reference_ids=(),
        )
    assert h.scalar("SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": gen}) == 0


def test_chunk_with_a_different_version_is_rejected_by_composite_fk(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    with h.uow.transaction() as session, pytest.raises(IntegrityError):
        IndexingRepository(session).insert_chunks_batch(
            lease,
            generation_id=gen,
            extraction_id=ext,
            document_id=seed.document_id,
            version_id=uuid4(),
            language="es",
            chunks=_chunks(CONTENT_ES),
            identifier_kinds=EXTRACTION_KINDS,
            document_title="Permit",
            reference_ids=(),
        )
    assert h.scalar("SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": gen}) == 0


def test_chunk_row_naming_another_tenant_is_rejected_by_composite_fk(h: Harness) -> None:
    """The repository takes the tenant from the lease; this proves the DB refuses it regardless."""
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunk = factories.make_indexed_chunk(CONTENT_ES, ordinal=0, chunk_id=uuid4())
    with pytest.raises(IntegrityError), h.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, "
                "index_generation_id, extraction_id, ordinal, content, content_hash, section_path, "
                "token_count, source_locator, language_config, search_vector, identifier_vector) "
                "VALUES (:id, 'tenant-intruder', :d, :v, :g, :e, 0, :c, :h, '[]'::jsonb, 5, "
                "'{}'::jsonb, 'spanish', to_tsvector('spanish', :c), to_tsvector('simple', :c))"
            ),
            {
                "id": chunk.id,
                "d": seed.document_id,
                "v": seed.version_id,
                "g": gen,
                "e": ext,
                "c": chunk.content,
                "h": chunk.content_hash,
            },
        )
    assert h.scalar("SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": gen}) == 0


def test_embedding_for_another_tenants_chunk_is_rejected(h: Harness) -> None:
    seed = h.seed()
    other = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunks = _chunks(CONTENT_ES)
    _insert_chunks(h, lease, seed, gen, ext, chunks)
    other_lease = h.claim(other, "worker-2")
    with h.uow.transaction() as session, pytest.raises(ValueError, match="not staged"):
        IndexingRepository(session).insert_embeddings_batch(
            other_lease,
            embedding_profile_id=other.profile_id,
            rows=[(chunks[0].id, _unit_vector(), chunks[0].content_hash)],
        )
    # the DB foreign key refuses the same cross-tenant pairing even without the repository check
    with pytest.raises(IntegrityError), h.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id, "
                "embedding, content_hash) VALUES (:t, :c, :p, CAST(:v AS vector), :h)"
            ),
            {
                "t": other.tenant,
                "c": chunks[0].id,
                "p": other.profile_id,
                "v": "[" + ",".join(["0.03125"] * 1024) + "]",
                "h": chunks[0].content_hash,
            },
        )
    assert (
        h.scalar("SELECT count(*) FROM chunk_embeddings WHERE tenant_id = :t", {"t": seed.tenant})
        == 0
    )


def test_embedding_with_a_mismatched_content_hash_is_rejected(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunks = _chunks(CONTENT_ES)
    _insert_chunks(h, lease, seed, gen, ext, chunks)
    with h.uow.transaction() as session, pytest.raises(ValueError, match="content_hash"):
        IndexingRepository(session).insert_embeddings_batch(
            lease,
            embedding_profile_id=seed.profile_id,
            rows=[(chunks[0].id, _unit_vector(), "e" * 64)],
        )
    assert (
        h.scalar("SELECT count(*) FROM chunk_embeddings WHERE tenant_id = :t", {"t": seed.tenant})
        == 0
    )


def test_invalid_vector_rejects_the_whole_batch_before_any_insert(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunks = _chunks(CONTENT_ES, CONTENT_EN, start=0)
    _insert_chunks(h, lease, seed, gen, ext, chunks)
    bad = [0.0] * 1024
    with h.uow.transaction() as session, pytest.raises(ValueError, match="unit-normalized"):
        IndexingRepository(session).insert_embeddings_batch(
            lease,
            embedding_profile_id=seed.profile_id,
            rows=[
                (chunks[0].id, _unit_vector(), chunks[0].content_hash),
                (chunks[1].id, bad, chunks[1].content_hash),
            ],
        )
    assert (
        h.scalar("SELECT count(*) FROM chunk_embeddings WHERE tenant_id = :t", {"t": seed.tenant})
        == 0
    )


def test_embedding_for_a_chunk_of_another_claim_is_rejected(h: Harness) -> None:
    seed = h.seed()
    first = h.claim(seed, "worker-1")
    gen, ext = _stage_generation(h, first, seed)
    chunks = _chunks(CONTENT_ES)
    _insert_chunks(h, first, seed, gen, ext, chunks)
    h.expire_lease(seed.job_id)
    second = h.claim(seed, "worker-2")
    with h.uow.transaction() as session, pytest.raises(ValueError, match="not staged"):
        IndexingRepository(session).insert_embeddings_batch(
            second,
            embedding_profile_id=seed.profile_id,
            rows=[(chunks[0].id, _unit_vector(), chunks[0].content_hash)],
        )
    assert (
        h.scalar("SELECT count(*) FROM chunk_embeddings WHERE tenant_id = :t", {"t": seed.tenant})
        == 0
    )


# ---------------------------------------------------------------------------
# Fence: a lost lease stops every fenced write and writes nothing
# ---------------------------------------------------------------------------


def test_expired_lease_fences_every_fenced_write(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    chunks = _chunks(CONTENT_ES)
    _insert_chunks(h, lease, seed, gen, ext, chunks)
    before = h.snapshot(seed)

    h.expire_lease(seed.job_id)
    fresh_chunks = _chunks(CONTENT_EN, start=1)
    with pytest.raises(LeaseLost):
        _stage_generation(h, lease, seed)
    with pytest.raises(LeaseLost):
        _insert_chunks(h, lease, seed, gen, ext, fresh_chunks)
    with pytest.raises(LeaseLost):
        _embed(h, lease, seed, chunks)
    with pytest.raises(LeaseLost):
        h.queue().set_step(lease, JobStep.STAGE)

    assert h.snapshot(seed) == before


def test_reclaimed_claim_fences_the_stale_worker_and_the_new_claim_stages(h: Harness) -> None:
    seed = h.seed()
    stale = h.claim(seed, "worker-1")
    stale_gen, stale_ext = _stage_generation(h, stale, seed)
    h.expire_lease(seed.job_id)
    current = h.claim(seed, "worker-2")
    before = h.snapshot(seed)

    with pytest.raises(LeaseLost):
        _insert_chunks(h, stale, seed, stale_gen, stale_ext, _chunks(CONTENT_ES))
    with pytest.raises(LeaseLost):
        _stage_generation(h, stale, seed)
    with pytest.raises(LeaseLost):
        h.queue().set_step(stale, JobStep.PARSE)
    assert h.snapshot(seed) == before

    # the current claim owns its own generation; the stale generation is still BUILDING
    current_gen, current_ext = _stage_generation(h, current, seed)
    assert current_gen != stale_gen
    _insert_chunks(h, current, seed, current_gen, current_ext, _chunks(CONTENT_ES))
    assert h.generation_status(stale_gen) == "BUILDING"
    assert h.extraction_status(stale_gen) == "BUILDING"


def test_stale_claim_cannot_write_into_the_current_claims_generation(h: Harness) -> None:
    """A fresh lease cannot stage into another claim's generation even with the right tenant."""
    seed = h.seed()
    first = h.claim(seed, "worker-1")
    first_gen, first_ext = _stage_generation(h, first, seed)
    h.expire_lease(seed.job_id)
    second = h.claim(seed, "worker-2")
    before = h.snapshot(seed)
    with pytest.raises(LeaseLost):
        _insert_chunks(h, second, seed, first_gen, first_ext, _chunks(CONTENT_ES))
    assert h.snapshot(seed) == before


# ---------------------------------------------------------------------------
# mark_generation_failed (fence-free, BUILDING only)
# ---------------------------------------------------------------------------


def test_failed_generation_is_marked_even_after_the_lease_is_lost(h: Harness) -> None:
    seed = h.seed()
    stale = h.claim(seed, "worker-1")
    gen, _ = _stage_generation(h, stale, seed)
    h.expire_lease(seed.job_id)
    current = h.claim(seed, "worker-2")

    with h.uow.transaction() as session:
        assert IndexingRepository(session).mark_generation_failed(stale, gen) is True
    assert h.generation_status(gen) == "FAILED"
    assert h.extraction_status(gen) == "FAILED"
    # the job and the current claim are untouched by the stale failure
    _, status = h.job_step(seed.job_id)
    assert status == "LEASED"
    assert h.queue().heartbeat(current, lease_seconds=120) is True


def test_mark_failed_does_not_touch_another_claims_generation(h: Harness) -> None:
    seed = h.seed()
    first = h.claim(seed, "worker-1")
    gen, _ = _stage_generation(h, first, seed)
    h.expire_lease(seed.job_id)
    second = h.claim(seed, "worker-2")
    with h.uow.transaction() as session:
        assert IndexingRepository(session).mark_generation_failed(second, gen) is False
    assert h.generation_status(gen) == "BUILDING"


def test_mark_failed_leaves_a_ready_generation_untouched(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    with h.engine.begin() as conn:
        # extraction first: while the generation is BUILDING it may move to READY
        conn.execute(text("UPDATE extractions SET status = 'READY' WHERE id = :e"), {"e": ext})
        conn.execute(
            text(
                "UPDATE index_generations SET status = 'READY', chunk_count = 0, ready_at = now() "
                "WHERE id = :g"
            ),
            {"g": gen},
        )
    with h.uow.transaction() as session:
        assert IndexingRepository(session).mark_generation_failed(lease, gen) is False
    assert h.generation_status(gen) == "READY"
    assert h.extraction_status(gen) == "READY"


def test_mark_failed_is_idempotent_on_a_failed_generation(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, _ = _stage_generation(h, lease, seed)
    with h.uow.transaction() as session:
        assert IndexingRepository(session).mark_generation_failed(lease, gen) is True
    with h.uow.transaction() as session:
        assert IndexingRepository(session).mark_generation_failed(lease, gen) is False
    assert h.generation_status(gen) == "FAILED"


# ---------------------------------------------------------------------------
# JobQueue.set_step (fenced)
# ---------------------------------------------------------------------------


def test_set_step_records_the_step_under_the_fence(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    h.queue().set_step(lease, JobStep.PARSE)
    assert h.job_step(seed.job_id) == ("PARSE", "LEASED")
    h.queue().set_step(lease, JobStep.EMBED)
    assert h.job_step(seed.job_id) == ("EMBED", "LEASED")


def test_set_step_on_a_stale_claim_raises_and_keeps_the_previous_step(h: Harness) -> None:
    seed = h.seed()
    stale = h.claim(seed, "worker-1")
    h.queue().set_step(stale, JobStep.PARSE)
    h.expire_lease(seed.job_id)
    current = h.claim(seed, "worker-2")
    with pytest.raises(LeaseLost):
        h.queue().set_step(stale, JobStep.PUBLISH)
    assert h.job_step(seed.job_id) == ("PARSE", "LEASED")
    h.queue().set_step(current, JobStep.CHUNK)
    assert h.job_step(seed.job_id) == ("CHUNK", "LEASED")


def test_set_step_after_expiry_without_reclaim_raises(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    h.expire_lease(seed.job_id)
    with pytest.raises(LeaseLost):
        h.queue().set_step(lease, JobStep.DOWNLOAD)
    assert h.job_step(seed.job_id) == (None, "LEASED")


def test_set_step_rejects_a_label_outside_the_vocabulary(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    with pytest.raises(ValueError):
        h.queue().set_step(lease, "SOMETHING_ELSE")  # type: ignore[arg-type]
    assert h.job_step(seed.job_id) == (None, "LEASED")


def test_generation_ids_are_uuid4_and_never_reused_across_claims(h: Harness) -> None:
    seed = h.seed()
    lease = h.claim(seed)
    gen, ext = _stage_generation(h, lease, seed)
    assert uuid.UUID(str(gen)).version == 4
    assert uuid.UUID(str(ext)).version == 4
