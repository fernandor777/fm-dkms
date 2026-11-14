"""S11-014e1: migration 0009 (generation lexical fingerprint) on real PostgreSQL 16 with pgvector.

Covers (ADR-014 decision 6 and the S11-014e addendum):
  (a) upgrade of a populated 0008 database keeps every original, document, version, job,
      generation, extraction and chunk unchanged, and the new column is NULL for every existing
      generation;
  (b) the column is a nullable char(64) with the named CHECK
      ck_index_generations_lexical_fingerprint (NULL or 64 lower-case hexadecimal characters),
      and the CHECK refuses everything else;
  (c) dkms_runtime can INSERT the column (table-level INSERT from 0003) and cannot UPDATE it
      (no column grant); its legitimate status updates still work;
  (d) the immutability trigger refuses every change of the column for the migrator, on READY,
      FAILED, BUILDING and legacy NULL generations; a rewrite of the same value is allowed; the
      0003 lifecycle guard still refuses changes to READY generations (not replaced);
  (e) no index was added to index_generations (the existing uq_index_generations_tenant_id covers
      the backfill access path), and the ORM mapping matches the database;
  (f) downgrade on a populated database drops only the trigger, its function, the CHECK and the
      column; it never refuses and never touches any row or the 0008 objects;
  (g) upgrade, downgrade, upgrade round trip keeps every row; the values are NULL after the second
      upgrade (they were dropped with the column), which the backfill treats as stale;
  (h) the offline SQL emission of the revision works (no connection needed).

Seeding is direct SQL as the migrator (schema owner), in the same row shapes as test_migration_0008.
Upgrade and downgrade tests use their own throwaway database (empty_db). The other tests use the
module's migrated database with fresh tenants.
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
    InsufficientPrivilege,
    IntegrityConstraintViolation,
    StringDataRightTruncation,
)

from dkms.adapters.db.models import IndexGenerationRow

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

# Head moved to 0010 (S11-015a). The assertions here describe the 0009 state, so every upgrade in
# this module targets THIS_REVISION explicitly instead of head.
THIS_REVISION = "0009_generation_lexical_fp"
PREVIOUS_REVISION = "0008_lexical_search"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]

FINGERPRINT = "c" * 64  # job pipeline fingerprint (not the lexical one)
LEXICAL_A = "a" * 64
LEXICAL_B = "b" * 64
PROFILE_HASH = "b" * 64
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
ONE_VECTOR = "[" + ",".join(["0.03125"] * 1024) + "]"  # unit norm: 1024 * (1/32)^2 = 1
COUNTED_TABLES = (
    "documents",
    "document_versions",
    "processing_jobs",
    "extractions",
    "index_generations",
    "chunks",
    "chunk_embeddings",
)
# Index names of index_generations as of 0003 (constraint-backed names included). 0009 adds none.
GENERATION_INDEXES = {
    "pk_index_generations",
    "uq_index_generations_tenant_id",
    "uq_index_generations_lineage",
    "uq_index_generations_job_claim",
    "ix_index_generations_profile",
}


@dataclass(frozen=True)
class Generation:
    gen_id: uuid.UUID
    tenant_id: str
    doc_id: uuid.UUID
    version_id: uuid.UUID
    job_id: uuid.UUID
    extraction_id: uuid.UUID
    profile_id: uuid.UUID
    chunk_ids: tuple[uuid.UUID, ...]


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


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


def function_exists(dsn: str, name: str) -> bool:
    with connect(dsn) as conn:
        return bool(scalar(conn, "SELECT count(*) > 0 FROM pg_proc WHERE proname = %s", (name,)))


def trigger_names(dsn: str, table: str) -> set[str]:
    with connect(dsn) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT t.tgname FROM pg_trigger t WHERE t.tgrelid = %s::regclass "
                "AND NOT t.tgisinternal",
                (table,),
            )
        }


def constraint_definition(dsn: str, name: str) -> str | None:
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s", (name,)
        ).fetchone()
    return None if row is None else str(row[0])


def generation_indexes(dsn: str) -> set[str]:
    with connect(dsn) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'index_generations'"
            )
        }


def extension_names(dsn: str) -> set[str]:
    with connect(dsn) as conn:
        return {row[0] for row in conn.execute("SELECT extname FROM pg_extension")}


def lexical_values(dsn: str) -> dict[uuid.UUID, str | None]:
    """Every generation's lexical_fingerprint, read as the migrator."""
    with connect(dsn) as conn:
        return {
            row[0]: row[1]
            for row in conn.execute("SELECT id, lexical_fingerprint FROM index_generations")
        }


