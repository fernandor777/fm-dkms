"""S11-014a: migration 0008 (lexical search) on real PostgreSQL 16 with pgvector.

Covers (design v0.3.0 sections 5.2 and 7.6, ADR-014 decisions 5 and 6):
  (a) upgrade of a populated 0007 database keeps every original, document, version,
      job, generation, extraction, chunk and embedding unchanged, and
      search_vector_simple is NULL for every chunk;
  (b) unaccent and pg_trgm are installed; dkms_es, dkms_en and dkms_simple fold
      accents and case, each word passes through unaccent first, dkms_simple does not
      stem, and dkms_es does;
  (c) chunks.search_vector_simple is nullable and has a GIN index; chunk_identifiers
      has its named CHECK constraints, composite tenant foreign key, staging trigger
      and two indexes;
  (d) chunk_identifiers and chunks.search_vector_simple stay immutable: UPDATE and
      TRUNCATE are refused for the migrator, and dkms_runtime has no UPDATE on either;
  (e) chunk_identifiers is deletable only while its generation is not READY; runtime
      privileges are exactly SELECT, INSERT and DELETE on chunk_identifiers, and the
      table-level INSERT on chunks covers the new column;
  (f) processing_jobs accepts REFRESH_LEXICAL and refuses unknown kinds, and the real
      claim query never leases a REFRESH_LEXICAL job (it stays PENDING with zero
      attempts while index jobs are claimed);
  (g) downgrade with no REFRESH_LEXICAL job drops only derived objects, restores the
      0007 CHECK and keeps both extensions and every original row; downgrade with one
      refuses and changes nothing;
  (h) upgrade, downgrade, upgrade round trip on a populated database;
  (i) the ORM mappings match the database columns of chunks and chunk_identifiers;
  (j) the offline SQL emission of the revision works (no connection needed).

Seeding is direct SQL as the migrator (schema owner), in the same row shapes as
test_migration_0005. Upgrade and downgrade tests use their own throwaway database
(empty_db). Trigger and grant tests use the module's migrated database with fresh
tenants. The claim test uses its own database, because the claim query is not
tenant-scoped.
"""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    IntegrityConstraintViolation,
)
from sqlalchemy import create_engine, text

from dkms.adapters.db.models import ChunkIdentifierRow, ChunkRow
from dkms.adapters.db.repositories.jobs import CLAIM_SQL

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

# Head moved to 0010 (S11-015a). The 0008 assertions below hold at any head at or above 0008,
# because 0009 adds a nullable column and its trigger, and 0010 adds two nullable columns and a
# table.
HEAD_REVISION = "0010_validity_relations"
PREVIOUS_REVISION = "0007_collection_visibility"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]

PROFILE_HASH = "b" * 64
FINGERPRINT = "c" * 64
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
ONE_VECTOR = "[" + ",".join(["0.03125"] * 1024) + "]"  # unit norm: 1024 * (1/32)^2 = 1
IDENTIFIER_KINDS = (
    "PERMIT_CASE",
    "ARTICLE_REF",
    "BOE_ID",
    "CADASTRAL_REF",
    "GENERIC_CODE",
    "TITLE",
    "DOCUMENT_REF",
)
TEXT_CONFIGS = ("dkms_es", "dkms_en", "dkms_simple")
COUNTED_TABLES = (
    "documents",
    "document_versions",
    "processing_jobs",
    "extractions",
    "index_generations",
    "chunks",
    "chunk_embeddings",
)


@dataclass(frozen=True)
class Generation:
    gen_id: uuid.UUID
    doc_id: uuid.UUID
    version_id: uuid.UUID
    extraction_id: uuid.UUID
    chunk_ids: tuple[uuid.UUID, ...]


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


def sqlalchemy_url(dsn: str) -> str:
    return dsn.replace("postgresql://", "postgresql+psycopg://", 1)


@contextmanager
def connect(dsn: str) -> Iterator[Conn]:
    """Non-autocommit connection. Tests commit or roll back explicitly; close never commits."""
    conn: Conn = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(dsn: str) -> Iterator[Conn]:
    """Commit when the block completes; an exception inside the block rolls back on close."""
    with connect(dsn) as conn:
        yield conn
        conn.commit()


def scalar(conn: Conn, statement: str, params: tuple[Any, ...] = ()) -> Any:
    row = conn.execute(statement, params).fetchone()
    assert row is not None
    return row[0]


def current_versions(dsn: str) -> list[str]:
    with connect(dsn) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


def object_exists(dsn: str, name: str) -> bool:
    with connect(dsn) as conn:
        return bool(scalar(conn, "SELECT to_regclass(%s) IS NOT NULL", (name,)))


