"""S11-012b: migration 0005 (generation_embedding_status) on real PostgreSQL + pgvector.

Covers (ADR-014 decisions 2 and 6):
  (a) upgrade of a populated 0004 database: one COMPLETE row per READY generation, for its own
      profile, with embedding_count equal to the chunk count; BUILDING and FAILED generations get
      no row; no original or staged row changes;
  (b) the abort path: a READY generation with a missing embedding stops the upgrade before any
      insert, and the database stays at 0004;
  (c) downgrade to 0004 on the populated database drops only the new table, and the counts and
      identifiers of index_generations, chunks, chunk_embeddings and the originals are unchanged;
  (d) the upgrade round trip after the downgrade backfills again;
  (e) runtime privileges are exactly SELECT, INSERT and UPDATE of the status fields, with no DELETE
      and no TRUNCATE;
  (f) row triggers: the profile must be the generation's own profile, and COMPLETE rows are
      terminal and cannot be deleted.

Seeding is direct SQL as the migrator (schema owner), in the same row shapes as test_migration_0004.
Each upgrade or downgrade test uses its own throwaway database. The trigger test uses the shared
migrated database with fresh tenants.
"""

from __future__ import annotations

import hashlib
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, IntegrityConstraintViolation

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

HEAD_REVISION = "0005_generation_embedding_status"
PREVIOUS_REVISION = "0004_publication_lock"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]

PROFILE_HASH = "b" * 64
FINGERPRINT = "c" * 64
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


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


@contextmanager
def transaction(dsn: str) -> Iterator[Conn]:
    """Commit when the block completes; an exception inside the block rolls back on close."""
    conn: Conn = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def scalar(conn: Conn, statement: str, params: tuple[Any, ...] = ()) -> Any:
    row = conn.execute(statement, params).fetchone()
    assert row is not None
    return row[0]


def dict_rows(conn: Conn, statement: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = conn.execute(statement, params)
    names = [column.name for column in cursor.description or []]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def current_versions(dsn: str) -> list[str]:
    with transaction(dsn) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


def table_exists(dsn: str) -> bool:
    with transaction(dsn) as conn:
        return bool(scalar(conn, "SELECT to_regclass('generation_embedding_status') IS NOT NULL"))


def snapshot(dsn: str) -> dict[str, Any]:
    """Counts and identifiers of every table that 0005 must leave alone, plus the originals."""
    with transaction(dsn) as conn:
        counts = {table: scalar(conn, f"SELECT count(*) FROM {table}") for table in COUNTED_TABLES}
        return {
            "counts": counts,
            "generations": conn.execute(
                "SELECT id, status, chunk_count FROM index_generations ORDER BY id"
            ).fetchall(),
            "chunks": conn.execute(
                "SELECT id, index_generation_id, ordinal FROM chunks ORDER BY id"
            ).fetchall(),
            "originals": conn.execute(
                "SELECT id, object_key, sha256, size_bytes FROM document_versions ORDER BY id"
            ).fetchall(),
        }


def new_profile(conn: Conn, tenant_id: str, *, active: bool = True) -> uuid.UUID:
    profile_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, dimensions, "
        "normalized, distance_metric, preprocessing_hash, active) "
        "VALUES (%s, %s, 'BAAI/bge-m3', %s, 1024, true, 'cosine', %s, %s)",
        (profile_id, tenant_id, MODEL_REVISION, PROFILE_HASH, active),
    )
    return profile_id


