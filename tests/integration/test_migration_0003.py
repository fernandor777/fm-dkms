"""MVP-008: migration 0003 (indexing state and vectors) on real PostgreSQL + pgvector.

Covers: 0002 -> 0003 upgrade of a populated database, empty -> head, offline SQL, the vector
extension version, catalog (named constraints, indexes, triggers, deferrability), VECTOR(1024)
dimension enforcement, tenant/document/version-safe composite keys, the deferred active and search
pointer rules, staging immutability, READY/FAILED terminal states, one active job per version,
the (job_id, claim_generation) fence, the plan 8.2 claim query, profile identity immutability,
historical generations, runtime privileges (exact set) and the full legitimate publication
sequence as dkms_runtime in one transaction. The seed-profile CLI is exercised end to end here too.

Each test uses fresh random tenant IDs. The module-scoped database is shared across tests, so the
claim test (which claims any due job) uses its own database.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    IntegrityConstraintViolation,
    UniqueViolation,
)
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from dkms.adapters.db.models import (
    ChunkRow,
    EmbeddingProfileRow,
    IndexGenerationRow,
    ProcessingJobRow,
)

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

HEAD_REVISION = "0005_generation_embedding_status"
PREVIOUS_REVISION = "0002_collections"
MIGRATION_SQL = (
    Path(__file__).resolve().parents[2] / "migrations" / "sql" / "0003_index_pipeline.sql"
)
REPO_ROOT = Path(__file__).resolve().parents[2]
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]

NEW_TABLES = (
    "embedding_profiles",
    "processing_jobs",
    "index_generations",
    "extractions",
    "chunks",
    "chunk_embeddings",
)
PROFILE_HASH = "b" * 64
FINGERPRINT = "c" * 64
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
ONE_VECTOR = "[" + ",".join(["0.03125"] * 1024) + "]"  # unit norm: 1024 * (1/32)^2 = 1


def with_driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


@contextmanager
def transaction(dsn: str) -> Iterator[psycopg.Connection[Any]]:
    """One transaction: committed when the block completes, rolled back by close otherwise.

    Commit happens inside the block's exit, so a deferred constraint violation raises here.
    """
    conn: psycopg.Connection[Any] = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def scalar(conn: psycopg.Connection[Any], query: str, params: tuple[Any, ...] = ()) -> Any:
    row = conn.execute(query, params).fetchone()  # type: ignore[misc]
    assert row is not None
    return row[0]


# ---------------------------------------------------------------------------
# Builders. Owner (migrator) and runtime connections are both accepted; the builders issue
# only statements that the runtime role is allowed to run, so runtime tests are honest.
# ---------------------------------------------------------------------------


def new_profile(conn: psycopg.Connection[Any], tenant_id: str, *, active: bool = True) -> uuid.UUID:
    profile_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, dimensions, "
        "normalized, distance_metric, preprocessing_hash, active) "
        "VALUES (%s, %s, 'BAAI/bge-m3', %s, 1024, true, 'cosine', %s, %s)",
        (profile_id, tenant_id, MODEL_REVISION, PROFILE_HASH, active),
    )
    return profile_id


def new_document(conn: psycopg.Connection[Any], tenant_id: str) -> uuid.UUID:
    doc_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
        "VALUES (%s, %s, 'alice', 'Building permit', 'en', 'alice')",
        (doc_id, tenant_id),
    )
    return doc_id


def new_version(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    *,
    number: int = 1,
) -> uuid.UUID:
    version_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key, "
        "sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, 1024, 'application/pdf', 'permit.pdf', 'QUEUED', 'alice')",
        (version_id, tenant_id, doc_id, number, f"originals/{uuid.uuid4()}", "0" * 64),
    )
    return version_id


def new_job(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    status: str = "PENDING",
    run_key: uuid.UUID | None = None,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    leased = status == "LEASED"
    conn.execute(
        "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
        "pipeline_fingerprint, run_key, status, attempts, claim_generation, lease_owner, "
        "lease_until) VALUES (%s, %s, %s, %s, 'INDEX_VERSION', %s, %s, %s, %s, %s, %s, "
        "CASE WHEN %s THEN now() + interval '300 seconds' END)",
        (
            job_id,
            tenant_id,
            doc_id,
            version_id,
            FINGERPRINT,
            run_key or uuid.uuid4(),
            status,
            1 if leased else 0,
            1 if leased else 0,
            "worker-1" if leased else None,
            leased,
        ),
    )
    return job_id


def new_generation(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    job_id: uuid.UUID,
    profile_id: uuid.UUID,
    *,
    claim: int = 1,
    status: str = "BUILDING",
) -> uuid.UUID:
    gen_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
        "claim_generation, pipeline_fingerprint, embedding_profile_id, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (gen_id, tenant_id, doc_id, version_id, job_id, claim, FINGERPRINT, profile_id, status),
    )
    return gen_id


def new_extraction(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    gen_id: uuid.UUID,
) -> uuid.UUID:
    extraction_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO extractions (id, tenant_id, index_generation_id, document_id, "
        "document_version_id, parser_id, parser_version, options_hash, "
        "structured_json_object_key, language_detected, status) "
        "VALUES (%s, %s, %s, %s, %s, 'text_only', '1', %s, %s, 'en', 'BUILDING')",
        (
            extraction_id,
            tenant_id,
            gen_id,
            doc_id,
            version_id,
            "e" * 64,
            f"structured/{uuid.uuid4()}.json",
        ),
    )
    return extraction_id


def new_chunk(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    gen_id: uuid.UUID,
    extraction_id: uuid.UUID,
    *,
    ordinal: int = 0,
    content: str = "Permit application for a new roof.",
) -> uuid.UUID:
    chunk_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, index_generation_id, "
        "extraction_id, ordinal, content, content_hash, section_path, char_start, char_end, "
        "token_count, source_locator, language_config, search_vector, identifier_vector) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '[]'::jsonb, 0, %s, 8, "
        "'{\"kind\": \"text\"}'::jsonb, 'english', to_tsvector('english', %s), "
        "to_tsvector('simple', %s))",
        (
            chunk_id,
            tenant_id,
            doc_id,
            version_id,
            gen_id,
            extraction_id,
            ordinal,
            content,
            hashlib.sha256(content.encode("utf-8")).hexdigest(),
            len(content),
            content,
            content,
        ),
    )
    return chunk_id


def new_embedding(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    chunk_id: uuid.UUID,
    profile_id: uuid.UUID,
    vector: str = ONE_VECTOR,
) -> None:
    conn.execute(
        "INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id, embedding, "
        "content_hash) VALUES (%s, %s, %s, %s::vector, %s)",
        (tenant_id, chunk_id, profile_id, vector, "d" * 64),
    )


def mark_ready(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    gen_id: uuid.UUID,
    extraction_id: uuid.UUID,
    chunk_count: int,
) -> None:
    conn.execute(
        "UPDATE extractions SET status = 'READY', page_count = 1, language_detected = 'en' "
        "WHERE tenant_id = %s AND id = %s",
        (tenant_id, extraction_id),
    )
    conn.execute(
        "UPDATE index_generations SET status = 'READY', chunk_count = %s, ready_at = now() "
        "WHERE tenant_id = %s AND id = %s",
        (chunk_count, tenant_id, gen_id),
    )


def activate(
    conn: psycopg.Connection[Any], tenant_id: str, version_id: uuid.UUID, gen_id: uuid.UUID | None
) -> None:
    conn.execute(
        "UPDATE document_versions SET active_index_generation_id = %s, index_status = 'READY' "
        "WHERE tenant_id = %s AND id = %s",
        (gen_id, tenant_id, version_id),
    )


def set_search(
    conn: psycopg.Connection[Any], tenant_id: str, doc_id: uuid.UUID, version_id: uuid.UUID | None
) -> None:
    conn.execute(
        "UPDATE documents SET search_version_id = %s, row_revision = row_revision + 1, "
        "updated_at = now() WHERE tenant_id = %s AND id = %s",
        (version_id, tenant_id, doc_id),
    )


class Lineage:
    """Committed IDs of one tenant's document, version, job, generation and extraction."""

    def __init__(self, tenant_id: str, profile: uuid.UUID) -> None:
        self.tenant = tenant_id
        self.profile = profile
        self.doc: uuid.UUID
        self.version: uuid.UUID
        self.job: uuid.UUID
        self.gen: uuid.UUID
        self.extraction: uuid.UUID