def column_exists(dsn: str, table: str, column: str) -> bool:
    with connect(dsn) as conn:
        return bool(
            scalar(
                conn,
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = %s AND column_name = %s",
                (table, column),
            )
        )


def extension_names(dsn: str) -> set[str]:
    with connect(dsn) as conn:
        return {row[0] for row in conn.execute("SELECT extname FROM pg_extension")}


def config_names(dsn: str) -> set[str]:
    with connect(dsn) as conn:
        return {
            row[0]
            for row in conn.execute("SELECT cfgname FROM pg_ts_config WHERE cfgname LIKE 'dkms%'")
        }


def kind_check_definition(dsn: str) -> str:
    with connect(dsn) as conn:
        return str(
            scalar(
                conn,
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_processing_jobs_kind'",
            )
        )


def snapshot(dsn: str) -> dict[str, Any]:
    """Counts and identifiers of every table 0008 must leave alone, plus the originals.

    Columns are listed explicitly, so the new chunks column does not change the comparison.
    chunk_identifiers is not compared: it is derived data that the downgrade may drop.
    """
    with connect(dsn) as conn:
        counts = {table: scalar(conn, f"SELECT count(*) FROM {table}") for table in COUNTED_TABLES}
        return {
            "counts": counts,
            "jobs": conn.execute(
                "SELECT id, kind, status, attempts, claim_generation FROM processing_jobs "
                "ORDER BY id"
            ).fetchall(),
            "generations": conn.execute(
                "SELECT id, status, chunk_count FROM index_generations ORDER BY id"
            ).fetchall(),
            "chunks": conn.execute(
                "SELECT id, index_generation_id, ordinal, content, search_vector::text "
                "FROM chunks ORDER BY id"
            ).fetchall(),
            "originals": conn.execute(
                "SELECT id, object_key, sha256, size_bytes FROM document_versions ORDER BY id"
            ).fetchall(),
        }


def new_profile(conn: Conn, tenant_id: str) -> uuid.UUID:
    profile_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, dimensions, "
        "normalized, distance_metric, preprocessing_hash, active) "
        "VALUES (%s, %s, 'BAAI/bge-m3', %s, 1024, true, 'cosine', %s, true)",
        (profile_id, tenant_id, MODEL_REVISION, PROFILE_HASH),
    )
    return profile_id


def seed_document_job(
    conn: Conn, tenant_id: str, *, kind: str, status: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """One document, one version and one job of the given kind. Returns (document, version, job)."""
    doc_id, version_id, job_id = (uuid.uuid4() for _ in range(3))
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
        "VALUES (%s, %s, 'alice', 'Building permit', 'en', 'alice')",
        (doc_id, tenant_id),
    )
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key, "
        "sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
        "VALUES (%s, %s, %s, 1, %s, %s, 1024, 'application/pdf', 'permit.pdf', 'QUEUED', 'alice')",
        (version_id, tenant_id, doc_id, f"originals/{uuid.uuid4()}", "0" * 64),
    )
    conn.execute(
        "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
        "pipeline_fingerprint, run_key, status, attempts, claim_generation) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, 0)",
        (job_id, tenant_id, doc_id, version_id, kind, FINGERPRINT, uuid.uuid4(), status),
    )
    return doc_id, version_id, job_id


