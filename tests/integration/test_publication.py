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
import threading
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.repositories.audit import AuditRepository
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
from dkms.domain.indexing import PublicationResult
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, Staged, db_engine  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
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


def test_deferred_integrity_failure_at_commit_is_sanitized_and_rolls_back(
    env: Env, admin_dsn: str
) -> None:
    """Exercise PublicationService's IntegrityError mapping at the actual COMMIT boundary."""
    doc = env.new_document()
    version = env.add_version(doc)
    staged = env.stage_version(doc, version)
    before = env.snapshot(doc.tenant)

    suffix = uuid4().hex
    trigger_name = f"test_fail_publication_{suffix}"
    function_name = f"test_fail_publication_fn_{suffix}"
    database = str(env.engine.url.database)
    owner_dsn = make_url(admin_dsn).set(database=database).render_as_string(hide_password=False)
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(
            sql.SQL("""
                CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $body$
                BEGIN
                  IF NEW.tenant_id = {} AND
                     NEW.search_version_id IS DISTINCT FROM OLD.search_version_id THEN
                    RAISE EXCEPTION 'test-only deferred publication integrity failure'
                      USING ERRCODE = '23514';
                  END IF;
                  RETURN NEW;
                END
                $body$
            """).format(sql.Identifier(function_name), sql.Literal(doc.tenant))
        )
        conn.execute(
            sql.SQL("""
                CREATE CONSTRAINT TRIGGER {}
                AFTER UPDATE ON documents
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                EXECUTE FUNCTION {}()
            """).format(sql.Identifier(trigger_name), sql.Identifier(function_name))
        )

    try:
        with pytest.raises(PublicationDenied) as exc:
            env.publish(staged)
        assert exc.value.code == "INTEGRITY"
        assert str(exc.value) == "INTEGRITY"
        assert "test-only" not in str(exc.value)
        assert env.snapshot(doc.tenant) == before
        assert env.generation(staged.receipt.generation_id) == ("BUILDING", None, False)
        assert env.job(staged.job_id)[0] == "LEASED"
        assert env.pointers(doc) == (None, 1)
        assert env.audit_count(doc.tenant) == 0
    finally:
        with psycopg.connect(owner_dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP TRIGGER IF EXISTS {} ON documents").format(
                    sql.Identifier(trigger_name)
                )
            )
            conn.execute(
                sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function_name))
            )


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