def seed_lineage(
    target: DatabaseTarget,
    *,
    number: int = 1,
    doc_id: uuid.UUID | None = None,
    tenant_id: str | None = None,
    profile: uuid.UUID | None = None,
    job_status: str = "PENDING",
) -> Lineage:
    """Commit a version with an active profile, one job and one BUILDING generation (owner)."""
    t = tenant_id or tenant()
    with transaction(target.migrator_dsn) as conn:
        prof = profile or new_profile(conn, t)
        doc = doc_id or new_document(conn, t)
        version = new_version(conn, t, doc, number=number)
        job = new_job(conn, t, doc, version, status=job_status)
        gen = new_generation(conn, t, doc, version, job, prof)
        extraction = new_extraction(conn, t, doc, version, gen)
    lin = Lineage(t, prof)
    lin.doc, lin.version, lin.job, lin.gen, lin.extraction = doc, version, job, gen, extraction
    return lin


def stage_chunks(target: DatabaseTarget, lin: Lineage, count: int = 1) -> list[uuid.UUID]:
    """Commit `count` chunks, each with an embedding, into the BUILDING generation."""
    chunk_ids: list[uuid.UUID] = []
    with transaction(target.migrator_dsn) as conn:
        for i in range(count):
            chunk = new_chunk(
                conn,
                lin.tenant,
                lin.doc,
                lin.version,
                lin.gen,
                lin.extraction,
                ordinal=i,
                content=f"Permit text block {i}.",
            )
            new_embedding(conn, lin.tenant, chunk, lin.profile)
            chunk_ids.append(chunk)
    return chunk_ids


def publish_committed(target: DatabaseTarget, lin: Lineage, chunk_count: int) -> None:
    """Commit the READY transition, the active pointer and the search pointer (owner)."""
    with transaction(target.migrator_dsn) as conn:
        mark_ready(conn, lin.tenant, lin.gen, lin.extraction, chunk_count)
        activate(conn, lin.tenant, lin.version, lin.gen)
        set_search(conn, lin.tenant, lin.doc, lin.version)


# ---------------------------------------------------------------------------
# Alembic: upgrades, heads, offline SQL
# ---------------------------------------------------------------------------