def add_generation(
    conn: Conn,
    tenant_id: str,
    profile_id: uuid.UUID,
    *,
    outcome: str,
    chunks: int,
    embedded: int,
) -> uuid.UUID:
    """One document, version, job and generation, with ``chunks`` chunks and ``embedded`` vectors.

    ``outcome`` is READY (publish-shaped, chunk_count set), BUILDING or FAILED. The first
    ``embedded`` chunks get an embedding for the generation's profile.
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
    return gen_id


def seed_populated(target: DatabaseTarget) -> dict[str, Any]:
    """Three READY generations (two tenants, one profile each), one BUILDING and one FAILED."""
    t1, t2 = tenant(), tenant()
    with transaction(target.migrator_dsn) as conn:
        p1 = new_profile(conn, t1)
        p2 = new_profile(conn, t2)
        ready_a = add_generation(conn, t1, p1, outcome="READY", chunks=3, embedded=3)
        ready_b = add_generation(conn, t1, p1, outcome="READY", chunks=1, embedded=1)
        ready_c = add_generation(conn, t2, p2, outcome="READY", chunks=2, embedded=2)
        building = add_generation(conn, t1, p1, outcome="BUILDING", chunks=1, embedded=1)
        failed = add_generation(conn, t1, p1, outcome="FAILED", chunks=2, embedded=0)
    return {
        "expected": {ready_a: 3, ready_b: 1, ready_c: 2},
        "building": building,
        "failed": failed,
    }


def test_populated_0004_database_backfills_one_complete_row_per_ready_generation(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    seeded = seed_populated(empty_db)
    before = snapshot(empty_db.migrator_dsn)

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before

    expected: dict[uuid.UUID, int] = seeded["expected"]
    with transaction(empty_db.migrator_dsn) as conn:
        rows = dict_rows(
            conn,
            "SELECT s.index_generation_id, s.embedding_profile_id, s.state, s.embedding_count, "
            "s.completed_at, g.embedding_profile_id AS gen_profile, g.chunk_count, g.ready_at, "
            "(SELECT count(*) FROM chunks c WHERE c.tenant_id = g.tenant_id "
            "AND c.index_generation_id = g.id) AS chunk_rows "
            "FROM generation_embedding_status s "
            "JOIN index_generations g "
            "ON g.tenant_id = s.tenant_id AND g.id = s.index_generation_id",
        )
        ready_total = scalar(conn, "SELECT count(*) FROM index_generations WHERE status = 'READY'")
        total_rows = scalar(conn, "SELECT count(*) FROM generation_embedding_status")

    # Exactly one row per READY generation: BUILDING and FAILED generations get none.
    assert ready_total == len(expected) == total_rows == len(rows) == 3
    assert {row["index_generation_id"] for row in rows} == set(expected)
    assert seeded["building"] not in {row["index_generation_id"] for row in rows}
    assert seeded["failed"] not in {row["index_generation_id"] for row in rows}
    for row in rows:
        gen_id = row["index_generation_id"]
        assert row["state"] == "COMPLETE", gen_id
        assert row["embedding_profile_id"] == row["gen_profile"], gen_id
        assert row["embedding_count"] == row["chunk_rows"] == row["chunk_count"], gen_id
        assert row["embedding_count"] == expected[gen_id], gen_id
        assert row["completed_at"] == row["ready_at"], gen_id


def test_missing_embedding_aborts_backfill_and_leaves_database_at_0004(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    t = tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        add_generation(conn, t, profile, outcome="READY", chunks=2, embedded=2)
        missing = add_generation(conn, t, profile, outcome="READY", chunks=2, embedded=1)
    before = snapshot(empty_db.migrator_dsn)

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode != 0
    assert "generation_embedding_status backfill aborted" in upgrade.stderr, upgrade.stderr
    assert str(missing) in upgrade.stderr, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert not table_exists(empty_db.migrator_dsn)
    assert snapshot(empty_db.migrator_dsn) == before


def test_downgrade_to_0004_keeps_originals_and_staged_rows(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db)
    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    before = snapshot(empty_db.migrator_dsn)
    assert before["counts"]["index_generations"] == 5
    assert before["counts"]["chunk_embeddings"] > 0

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert not table_exists(empty_db.migrator_dsn)
    assert snapshot(empty_db.migrator_dsn) == before


def test_upgrade_after_downgrade_round_trips_and_backfills_again(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seeded = seed_populated(empty_db)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION).returncode
        == 0
    )

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    with transaction(empty_db.migrator_dsn) as conn:
        rows = conn.execute(
            "SELECT index_generation_id, state, embedding_count FROM generation_embedding_status"
        ).fetchall()
    assert {row[0]: (row[1], row[2]) for row in rows} == {
        gen: ("COMPLETE", count) for gen, count in seeded["expected"].items()
    }


def test_runtime_privileges_are_select_insert_and_status_update_only(
    migrated_db: DatabaseTarget,
) -> None:
    with transaction(migrated_db.migrator_dsn) as conn:
        table_rows = conn.execute(
            "SELECT privilege_type FROM information_schema.table_privileges "
            "WHERE grantee = 'dkms_runtime' AND table_name = 'generation_embedding_status'"
        ).fetchall()
        update_columns = conn.execute(
            "SELECT column_name FROM information_schema.column_privileges "
            "WHERE grantee = 'dkms_runtime' AND table_name = 'generation_embedding_status' "
            "AND privilege_type = 'UPDATE'"
        ).fetchall()
    assert {row[0] for row in table_rows} == {"SELECT", "INSERT"}
    assert {row[0] for row in update_columns} == {"state", "embedding_count", "completed_at"}

    with pytest.raises(InsufficientPrivilege), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("DELETE FROM generation_embedding_status")
    with pytest.raises(InsufficientPrivilege), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("TRUNCATE generation_embedding_status")


def test_status_rows_use_own_profile_and_complete_is_terminal(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        other = new_profile(conn, t, active=False)
        ready = add_generation(conn, t, profile, outcome="READY", chunks=2, embedded=2)
        conn.execute(
            "INSERT INTO generation_embedding_status (tenant_id, index_generation_id, "
            "embedding_profile_id, state, embedding_count, completed_at) "
            "VALUES (%s, %s, %s, 'BUILDING', 0, NULL)",
            (t, ready, profile),
        )

    # A row must use the generation's own profile (ADR-014 decision 2).
    with (
        pytest.raises(IntegrityConstraintViolation),
        transaction(migrated_db.migrator_dsn) as conn,
    ):
        conn.execute(
            "INSERT INTO generation_embedding_status (tenant_id, index_generation_id, "
            "embedding_profile_id, state, embedding_count) VALUES (%s, %s, %s, 'BUILDING', 0)",
            (t, ready, other),
        )

    # COMPLETE requires completed_at.
    with pytest.raises(CheckViolation), transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE generation_embedding_status SET state = 'COMPLETE', embedding_count = 2 "
            "WHERE tenant_id = %s AND index_generation_id = %s",
            (t, ready),
        )

    with transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE generation_embedding_status SET state = 'COMPLETE', embedding_count = 2, "
            "completed_at = now() WHERE tenant_id = %s AND index_generation_id = %s",
            (t, ready),
        )

    # COMPLETE is terminal: no change and no delete.
    with (
        pytest.raises(IntegrityConstraintViolation),
        transaction(migrated_db.migrator_dsn) as conn,
    ):
        conn.execute(
            "UPDATE generation_embedding_status SET embedding_count = 5 "
            "WHERE tenant_id = %s AND index_generation_id = %s",
            (t, ready),
        )
    with (
        pytest.raises(IntegrityConstraintViolation),
        transaction(migrated_db.migrator_dsn) as conn,
    ):
        conn.execute(
            "DELETE FROM generation_embedding_status WHERE tenant_id = %s "
            "AND index_generation_id = %s",
            (t, ready),
        )
    with transaction(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(
                conn,
                "SELECT embedding_count FROM generation_embedding_status "
                "WHERE tenant_id = %s AND index_generation_id = %s",
                (t, ready),
            )
            == 2
        )