def seed_generation(
    conn: Conn,
    tenant_id: str,
    profile_id: uuid.UUID,
    *,
    outcome: str,
    chunks: int,
    embedded: int = 0,
    identifiers: bool = False,
    simple_vector: bool = False,
) -> Generation:
    """One document, version, job and generation with ``chunks`` chunks.

    ``outcome`` is READY (publish-shaped), BUILDING or FAILED. The first ``embedded``
    chunks get an embedding for the profile. ``identifiers`` adds one chunk_identifiers
    row per chunk and ``simple_vector`` fills search_vector_simple. Both are written
    before the READY update, because staged rows are refused once a generation is
    READY. The 0008 columns are only written when asked, so the same helper seeds a
    0007 database.
    """
    doc_id, version_id, job_id, gen_id, extraction_id = (uuid.uuid4() for _ in range(5))
    job_status = {"READY": "SUCCEEDED", "FAILED": "DEAD", "BUILDING": "PENDING"}[outcome]
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
        "VALUES (%s, %s, 'alice', 'Building permit', 'en', 'alice')",
        (doc_id, tenant_id),
    )
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key, "
        "sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
        "VALUES (%s, %s, %s, 1, %s, %s, 1024, 'application/pdf', 'permit.pdf', 'QUEUED', 'alice')",
        (version_id, tenant_id, doc_id, f"originals/{uuid.uuid4()}", "0" * 64),
    )
    conn.execute(
        "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
        "pipeline_fingerprint, run_key, status, attempts, claim_generation) "
        "VALUES (%s, %s, %s, %s, 'INDEX_VERSION', %s, %s, %s, 0, 0)",
        (job_id, tenant_id, doc_id, version_id, FINGERPRINT, uuid.uuid4(), job_status),
    )
    conn.execute(
        "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
        "claim_generation, pipeline_fingerprint, embedding_profile_id, status) "
        "VALUES (%s, %s, %s, %s, %s, 1, %s, %s, 'BUILDING')",
        (gen_id, tenant_id, doc_id, version_id, job_id, FINGERPRINT, profile_id),
    )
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
    chunk_ids: list[uuid.UUID] = []
    for ordinal in range(chunks):
        chunk_id = uuid.uuid4()
        content = f"Permit text block {ordinal}."
        params: tuple[Any, ...] = (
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
        )
        if simple_vector:
            conn.execute(
                "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, "
                "index_generation_id, extraction_id, ordinal, content, content_hash, "
                "section_path, char_start, char_end, token_count, source_locator, "
                "language_config, search_vector, identifier_vector, search_vector_simple) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "'[]'::jsonb, 0, %s, 4, '{\"kind\": \"text\"}'::jsonb, 'english', "
                "to_tsvector('english', %s), to_tsvector('simple', %s), "
                "to_tsvector('dkms_simple', %s))",
                (*params, content),
            )
        else:
            conn.execute(
                "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, "
                "index_generation_id, extraction_id, ordinal, content, content_hash, "
                "section_path, char_start, char_end, token_count, source_locator, "
                "language_config, search_vector, identifier_vector) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '[]'::jsonb, 0, %s, 4, "
                "'{\"kind\": \"text\"}'::jsonb, 'english', to_tsvector('english', %s), "
                "to_tsvector('simple', %s))",
                params,
            )
        chunk_ids.append(chunk_id)
    if identifiers:
        for chunk_id in chunk_ids:
            insert_identifier(conn, tenant_id=tenant_id, chunk_id=chunk_id)
    for chunk_id in chunk_ids[:embedded]:
        conn.execute(
            "INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id, embedding, "
            "content_hash) VALUES (%s, %s, %s, %s::vector, %s)",
            (tenant_id, chunk_id, profile_id, ONE_VECTOR, "d" * 64),
        )
    if outcome == "READY":
        conn.execute(
            "UPDATE extractions SET status = 'READY', page_count = 1, language_detected = 'en' "
            "WHERE tenant_id = %s AND id = %s",
            (tenant_id, extraction_id),
        )
        conn.execute(
            "UPDATE index_generations SET status = 'READY', chunk_count = %s, ready_at = now() "
            "WHERE tenant_id = %s AND id = %s",
            (chunks, tenant_id, gen_id),
        )
    elif outcome == "FAILED":
        conn.execute(
            "UPDATE index_generations SET status = 'FAILED' WHERE tenant_id = %s AND id = %s",
            (tenant_id, gen_id),
        )
    elif outcome != "BUILDING":
        raise ValueError(outcome)
    return Generation(gen_id, doc_id, version_id, extraction_id, tuple(chunk_ids))


def insert_identifier(
    conn: Conn,
    *,
    tenant_id: str,
    chunk_id: uuid.UUID,
    kind: str = "GENERIC_CODE",
    raw: str = "GP-2026-0142",
    norm: str = "GP20260142",
) -> None:
    conn.execute(
        "INSERT INTO chunk_identifiers (tenant_id, chunk_id, identifier_kind, identifier_raw, "
        "identifier_norm) VALUES (%s, %s, %s, %s, %s)",
        (tenant_id, chunk_id, kind, raw, norm),
    )


def seed_populated(target: DatabaseTarget, *, post_0008: bool) -> dict[str, Any]:
    """Three READY generations across two tenants, one BUILDING and one FAILED.

    With ``post_0008`` the seed also writes search_vector_simple and chunk_identifiers rows.
    """
    t1, t2 = tenant(), tenant()
    extra = {"identifiers": post_0008, "simple_vector": post_0008}
    with transaction(target.migrator_dsn) as conn:
        p1 = new_profile(conn, t1)
        p2 = new_profile(conn, t2)
        ready_a = seed_generation(conn, t1, p1, outcome="READY", chunks=3, embedded=3, **extra)
        ready_b = seed_generation(conn, t1, p1, outcome="READY", chunks=1, embedded=1, **extra)
        ready_c = seed_generation(conn, t2, p2, outcome="READY", chunks=2, embedded=2, **extra)
        building = seed_generation(conn, t1, p1, outcome="BUILDING", chunks=1, embedded=1, **extra)
        failed = seed_generation(conn, t1, p1, outcome="FAILED", chunks=2, **extra)
    return {"ready": (ready_a, ready_b, ready_c), "building": building, "failed": failed}