def test_populated_0002_database_upgrades_to_0003_with_rows_intact(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr

    t = tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        doc = new_document(conn, t)
        new_version(conn, t, doc)

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr

    with transaction(empty_db.migrator_dsn) as conn:
        assert scalar(conn, "SELECT count(*) FROM documents WHERE tenant_id = %s", (t,)) == 1
        assert (
            scalar(conn, "SELECT count(*) FROM document_versions WHERE tenant_id = %s", (t,)) == 1
        )
        # The new tables are usable immediately after the upgrade.
        prof = new_profile(conn, t)
        assert prof is not None
        versions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
    assert versions == [HEAD_REVISION]


def test_empty_database_reaches_head_with_one_head(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    heads = run_alembic(empty_db.migrator_sqlalchemy_url, "heads")
    assert [line for line in heads.stdout.splitlines() if "(head)" in line] == [
        f"{HEAD_REVISION} (head)"
    ], heads.stdout
    assert len([line for line in heads.stdout.splitlines() if line.strip()]) == 1, heads.stdout
    with transaction(empty_db.migrator_dsn) as conn:
        for table in NEW_TABLES:
            assert conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone() == (
                True,
            ), table


def test_offline_sql_contains_0003_script(run_alembic: RunAlembic) -> None:
    result = run_alembic(
        with_driver("postgresql://offline:offline@127.0.0.1:1/offline"),
        "upgrade",
        "head",
        "--sql",
    )
    assert result.returncode == 0, result.stderr
    assert MIGRATION_SQL.read_text(encoding="utf-8") in result.stdout
    for needle in (
        "CREATE EXTENSION IF NOT EXISTS vector",
        "CREATE TABLE processing_jobs",
        "CREATE TABLE chunk_embeddings",
        "embedding vector(1024) NOT NULL",
        "fk_document_versions_active_generation",
        "trg_document_versions_active_generation_ready",
    ):
        assert needle in result.stdout, needle


def test_vector_extension_is_at_least_0_8_and_recorded(migrated_db: DatabaseTarget) -> None:
    with transaction(migrated_db.migrator_dsn) as conn:
        version = scalar(conn, "SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    major, minor, *_ = (int(part) for part in version.split("."))
    assert (major, minor) >= (0, 8), version
    print(f"pgvector extversion={version}")


# ---------------------------------------------------------------------------
# Catalog: named constraints, indexes, triggers, deferrability, absence of ANN indexes
# ---------------------------------------------------------------------------

EXPECTED_CONSTRAINTS = {
    "pk_embedding_profiles",
    "uq_embedding_profiles_tenant_id",
    "ck_embedding_profiles_dimensions",
    "ck_embedding_profiles_normalized",
    "ck_embedding_profiles_distance_metric",
    "ck_embedding_profiles_preprocessing_hash",
    "pk_processing_jobs",
    "uq_processing_jobs_tenant_id",
    "uq_processing_jobs_lineage",
    "uq_processing_jobs_run",
    "fk_processing_jobs_version",
    "ck_processing_jobs_status",
    "ck_processing_jobs_kind",
    "ck_processing_jobs_attempts",
    "ck_processing_jobs_leased_requires_lease",
    "pk_index_generations",
    "uq_index_generations_lineage",
    "uq_index_generations_job_claim",
    "fk_index_generations_version",
    "fk_index_generations_job",
    "fk_index_generations_profile",
    "ck_index_generations_status",
    "ck_index_generations_ready_at",
    "ck_index_generations_chunk_count_when_ready",
    "pk_extractions",
    "uq_extractions_generation",
    "uq_extractions_lineage",
    "fk_extractions_generation",
    "ck_extractions_language_detected",
    "pk_chunks",
    "uq_chunks_extraction_ordinal",
    "fk_chunks_generation",
    "fk_chunks_extraction",
    "ck_chunks_ordinal",
    "ck_chunks_page_range",
    "ck_chunks_char_range",
    "ck_chunks_language_config",
    "ck_chunks_token_count",
    "ck_chunks_section_path",
    "ck_chunks_source_locator",
    "ck_chunks_content_hash",
    "pk_chunk_embeddings",
    "fk_chunk_embeddings_chunk",
    "fk_chunk_embeddings_profile",
    "fk_document_versions_active_generation",
}
EXPECTED_INDEXES = {
    "uq_embedding_profiles_one_active_per_tenant",
    "uq_processing_jobs_one_active_per_version",
    "ix_processing_jobs_due",
    "ix_processing_jobs_lease_expiry",
    "ix_index_generations_profile",
    "ix_chunks_search_vector",
    "ix_chunks_identifier_vector",
    "ix_chunks_generation_ordinal",
    "ix_chunk_embeddings_profile",
}
EXPECTED_TRIGGERS = {
    ("embedding_profiles", "trg_embedding_profiles_guard_identity"),
    ("processing_jobs", "trg_processing_jobs_guard_lineage"),
    ("processing_jobs", "trg_processing_jobs_no_delete"),
    ("index_generations", "trg_index_generations_guard_update"),
    ("index_generations", "trg_index_generations_guard_delete"),
    ("extractions", "trg_extractions_require_building"),
    ("extractions", "trg_extractions_guard_update"),
    ("extractions", "trg_extractions_guard_delete"),
    ("chunks", "trg_chunks_require_building"),
    ("chunks", "trg_chunks_no_update"),
    ("chunks", "trg_chunks_guard_delete"),
    ("chunk_embeddings", "trg_chunk_embeddings_require_building"),
    ("chunk_embeddings", "trg_chunk_embeddings_no_update"),
    ("chunk_embeddings", "trg_chunk_embeddings_guard_delete"),
    ("document_versions", "trg_document_versions_active_generation_ready"),
    ("document_versions", "trg_document_versions_searched_stays_published"),
    ("documents", "trg_documents_search_version_ready"),
}


def test_named_constraints_indexes_and_triggers_are_installed(migrated_db: DatabaseTarget) -> None:
    with transaction(migrated_db.migrator_dsn) as conn:
        constraints = {
            row[0]
            for row in conn.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid IN (SELECT oid FROM pg_class "
                "WHERE relname = ANY(%s))",
                (list(NEW_TABLES) + ["document_versions"],),
            )
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = ANY(%s)",
                (list(NEW_TABLES),),
            )
        }
        triggers = {
            (row[0], row[1])
            for row in conn.execute(
                "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE NOT t.tgisinternal AND c.relname = ANY(%s)",
                (list(NEW_TABLES) + ["document_versions", "documents"],),
            )
        }
        deferred = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT tgname, tgdeferrable, tginitdeferred FROM pg_trigger "
                "WHERE tgname = ANY(%s)",
                (
                    [
                        "trg_document_versions_active_generation_ready",
                        "trg_documents_search_version_ready",
                        "trg_document_versions_searched_stays_published",
                    ],
                ),
            )
        }
        fk_deferred = conn.execute(
            "SELECT condeferrable, condeferred FROM pg_constraint "
            "WHERE conname = 'fk_document_versions_active_generation'"
        ).fetchone()
        ann_indexes = scalar(
            conn,
            "SELECT count(*) FROM pg_indexes WHERE indexdef ~* 'hnsw|ivfflat'",
        )
        gin = conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN "
            "('ix_chunks_search_vector', 'ix_chunks_identifier_vector')"
        ).fetchall()
        one_active = scalar(
            conn,
            "SELECT indexdef FROM pg_indexes WHERE indexname = "
            "'uq_processing_jobs_one_active_per_version'",
        )
    assert EXPECTED_CONSTRAINTS <= constraints, EXPECTED_CONSTRAINTS - constraints
    assert EXPECTED_INDEXES <= indexes, EXPECTED_INDEXES - indexes
    assert EXPECTED_TRIGGERS <= triggers, EXPECTED_TRIGGERS - triggers
    assert deferred == {
        "trg_document_versions_active_generation_ready": (True, True),
        "trg_documents_search_version_ready": (True, True),
        "trg_document_versions_searched_stays_published": (True, True),
    }
    assert fk_deferred == (True, True), fk_deferred
    assert ann_indexes == 0
    assert len(gin) == 2 and all("USING gin" in definition for _, definition in gin), gin
    assert "UNIQUE" in one_active and "PENDING" in one_active and "RETRY_WAIT" in one_active


