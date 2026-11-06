"""Write skew between the publication pointers and the un-publish check (migration 0004).

Under READ COMMITTED the deferred constraint triggers of 0003 read related rows without a lock:

  (b) documents.search_version_id must name a version whose active generation is READY;
  (c) document_versions.active_index_generation_id may not become NULL while a document points
      at that version (trg_document_versions_searched_stays_published).

Transaction P sets documents.search_version_id = V. Transaction U sets V.active_index_generation_id
= NULL. Each check runs before the other transaction's write is visible, so both pass, and both
commit: a document then points at a version with no READY active generation.

The race window is the COMMIT of each transaction. To make it deterministic, the first transaction
runs its deferred checks immediately (SET CONSTRAINTS ALL IMMEDIATE) and stays uncommitted. The
second transaction then commits in a thread. Either it finishes (the skew, on 0003), or it blocks
on the lock taken by the first transaction (0004). The main thread commits the first transaction
only once the second has finished or is waiting on a lock (pg_stat_activity), so no fixed sleep
is involved. After that, the second transaction either commits or fails its check.

Every iteration uses fresh rows. Both orders (pointer first, un-publish first) are exercised.
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import IntegrityConstraintViolation

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

FINGERPRINT = "c" * 64
PROFILE_HASH = "b" * 64
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
ONE_VECTOR = "[" + ",".join(["0.03125"] * 1024) + "]"  # unit norm


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


@contextmanager
def transaction(dsn: str) -> Iterator[psycopg.Connection[Any]]:
    """Commit when the block completes; a deferred violation raises from the commit."""
    conn: psycopg.Connection[Any] = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def new_profile(conn: psycopg.Connection[Any], tenant_id: str) -> uuid.UUID:
    profile_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, dimensions, "
        "normalized, distance_metric, preprocessing_hash, active) "
        "VALUES (%s, %s, 'BAAI/bge-m3', %s, 1024, true, 'cosine', %s, true)",
        (profile_id, tenant_id, MODEL_REVISION, PROFILE_HASH),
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


def new_version(conn: psycopg.Connection[Any], tenant_id: str, doc_id: uuid.UUID) -> uuid.UUID:
    version_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key, "
        "sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
        "VALUES (%s, %s, %s, 1, %s, %s, 1024, 'application/pdf', 'permit.pdf', 'QUEUED', 'alice')",
        (version_id, tenant_id, doc_id, f"originals/{uuid.uuid4()}", "0" * 64),
    )
    return version_id


def new_job(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    status: str,
) -> uuid.UUID:
    job_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
        "pipeline_fingerprint, run_key, status, attempts, claim_generation) "
        "VALUES (%s, %s, %s, %s, 'INDEX_VERSION', %s, %s, %s, 0, 0)",
        (job_id, tenant_id, doc_id, version_id, FINGERPRINT, uuid.uuid4(), status),
    )
    return job_id


def new_generation(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    doc_id: uuid.UUID,
    version_id: uuid.UUID,
    job_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> uuid.UUID:
    gen_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
        "claim_generation, pipeline_fingerprint, embedding_profile_id, status) "
        "VALUES (%s, %s, %s, %s, %s, 1, %s, %s, 'BUILDING')",
        (gen_id, tenant_id, doc_id, version_id, job_id, FINGERPRINT, profile_id),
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
) -> uuid.UUID:
    chunk_id = uuid.uuid4()
    content = "Permit application for a new roof."
    conn.execute(
        "INSERT INTO chunks (id, tenant_id, document_id, document_version_id, index_generation_id, "
        "extraction_id, ordinal, content, content_hash, section_path, char_start, char_end, "
        "token_count, source_locator, language_config, search_vector, identifier_vector) "
        "VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s, '[]'::jsonb, 0, %s, 8, "
        "'{\"kind\": \"text\"}'::jsonb, 'english', to_tsvector('english', %s), "
        "to_tsvector('simple', %s))",
        (
            chunk_id,
            tenant_id,
            doc_id,
            version_id,
            gen_id,
            extraction_id,
            content,
            hashlib.sha256(content.encode("utf-8")).hexdigest(),
            len(content),
            content,
            content,
        ),
    )
    return chunk_id


def new_embedding(
    conn: psycopg.Connection[Any], tenant_id: str, chunk_id: uuid.UUID, profile_id: uuid.UUID
) -> None:
    conn.execute(
        "INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id, embedding, "
        "content_hash) VALUES (%s, %s, %s, %s::vector, %s)",
        (tenant_id, chunk_id, profile_id, ONE_VECTOR, "d" * 64),
    )


def mark_ready(
    conn: psycopg.Connection[Any],
    tenant_id: str,
    gen_id: uuid.UUID,
    extraction_id: uuid.UUID,
) -> None:
    conn.execute(
        "UPDATE extractions SET status = 'READY', page_count = 1, language_detected = 'en' "
        "WHERE tenant_id = %s AND id = %s",
        (tenant_id, extraction_id),
    )
    conn.execute(
        "UPDATE index_generations SET status = 'READY', chunk_count = 1, ready_at = now() "
        "WHERE tenant_id = %s AND id = %s",
        (tenant_id, gen_id),
    )


def activate(
    conn: psycopg.Connection[Any], tenant_id: str, version_id: uuid.UUID, gen_id: uuid.UUID
) -> None:
    conn.execute(
        "UPDATE document_versions SET active_index_generation_id = %s, index_status = 'READY' "
        "WHERE tenant_id = %s AND id = %s",
        (gen_id, tenant_id, version_id),
    )


ITERATIONS = 20
WAIT_DEADLINE_SECONDS = 30.0

Outcomes = dict[str, BaseException | None]
Statement = Callable[[psycopg.Connection[Any]], None]


def _seed_published_version(target: DatabaseTarget) -> tuple[str, uuid.UUID, uuid.UUID]:
    """Commit a document whose version V has a READY active generation and no search pointer."""
    t = tenant()
    with transaction(target.migrator_dsn) as conn:
        profile = new_profile(conn, t)
        doc = new_document(conn, t)
        version = new_version(conn, t, doc)
        job = new_job(conn, t, doc, version, "SUCCEEDED")
        gen = new_generation(conn, t, doc, version, job, profile)
        extraction = new_extraction(conn, t, doc, version, gen)
        chunk = new_chunk(conn, t, doc, version, gen, extraction)
        new_embedding(conn, t, chunk, profile)
        mark_ready(conn, t, gen, extraction)
        activate(conn, t, version, gen)
    return t, doc, version


def _set_search_pointer(tenant_id: str, doc: uuid.UUID, version: uuid.UUID) -> Statement:
    def run(conn: psycopg.Connection[Any]) -> None:
        conn.execute(
            "UPDATE documents SET search_version_id = %s WHERE tenant_id = %s AND id = %s",
            (version, tenant_id, doc),
        )

    return run


def _unpublish_version(tenant_id: str, version: uuid.UUID) -> Statement:
    def run(conn: psycopg.Connection[Any]) -> None:
        conn.execute(
            "UPDATE document_versions SET active_index_generation_id = NULL "
            "WHERE tenant_id = %s AND id = %s",
            (tenant_id, version),
        )

    return run


def _commit_into(conn: psycopg.Connection[Any], outcomes: Outcomes, key: str) -> None:
    """Commit and record the error (if any). The connection is always closed."""
    try:
        conn.commit()
        outcomes[key] = None
    except Exception as exc:  # the deferred check raises here
        outcomes[key] = exc
    finally:
        conn.close()


def _wait_until_blocked_or_done(
    thread: threading.Thread, monitor: psycopg.Connection[Any], pid: int
) -> None:
    """Return once the thread has finished or its backend waits on a heavyweight lock."""
    deadline = time.monotonic() + WAIT_DEADLINE_SECONDS
    while thread.is_alive():
        row = monitor.execute(
            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()
        if row is not None and row[0] == "Lock":
            return
        if time.monotonic() > deadline:
            raise AssertionError("second transaction neither finished nor blocked on a lock")
        thread.join(timeout=0.02)


def _race_once(target: DatabaseTarget, order: str) -> None:
    tenant_id, doc, version = _seed_published_version(target)
    pointer = _set_search_pointer(tenant_id, doc, version)
    unpublish = _unpublish_version(tenant_id, version)
    statements = {"pointer": pointer, "unpublish": unpublish}
    first_name, second_name = order.split("_then_")

    first = psycopg.connect(target.runtime_dsn, connect_timeout=10)
    second = psycopg.connect(target.runtime_dsn, connect_timeout=10)
    monitor = psycopg.connect(target.migrator_dsn, autocommit=True, connect_timeout=10)
    outcomes: Outcomes = {}
    try:
        # First transaction: its own write, then its deferred checks run now, uncommitted.
        statements[first_name](first)
        first.execute("SET CONSTRAINTS ALL IMMEDIATE")
        # Second transaction: its write, then COMMIT in a thread (its checks run there).
        statements[second_name](second)
        second_pid = second.info.backend_pid
        thread = threading.Thread(target=_commit_into, args=(second, outcomes, "second"))
        thread.start()
        _wait_until_blocked_or_done(thread, monitor, second_pid)
        _commit_into(first, outcomes, "first")
        thread.join(timeout=WAIT_DEADLINE_SECONDS)
        assert not thread.is_alive(), "second commit did not return"
    finally:
        monitor.close()
        for conn in (first, second):
            if not conn.closed:
                conn.close()

    failures = [exc for exc in outcomes.values() if exc is not None]
    both_committed = not failures
    with psycopg.connect(target.migrator_dsn, autocommit=True, connect_timeout=10) as check:
        dangling = check.execute(
            "SELECT count(*) FROM documents d "
            "JOIN document_versions v ON v.tenant_id = d.tenant_id AND v.id = d.search_version_id "
            "LEFT JOIN index_generations g ON g.tenant_id = v.tenant_id "
            "AND g.id = v.active_index_generation_id AND g.status = 'READY' "
            "WHERE d.tenant_id = %s AND d.id = %s AND g.id IS NULL",
            (tenant_id, doc),
        ).fetchone()
    assert dangling is not None
    # Skew evidence: both commits succeeded and a document points at a version that has no READY
    # active generation. The second assertion covers the state even when one commit failed.
    assert not both_committed, (
        f"write skew ({order}): both commits succeeded; document {doc} points at version "
        f"{version} with no READY active generation (outcomes: {outcomes!r})"
    )
    assert dangling[0] == 0, f"committed state is inconsistent ({order}): {dangling[0]} rows"
    assert all(isinstance(exc, IntegrityConstraintViolation) for exc in failures), outcomes


@pytest.mark.parametrize("order", ["pointer_then_unpublish", "unpublish_then_pointer"])
def test_pointer_and_unpublish_cannot_both_commit(migrated_db: DatabaseTarget, order: str) -> None:
    for iteration in range(ITERATIONS):
        try:
            _race_once(migrated_db, order)
        except AssertionError as exc:
            raise AssertionError(f"iteration {iteration}: {exc}") from exc
