"""S11-013a: poison-job dead-lettering on real PostgreSQL (Stage 1.1, ADR-014 decision 4).

A worker killed on every attempt never heartbeats or fails. Each claim is one attempt. When its
lease expires the job is claimable again until ``attempts == max_attempts``. At the cap the claim
refuses it, and the reaper writes DEAD with ``WORKER_CRASH_LOOP`` on the job, on the ``JOB_DEAD``
audit event and on the version. A READY version of the same document stays published and
searchable. Worker-reported failures at the cap keep their own code.

Uses the real queue, staging and publication code (``helpers_indexing.Env``). The fakes are the
deterministic embedder and the word tokenizer, so this proves relational state only, not retrieval
quality. Nothing sleeps: lease expiry is an explicit database clock move.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.scope import eligible_chunks_stmt, resolve_scope, search_read_transaction
from dkms.adapters.db.session import build_sessionmaker
from dkms.application.job_queue import WORKER_CRASH_LOOP_CODE
from dkms.domain.identity import IdentityContext
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore
from dkms.telemetry.metrics import DEAD_JOBS_TOTAL
from integration.helpers_indexing import Env, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

# A crash loop that never ends would be a bug in the cap; the bound fails the test instead.
CLAIM_GUARD = 20


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


# -- helpers ---------------------------------------------------------------------------------


def _identity(tenant: str) -> IdentityContext:
    return IdentityContext(
        tenant_id=tenant, user_id="alice", roles=frozenset(), request_id="req-poison"
    )


def _job_row(env: Env, job_id: UUID) -> dict[str, Any]:
    with env.engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT status, attempts, max_attempts, last_error_code, lease_owner, lease_until "
                "FROM processing_jobs WHERE id = :id"
            ),
            {"id": job_id},
        ).one()
        return dict(row._mapping)


def _version_row(env: Env, version_id: UUID) -> dict[str, Any]:
    with env.engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT index_status, error_code, active_index_generation_id "
                "FROM document_versions WHERE id = :id"
            ),
            {"id": version_id},
        ).one()
        return dict(row._mapping)


def _active_chunk_ids(env: Env, version_id: UUID) -> set[UUID]:
    """Oracle from publication state (the version's active pointer), not from the scope SQL."""
    with env.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.id FROM chunks c JOIN document_versions v "
                "ON v.id = c.document_version_id "
                "AND v.active_index_generation_id = c.index_generation_id "
                "WHERE v.id = :v"
            ),
            {"v": version_id},
        ).all()
    return {row[0] for row in rows}


def _searchable_ids(sessions: sessionmaker[Session], tenant: str) -> list[UUID]:
    """The authorized published-scope eligible query, as the search endpoint runs it."""
    command = SearchCommand(
        query="permiso",
        mode="keyword",
        filters=SearchFilters(None, (), None, None, ()),
        version_scope="published",
        limit=10,
    )
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, _identity(tenant), command, "published")
        return [row.id for row in session.scalars(eligible_chunks_stmt(scope))]


def _job_dead_audit(env: Env, tenant: str) -> list[dict[str, Any]]:
    with env.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT actor_user_id, document_version_id::text AS document_version_id, "
                "metadata FROM audit_events WHERE tenant_id = :t AND action = 'JOB_DEAD' "
                "ORDER BY occurred_at, id"
            ),
            {"t": tenant},
        ).mappings()
        return [dict(row) for row in rows]


def _set_max_attempts(env: Env, job_id: UUID, value: int) -> None:
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE processing_jobs SET max_attempts = :m WHERE id = :j"),
            {"m": value, "j": job_id},
        )


def _crash_on_every_attempt(env: Env, job_id: UUID) -> int:
    """Claim, then never heartbeat or fail: the lease expires. Returns the number of claims."""
    for expected in range(1, CLAIM_GUARD + 1):
        lease = env.queue.claim(f"crash-{expected}", lease_seconds=300)
        if lease is None:
            return expected - 1
        assert lease.job_id == job_id
        assert lease.attempt == expected
        env.expire_lease(job_id)
    raise AssertionError(f"job claimed more than {CLAIM_GUARD} times; the attempt cap is broken")


# -- poison job: worker killed on every attempt ----------------------------------------------