# ---------------------------------------------------------------------------
# Vector dimension and the vector type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dimensions", [3, 1025])
def test_wrong_dimension_vector_insert_fails(migrated_db: DatabaseTarget, dimensions: int) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    vector = "[" + ",".join(["0.5"] * dimensions) + "]"
    with transaction(migrated_db.migrator_dsn) as conn:
        chunk = conn.execute(
            "SELECT id FROM chunks WHERE index_generation_id = %s", (lin.gen,)
        ).fetchone()
        assert chunk is not None
    with pytest.raises(psycopg.DataError), transaction(migrated_db.migrator_dsn) as conn:
        new_embedding(conn, lin.tenant, chunk[0], lin.profile, vector)


def test_vector_column_type_is_vector_1024(migrated_db: DatabaseTarget) -> None:
    with transaction(migrated_db.migrator_dsn) as conn:
        typ = scalar(
            conn,
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = 'chunk_embeddings'::regclass AND attname = 'embedding'",
        )
    assert typ == "vector(1024)"


# ---------------------------------------------------------------------------
# Tenant-safe and lineage-safe composite keys
# ---------------------------------------------------------------------------


def test_chunk_cannot_reference_another_versions_or_documents_extraction(
    migrated_db: DatabaseTarget,
) -> None:
    """Chunk for generation G1 (doc1 v1) points at an extraction of doc1 v2 or of doc2."""
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        prof = new_profile(conn, t)
        doc1 = new_document(conn, t)
        doc2 = new_document(conn, t)
        v1 = new_version(conn, t, doc1, number=1)
        v2 = new_version(conn, t, doc1, number=2)
        w1 = new_version(conn, t, doc2, number=1)
        jobs = {
            name: new_job(conn, t, d, v)
            for name, d, v in (("v1", doc1, v1), ("v2", doc1, v2), ("w1", doc2, w1))
        }
        g1 = new_generation(conn, t, doc1, v1, jobs["v1"], prof)
        g2 = new_generation(conn, t, doc1, v2, jobs["v2"], prof)
        g3 = new_generation(conn, t, doc2, w1, jobs["w1"], prof)
        e2 = new_extraction(conn, t, doc1, v2, g2)
        e3 = new_extraction(conn, t, doc2, w1, g3)
    for other_extraction in (e2, e3):
        with pytest.raises(ForeignKeyViolation), transaction(migrated_db.migrator_dsn) as conn:
            new_chunk(conn, t, doc1, v1, g1, other_extraction)


def test_extraction_cannot_reference_another_versions_generation(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        prof = new_profile(conn, t)
        doc = new_document(conn, t)
        v1 = new_version(conn, t, doc, number=1)
        v2 = new_version(conn, t, doc, number=2)
        g1 = new_generation(conn, t, doc, v1, new_job(conn, t, doc, v1), prof)
    with pytest.raises(ForeignKeyViolation), transaction(migrated_db.migrator_dsn) as conn:
        # Lineage says v2 but the generation belongs to v1.
        new_extraction(conn, t, doc, v2, g1)


@pytest.mark.parametrize(
    "case",
    ["job_version", "generation_profile", "generation_job", "chunk_generation", "chunk_embedding"],
)
def test_cross_tenant_references_fail_at_each_composite_foreign_key(
    migrated_db: DatabaseTarget, case: str
) -> None:
    a = seed_lineage(migrated_db)
    b = seed_lineage(migrated_db)
    with transaction(migrated_db.migrator_dsn) as conn:
        chunk_a = new_chunk(conn, a.tenant, a.doc, a.version, a.gen, a.extraction)
    with pytest.raises(ForeignKeyViolation), transaction(migrated_db.migrator_dsn) as conn:
        if case == "job_version":
            # Tenant A job pointing at tenant B's document version.
            new_job(conn, a.tenant, b.doc, b.version)
        elif case == "generation_profile":
            # Tenant A generation with tenant B's embedding profile.
            new_generation(conn, a.tenant, a.doc, a.version, a.job, b.profile, claim=2)
        elif case == "generation_job":
            # Tenant A generation with tenant B's job (version and document match tenant B).
            new_generation(conn, a.tenant, b.doc, b.version, b.job, a.profile, claim=2)
        elif case == "chunk_generation":
            # Tenant A chunk claiming tenant B's generation.
            new_chunk(conn, a.tenant, b.doc, b.version, b.gen, b.extraction, ordinal=5)
        else:
            # Tenant B embedding row referencing tenant A's chunk (tenant column is B).
            new_embedding(conn, b.tenant, chunk_a, b.profile)


def test_embedding_profile_must_match_generation_profile(migrated_db: DatabaseTarget) -> None:
    a = seed_lineage(migrated_db)
    stage_chunks(migrated_db, a, count=1)
    other_profile = None
    with transaction(migrated_db.migrator_dsn) as conn:
        other_profile = new_profile(conn, a.tenant, active=False)
        chunk = conn.execute(
            "SELECT id FROM chunks WHERE index_generation_id = %s", (a.gen,)
        ).fetchone()
        assert chunk is not None
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.migrator_dsn) as conn:
        new_embedding(conn, a.tenant, chunk[0], other_profile)


def test_chunk_cannot_reference_another_tenants_generation_extraction_pair(
    migrated_db: DatabaseTarget,
) -> None:
    a = seed_lineage(migrated_db)
    b = seed_lineage(migrated_db)
    with pytest.raises(ForeignKeyViolation), transaction(migrated_db.migrator_dsn) as conn:
        # Tenant A document and version, tenant B generation and extraction.
        new_chunk(conn, a.tenant, a.doc, a.version, b.gen, b.extraction)


@pytest.mark.parametrize("pointer", ["active", "search"])
def test_cross_tenant_pointers_fail_at_commit(migrated_db: DatabaseTarget, pointer: str) -> None:
    a = seed_lineage(migrated_db)
    b = seed_lineage(migrated_db)
    stage_chunks(migrated_db, b, count=1)
    publish_committed(migrated_db, b, chunk_count=1)
    expected = (ForeignKeyViolation, IntegrityConstraintViolation)
    with pytest.raises(expected), transaction(migrated_db.migrator_dsn) as conn:
        if pointer == "active":
            activate(conn, a.tenant, a.version, b.gen)
        else:
            set_search(conn, a.tenant, a.doc, b.version)