def seed_building(target: DatabaseTarget) -> tuple[str, Generation]:
    """A tenant with one BUILDING generation of two chunks, with search_vector_simple set."""
    t = tenant()
    with transaction(target.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        gen = seed_generation(conn, t, profile, outcome="BUILDING", chunks=2, simple_vector=True)
    return t, gen


def seed_ready(target: DatabaseTarget) -> tuple[str, Generation]:
    """A tenant with one READY generation of two chunks, each with one identifier row."""
    t = tenant()
    with transaction(target.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        gen = seed_generation(
            conn,
            t,
            profile,
            outcome="READY",
            chunks=2,
            embedded=2,
            identifiers=True,
            simple_vector=True,
        )
    return t, gen


def seed_building_identifier(target: DatabaseTarget) -> tuple[str, uuid.UUID]:
    """A tenant, a BUILDING generation and one identifier row on its first chunk."""
    t, gen = seed_building(target)
    with transaction(target.migrator_dsn) as conn:
        insert_identifier(conn, tenant_id=t, chunk_id=gen.chunk_ids[0])
    return t, gen.chunk_ids[0]


def refused(
    dsn: str, statement: str, params: tuple[Any, ...], error: type[Exception], match: str
) -> None:
    """The statement must raise ``error`` (matching ``match``), and nothing is committed."""
    with connect(dsn) as conn:
        with pytest.raises(error, match=match):
            conn.execute(statement, params)
            conn.commit()
        conn.rollback()


# ---------------------------------------------------------------------------
# (a) Populated 0007 upgrade keeps every row; the new column is NULL for existing chunks
# ---------------------------------------------------------------------------


def test_populated_0007_upgrade_keeps_every_row_and_leaves_existing_vectors_null(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    seed_populated(empty_db, post_0008=False)
    before = snapshot(empty_db.migrator_dsn)
    assert before["counts"]["chunks"] == 3 + 1 + 2 + 1 + 2

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]

    assert snapshot(empty_db.migrator_dsn) == before
    with connect(empty_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM chunks WHERE search_vector_simple IS NOT NULL") == 0
        )
        assert scalar(conn, "SELECT count(*) FROM chunk_identifiers") == 0
    assert object_exists(empty_db.migrator_dsn, "chunk_identifiers")
    assert config_names(empty_db.migrator_dsn) == set(TEXT_CONFIGS)
    assert {"unaccent", "pg_trgm"} <= extension_names(empty_db.migrator_dsn)


# ---------------------------------------------------------------------------
# (b) Text search configurations: accent and case folding; no stemming in dkms_simple
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("config", TEXT_CONFIGS)
def test_accented_and_unaccented_spelling_produce_the_same_vector(
    migrated_db: DatabaseTarget, config: str
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        same = scalar(
            conn,
            "SELECT to_tsvector(%s, 'edificación') = to_tsvector(%s, 'edificacion')",
            (config, config),
        )
        upper = scalar(
            conn,
            "SELECT to_tsvector(%s, 'EDIFICACIÓN') = to_tsvector(%s, 'edificacion')",
            (config, config),
        )
    assert same is True
    assert upper is True


@pytest.mark.parametrize("config", TEXT_CONFIGS)
def test_unaccented_query_matches_accented_text(migrated_db: DatabaseTarget, config: str) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        matched = scalar(
            conn,
            "SELECT to_tsvector(%s, 'Vía Pública de edificación') "
            "@@ websearch_to_tsquery(%s, 'via publica edificacion')",
            (config, config),
        )
    assert matched is True


@pytest.mark.parametrize("config", TEXT_CONFIGS)
def test_each_word_passes_through_unaccent_first(migrated_db: DatabaseTarget, config: str) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        dictionaries = scalar(
            conn,
            "SELECT array_to_string(dictionaries, ',') FROM ts_debug(%s, 'Edificación') LIMIT 1",
            (config,),
        )
    assert str(dictionaries).startswith("unaccent,"), dictionaries


def test_dkms_simple_does_not_stem_while_dkms_es_does(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        simple = scalar(conn, "SELECT to_tsvector('dkms_simple', 'edificaciones')::text")
        spanish = scalar(conn, "SELECT to_tsvector('dkms_es', 'edificaciones')::text")
    assert simple == "'edificaciones':1"
    assert spanish == "'edif':1"


def test_dkms_en_uses_the_english_stemmer(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        english = scalar(conn, "SELECT to_tsvector('dkms_en', 'edificaciones')::text")
    assert english == "'edificacion':1"


# ---------------------------------------------------------------------------
# (c) Column, index and chunk_identifiers catalog
# ---------------------------------------------------------------------------


def test_search_vector_simple_is_a_nullable_tsvector_with_a_gin_index(
    migrated_db: DatabaseTarget,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        nullable, data_type = conn.execute(
            "SELECT is_nullable, data_type FROM information_schema.columns "
            "WHERE table_name = 'chunks' AND column_name = 'search_vector_simple'"
        ).fetchone()
        indexdef = scalar(
            conn,
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_chunks_search_vector_simple'",
        )
    assert (nullable, data_type) == ("YES", "tsvector")
    assert "USING gin (search_vector_simple)" in indexdef


def test_chunk_identifiers_catalog_names_access_methods_and_primary_key(
    migrated_db: DatabaseTarget,
) -> None:
    expected_constraints = {
        "pk_chunk_identifiers",
        "fk_chunk_identifiers_chunk",
        "ck_chunk_identifiers_tenant_id_format",
        "ck_chunk_identifiers_identifier_kind",
        "ck_chunk_identifiers_identifier_raw",
        "ck_chunk_identifiers_identifier_norm",
    }
    with connect(migrated_db.migrator_dsn) as conn:
        constraints = {
            row[0]
            for row in conn.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'chunk_identifiers'::regclass"
            )
        }
        access = dict(
            conn.execute(
                "SELECT i.relname, am.amname FROM pg_index x "
                "JOIN pg_class i ON i.oid = x.indexrelid "
                "JOIN pg_am am ON am.oid = i.relam "
                "WHERE x.indrelid = 'chunk_identifiers'::regclass"
            ).fetchall()
        )
        pk_columns = scalar(
            conn,
            "SELECT string_agg(a.attname, ',' ORDER BY a.attnum) FROM pg_index x "
            "JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = ANY(x.indkey) "
            "WHERE x.indrelid = 'chunk_identifiers'::regclass AND x.indisprimary",
        )
    assert expected_constraints <= constraints, expected_constraints - constraints
    assert access.get("ix_chunk_identifiers_tenant_norm") == "btree"
    assert access.get("ix_chunk_identifiers_norm_trgm") == "gin"
    assert pk_columns == "chunk_id,identifier_kind,identifier_norm"


# ---------------------------------------------------------------------------
# (c, cont.) CHECK constraints, composite tenant foreign key and staging trigger
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", IDENTIFIER_KINDS)
def test_every_identifier_kind_is_accepted(migrated_db: DatabaseTarget, kind: str) -> None:
    t, gen = seed_building(migrated_db)
    with transaction(migrated_db.migrator_dsn) as conn:
        insert_identifier(
            conn, tenant_id=t, chunk_id=gen.chunk_ids[0], kind=kind, raw=f"raw {kind}", norm=kind
        )
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM chunk_identifiers WHERE chunk_id = %s",
                (gen.chunk_ids[0],),
            )
            == 1
        )


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"kind": "PHONE"}, "ck_chunk_identifiers_identifier_kind"),
        ({"kind": "permit_case"}, "ck_chunk_identifiers_identifier_kind"),
        ({"raw": ""}, "ck_chunk_identifiers_identifier_raw"),
        ({"raw": "x" * 513}, "ck_chunk_identifiers_identifier_raw"),
        ({"raw": "bad\x01raw"}, "ck_chunk_identifiers_identifier_raw"),
        ({"norm": ""}, "ck_chunk_identifiers_identifier_norm"),
        ({"norm": "x" * 513}, "ck_chunk_identifiers_identifier_norm"),
        ({"norm": "GP\x7f2026"}, "ck_chunk_identifiers_identifier_norm"),
    ],
    ids=lambda v: str(v)[:40],
)
def test_chunk_identifiers_check_constraints_refuse_bad_values(
    migrated_db: DatabaseTarget, overrides: dict[str, str], constraint: str
) -> None:
    t, gen = seed_building(migrated_db)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match=constraint):
            insert_identifier(conn, tenant_id=t, chunk_id=gen.chunk_ids[0], **overrides)
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize("tenant_value", ["", "bad\x01tenant", "t" * 129])
def test_chunk_identifiers_tenant_format_is_checked(
    migrated_db: DatabaseTarget, tenant_value: str
) -> None:
    _, gen = seed_building(migrated_db)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_chunk_identifiers_tenant_id_format"):
            insert_identifier(conn, tenant_id=tenant_value, chunk_id=gen.chunk_ids[0])
            conn.commit()
        conn.rollback()