def snapshot(dsn: str) -> dict[str, Any]:
    """Counts and rows of every table 0009 must leave alone. The new column is not compared, so the
    same snapshot is valid before and after the column exists.
    """
    with connect(dsn) as conn:
        counts = {table: scalar(conn, f"SELECT count(*) FROM {table}") for table in COUNTED_TABLES}
        return {
            "counts": counts,
            "generations": conn.execute(
                "SELECT id, tenant_id, document_id, document_version_id, job_id, claim_generation, "
                "pipeline_fingerprint, embedding_profile_id, status, chunk_count "
                "FROM index_generations ORDER BY id"
            ).fetchall(),
            "jobs": conn.execute(
                "SELECT id, kind, status, attempts, claim_generation FROM processing_jobs "
                "ORDER BY id"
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


def seed_chain(
    conn: Conn, tenant_id: str, *, job_status: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """One document, one version and one INDEX_VERSION job. Returns (document, version, job)."""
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
        "VALUES (%s, %s, %s, %s, 'INDEX_VERSION', %s, %s, %s, 0, 0)",
        (job_id, tenant_id, doc_id, version_id, FINGERPRINT, uuid.uuid4(), job_status),
    )
    return doc_id, version_id, job_id


def seed_generation(
    conn: Conn,
    tenant_id: str,
    profile_id: uuid.UUID,
    *,
    outcome: str,
    chunks: int = 1,
    embedded: int = 0,
    with_lexical: bool = False,
    lexical: str | None = None,
) -> Generation:
    """One document, version, job, generation, extraction and ``chunks`` chunks.

    ``outcome`` is READY, BUILDING or FAILED. Staged rows are written before the READY update.
    ``with_lexical`` writes the 0009 column (only valid on a 0009 database); without it the row is
    shaped like a 0008 row, so the same helper seeds a 0008 database.
    """
    job_status = {"READY": "SUCCEEDED", "FAILED": "DEAD", "BUILDING": "PENDING"}[outcome]
    doc_id, version_id, job_id = seed_chain(conn, tenant_id, job_status=job_status)
    gen_id, extraction_id = uuid.uuid4(), uuid.uuid4()
    if with_lexical:
        conn.execute(
            "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, "
            "job_id, claim_generation, pipeline_fingerprint, embedding_profile_id, status, "
            "lexical_fingerprint) VALUES (%s, %s, %s, %s, %s, 1, %s, %s, 'BUILDING', %s)",
            (gen_id, tenant_id, doc_id, version_id, job_id, FINGERPRINT, profile_id, lexical),
        )
    else:
        conn.execute(
            "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, "
            "job_id, claim_generation, pipeline_fingerprint, embedding_profile_id, status) "
            "VALUES (%s, %s, %s, %s, %s, 1, %s, %s, 'BUILDING')",
            (gen_id, tenant_id, doc_id, version_id, job_id, FINGERPRINT, profile_id),
        )
    conn.execute(
        "INSERT INTO extractions (id, tenant_id, index_generation_id, document_id, "
        "document_version_id, parser_id, parser_version, options_hash, "
        "structured_json_object_key, language_detected, status) "
        "VALUES (%s, %s, %s, %s, %s, 'text_only', '1', %s, %s, 'en', 'BUILDING')",
        (extraction_id, tenant_id, gen_id, doc_id, version_id, "e" * 64, f"s/{uuid.uuid4()}.json"),
    )
    chunk_ids: list[uuid.UUID] = []
    for ordinal in range(chunks):
        chunk_id = uuid.uuid4()
        content = f"Permit text block {ordinal}."
        conn.execute(
            "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, "
            "index_generation_id, extraction_id, ordinal, content, content_hash, section_path, "
            "char_start, char_end, token_count, source_locator, language_config, search_vector, "
            "identifier_vector) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '[]'::jsonb, 0, %s, 4, "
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
        chunk_ids.append(chunk_id)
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
    return Generation(
        gen_id, tenant_id, doc_id, version_id, job_id, extraction_id, profile_id, tuple(chunk_ids)
    )


def seed_populated(target: DatabaseTarget, *, post_0009: bool) -> dict[str, Generation]:
    """Two tenants: READY, BUILDING and FAILED generations. ``post_0009`` writes LEXICAL_A."""
    t1, t2 = tenant(), tenant()
    extra: dict[str, Any] = {"with_lexical": post_0009, "lexical": LEXICAL_A}
    with transaction(target.migrator_dsn) as conn:
        p1 = new_profile(conn, t1)
        p2 = new_profile(conn, t2)
        ready_a = seed_generation(conn, t1, p1, outcome="READY", chunks=3, embedded=3, **extra)
        ready_b = seed_generation(conn, t2, p2, outcome="READY", chunks=2, embedded=2, **extra)
        building = seed_generation(conn, t1, p1, outcome="BUILDING", chunks=1, embedded=1, **extra)
        failed = seed_generation(conn, t1, p1, outcome="FAILED", chunks=2, **extra)
    return {"ready_a": ready_a, "ready_b": ready_b, "building": building, "failed": failed}


def refused(
    dsn: str, statement: str, params: tuple[Any, ...], error: type[Exception], match: str
) -> None:
    """The statement must raise ``error`` (matching ``match``), and nothing is committed."""
    with connect(dsn) as conn:
        with pytest.raises(error, match=match):
            conn.execute(statement, params)
            conn.commit()
        conn.rollback()


def has_column_privilege(dsn: str, role: str, column: str, privilege: str) -> bool:
    with connect(dsn) as conn:
        return bool(
            scalar(
                conn,
                "SELECT has_column_privilege(%s, 'index_generations', %s, %s)",
                (role, column, privilege),
            )
        )


def insert_generation(
    conn: Conn, tenant_id: str, profile_id: uuid.UUID, lexical: str | None
) -> uuid.UUID:
    """A new BUILDING generation of a fresh chain, written with the given lexical value."""
    doc_id, version_id, job_id = seed_chain(conn, tenant_id, job_status="PENDING")
    gen_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
        "claim_generation, pipeline_fingerprint, embedding_profile_id, status, "
        "lexical_fingerprint) VALUES (%s, %s, %s, %s, %s, 1, %s, %s, 'BUILDING', %s)",
        (gen_id, tenant_id, doc_id, version_id, job_id, FINGERPRINT, profile_id, lexical),
    )
    return gen_id


# ---------------------------------------------------------------------------
# (a) Populated 0008 upgrade keeps every row; the new column is NULL for existing generations
# ---------------------------------------------------------------------------


def test_populated_0008_upgrade_keeps_every_row_and_leaves_existing_fingerprints_null(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    seed_populated(empty_db, post_0009=False)
    before = snapshot(empty_db.migrator_dsn)
    assert len(before["generations"]) == 4

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION)
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [THIS_REVISION]

    assert snapshot(empty_db.migrator_dsn) == before
    values = lexical_values(empty_db.migrator_dsn)
    assert len(values) == 4
    assert set(values.values()) == {None}


# ---------------------------------------------------------------------------
# (b) Column shape and CHECK
# ---------------------------------------------------------------------------


def test_column_is_a_nullable_char_64_with_the_named_hex_check(
    migrated_db: DatabaseTarget,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        nullable, data_type, length = conn.execute(
            "SELECT is_nullable, data_type, character_maximum_length "
            "FROM information_schema.columns "
            "WHERE table_name = 'index_generations' AND column_name = 'lexical_fingerprint'"
        ).fetchone()
    assert (nullable, data_type, length) == ("YES", "character", 64)
    definition = constraint_definition(
        migrated_db.migrator_dsn, "ck_index_generations_lexical_fingerprint"
    )
    assert definition is not None
    assert "lexical_fingerprint IS NULL" in definition
    assert "[0-9a-f]{64}" in definition


@pytest.mark.parametrize(
    "value",
    ["A" * 64, "a" * 63, "g" * 64, "", " " + "a" * 63, "a" * 63 + "\n"],
    ids=["upper", "short", "non-hex", "empty", "leading-space", "trailing-newline"],
)
def test_check_refuses_every_value_that_is_not_lower_hex_or_null(
    migrated_db: DatabaseTarget, value: str
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        _, _, job = seed_chain(conn, t, job_status="PENDING")
    # The chain comes from the job row, so tenant, document and version match the job.
    refused(
        migrated_db.migrator_dsn,
        "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
        "claim_generation, pipeline_fingerprint, embedding_profile_id, status, "
        "lexical_fingerprint) SELECT %s, tenant_id, document_id, document_version_id, id, 1, "
        "%s, %s, 'BUILDING', %s "
        "FROM processing_jobs WHERE id = %s",
        (uuid.uuid4(), FINGERPRINT, profile, value, job),
        CheckViolation,
        "ck_index_generations_lexical_fingerprint",
    )


def test_a_value_longer_than_64_is_refused_by_the_column_type_before_the_check(
    migrated_db: DatabaseTarget,
) -> None:
    """char(64) rejects 65 characters (SQLSTATE 22001) before the CHECK is evaluated."""
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        _, _, job = seed_chain(conn, t, job_status="PENDING")
    refused(
        migrated_db.migrator_dsn,
        "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
        "claim_generation, pipeline_fingerprint, embedding_profile_id, status, "
        "lexical_fingerprint) SELECT %s, tenant_id, document_id, document_version_id, id, 1, "
        "%s, %s, 'BUILDING', %s FROM processing_jobs WHERE id = %s",
        (uuid.uuid4(), FINGERPRINT, profile, "a" * 65, job),
        StringDataRightTruncation,
        "too long",
    )


def test_check_accepts_null_and_lower_hex(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        null_gen = insert_generation(conn, t, profile, None)
        hex_gen = insert_generation(conn, t, profile, LEXICAL_A)
    values = lexical_values(migrated_db.migrator_dsn)
    assert values[null_gen] is None
    assert values[hex_gen] == LEXICAL_A


# ---------------------------------------------------------------------------
# (c) Runtime privileges: INSERT covers the column, UPDATE does not
# ---------------------------------------------------------------------------


def test_runtime_privileges_on_the_column_are_insert_and_select_only(
    migrated_db: DatabaseTarget,
) -> None:
    assert has_column_privilege(
        migrated_db.migrator_dsn, "dkms_runtime", "lexical_fingerprint", "INSERT"
    )
    assert has_column_privilege(
        migrated_db.migrator_dsn, "dkms_runtime", "lexical_fingerprint", "SELECT"
    )
    assert not has_column_privilege(
        migrated_db.migrator_dsn, "dkms_runtime", "lexical_fingerprint", "UPDATE"
    )


def test_runtime_insert_writes_the_column_and_the_migrator_reads_it_back(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        doc, version, job = seed_chain(conn, t, job_status="PENDING")
    gen_id = uuid.uuid4()
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, "
            "job_id, claim_generation, pipeline_fingerprint, embedding_profile_id, status, "
            "lexical_fingerprint) VALUES (%s, %s, %s, %s, %s, 1, %s, %s, 'BUILDING', %s)",
            (gen_id, t, doc, version, job, FINGERPRINT, profile, LEXICAL_B),
        )
    assert lexical_values(migrated_db.migrator_dsn)[gen_id] == LEXICAL_B


def test_runtime_cannot_update_the_column_of_any_generation(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        building = seed_generation(
            conn, t, profile, outcome="BUILDING", with_lexical=True, lexical=LEXICAL_A
        )
    with transaction(migrated_db.migrator_dsn) as conn:
        ready = seed_generation(
            conn,
            t,
            profile,
            outcome="READY",
            chunks=1,
            embedded=1,
            with_lexical=True,
            lexical=LEXICAL_A,
        )
    for gen in (building, ready):
        refused(
            migrated_db.runtime_dsn,
            "UPDATE index_generations SET lexical_fingerprint = %s "
            "WHERE tenant_id = %s AND id = %s",
            (LEXICAL_B, t, gen.gen_id),
            InsufficientPrivilege,
            "permission denied",
        )
    assert lexical_values(migrated_db.migrator_dsn)[building.gen_id] == LEXICAL_A
    assert lexical_values(migrated_db.migrator_dsn)[ready.gen_id] == LEXICAL_A


def test_runtime_lifecycle_update_of_a_building_generation_still_works(
    migrated_db: DatabaseTarget,
) -> None:
    """The column-level grants of 0003 are unchanged: status and chunk_count remain writable."""
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        building = seed_generation(
            conn, t, profile, outcome="BUILDING", with_lexical=True, lexical=LEXICAL_A
        )
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE index_generations SET status = 'FAILED' WHERE tenant_id = %s AND id = %s",
            (t, building.gen_id),
        )
    with connect(migrated_db.migrator_dsn) as conn:
        status = scalar(
            conn, "SELECT status FROM index_generations WHERE id = %s", (building.gen_id,)
        )
    assert status == "FAILED"
    assert lexical_values(migrated_db.migrator_dsn)[building.gen_id] == LEXICAL_A


# ---------------------------------------------------------------------------
# (d) Immutability for the migrator, and the 0003 guard is still in place
# ---------------------------------------------------------------------------


def test_migrator_cannot_change_the_column_on_a_ready_generation(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        ready = seed_generation(
            conn,
            t,
            profile,
            outcome="READY",
            chunks=1,
            embedded=1,
            with_lexical=True,
            lexical=LEXICAL_A,
        )
    for new_value in (LEXICAL_B, None):
        refused(
            migrated_db.migrator_dsn,
            "UPDATE index_generations SET lexical_fingerprint = %s "
            "WHERE tenant_id = %s AND id = %s",
            (new_value, t, ready.gen_id),
            IntegrityConstraintViolation,
            "lexical_fingerprint is immutable",
        )
    assert lexical_values(migrated_db.migrator_dsn)[ready.gen_id] == LEXICAL_A


def test_migrator_cannot_fill_the_column_of_a_legacy_null_ready_generation(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    """A generation built before 0009 keeps NULL: it is never filled in place (it is stale)."""
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seeded = seed_populated(empty_db, post_0009=False)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    legacy = seeded["ready_a"]
    refused(
        empty_db.migrator_dsn,
        "UPDATE index_generations SET lexical_fingerprint = %s WHERE tenant_id = %s AND id = %s",
        (LEXICAL_A, legacy.tenant_id, legacy.gen_id),
        IntegrityConstraintViolation,
        "lexical_fingerprint is immutable",
    )
    assert lexical_values(empty_db.migrator_dsn)[legacy.gen_id] is None


def test_migrator_cannot_change_the_column_of_a_building_generation_but_can_fail_it(
    migrated_db: DatabaseTarget,
) -> None:
    """The identity is fixed at build time. Lifecycle updates (0003) are not affected."""
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        building = seed_generation(
            conn, t, profile, outcome="BUILDING", with_lexical=True, lexical=LEXICAL_A
        )
    refused(
        migrated_db.migrator_dsn,
        "UPDATE index_generations SET lexical_fingerprint = %s WHERE tenant_id = %s AND id = %s",
        (LEXICAL_B, t, building.gen_id),
        IntegrityConstraintViolation,
        "lexical_fingerprint is immutable",
    )
    with transaction(migrated_db.migrator_dsn) as conn:
        # Re-writing the same value is not a change, so it is allowed.
        conn.execute(
            "UPDATE index_generations SET lexical_fingerprint = %s "
            "WHERE tenant_id = %s AND id = %s",
            (LEXICAL_A, t, building.gen_id),
        )
        conn.execute(
            "UPDATE index_generations SET status = 'FAILED' WHERE tenant_id = %s AND id = %s",
            (t, building.gen_id),
        )
    assert lexical_values(migrated_db.migrator_dsn)[building.gen_id] == LEXICAL_A


def test_the_0003_lifecycle_guard_still_refuses_changes_to_a_ready_generation(
    migrated_db: DatabaseTarget,
) -> None:
    """0009 adds its own function and leaves dkms_guard_index_generation_update (0003) in place."""
    assert function_exists(migrated_db.migrator_dsn, "dkms_guard_index_generation_update")
    assert "trg_index_generations_guard_update" in trigger_names(
        migrated_db.migrator_dsn, "index_generations"
    )
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        ready = seed_generation(
            conn,
            t,
            profile,
            outcome="READY",
            chunks=1,
            embedded=1,
            with_lexical=True,
            lexical=LEXICAL_A,
        )
    refused(
        migrated_db.migrator_dsn,
        "UPDATE index_generations SET chunk_count = 99 WHERE tenant_id = %s AND id = %s",
        (t, ready.gen_id),
        IntegrityConstraintViolation,
        "terminal",
    )


def test_trigger_is_a_before_update_of_the_column_with_its_own_function(
    migrated_db: DatabaseTarget,
) -> None:
    assert "trg_index_generations_guard_lexical_fingerprint" in trigger_names(
        migrated_db.migrator_dsn, "index_generations"
    )
    assert function_exists(
        migrated_db.migrator_dsn, "dkms_guard_index_generation_lexical_fingerprint"
    )
    with connect(migrated_db.migrator_dsn) as conn:
        # tgtype bits: 2 = BEFORE, 16 = UPDATE (catalog encoding). tgattr names the column.
        tgtype, column = conn.execute(
            "SELECT t.tgtype, a.attname FROM pg_trigger t "
            "JOIN pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = ANY(t.tgattr) "
            "WHERE t.tgname = 'trg_index_generations_guard_lexical_fingerprint'"
        ).fetchone()
    assert tgtype & 2 == 2
    assert tgtype & 16 == 16
    assert column == "lexical_fingerprint"


# ---------------------------------------------------------------------------
# (e) No new index; ORM mapping matches the database
# ---------------------------------------------------------------------------


def test_no_index_was_added_to_index_generations(migrated_db: DatabaseTarget) -> None:
    assert generation_indexes(migrated_db.migrator_dsn) == GENERATION_INDEXES


def test_orm_mapping_matches_the_database_column(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        db_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'index_generations'"
            )
        }
    assert {column.name for column in IndexGenerationRow.__table__.columns} == db_columns
    assert IndexGenerationRow.__table__.c.lexical_fingerprint.nullable is True


# ---------------------------------------------------------------------------
# (f) Downgrade on a populated database: drops only the column, never refuses
# ---------------------------------------------------------------------------


def test_downgrade_on_a_populated_database_drops_only_the_column_and_its_guard(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    seed_populated(empty_db, post_0009=True)
    before = snapshot(empty_db.migrator_dsn)
    assert len(before["generations"]) == 4

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert not column_exists(empty_db.migrator_dsn, "index_generations", "lexical_fingerprint")
    assert (
        constraint_definition(empty_db.migrator_dsn, "ck_index_generations_lexical_fingerprint")
        is None
    )
    assert not function_exists(
        empty_db.migrator_dsn, "dkms_guard_index_generation_lexical_fingerprint"
    )
    assert "trg_index_generations_guard_lexical_fingerprint" not in trigger_names(
        empty_db.migrator_dsn, "index_generations"
    )
    assert snapshot(empty_db.migrator_dsn) == before
    # The 0008 objects, the 0003 guard and the extensions are untouched.
    assert object_exists(empty_db.migrator_dsn, "chunk_identifiers")
    assert column_exists(empty_db.migrator_dsn, "chunks", "search_vector_simple")
    assert function_exists(empty_db.migrator_dsn, "dkms_guard_index_generation_update")
    assert {"unaccent", "pg_trgm"} <= extension_names(empty_db.migrator_dsn)


# ---------------------------------------------------------------------------
# (g) Round trip on a populated database
# ---------------------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip_keeps_every_row(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db, post_0009=False)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    seed_populated(empty_db, post_0009=True)
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert snapshot(empty_db.migrator_dsn) == before

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION)
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [THIS_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before
    # The values were dropped with the column, so every generation is NULL (stale) again.
    values = lexical_values(empty_db.migrator_dsn)
    assert len(values) == 8
    assert set(values.values()) == {None}
    assert column_exists(empty_db.migrator_dsn, "index_generations", "lexical_fingerprint")
    assert "trg_index_generations_guard_lexical_fingerprint" in trigger_names(
        empty_db.migrator_dsn, "index_generations"
    )


# ---------------------------------------------------------------------------
# (h) Offline SQL emission of this revision
# ---------------------------------------------------------------------------


def test_offline_sql_emission_contains_the_column_and_the_guard(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    emitted = run_alembic(
        empty_db.migrator_sqlalchemy_url,
        "upgrade",
        f"{PREVIOUS_REVISION}:{THIS_REVISION}",
        "--sql",
    )
    assert emitted.returncode == 0, emitted.stderr
    assert "ALTER TABLE index_generations ADD COLUMN lexical_fingerprint char(64) NULL" in (
        emitted.stdout
    )
    assert "BEFORE UPDATE OF lexical_fingerprint ON index_generations" in emitted.stdout