# ---------------------------------------------------------------------------
# Deferred publication pointers (plan 5.2)
# ---------------------------------------------------------------------------


def test_search_pointer_cannot_commit_against_building_generation(
    migrated_db: DatabaseTarget,
) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        set_search(conn, lin.tenant, lin.doc, lin.version)


def test_search_pointer_cannot_commit_against_version_without_generation(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        set_search(conn, t, doc, version)


@pytest.mark.parametrize("gen_status", ["BUILDING", "FAILED"])
def test_active_pointer_cannot_reference_building_or_failed_generation(
    migrated_db: DatabaseTarget, gen_status: str
) -> None:
    lin = seed_lineage(migrated_db)
    if gen_status == "FAILED":
        with transaction(migrated_db.migrator_dsn) as conn:
            conn.execute("UPDATE index_generations SET status = 'FAILED' WHERE id = %s", (lin.gen,))
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        activate(conn, lin.tenant, lin.version, lin.gen)


def test_version_pointing_at_another_versions_generation_fails(
    migrated_db: DatabaseTarget,
) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    publish_committed(migrated_db, lin, chunk_count=1)
    other = seed_lineage(
        migrated_db, doc_id=lin.doc, number=2, tenant_id=lin.tenant, profile=lin.profile
    )
    with (
        pytest.raises((ForeignKeyViolation, IntegrityConstraintViolation)),
        transaction(migrated_db.runtime_dsn) as conn,
    ):
        activate(conn, lin.tenant, other.version, lin.gen)


def test_unpublishing_a_searched_version_is_rejected(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    publish_committed(migrated_db, lin, chunk_count=1)
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        activate(conn, lin.tenant, lin.version, None)
    with transaction(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(
                conn,
                "SELECT active_index_generation_id FROM document_versions WHERE id = %s",
                (lin.version,),
            )
            == lin.gen
        )


def test_reindexing_the_searched_version_replaces_its_active_generation(
    migrated_db: DatabaseTarget,
) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    publish_committed(migrated_db, lin, chunk_count=1)
    # A reindex creates a new generation for the same version, then swaps the pointer.
    with transaction(migrated_db.migrator_dsn) as conn:
        job2 = new_job(conn, lin.tenant, lin.doc, lin.version, status="SUCCEEDED")
        gen2 = new_generation(conn, lin.tenant, lin.doc, lin.version, job2, lin.profile)
        ext2 = new_extraction(conn, lin.tenant, lin.doc, lin.version, gen2)
        new_chunk(conn, lin.tenant, lin.doc, lin.version, gen2, ext2)
        mark_ready(conn, lin.tenant, gen2, ext2, 1)
        activate(conn, lin.tenant, lin.version, gen2)
    with transaction(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM documents WHERE id = %s AND search_version_id = %s",
                (lin.doc, lin.version),
            )
            == 1
        )


def test_historical_generation_stays_valid_after_newer_version_publishes(
    migrated_db: DatabaseTarget,
) -> None:
    v1 = seed_lineage(migrated_db, number=1)
    stage_chunks(migrated_db, v1, count=2)
    publish_committed(migrated_db, v1, chunk_count=2)
    with transaction(migrated_db.migrator_dsn) as conn:
        conn.execute("UPDATE processing_jobs SET status = 'SUCCEEDED' WHERE id = %s", (v1.job,))
    v2 = seed_lineage(migrated_db, doc_id=v1.doc, number=2, tenant_id=v1.tenant, profile=v1.profile)
    stage_chunks(migrated_db, v2, count=1)
    publish_committed(migrated_db, v2, chunk_count=1)
    with transaction(migrated_db.migrator_dsn) as conn:
        superseded = conn.execute(
            "UPDATE document_versions SET index_status = 'SUPERSEDED' WHERE id = %s", (v1.version,)
        ).rowcount
        assert superseded == 1
        assert (
            scalar(conn, "SELECT status FROM index_generations WHERE id = %s", (v1.gen,)) == "READY"
        )
        assert (
            scalar(
                conn,
                "SELECT active_index_generation_id FROM document_versions WHERE id = %s",
                (v1.version,),
            )
            == v1.gen
        )
        assert (
            scalar(conn, "SELECT count(*) FROM chunks WHERE index_generation_id = %s", (v1.gen,))
            == 2
        )
        assert (
            scalar(conn, "SELECT search_version_id FROM documents WHERE id = %s", (v1.doc,))
            == v2.version
        )
    # The historical READY generation is still immutable.
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("UPDATE index_generations SET status = 'FAILED' WHERE id = %s", (v1.gen,))


# ---------------------------------------------------------------------------
# Staging immutability and terminal states
# ---------------------------------------------------------------------------


def test_ready_generation_rows_are_immutable(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    chunks = stage_chunks(migrated_db, lin, count=2)
    publish_committed(migrated_db, lin, chunk_count=2)

    attempts: list[Callable[[psycopg.Connection[Any]], object]] = [
        lambda c: c.execute("UPDATE chunks SET content = 'changed' WHERE id = %s", (chunks[0],)),
        lambda c: c.execute("DELETE FROM chunks WHERE id = %s", (chunks[0],)),
        lambda c: c.execute("DELETE FROM chunk_embeddings WHERE chunk_id = %s", (chunks[0],)),
        lambda c: c.execute(
            "UPDATE chunk_embeddings SET content_hash = %s WHERE chunk_id = %s",
            ("e" * 64, chunks[0]),
        ),
        lambda c: new_chunk(
            c, lin.tenant, lin.doc, lin.version, lin.gen, lin.extraction, ordinal=9
        ),
        lambda c: new_extraction(c, lin.tenant, lin.doc, lin.version, lin.gen),
        lambda c: c.execute("DELETE FROM extractions WHERE id = %s", (lin.extraction,)),
        lambda c: c.execute(
            "UPDATE extractions SET page_count = 9 WHERE id = %s", (lin.extraction,)
        ),
        lambda c: c.execute("DELETE FROM index_generations WHERE id = %s", (lin.gen,)),
        lambda c: c.execute(
            "UPDATE index_generations SET status = 'BUILDING', ready_at = NULL, chunk_count = NULL "
            "WHERE id = %s",
            (lin.gen,),
        ),
    ]
    # Owner connection: runtime lacks some of these privileges, so the trigger is what is tested.
    for attempt in attempts:
        with (
            pytest.raises(IntegrityConstraintViolation),
            transaction(migrated_db.migrator_dsn) as conn,
        ):
            attempt(conn)
    with transaction(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM chunks WHERE index_generation_id = %s", (lin.gen,))
            == 2
        )


def test_ready_is_terminal_and_failed_is_terminal(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    # BUILDING -> READY without ready_at / chunk_count is refused by CHECK.
    with pytest.raises(CheckViolation), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("UPDATE index_generations SET status = 'READY' WHERE id = %s", (lin.gen,))
    publish_committed(migrated_db, lin, chunk_count=1)
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("UPDATE index_generations SET status = 'BUILDING' WHERE id = %s", (lin.gen,))

    failed_lin = seed_lineage(migrated_db)
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE index_generations SET status = 'FAILED' WHERE id = %s", (failed_lin.gen,)
        )
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE index_generations SET status = 'READY', chunk_count = 0, "
            "ready_at = now() WHERE id = %s",
            (failed_lin.gen,),
        )


def test_ready_at_and_chunk_count_follow_status(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    with pytest.raises(CheckViolation), transaction(migrated_db.runtime_dsn) as conn:
        # READY with ready_at but no chunk_count.
        conn.execute(
            "UPDATE index_generations SET status = 'READY', ready_at = now() WHERE id = %s",
            (lin.gen,),
        )
    with pytest.raises(CheckViolation), transaction(migrated_db.runtime_dsn) as conn:
        # BUILDING with ready_at set.
        conn.execute("UPDATE index_generations SET ready_at = now() WHERE id = %s", (lin.gen,))


def test_building_and_failed_staging_can_be_cleaned_up(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=2)
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "DELETE FROM chunk_embeddings WHERE tenant_id = %s AND chunk_id IN "
            "(SELECT id FROM chunks WHERE index_generation_id = %s)",
            (lin.tenant, lin.gen),
        )
        conn.execute("DELETE FROM chunks WHERE index_generation_id = %s", (lin.gen,))
    # Runtime has no DELETE on extractions or index_generations: the owner removes those rows.
    with transaction(migrated_db.migrator_dsn) as conn:
        conn.execute("DELETE FROM extractions WHERE id = %s", (lin.extraction,))
        conn.execute("DELETE FROM index_generations WHERE id = %s", (lin.gen,))
        assert scalar(conn, "SELECT count(*) FROM index_generations WHERE id = %s", (lin.gen,)) == 0


def test_one_extraction_per_generation(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    with pytest.raises(UniqueViolation), transaction(migrated_db.migrator_dsn) as conn:
        new_extraction(conn, lin.tenant, lin.doc, lin.version, lin.gen)


def test_job_and_claim_generation_pair_is_unique(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    with pytest.raises(UniqueViolation), transaction(migrated_db.migrator_dsn) as conn:
        # Same job and same claim generation (1) as the existing generation.
        new_generation(conn, lin.tenant, lin.doc, lin.version, lin.job, lin.profile, claim=1)


@pytest.mark.parametrize(
    "bad",
    [
        {"ordinal": -1},
        {"token_count": 0},
        {"page_start": 3, "page_end": 2},
        {"char_start": 5, "char_end": 5},
        {"content": ""},
        {"language_config": "french"},
    ],
)
def test_chunk_value_checks_reject_invalid_rows(
    migrated_db: DatabaseTarget, bad: dict[str, Any]
) -> None:
    lin = seed_lineage(migrated_db)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "ordinal": 0,
        "content": "x",
        "page_start": None,
        "page_end": None,
        "char_start": 0,
        "char_end": 1,
        "token_count": 1,
        "language_config": "english",
    }
    values.update(bad)
    with pytest.raises(CheckViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, "
            "index_generation_id, extraction_id, ordinal, content, content_hash, page_start, "
            "page_end, section_path, char_start, char_end, token_count, source_locator, "
            "language_config, search_vector, identifier_vector) VALUES (%s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, '[]'::jsonb, %s, %s, %s, '{}'::jsonb, %s, to_tsvector('simple', "
            "'x'), to_tsvector('simple', 'x'))",
            (
                values["id"],
                lin.tenant,
                lin.doc,
                lin.version,
                lin.gen,
                lin.extraction,
                values["ordinal"],
                values["content"],
                "f" * 64,
                values["page_start"],
                values["page_end"],
                values["char_start"],
                values["char_end"],
                values["token_count"],
                values["language_config"],
            ),
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"dimensions": 768},
        {"normalized": False},
        {"distance_metric": "l2"},
        {"preprocessing_hash": "XYZ"},
    ],
)
def test_profile_value_checks_reject_invalid_rows(
    migrated_db: DatabaseTarget, bad: dict[str, Any]
) -> None:
    values: dict[str, Any] = {
        "dimensions": 1024,
        "normalized": True,
        "distance_metric": "cosine",
        "preprocessing_hash": PROFILE_HASH,
    }
    values.update(bad)
    with pytest.raises(CheckViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, dimensions, "
            "normalized, distance_metric, preprocessing_hash, active) "
            "VALUES (%s, %s, 'BAAI/bge-m3', 'r1', %s, %s, %s, %s, false)",
            (
                uuid.uuid4(),
                tenant(),
                values["dimensions"],
                values["normalized"],
                values["distance_metric"],
                values["preprocessing_hash"],
            ),
        )


