"""S11-012c: generation_embedding_status written by publication, read by semantic search, cleanup.

Real PostgreSQL (the migrated throwaway database, dkms_runtime for every application call), real
staging, publication, search and reconciliation. Test-only owner-role statements (as the table
owner) install a failing trigger, delete one COMPLETE row with its guard trigger disabled inside
one transaction, or age a generation. The embedder is a relational stand-in: every vector is the
same unit vector, so these tests prove the status gate, not retrieval quality.
"""

from __future__ import annotations

import math
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.session import build_sessionmaker
from dkms.application.reconcile_service import (
    KIND_DELETE_GENERATION_OUTPUT,
    RESULT_OUTPUT_DELETED,
    GenerationReconciler,
)
from dkms.application.search_service import SearchHit, SearchService
from dkms.domain.identity import IdentityContext
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, FakeEmbedder, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

GRACE = timedelta(hours=1)
STATUS_GUARD_DELETE_TRIGGER = "trg_generation_embedding_status_guard_delete"
UNIT = 1.0 / math.sqrt(1024)


class SemanticStandIn(FakeEmbedder):
    """Relational stand-in: one constant unit vector for documents and for queries."""

    def embed_query(self, query: str) -> list[float]:
        return [UNIT] * 1024


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


@pytest.fixture
def owner_dsn(db_engine: Engine, admin_dsn: str) -> str:  # noqa: F811
    """Owner/superuser DSN on this test's throwaway database (test-only statements)."""
    return (
        make_url(admin_dsn)
        .set(database=db_engine.url.database)
        .render_as_string(hide_password=False)
    )


@pytest.fixture
def sessions(db_engine: Engine) -> sessionmaker[Session]:  # noqa: F811
    return build_sessionmaker(db_engine)


def _identity(tenant: str, user: str = "alice") -> IdentityContext:
    return IdentityContext(tenant_id=tenant, user_id=user, roles=frozenset(), request_id="req-s12c")


def _search(
    sessions: sessionmaker[Session], identity: IdentityContext, mode: str, query: str
) -> list[SearchHit]:
    command = SearchCommand(
        query=query,
        mode=mode,  # type: ignore[arg-type]
        filters=SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=50,
    )
    service = SearchService(sessions, embedder=SemanticStandIn())  # type: ignore[arg-type]
    return service.search(identity, command)


def _chunk_of(env: Env, version_id: UUID) -> UUID:
    rows = env.rows(
        "SELECT c.id FROM chunks c JOIN document_versions v ON v.id = c.document_version_id "
        "AND v.active_index_generation_id = c.index_generation_id WHERE v.id = :v",
        {"v": version_id},
    )
    assert len(rows) == 1
    return rows[0][0]


def _status_rows(env: Env, generation_id: UUID) -> list[tuple[Any, ...]]:
    return env.rows(
        "SELECT tenant_id, state, embedding_profile_id, embedding_count, completed_at "
        "FROM generation_embedding_status WHERE index_generation_id = :g",
        {"g": generation_id},
    )


def _publish_text(env: Env, doc: Doc, body: str) -> tuple[UUID, Any]:
    version = env.add_version(doc, data=body.encode("utf-8"))
    staged = env.stage_version(doc, version)
    env.publish(staged)
    return version, staged


# -- publication writes the status row ---------------------------------------------------------


def test_publication_writes_one_complete_status_row_with_own_profile_and_count(
    env: Env,
) -> None:
    doc = env.new_document()
    version = env.add_version(doc, data=b"# Permit\n\nalphamarker permit text.")
    staged = env.stage_version(doc, version)
    gen = staged.receipt.generation_id
    assert _status_rows(env, gen) == []  # BUILDING has no status row

    env.publish(staged)

    rows = _status_rows(env, gen)
    assert len(rows) == 1
    tenant_id, state, profile_id, count, completed_at = rows[0]
    assert tenant_id == doc.tenant
    assert state == "COMPLETE"
    assert profile_id == staged.receipt.embedding_profile_id
    assert profile_id == env.scalar(
        "SELECT embedding_profile_id FROM index_generations WHERE id = :g", {"g": gen}
    )
    assert count == staged.receipt.expected_chunk_count
    assert count == env.scalar(
        "SELECT chunk_count FROM index_generations WHERE id = :g", {"g": gen}
    )
    assert completed_at is not None
    assert completed_at >= env.scalar(
        "SELECT ready_at FROM index_generations WHERE id = :g", {"g": gen}
    )


def test_status_insert_failure_rolls_back_the_whole_publication(env: Env, owner_dsn: str) -> None:
    doc = env.new_document()
    version = env.add_version(doc, data=b"# Permit\n\nalphamarker permit text.")
    staged = env.stage_version(doc, version)
    gen = staged.receipt.generation_id
    before = env.snapshot(doc.tenant)

    suffix = uuid4().hex
    trigger = f"test_fail_status_{suffix}"
    function = f"test_fail_status_fn_{suffix}"
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(
            sql.SQL("""
                CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $body$
                BEGIN
                  RAISE EXCEPTION 'test-only status insert failure';
                END
                $body$
            """).format(sql.Identifier(function))
        )
        conn.execute(
            sql.SQL(
                "CREATE TRIGGER {} BEFORE INSERT ON generation_embedding_status "
                "FOR EACH ROW EXECUTE FUNCTION {}()"
            ).format(sql.Identifier(trigger), sql.Identifier(function))
        )
    try:
        with pytest.raises(DBAPIError, match="test-only status insert failure"):
            env.publish(staged)
    finally:
        with psycopg.connect(owner_dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP TRIGGER IF EXISTS {} ON generation_embedding_status").format(
                    sql.Identifier(trigger)
                )
            )
            conn.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))

    assert env.snapshot(doc.tenant) == before
    assert env.generation(gen) == ("BUILDING", None, False)
    assert env.pointers(doc) == (None, 1)
    assert env.version(version) == ("PROCESSING", None, None)  # staged, not yet searchable
    assert env.job(staged.job_id)[0] == "LEASED"
    assert _status_rows(env, gen) == []
    assert env.audit_count(doc.tenant) == 0

    # The lease is still ours and the failing trigger is gone: the same publication succeeds.
    assert env.publish(staged).promoted is True
    assert len(_status_rows(env, gen)) == 1