def test_identifier_row_of_another_tenant_is_refused_by_the_composite_foreign_key(
    migrated_db: DatabaseTarget,
) -> None:
    _, gen = seed_building(migrated_db)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(ForeignKeyViolation, match="fk_chunk_identifiers_chunk"):
            insert_identifier(conn, tenant_id=tenant(), chunk_id=gen.chunk_ids[0])
            conn.commit()
        conn.rollback()


def test_identifier_for_an_unknown_chunk_is_refused(migrated_db: DatabaseTarget) -> None:
    t, _ = seed_building(migrated_db)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(ForeignKeyViolation, match="fk_chunk_identifiers_chunk"):
            insert_identifier(conn, tenant_id=t, chunk_id=uuid.uuid4())
            conn.commit()
        conn.rollback()


def test_identifier_insert_into_a_ready_generation_is_refused(
    migrated_db: DatabaseTarget,
) -> None:
    t, gen = seed_ready(migrated_db)
    refused(
        migrated_db.migrator_dsn,
        "INSERT INTO chunk_identifiers (tenant_id, chunk_id, identifier_kind, identifier_raw, "
        "identifier_norm) VALUES (%s, %s, 'TITLE', 'late', 'LATE')",
        (t, gen.chunk_ids[0]),
        IntegrityConstraintViolation,
        "can only be staged for a BUILDING index generation",
    )