# ---------------------------------------------------------------------------
# Jobs and profiles
# ---------------------------------------------------------------------------


def test_second_active_job_per_version_fails_until_the_first_is_terminal(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
        first = new_job(conn, t, doc, version, status="PENDING")
    with pytest.raises(UniqueViolation), transaction(migrated_db.migrator_dsn) as conn:
        new_job(conn, t, doc, version, status="PENDING")
    with pytest.raises(UniqueViolation), transaction(migrated_db.runtime_dsn) as conn:
        new_job(conn, t, doc, version, status="LEASED")
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE processing_jobs SET status = 'RETRY_WAIT', attempts = 1, "
            "next_attempt_at = now() WHERE id = %s",
            (first,),
        )
    with pytest.raises(UniqueViolation), transaction(migrated_db.runtime_dsn) as conn:
        new_job(conn, t, doc, version, status="PENDING")
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("UPDATE processing_jobs SET status = 'SUCCEEDED' WHERE id = %s", (first,))
    with transaction(migrated_db.runtime_dsn) as conn:
        new_job(conn, t, doc, version, status="PENDING")  # after SUCCEEDED a new job works


def test_dead_job_allows_a_new_active_job(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
        first = new_job(conn, t, doc, version, status="PENDING")
        conn.execute("UPDATE processing_jobs SET status = 'DEAD' WHERE id = %s", (first,))
    with transaction(migrated_db.runtime_dsn) as conn:
        new_job(conn, t, doc, version, status="PENDING")


def test_processing_job_lineage_is_immutable_and_jobs_are_not_deleted(
    migrated_db: DatabaseTarget,
) -> None:
    lin = seed_lineage(migrated_db)
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE processing_jobs SET kind = 'REINDEX_VERSION' WHERE id = %s", (lin.job,)
        )
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE processing_jobs SET run_key = gen_random_uuid() WHERE id = %s", (lin.job,)
        )
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute("DELETE FROM processing_jobs WHERE id = %s", (lin.job,))