# -- semantic search joins COMPLETE; keyword does not ------------------------------------------


def test_ready_generation_without_complete_row_is_semantic_excluded_but_keyword_matched(
    env: Env, sessions: sessionmaker[Session], owner_dsn: str
) -> None:
    doc = env.new_document()
    version, staged = _publish_text(env, doc, "# Permit\n\nalphamarker permit text.")
    gen = staged.receipt.generation_id
    chunk = _chunk_of(env, version)
    identity = _identity(doc.tenant)
    assert chunk in {h.chunk_id for h in _search(sessions, identity, "semantic", "alphamarker")}

    # Test-only: remove the COMPLETE row as the owner, with its guard trigger disabled, in one
    # transaction. Production runtime has no DELETE on this table.
    with psycopg.connect(owner_dsn) as conn:
        conn.execute(
            f"ALTER TABLE generation_embedding_status DISABLE TRIGGER {STATUS_GUARD_DELETE_TRIGGER}"
        )
        conn.execute(
            "DELETE FROM generation_embedding_status WHERE index_generation_id = %s", (gen,)
        )
        conn.execute(
            f"ALTER TABLE generation_embedding_status ENABLE TRIGGER {STATUS_GUARD_DELETE_TRIGGER}"
        )
    assert _status_rows(env, gen) == []
    assert env.generation(gen)[0] == "READY"

    semantic = _search(sessions, identity, "semantic", "alphamarker")
    assert chunk not in {h.chunk_id for h in semantic}
    keyword = _search(sessions, identity, "keyword", "alphamarker")
    assert chunk in {h.chunk_id for h in keyword}


def test_building_generation_chunks_never_appear_in_semantic_results(
    env: Env, sessions: sessionmaker[Session]
) -> None:
    doc = env.new_document()
    published_version, _ = _publish_text(env, doc, "# Permit\n\nalphamarker published text.")
    published_chunk = _chunk_of(env, published_version)
    identity = _identity(doc.tenant)

    # A newer version is staged (chunks and embeddings exist) but never published.
    staged_version = env.add_version(doc, data=b"# Permit v2\n\nalphamarker staged text.")
    staged = env.stage_version(doc, staged_version)
    gen = staged.receipt.generation_id
    assert env.generation(gen)[0] == "BUILDING"
    assert _status_rows(env, gen) == []
    staged_chunk = env.rows("SELECT id FROM chunks WHERE index_generation_id = :g", {"g": gen})[0][
        0
    ]

    semantic_ids = {h.chunk_id for h in _search(sessions, identity, "semantic", "alphamarker")}
    assert published_chunk in semantic_ids
    assert staged_chunk not in semantic_ids


# -- cleanup of a FAILED generation ----------------------------------------------------------


def test_failed_generation_with_status_row_is_cleaned_up_and_runtime_cannot_delete_rows(
    env: Env, sessions: sessionmaker[Session], owner_dsn: str
) -> None:
    doc = env.new_document()
    version = env.add_version(doc, data=b"# Permit\n\nalphamarker failed text.")
    staged = env.stage_version(doc, version)
    gen = staged.receipt.generation_id
    env.service().abandon_generation(staged.lease, gen)
    assert env.generation(gen)[0] == "FAILED"

    # Test-only: a FAILED status row, written as the owner (publication never writes one).
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO generation_embedding_status (tenant_id, index_generation_id, "
            "embedding_profile_id, state, embedding_count, completed_at) "
            "SELECT tenant_id, id, embedding_profile_id, 'FAILED', 0, NULL "
            "FROM index_generations WHERE id = %s",
            (gen,),
        )
    assert [row[1] for row in _status_rows(env, gen)] == ["FAILED"]

    # Age the generation past grace (owner only; the immutability trigger is disabled for this).
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(
            "ALTER TABLE index_generations DISABLE TRIGGER trg_index_generations_guard_update"
        )
        try:
            conn.execute(
                "UPDATE index_generations SET created_at = clock_timestamp() - interval '2 hours'"
                " WHERE id = %s",
                (gen,),
            )
        finally:
            conn.execute(
                "ALTER TABLE index_generations ENABLE TRIGGER trg_index_generations_guard_update"
            )

    reconciler = GenerationReconciler(
        sessions, env.store, grace=GRACE, page_size=100, limit=None, hooks=None
    )
    report = reconciler.sweep_generations(apply=True)

    assert report.counts.errors == 0
    assert [
        (a.kind, a.result)
        for a in report.actions
        if a.tenant_id == doc.tenant and a.operation_id == str(gen)
    ] == [(KIND_DELETE_GENERATION_OUTPUT, RESULT_OUTPUT_DELETED)]
    assert env.generation(gen)[0] == "FAILED"
    # The sweep never deletes a database row, and dkms_runtime holds no DELETE on the status table.
    assert [row[1] for row in _status_rows(env, gen)] == ["FAILED"]
    assert (
        env.scalar("SELECT has_table_privilege('generation_embedding_status', 'DELETE')") is False
    )