# ---------------------------------------------------------------------------
# (d) Immutability: UPDATE and TRUNCATE are refused; no UPDATE grant for dkms_runtime
# ---------------------------------------------------------------------------


def test_chunk_identifiers_cannot_be_updated_by_the_migrator(migrated_db: DatabaseTarget) -> None:
    t, _ = seed_building_identifier(migrated_db)
    refused(
        migrated_db.migrator_dsn,
        "UPDATE chunk_identifiers SET identifier_raw = 'changed' WHERE tenant_id = %s",
        (t,),
        IntegrityConstraintViolation,
        "UPDATE on chunk_identifiers is not allowed",
    )


def test_chunk_identifiers_cannot_be_truncated(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="TRUNCATE on chunk_identifiers"):
            conn.execute("TRUNCATE chunk_identifiers")
            conn.commit()
        conn.rollback()


def test_search_vector_simple_cannot_be_updated_by_any_role(migrated_db: DatabaseTarget) -> None:
    """Chunks stay immutable: no backfill in place (ADR-014 decision 5)."""
    _, gen = seed_ready(migrated_db)
    statement = (
        "UPDATE chunks SET search_vector_simple = to_tsvector('dkms_simple', 'changed') "
        "WHERE id = %s"
    )
    refused(
        migrated_db.migrator_dsn,
        statement,
        (gen.chunk_ids[0],),
        IntegrityConstraintViolation,
        "UPDATE on chunks is not allowed",
    )
    refused(
        migrated_db.runtime_dsn,
        statement,
        (gen.chunk_ids[0],),
        InsufficientPrivilege,
        "permission denied",
    )


# ---------------------------------------------------------------------------
# (e) Delete guard and runtime privileges
# ---------------------------------------------------------------------------


def test_identifiers_of_a_ready_generation_cannot_be_deleted(migrated_db: DatabaseTarget) -> None:
    t, gen = seed_ready(migrated_db)
    refused(
        migrated_db.runtime_dsn,
        "DELETE FROM chunk_identifiers WHERE tenant_id = %s AND chunk_id = %s",
        (t, gen.chunk_ids[0]),
        IntegrityConstraintViolation,
        "cannot be deleted",
    )
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM chunk_identifiers WHERE chunk_id = %s",
                (gen.chunk_ids[0],),
            )
            == 1
        )


def test_runtime_can_delete_identifiers_of_a_building_generation(
    migrated_db: DatabaseTarget,
) -> None:
    t, chunk = seed_building_identifier(migrated_db)
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "DELETE FROM chunk_identifiers WHERE tenant_id = %s AND chunk_id = %s", (t, chunk)
        )
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM chunk_identifiers WHERE chunk_id = %s", (chunk,))
            == 0
        )