def test_profile_identity_is_immutable_and_one_active_profile_per_tenant(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        prof = new_profile(conn, t)
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE embedding_profiles SET model_revision = 'other' WHERE id = %s", (prof,)
        )
    with pytest.raises(InsufficientPrivilege), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("UPDATE embedding_profiles SET model_id = 'x' WHERE id = %s", (prof,))
    with pytest.raises(UniqueViolation), transaction(migrated_db.migrator_dsn) as conn:
        new_profile(conn, t, active=True)
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("UPDATE embedding_profiles SET active = false WHERE id = %s", (prof,))
        new_profile(conn, t, active=True)  # deactivation frees the single active slot


# ---------------------------------------------------------------------------
# Plan 8.2 claim query, executed as the runtime role on a database of its own
# ---------------------------------------------------------------------------

CLAIM_SQL = """
WITH candidate AS (
    SELECT id
    FROM processing_jobs
    WHERE attempts < max_attempts
      AND (
        (status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= clock_timestamp())
        OR (status = 'LEASED' AND lease_until < clock_timestamp())
      )
    ORDER BY next_attempt_at, created_at, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE processing_jobs AS j
SET status = 'LEASED',
    lease_owner = %(worker_id)s,
    lease_until = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
    attempts = j.attempts + 1,
    claim_generation = j.claim_generation + 1,
    updated_at = clock_timestamp()
FROM candidate c
WHERE j.id = c.id
RETURNING j.id, j.status, j.attempts, j.claim_generation, j.lease_owner
"""


def test_plan_claim_query_runs_as_runtime_role(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    t = tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
        job = new_job(conn, t, doc, version, status="PENDING")
    with transaction(empty_db.runtime_dsn) as conn:
        row = conn.execute(CLAIM_SQL, {"worker_id": "worker-7", "lease_seconds": 300}).fetchone()
        assert row is not None and row[0] == job
    with transaction(empty_db.runtime_dsn) as conn:
        assert (
            conn.execute(CLAIM_SQL, {"worker_id": "worker-8", "lease_seconds": 300}).fetchone()
            is None
        )  # the lease is live, nothing is claimable
    with transaction(empty_db.migrator_dsn) as conn:
        assert conn.execute(
            "SELECT status, attempts, claim_generation, lease_owner FROM processing_jobs "
            "WHERE id = %s",
            (job,),
        ).fetchone() == ("LEASED", 1, 1, "worker-7")


# ---------------------------------------------------------------------------
# Runtime role: exact privileges, DDL and original mutation denied
# ---------------------------------------------------------------------------

EXPECTED_TABLE_PRIVILEGES = {
    "embedding_profiles": {"SELECT", "INSERT"},
    "processing_jobs": {"SELECT", "INSERT"},
    "index_generations": {"SELECT", "INSERT"},
    "extractions": {"SELECT", "INSERT"},
    "chunks": {"SELECT", "INSERT", "DELETE"},
    "chunk_embeddings": {"SELECT", "INSERT", "DELETE"},
}
EXPECTED_COLUMN_UPDATES = {
    "embedding_profiles": {"active"},
    "processing_jobs": {
        "status",
        "step",
        "attempts",
        "next_attempt_at",
        "lease_owner",
        "lease_until",
        "claim_generation",
        "last_error_code",
        "last_error_detail",
        "updated_at",
        "max_attempts",
    },
    "index_generations": {"status", "chunk_count", "ready_at"},
    "extractions": {
        "status",
        "page_count",
        "language_detected",
        "structured_json_object_key",
        "extracted_text_object_key",
    },
}


def test_runtime_privileges_are_exactly_the_granted_set(migrated_db: DatabaseTarget) -> None:
    with transaction(migrated_db.migrator_dsn) as conn:
        table_rows = conn.execute(
            "SELECT table_name, privilege_type FROM information_schema.table_privileges "
            "WHERE grantee = 'dkms_runtime' AND table_name = ANY(%s)",
            (list(NEW_TABLES),),
        ).fetchall()
        column_rows = conn.execute(
            "SELECT table_name, column_name, privilege_type "
            "FROM information_schema.column_privileges "
            "WHERE grantee = 'dkms_runtime' AND table_name = ANY(%s)",
            (list(NEW_TABLES),),
        ).fetchall()
    tables: dict[str, set[str]] = {name: set() for name in NEW_TABLES}
    for table, privilege in table_rows:
        tables[table].add(privilege)
    assert {k: v for k, v in tables.items() if v} == EXPECTED_TABLE_PRIVILEGES
    # column_privileges expands table-level grants per column, so only UPDATE is compared here.
    updates: dict[str, set[str]] = {}
    for table, column, privilege in column_rows:
        if privilege == "UPDATE":
            updates.setdefault(table, set()).add(column)
    assert updates == EXPECTED_COLUMN_UPDATES


def test_runtime_cannot_alter_schema_mutate_originals_or_delete_jobs(
    migrated_db: DatabaseTarget,
) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    denied: list[str] = [
        "CREATE TABLE runtime_probe (id integer)",
        "ALTER TABLE chunks ADD COLUMN probe integer",
        "DROP TABLE chunks",
        "TRUNCATE chunks",
        "DELETE FROM processing_jobs",
        "DELETE FROM index_generations",
        "DELETE FROM embedding_profiles",
        "UPDATE processing_jobs SET kind = 'REINDEX_VERSION'",
        "UPDATE processing_jobs SET tenant_id = 'x'",
        "UPDATE index_generations SET job_id = job_id",
        "UPDATE chunks SET content = 'changed'",
        "UPDATE chunk_embeddings SET content_hash = content_hash",
        "UPDATE document_versions SET sha256 = sha256",
        "UPDATE document_versions SET object_key = object_key",
    ]
    for statement in denied:
        with pytest.raises(InsufficientPrivilege), transaction(migrated_db.runtime_dsn) as conn:
            conn.execute(statement)


# ---------------------------------------------------------------------------
# Legitimate publication as dkms_runtime in ONE transaction
# ---------------------------------------------------------------------------


def test_legitimate_publication_sequence_commits_in_one_runtime_transaction(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        prof = new_profile(conn, t)
    with transaction(migrated_db.runtime_dsn) as conn:
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
        job = new_job(conn, t, doc, version, status="LEASED")
        gen = new_generation(conn, t, doc, version, job, prof)
        extraction = new_extraction(conn, t, doc, version, gen)
        chunk_a = new_chunk(conn, t, doc, version, gen, extraction, ordinal=0)
        chunk_b = new_chunk(
            conn,
            t,
            doc,
            version,
            gen,
            extraction,
            ordinal=1,
            content="Second block about the inspection schedule.",
        )
        new_embedding(conn, t, chunk_a, prof)
        new_embedding(conn, t, chunk_b, prof)
        mark_ready(conn, t, gen, extraction, chunk_count=2)
        activate(conn, t, version, gen)
        set_search(conn, t, doc, version)
        conn.execute(
            "UPDATE processing_jobs SET status = 'SUCCEEDED', lease_owner = NULL, "
            "lease_until = NULL, updated_at = now() WHERE id = %s",
            (job,),
        )
    with transaction(migrated_db.migrator_dsn) as conn:
        assert scalar(conn, "SELECT status FROM index_generations WHERE id = %s", (gen,)) == "READY"
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM chunk_embeddings WHERE chunk_id = ANY(%s)",
                ([chunk_a, chunk_b],),
            )
            == 2
        )
        assert scalar(conn, "SELECT search_version_id FROM documents WHERE id = %s", (doc,)) == (
            version
        )