def test_worker_killed_on_every_attempt_dead_letters_with_worker_crash_loop(
    env: Env,
    db_engine: Engine,  # noqa: F811
) -> None:
    sessions = build_sessionmaker(db_engine)
    doc = env.new_document()
    v1 = env.add_version(doc)
    env.publish(env.stage_version(doc, v1))  # READY and published
    published = _active_chunk_ids(env, v1)
    assert published, "the published version must have chunks for the search check"
    assert set(_searchable_ids(sessions, doc.tenant)) == published

    v2 = env.add_version(doc)
    job = env.add_job(doc, v2)
    max_attempts = _job_row(env, job)["max_attempts"]

    assert _crash_on_every_attempt(env, job) == max_attempts

    # At the cap the claim refuses the job; the reaper terminalizes it exactly once.
    assert env.queue.claim("after-cap", lease_seconds=300) is None
    assert env.queue.reap(limit=10) == 1
    assert env.queue.reap(limit=10) == 0
    assert env.queue.claim("after-reap", lease_seconds=300) is None

    row = _job_row(env, job)
    assert row["status"] == "DEAD"
    assert row["attempts"] == row["max_attempts"] == max_attempts
    assert row["last_error_code"] == WORKER_CRASH_LOOP_CODE == "WORKER_CRASH_LOOP"
    assert row["lease_owner"] is None and row["lease_until"] is None

    version = _version_row(env, v2)
    assert version["index_status"] == "FAILED"
    assert version["error_code"] == "WORKER_CRASH_LOOP"
    assert version["active_index_generation_id"] is None

    # The previous READY version of the same document is untouched and still searchable.
    published_version = _version_row(env, v1)
    assert published_version["index_status"] == "READY"
    assert published_version["error_code"] is None
    assert published_version["active_index_generation_id"] is not None
    assert _active_chunk_ids(env, v1) == published
    searched = _searchable_ids(sessions, doc.tenant)
    assert len(searched) == len(set(searched)), "a chunk appeared more than once"
    assert set(searched) == published

    audit = _job_dead_audit(env, doc.tenant)
    assert len(audit) == 1
    assert audit[0]["actor_user_id"] == "system:worker"
    assert audit[0]["document_version_id"] == str(v2)
    assert audit[0]["metadata"] == {"code": "WORKER_CRASH_LOOP", "attempts": max_attempts}


def test_crash_loop_on_a_reindex_never_demotes_the_ready_version(
    env: Env,
    db_engine: Engine,  # noqa: F811
) -> None:
    sessions = build_sessionmaker(db_engine)
    doc = env.new_document()
    v1 = env.add_version(doc)
    env.publish(env.stage_version(doc, v1))
    published = _active_chunk_ids(env, v1)
    before = _version_row(env, v1)
    assert before["index_status"] == "READY" and before["error_code"] is None

    job = env.add_job(doc, v1, kind="REINDEX_VERSION")
    _crash_on_every_attempt(env, job)
    assert env.queue.reap(limit=10) == 1

    row = _job_row(env, job)
    assert row["status"] == "DEAD"
    assert row["last_error_code"] == "WORKER_CRASH_LOOP"
    assert _version_row(env, v1) == before
    assert set(_searchable_ids(sessions, doc.tenant)) == published
    audit = _job_dead_audit(env, doc.tenant)
    assert [entry["metadata"] for entry in audit] == [
        {"code": "WORKER_CRASH_LOOP", "attempts": row["max_attempts"]}
    ]


def test_failure_reported_at_the_cap_keeps_its_own_code(
    env: Env,
) -> None:
    """A worker-reported failure that exhausts attempts is not a crash loop (kept as before)."""
    doc = env.new_document()
    v1 = env.add_version(doc)
    job = env.add_job(doc, v1)
    _set_max_attempts(env, job, 1)
    lease = env.queue.claim("reporter", lease_seconds=300)
    assert lease is not None and lease.job_id == job

    env.queue.fail(lease, code="PARSER_TIMEOUT", retryable=True)

    row = _job_row(env, job)
    assert row["status"] == "DEAD"
    assert row["last_error_code"] == "PARSER_TIMEOUT"
    version = _version_row(env, v1)
    assert version["index_status"] == "FAILED"
    assert version["error_code"] == "PARSER_TIMEOUT"
    audit = _job_dead_audit(env, doc.tenant)
    assert [entry["metadata"] for entry in audit] == [{"code": "PARSER_TIMEOUT", "attempts": 1}]


# -- S11-013e: dead-job counter ---------------------------------------------------------------


def test_dead_job_counter_increments_once_per_reaped_job(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    job = env.add_job(doc, v1)
    _crash_on_every_attempt(env, job)
    before = DEAD_JOBS_TOTAL.value({"error_code": WORKER_CRASH_LOOP_CODE})

    assert env.queue.reap(limit=10) == 1
    assert env.queue.reap(limit=10) == 0
    assert env.queue.reap(limit=10) == 0

    assert DEAD_JOBS_TOTAL.value({"error_code": WORKER_CRASH_LOOP_CODE}) - before == 1


def test_dead_job_counter_counts_worker_terminal_failure_at_the_cap_only(env: Env) -> None:
    doc = env.new_document()
    v1 = env.add_version(doc)
    job = env.add_job(doc, v1)
    _set_max_attempts(env, job, 2)
    before_dead = DEAD_JOBS_TOTAL.value({"error_code": "PARSE_TIMEOUT"})

    # First failure is retryable and attempts remain: RETRY_WAIT, not DEAD, not counted.
    lease = env.queue.claim("reporter-1", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    env.queue.fail(lease, code="PARSE_TIMEOUT", retryable=True)
    assert _job_row(env, job)["status"] == "RETRY_WAIT"
    assert DEAD_JOBS_TOTAL.value({"error_code": "PARSE_TIMEOUT"}) - before_dead == 0

    # Second failure exhausts the cap: DEAD, counted once under the recorded code.
    with env.engine.begin() as conn:  # the retry delay is random: move the due time into the past
        conn.execute(
            text(
                "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() - interval "
                "'1 second' WHERE id = :j"
            ),
            {"j": job},
        )
    lease = env.queue.claim("reporter-2", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    env.queue.fail(lease, code="PARSE_TIMEOUT", retryable=True)
    assert _job_row(env, job)["status"] == "DEAD"
    assert DEAD_JOBS_TOTAL.value({"error_code": "PARSE_TIMEOUT"}) - before_dead == 1