def test_runtime_privileges_on_chunk_identifiers_are_select_insert_and_delete(
    migrated_db: DatabaseTarget,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        privileges = {
            privilege: scalar(
                conn,
                "SELECT has_table_privilege('dkms_runtime', 'chunk_identifiers', %s)",
                (privilege,),
            )
            for privilege in ("SELECT", "INSERT", "DELETE", "UPDATE", "TRUNCATE")
        }
        public_grants = scalar(
            conn,
            "SELECT count(*) FROM information_schema.role_table_grants "
            "WHERE table_name = 'chunk_identifiers' AND grantee = 'PUBLIC'",
        )
    assert privileges == {
        "SELECT": True,
        "INSERT": True,
        "DELETE": True,
        "UPDATE": False,
        "TRUNCATE": False,
    }
    assert public_grants == 0


def test_runtime_insert_covers_the_new_chunks_column(migrated_db: DatabaseTarget) -> None:
    """Table-level INSERT on chunks (0003) includes search_vector_simple. No UPDATE is granted."""
    with connect(migrated_db.migrator_dsn) as conn:
        insert_ok = scalar(
            conn,
            "SELECT has_column_privilege("
            "'dkms_runtime', 'chunks', 'search_vector_simple', 'INSERT')",
        )
        update_ok = scalar(
            conn,
            "SELECT has_column_privilege("
            "'dkms_runtime', 'chunks', 'search_vector_simple', 'UPDATE')",
        )
    assert insert_ok is True
    assert update_ok is False

    t, gen = seed_building(migrated_db)
    content = "Runtime staged chunk."
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, "
            "index_generation_id, extraction_id, ordinal, content, content_hash, section_path, "
            "char_start, char_end, token_count, source_locator, language_config, search_vector, "
            "identifier_vector, search_vector_simple) VALUES (%s, %s, %s, %s, %s, %s, 50, %s, %s, "
            "'[]'::jsonb, 0, %s, 4, '{\"kind\": \"text\"}'::jsonb, 'english', "
            "to_tsvector('english', %s), to_tsvector('simple', %s), "
            "to_tsvector('dkms_simple', %s))",
            (
                uuid.uuid4(),
                t,
                gen.doc_id,
                gen.version_id,
                gen.gen_id,
                gen.extraction_id,
                content,
                hashlib.sha256(content.encode("utf-8")).hexdigest(),
                len(content),
                content,
                content,
                content,
            ),
        )
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM chunks WHERE tenant_id = %s AND search_vector_simple "
                "@@ websearch_to_tsquery('dkms_simple', 'runtime')",
                (t,),
            )
            == 1
        )


# ---------------------------------------------------------------------------
# (f) processing_jobs accepts REFRESH_LEXICAL; the claim query never leases it
# ---------------------------------------------------------------------------


def test_processing_jobs_accepts_refresh_lexical_and_rejects_unknown_kinds(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc, version, _ = seed_document_job(conn, t, kind="REFRESH_LEXICAL", status="PENDING")
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM processing_jobs "
                "WHERE tenant_id = %s AND kind = 'REFRESH_LEXICAL'",
                (t,),
            )
            == 1
        )
    refused(
        migrated_db.migrator_dsn,
        "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
        "pipeline_fingerprint, run_key, status) "
        "VALUES (%s, %s, %s, %s, 'BOGUS', %s, %s, 'PENDING')",
        (uuid.uuid4(), t, doc, version, FINGERPRINT, uuid.uuid4()),
        CheckViolation,
        "ck_processing_jobs_kind",
    )