def test_publication_with_search_pointer_but_no_generation_is_rejected_at_commit(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with pytest.raises(IntegrityConstraintViolation), transaction(migrated_db.runtime_dsn) as conn:
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
        set_search(conn, t, doc, version)


# ---------------------------------------------------------------------------
# ORM mappings and the seed-profile CLI (migrator DSN, real database)
# ---------------------------------------------------------------------------


def test_orm_mappings_read_the_new_tables(migrated_db: DatabaseTarget) -> None:
    lin = seed_lineage(migrated_db)
    stage_chunks(migrated_db, lin, count=1)
    engine = create_engine(migrated_db.migrator_sqlalchemy_url)
    try:
        with Session(engine) as session:
            assert (
                session.scalars(
                    select(EmbeddingProfileRow).where(EmbeddingProfileRow.id == lin.profile)
                )
                .one()
                .dimensions
                == 1024
            )
            assert (
                session.scalars(select(ProcessingJobRow).where(ProcessingJobRow.id == lin.job))
                .one()
                .status
                == "PENDING"
            )
            assert (
                session.scalars(select(IndexGenerationRow).where(IndexGenerationRow.id == lin.gen))
                .one()
                .status
                == "BUILDING"
            )
            assert (
                len(
                    session.scalars(
                        select(ChunkRow).where(ChunkRow.index_generation_id == lin.gen)
                    ).all()
                )
                == 1
            )
    finally:
        engine.dispose()


def _run_seed(
    target: DatabaseTarget, *args: str, dsn: str | None
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "DKMS_MIGRATION_DATABASE_URL"}
    if dsn is not None:
        env["DKMS_MIGRATION_DATABASE_URL"] = dsn
    return subprocess.run(
        [sys.executable, "-m", "dkms.cli", "seed-profile", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_seed_profile_cli_is_idempotent_and_refuses_a_conflicting_identity(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    dsn = migrated_db.migrator_sqlalchemy_url
    first = _run_seed(migrated_db, "--tenant-id", t, dsn=dsn)
    assert first.returncode == 0, first.stderr
    assert "inserted" in first.stdout, first.stdout
    second = _run_seed(migrated_db, "--tenant-id", t, dsn=dsn)
    assert second.returncode == 0, second.stderr
    assert "unchanged" in second.stdout, second.stdout
    with transaction(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM embedding_profiles WHERE tenant_id = %s", (t,)) == 1
        )
        row = conn.execute(
            "SELECT model_id, model_revision, dimensions, normalized, distance_metric, "
            "preprocessing_hash, active FROM embedding_profiles WHERE tenant_id = %s",
            (t,),
        ).fetchone()
    assert row is not None
    assert row[0] == "BAAI/bge-m3"
    assert row[2:] == (1024, True, "cosine", row[5], True)
    assert len(row[5]) == 64
    conflict = _run_seed(
        migrated_db, "--tenant-id", t, "--model-revision", "other-revision", dsn=dsn
    )
    assert conflict.returncode == 1, conflict.stdout
    assert "different identity" in conflict.stderr
    with transaction(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM embedding_profiles WHERE tenant_id = %s", (t,)) == 1
        )
    missing = _run_seed(migrated_db, "--tenant-id", tenant(), dsn=None)
    assert missing.returncode == 2
    assert "DKMS_MIGRATION_DATABASE_URL" in missing.stderr


def test_seeded_profile_is_usable_by_the_runtime_role(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    result = _run_seed(migrated_db, "--tenant-id", t, dsn=migrated_db.migrator_sqlalchemy_url)
    assert result.returncode == 0, result.stderr
    with transaction(migrated_db.runtime_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM embedding_profiles WHERE tenant_id = %s", (t,)) == 1
        )
        conn.execute("UPDATE embedding_profiles SET active = false WHERE tenant_id = %s", (t,))