def test_claim_query_never_leases_refresh_lexical_and_still_claims_index_jobs(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    t = tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        _, _, refresh_job = seed_document_job(conn, t, kind="REFRESH_LEXICAL", status="PENDING")

    engine = create_engine(sqlalchemy_url(empty_db.runtime_dsn))
    try:
        with engine.begin() as conn:
            nothing = (
                conn.execute(text(CLAIM_SQL), {"worker_id": "w-1", "lease_seconds": 60})
                .mappings()
                .first()
            )
        assert nothing is None

        with transaction(empty_db.migrator_dsn) as conn:
            _, _, index_job = seed_document_job(conn, t, kind="INDEX_VERSION", status="PENDING")

        with engine.begin() as conn:
            claimed = (
                conn.execute(text(CLAIM_SQL), {"worker_id": "w-1", "lease_seconds": 60})
                .mappings()
                .first()
            )
    finally:
        engine.dispose()

    assert claimed is not None
    assert claimed["id"] == index_job
    assert claimed["kind"] == "INDEX_VERSION"
    with connect(empty_db.migrator_dsn) as conn:
        status, attempts = conn.execute(
            "SELECT status, attempts FROM processing_jobs WHERE id = %s", (refresh_job,)
        ).fetchone()
    assert (status, attempts) == ("PENDING", 0)


# ---------------------------------------------------------------------------
# (g) Downgrade: refuses while REFRESH_LEXICAL jobs exist; otherwise drops only derived objects
# ---------------------------------------------------------------------------


def test_downgrade_without_refresh_jobs_drops_derived_objects_and_keeps_originals(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db, post_0008=False)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    seed_populated(empty_db, post_0008=True)
    before = snapshot(empty_db.migrator_dsn)
    assert before["counts"]["chunks"] > 0

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert not object_exists(empty_db.migrator_dsn, "chunk_identifiers")
    assert not column_exists(empty_db.migrator_dsn, "chunks", "search_vector_simple")
    assert config_names(empty_db.migrator_dsn) == set()
    assert {"unaccent", "pg_trgm"} <= extension_names(empty_db.migrator_dsn)
    assert "REFRESH_LEXICAL" not in kind_check_definition(empty_db.migrator_dsn)
    with connect(empty_db.migrator_dsn) as conn:
        job_document, job_version = conn.execute(
            "SELECT document_id, document_version_id FROM processing_jobs LIMIT 1"
        ).fetchone()
        with pytest.raises(CheckViolation, match="ck_processing_jobs_kind"):
            conn.execute(
                "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, "
                "kind, pipeline_fingerprint, run_key, status) "
                "SELECT %s, tenant_id, document_id, document_version_id, 'REFRESH_LEXICAL', "
                "pipeline_fingerprint, %s, 'PENDING' FROM processing_jobs "
                "WHERE document_id = %s AND document_version_id = %s LIMIT 1",
                (uuid.uuid4(), uuid.uuid4(), job_document, job_version),
            )
            conn.commit()
        conn.rollback()
    assert snapshot(empty_db.migrator_dsn) == before


def test_downgrade_refuses_while_a_refresh_lexical_job_exists_and_changes_nothing(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    seeded = seed_populated(empty_db, post_0008=True)
    target_generation = seeded["ready"][0]
    with transaction(empty_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
            "pipeline_fingerprint, run_key, status) "
            "SELECT %s, tenant_id, document_id, document_version_id, 'REFRESH_LEXICAL', "
            "pipeline_fingerprint, %s, 'PENDING' FROM processing_jobs "
            "WHERE document_version_id = %s AND kind = 'INDEX_VERSION' AND status = 'SUCCEEDED'",
            (uuid.uuid4(), uuid.uuid4(), target_generation.version_id),
        )
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode != 0
    assert "REFRESH_LEXICAL" in downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert object_exists(empty_db.migrator_dsn, "chunk_identifiers")
    assert column_exists(empty_db.migrator_dsn, "chunks", "search_vector_simple")
    assert config_names(empty_db.migrator_dsn) == set(TEXT_CONFIGS)
    assert "REFRESH_LEXICAL" in kind_check_definition(empty_db.migrator_dsn)
    assert snapshot(empty_db.migrator_dsn) == before


# ---------------------------------------------------------------------------
# (h) Round trip on a populated database
# ---------------------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip_keeps_every_row(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db, post_0008=False)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    seed_populated(empty_db, post_0008=True)
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert snapshot(empty_db.migrator_dsn) == before

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before
    # The derived data comes back empty: the column is NULL and the identifier table is empty.
    with connect(empty_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM chunks WHERE search_vector_simple IS NOT NULL") == 0
        )
        assert scalar(conn, "SELECT count(*) FROM chunk_identifiers") == 0
    assert column_exists(empty_db.migrator_dsn, "chunks", "search_vector_simple")


# ---------------------------------------------------------------------------
# (i) ORM mappings match the database
# ---------------------------------------------------------------------------


def test_orm_mappings_match_the_database_columns(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        db_chunk_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'chunks'"
            )
        }
        db_identifier_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'chunk_identifiers'"
            )
        }
    assert {column.name for column in ChunkRow.__table__.columns} == db_chunk_columns
    assert {column.name for column in ChunkIdentifierRow.__table__.columns} == db_identifier_columns
    assert ChunkRow.__table__.c.search_vector_simple.nullable is True
    assert {column.name for column in ChunkIdentifierRow.__table__.primary_key.columns} == {
        "chunk_id",
        "identifier_kind",
        "identifier_norm",
    }


# ---------------------------------------------------------------------------
# (j) Offline SQL emission of this revision
# ---------------------------------------------------------------------------


def test_offline_sql_emission_contains_the_script(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    emitted = run_alembic(
        empty_db.migrator_sqlalchemy_url,
        "upgrade",
        f"{PREVIOUS_REVISION}:{HEAD_REVISION}",
        "--sql",
    )
    assert emitted.returncode == 0, emitted.stderr
    assert "CREATE TABLE chunk_identifiers" in emitted.stdout
    assert "ALTER TABLE chunks ADD COLUMN search_vector_simple tsvector NULL" in emitted.stdout
