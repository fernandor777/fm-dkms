"""S11-014e3: REFRESH_LEXICAL copy-generation path on real PostgreSQL (ADR-014, design 8.4).

A LEGACY populated generation is built the way Stage 1 built it: the pre-S11-014c chunk INSERT
(no search_vector_simple, legacy config vectors), no chunk_identifiers, and no lexical fingerprint
(NULL). The refresh then stages a copy for the same embedding profile and publishes it through
PublicationService with the source as the expected active generation. Checked here: the copied
rows, byte-equal vectors, zero embedder and object-store calls, search before and after, the
crash, lease-theft, guard and tenant-isolation paths, and the already-current path.

Fakes are the deterministic 1024-dim embedder and the word tokenizer, as in the other indexing
tests. The varying embedder gives each text its own unit vector, so semantic ranks are informative.
That proves the copy and ordering contracts, not retrieval quality.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import logging
import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4, uuid5

import psycopg
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.repositories.indexing import IndexingRepository
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.indexing.fake_tokenizer import FakeWordTokenizer
from dkms.adapters.storage.keys import derived_artifact_key, derived_generation_prefix
from dkms.application.job_queue import LeaseLost
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.application.publication_service import (
    GENERATION_MISMATCH,
    PublicationDenied,
    PublicationService,
)
from dkms.application.read_service import ReadService
from dkms.application.reconcile_service import GenerationReconciler
from dkms.application.refresh_lexical_service import (
    REFRESH_SOURCE_INVALID,
    RefreshedGeneration,
    RefreshLexicalService,
)
from dkms.application.search_service import SearchService
from dkms.domain.identifiers import normalize_identifier
from dkms.domain.identity import IdentityContext
from dkms.domain.jobs import JobLease
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore, StorageNotFound, StorageUnavailable
from dkms.worker.handlers import RetryableJobError, TerminalJobError
from dkms.worker.scheduler import Scheduler
from dkms.worker.wiring import build_pipeline
from integration.helpers_indexing import (
    Doc,
    Env,
    RealTextParsingStep,
    db_engine,  # noqa: F401
)
from integration.helpers_refresh_lexical import (
    ALICE,
    BODY_A,
    BODY_B,
    REFRESH,
    VaryingEmbedder,
    _active,
    _add_document,
    _CountingStore,
    _FaultyStore,
    _handler,
    _queue,
    _run_once,
    _stage_legacy,
    _version_of,
)

pytestmark = pytest.mark.integration


LONG_BODY = "# Expediente largo GP-2026-0142\n\n" + "\n\n".join(
    f"## Sección {i}\n\n" + " ".join(f"tramite{i}palabra{j}" for j in range(40)) for i in range(80)
)
KEYWORD_QUERIES = (
    "edificacion",
    "edificación",
    "licencia",
    "tramite",
    "trámite",
    "retiros",
    "GP 2026/0142",
    "gp-2026-0142",
    "GP20260142",
    "ZON-2024-001",
)
IDENTIFIER_QUERIES = ("GP 2026/0142", "gp-2026-0142", "GP20260142")
NEWLY_HIT_IDENTIFIER_QUERIES = ("GP 2026/0142", "GP20260142")

# Stage 1 INSERT text (before S11-014c): no search_vector_simple column, FTS in the chunk's own
# language config (search_config = language_config_for, patched by _stage_legacy). The same text
# as the S11-014d legacy test, so both suites build one legacy shape.
# Stage 1 generation INSERT: no lexical_fingerprint column, so the value is NULL (S11-014e1).


class _Forbidden:
    """Stands in for the object store and the embedder. Any call is recorded and fails."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Callable[..., None]:
        def _record(*_args: object, **_kwargs: object) -> None:
            self.calls.append(name)
            raise AssertionError(f"{name} must not be called by the refresh path")

        return _record


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


@pytest.fixture
def owner_dsn(db_engine: Engine, admin_dsn: str) -> str:  # noqa: F811
    """Owner DSN on this test's database. Used only to age a generation past the grace period."""
    return (
        make_url(admin_dsn)
        .set(database=db_engine.url.database)
        .render_as_string(hide_password=False)
    )


# -- helpers ----------------------------------------------------------------------------------


def _identity(tenant: str) -> IdentityContext:
    return IdentityContext(tenant_id=tenant, user_id=ALICE, roles=frozenset(), request_id="e3")


def _command(query: str, *, mode: str = "keyword") -> SearchCommand:
    return SearchCommand(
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


def _chunk_rows(env: Env, generation_id: UUID) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in env.rows(
            "SELECT ordinal, content, content_hash, page_start, page_end, "
            "CAST(section_path AS text), char_start, char_end, token_count, "
            "CAST(source_locator AS text), language_config "
            "FROM chunks WHERE index_generation_id = :g ORDER BY ordinal",
            {"g": generation_id},
        )
    ]


def _vector_rows(env: Env, generation_id: UUID) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in env.rows(
            "SELECT c.ordinal, encode(vector_send(e.embedding), 'hex'), e.content_hash, "
            "e.embedding_profile_id FROM chunk_embeddings e "
            "JOIN chunks c ON c.tenant_id = e.tenant_id AND c.id = e.chunk_id "
            "WHERE c.index_generation_id = :g ORDER BY c.ordinal",
            {"g": generation_id},
        )
    ]


def _identifier_rows(env: Env, generation_id: UUID) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in env.rows(
            "SELECT c.ordinal, ci.identifier_kind, ci.identifier_norm FROM chunk_identifiers ci "
            "JOIN chunks c ON c.tenant_id = ci.tenant_id AND c.id = ci.chunk_id "
            "WHERE c.index_generation_id = :g ORDER BY c.ordinal, ci.identifier_kind, "
            "ci.identifier_norm",
            {"g": generation_id},
        )
    ]


def _lexical_state(env: Env, generation_id: UUID) -> tuple[int, int, int]:
    """(chunks, chunks with search_vector_simple, identifier rows) of one generation."""
    row = env.rows(
        "SELECT count(*), count(c.search_vector_simple), "
        "(SELECT count(*) FROM chunk_identifiers ci JOIN chunks x "
        "  ON x.tenant_id = ci.tenant_id AND x.id = ci.chunk_id "
        "  WHERE x.index_generation_id = :g) "
        "FROM chunks c WHERE c.index_generation_id = :g",
        {"g": generation_id},
    )[0]
    return (int(row[0]), int(row[1]), int(row[2]))


def _keyword_hits(
    env: Env, service: SearchService, identity: IdentityContext, query: str
) -> set[tuple[UUID, int]]:
    """(version_id, ordinal) of every keyword hit. Chunk IDs change on refresh, positions do not."""
    found: set[tuple[UUID, int]] = set()
    for hit in service.search(identity, _command(query)):
        found.add(_position(env, hit.chunk_id))
    return found


def _semantic_hits(
    env: Env, service: SearchService, identity: IdentityContext, query: str
) -> list[tuple[UUID, int, float]]:
    """(version_id, ordinal, score) of each hit in the order the service returns them."""
    ranked: list[tuple[UUID, int, float]] = []
    for hit in service.search(identity, _command(query, mode="semantic")):
        version_id, ordinal = _position(env, hit.chunk_id)
        ranked.append((version_id, ordinal, float(hit.score)))
    return ranked


def _position(env: Env, chunk_id: UUID) -> tuple[UUID, int]:
    version_id, ordinal = env.rows(
        "SELECT document_version_id, ordinal FROM chunks WHERE id = :c", {"c": chunk_id}
    )[0]
    return (version_id, int(ordinal))


def _key_of(env: Env, generation_id: UUID) -> str:
    """The structured artifact key of a generation's extraction."""
    return str(
        env.scalar(
            "SELECT structured_json_object_key FROM extractions WHERE index_generation_id = :g",
            {"g": generation_id},
        )
    )


def _age_generation(owner_dsn: str, generation_id: UUID, interval: str = "2 hours") -> None:
    """Owner-only: move created_at back past the grace period (the update trigger is disabled)."""
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        conn.execute(
            "ALTER TABLE index_generations DISABLE TRIGGER trg_index_generations_guard_update"
        )
        try:
            conn.execute(
                "UPDATE index_generations SET created_at = clock_timestamp() - %s::interval"
                " WHERE id = %s",
                (interval, generation_id),
            )
        finally:
            conn.execute(
                "ALTER TABLE index_generations ENABLE TRIGGER trg_index_generations_guard_update"
            )


def _generations_of(env: Env, version: UUID) -> int:
    return int(
        env.scalar(
            "SELECT count(*) FROM index_generations WHERE document_version_id = :v",
            {"v": version},
        )
    )


def _failed_generations(env: Env, version: UUID) -> list[UUID]:
    return [
        row[0]
        for row in env.rows(
            "SELECT id FROM index_generations WHERE document_version_id = :v AND status = 'FAILED'",
            {"v": version},
        )
    ]


def _two_documents_one_legacy(env: Env, tenant: str) -> tuple[Doc, Doc]:
    """Document A is legacy and is refreshed below. Document B is current and must not change."""
    doc_a = _add_document(env, tenant, BODY_A, title="Obra")
    _stage_legacy(env, doc_a, _version_of(doc_a))
    doc_b = _add_document(env, tenant, BODY_B, title="Ordenanza")
    env.publish(env.stage_version(doc_b, _version_of(doc_b)))
    return doc_a, doc_b


# -- the copy: content, vectors, lexical rows, publication -----------------------------------


def test_refresh_copies_chunks_and_vectors_and_publishes_a_new_active_generation(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    chunk_count = staged.receipt.expected_chunk_count

    # The legacy shape: no lexical fingerprint, no search_vector_simple, no identifier rows.
    assert env.scalar(
        "SELECT lexical_fingerprint IS NULL FROM index_generations WHERE id = :g", {"g": source}
    )
    assert _lexical_state(env, source) == (chunk_count, 0, 0)
    source_chunks = _chunk_rows(env, source)
    source_vectors = _vector_rows(env, source)
    assert len(source_vectors) == chunk_count == len(source_chunks)

    job = env.add_job(doc, version, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True

    assert env.job(job) == ("SUCCEEDED", None, None)
    new = _active(env, version)
    assert new != source
    # The source is READY and no longer active. Its rows are untouched.
    assert env.generation(source) == ("READY", chunk_count, True)
    assert env.version(version)[0] == "READY"
    assert env.pointers(doc)[0] == version
    assert _chunk_rows(env, source) == source_chunks

    # The new generation: READY, the current lexical identity, the same profile, COMPLETE status.
    assert env.generation(new) == ("READY", chunk_count, True)
    current = compute_lexical_fingerprint(env.settings)
    assert (
        env.scalar("SELECT lexical_fingerprint FROM index_generations WHERE id = :g", {"g": new})
        == current
    )
    assert env.scalar(
        "SELECT embedding_profile_id FROM index_generations WHERE id = :g", {"g": new}
    ) == env.scalar(
        "SELECT embedding_profile_id FROM index_generations WHERE id = :g", {"g": source}
    )
    assert env.rows(
        "SELECT state, embedding_count FROM generation_embedding_status "
        "WHERE index_generation_id = :g",
        {"g": new},
    ) == [("COMPLETE", chunk_count)]

    # The extraction copied the parser fields. Its artifact key is its own, under the new prefix.
    extraction_fields = (
        "SELECT parser_id, parser_version, options_hash, structured_json_object_key, "
        "page_count, language_detected, status FROM extractions WHERE index_generation_id = :g"
    )
    copied = tuple(env.rows(extraction_fields, {"g": new})[0])
    original = tuple(env.rows(extraction_fields, {"g": source})[0])
    assert copied[:3] + copied[4:] == original[:3] + original[4:]
    assert copied[3] != original[3]
    assert copied[3].startswith(derived_generation_prefix(tenant, doc.document_id, version, new))

    # Chunks identical in ordinal, content, hash, locators, offsets and language config.
    assert _chunk_rows(env, new) == source_chunks
    # Every new chunk has its lexical vector, and the GP number has its identifier row.
    assert _lexical_state(env, new)[1] == chunk_count
    identifiers = _identifier_rows(env, new)
    assert any(kind == "PERMIT_CASE" and norm == "GP20260142" for _, kind, norm in identifiers)
    # Vectors are byte-identical to the source, with the source content hashes.
    assert _vector_rows(env, new) == _vector_rows(env, source)


def test_refresh_logs_job_ids_and_counts_but_no_content_titles_or_identifiers(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _stage_legacy(env, doc, version)
    env.add_job(doc, version, kind=REFRESH)
    caplog.clear()

    assert _run_once(env.queue, _handler(env)) is True

    assert "refresh job" in caplog.text
    for secret in ("edificación", "GP-2026-0142", "GP20260142", "GP 2026", "Expediente"):
        assert secret not in caplog.text, secret


def test_refresh_reads_the_source_artifact_once_writes_the_new_one_once_and_never_embeds(
    env: Env,
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    source_key = _key_of(env, source)
    job = env.add_job(doc, version, kind=REFRESH)

    store = _CountingStore(env.store)
    embedder = _Forbidden()
    components = build_pipeline(
        env.settings,
        unit_of_work=env.uow,
        queue=env.queue,
        object_store=store,  # type: ignore[arg-type]
        tokenizer=FakeWordTokenizer(),
        embedder=embedder,  # type: ignore[arg-type]
        parsing=RealTextParsingStep(),  # type: ignore[arg-type]
    )
    scheduler = Scheduler(
        env.queue,
        components.handler,
        worker_id="w-refresh",
        lease_seconds=300,
        heartbeat_seconds=60.0,
        stop=threading.Event(),
        poll_seconds=0.01,
        supervise_tick_seconds=0.01,
    )
    assert scheduler.run_once() is True

    assert env.job(job) == ("SUCCEEDED", None, None)
    new_key = _key_of(env, _active(env, version))
    # Exactly one read of the source artifact and one write of the new artifact, in that order.
    assert store.calls == [("open_stream", source_key), ("put_stream", new_key)]
    assert embedder.calls == []


# -- search before and after ----------------------------------------------------------------


def test_keyword_hits_after_refresh_are_a_superset_and_accent_and_identifier_queries_hit(
    env: Env,
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc_a, doc_b = _two_documents_one_legacy(env, tenant)
    version_a = _version_of(doc_a)
    version_b = _version_of(doc_b)
    identity = _identity(tenant)
    service = SearchService(build_sessionmaker(env.engine), embedder=None)

    before = {query: _keyword_hits(env, service, identity, query) for query in KEYWORD_QUERIES}
    env.add_job(doc_a, version_a, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True
    after = {query: _keyword_hits(env, service, identity, query) for query in KEYWORD_QUERIES}

    # Every hit before the refresh is still a hit after it, for the fixed query list.
    for query in KEYWORD_QUERIES:
        assert before[query] <= after[query], query
    # Accent folding: the unaccented word finds the accented text of the refreshed document.
    assert not any(version == version_a for version, _ in before["edificacion"])
    assert any(version == version_a for version, _ in after["edificacion"])
    # The current document B keeps its hit before and after.
    assert any(version == version_b for version, _ in after["retiros"])
    # Identifier variants of the permit number. The two forms with no legacy hit are newly hit.
    # The hyphenated form already hit through the Stage 1 identifier vector, and still hits.
    for query in IDENTIFIER_QUERIES:
        assert any(version == version_a for version, _ in after[query]), query
    for query in NEWLY_HIT_IDENTIFIER_QUERIES:
        assert not any(version == version_a for version, _ in before[query]), query


def test_semantic_ordering_after_refresh_matches_before_by_version_ordinal_and_score(
    env: Env,
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc_a, _doc_b = _two_documents_one_legacy(env, tenant)
    version_a = _version_of(doc_a)
    identity = _identity(tenant)
    service = SearchService(
        build_sessionmaker(env.engine),
        embedder=VaryingEmbedder(),  # type: ignore[arg-type]
    )
    query = str(
        env.scalar(
            "SELECT content FROM chunks WHERE document_version_id = :v AND ordinal = 0",
            {"v": version_a},
        )
    )

    before = _semantic_hits(env, service, identity, query)
    env.add_job(doc_a, version_a, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True
    after = _semantic_hits(env, service, identity, query)

    assert len(before) >= 2, "the ordering comparison needs several ranked hits"
    assert after == before
    assert before[0][0] == version_a  # the query is the chunk's own text: it ranks first


# -- batches and identifier placement -----------------------------------------------------


def test_multi_batch_refresh_copies_every_chunk_in_ordinal_order(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, LONG_BODY, title="Expediente largo")
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    chunk_count = staged.receipt.expected_chunk_count
    batch = 2
    assert chunk_count > 4 * batch, "the document must span several batches"

    env.add_job(doc, version, kind=REFRESH)
    assert _run_once(env.queue, _handler(env, batch_size=batch)) is True

    new = _active(env, version)
    assert new != source
    assert env.generation(new) == ("READY", chunk_count, True)
    assert [row[0] for row in _chunk_rows(env, new)] == list(range(chunk_count))
    assert _chunk_rows(env, new) == _chunk_rows(env, source)
    assert _vector_rows(env, new) == _vector_rows(env, source)
    # Chunk IDs follow the indexing scheme: uuid5 over the new extraction and the ordinal.
    extraction = env.scalar("SELECT id FROM extractions WHERE index_generation_id = :g", {"g": new})
    chunk_ids = [
        row[0]
        for row in env.rows(
            "SELECT id FROM chunks WHERE index_generation_id = :g ORDER BY ordinal", {"g": new}
        )
    ]
    assert chunk_ids == [uuid5(extraction, str(ordinal)) for ordinal in range(chunk_count)]
    # The title row sits on ordinal 0 only, normalized like the indexing path.
    titles = [row for row in _identifier_rows(env, new) if row[1] == "TITLE"]
    assert titles == [(0, "TITLE", normalize_identifier("Expediente largo"))]


# -- failure paths -------------------------------------------------------------------------


def _crashing_repository(after_copies: int) -> Callable[..., IndexingRepository]:
    """A repository whose copy step raises once ``after_copies`` batches have been copied."""
    remaining = {"left": after_copies}

    class _CrashingRepository(IndexingRepository):
        def copy_embeddings_batch(self, lease: JobLease, **kwargs: Any) -> int:
            if remaining["left"] == 0:
                raise RuntimeError("simulated worker crash during the copy")
            remaining["left"] -= 1
            return super().copy_embeddings_batch(lease, **kwargs)

    return lambda session: _CrashingRepository(session)


def test_worker_crash_mid_copy_keeps_the_active_generation_then_retry_publishes(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, LONG_BODY, title="Expediente largo")
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    chunk_count = staged.receipt.expected_chunk_count
    identity = _identity(tenant)
    service = SearchService(build_sessionmaker(env.engine), embedder=None)
    search_before = {q: _keyword_hits(env, service, identity, q) for q in KEYWORD_QUERIES}
    version_before = env.version(version)
    pointers_before = env.pointers(doc)
    source_chunks_before = _chunk_rows(env, source)
    queue = _queue(env, retry_now=True)
    job = env.add_job(doc, version, kind=REFRESH)

    crashing = _handler(env, queue=queue, batch_size=2, repository_factory=_crashing_repository(2))
    assert _run_once(queue, crashing) is True

    # The attempt failed and is retryable. The ACTIVE generation is exactly as before.
    status, _owner, code = env.job(job)
    assert (status, code) == ("RETRY_WAIT", "INTERNAL_ERROR")
    assert env.version(version) == version_before
    assert env.pointers(doc) == pointers_before
    assert _active(env, version) == source
    assert env.generation(source) == ("READY", chunk_count, True)
    assert _chunk_rows(env, source) == source_chunks_before
    for query in KEYWORD_QUERIES:
        assert _keyword_hits(env, service, identity, query) == search_before[query], query
    # The abandoned BUILDING generation is FAILED, with its extraction. Its two committed batches
    # of two chunks remain as staged rows; the third batch was rolled back.
    failed = _failed_generations(env, version)
    assert len(failed) == 1
    assert env.rows(
        "SELECT status FROM extractions WHERE index_generation_id = :g", {"g": failed[0]}
    ) == [("FAILED",)]
    assert _lexical_state(env, failed[0])[0] == 2 * 2

    # Retry: a fresh claim stages a new generation, which publishes.
    assert _run_once(queue, _handler(env, queue=queue, batch_size=2)) is True
    assert env.job(job)[0] == "SUCCEEDED"
    new = _active(env, version)
    assert new not in (source, failed[0])
    assert env.generation(new) == ("READY", chunk_count, True)
    assert env.generation(failed[0])[0] == "FAILED"
    assert env.generation(source)[0] == "READY"
    assert _chunk_rows(env, new) == source_chunks_before


def test_shutdown_between_batches_stops_the_copy_and_keeps_the_active_generation(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, LONG_BODY, title="Expediente largo")
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    job = env.add_job(doc, version, kind=REFRESH)
    lease = env.queue.claim("w-1", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    checks = {"n": 0}

    def shutdown_after_two_batches() -> bool:
        # The copy checks the stop flag before each batch: two batches run, the third is refused.
        checks["n"] += 1
        return checks["n"] > 2

    with pytest.raises(RetryableJobError) as caught:
        _handler(env, batch_size=2).handle(lease, shutdown_after_two_batches)

    assert caught.value.code == "JOB_INTERRUPTED"
    assert _active(env, version) == source
    assert env.generation(source)[0] == "READY"
    failed = _failed_generations(env, version)
    assert len(failed) == 1
    assert _lexical_state(env, failed[0])[0] == 2 * 2


def test_lease_stolen_before_publish_is_denied_and_the_active_generation_is_untouched(
    env: Env,
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    job = env.add_job(doc, version, kind=REFRESH)
    version_before = env.version(version)
    pointers_before = env.pointers(doc)
    source_chunks_before = _chunk_rows(env, source)

    class _Thief:
        """At the publish step another worker takes the job over with a newer claim."""

        def __init__(self) -> None:
            self.stolen = False

        def reached(self, point: str, should_stop: Callable[[], bool]) -> None:
            if point == "before_publish" and not self.stolen:
                self.stolen = True
                env.expire_lease(job)
                thief = env.queue.claim("w-thief", lease_seconds=300)
                assert thief is not None and thief.job_id == job

    lease = env.queue.claim("w-1", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    handler = _handler(env, pause=_Thief())

    with pytest.raises(RetryableJobError) as caught:
        handler.handle(lease, lambda: False)

    assert caught.value.code == "LEASE_LOST"
    assert env.version(version) == version_before
    assert env.pointers(doc) == pointers_before
    assert _active(env, version) == source
    assert env.generation(source) == ("READY", staged.receipt.expected_chunk_count, True)
    assert _chunk_rows(env, source) == source_chunks_before
    assert env.job(job)[1] == "w-thief"
    # Our own BUILDING generation was abandoned and nothing of it was published.
    failed = _failed_generations(env, version)
    assert len(failed) == 1
    assert (
        env.scalar(
            "SELECT count(*) FROM generation_embedding_status WHERE index_generation_id = :g",
            {"g": failed[0]},
        )
        == 0
    )


def test_publication_guard_denies_a_changed_active_generation_and_writes_nothing(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    env.add_job(doc, version, kind=REFRESH)
    lease = env.queue.claim("w-guard", lease_seconds=300)
    assert lease is not None
    refreshed = RefreshLexicalService(env.uow, env.queue, env.settings, env.store).stage(
        lease, lambda: False
    )
    assert refreshed is not None and refreshed.source_generation_id == source
    before = env.snapshot(tenant)

    with pytest.raises(PublicationDenied) as caught:
        PublicationService(env.uow).publish(
            lease, refreshed.receipt, expected_active_generation_id=uuid4()
        )

    assert caught.value.code == GENERATION_MISMATCH
    assert env.snapshot(tenant) == before
    assert _active(env, version) == source

    # The true source publishes. The refreshed generation becomes active and the source stays READY.
    result = PublicationService(env.uow).publish(
        lease, refreshed.receipt, expected_active_generation_id=source
    )
    assert result.promoted is False
    assert _active(env, version) == refreshed.receipt.generation_id
    assert env.generation(source)[0] == "READY"


def test_handler_maps_a_changed_source_to_refresh_source_changed_and_keeps_the_active_generation(
    env: Env,
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    staged = _stage_legacy(env, doc, version)
    source = staged.receipt.generation_id
    job = env.add_job(doc, version, kind=REFRESH)
    version_before = env.version(version)

    class _WrongSource:
        """The copy names a source that is no longer the active generation."""

        def __init__(self, inner: RefreshLexicalService) -> None:
            self._inner = inner

        def stage(
            self, lease: JobLease, should_stop: Callable[[], bool]
        ) -> RefreshedGeneration | None:
            refreshed = self._inner.stage(lease, should_stop)
            assert refreshed is not None
            return dataclasses.replace(refreshed, source_generation_id=uuid4())

        def abandon_generation(self, lease: JobLease, generation_id: UUID) -> None:
            self._inner.abandon_generation(lease, generation_id)

    handler = _handler(env, service_wrapper=_WrongSource)
    lease = env.queue.claim("w-1", lease_seconds=300)
    assert lease is not None and lease.job_id == job

    with pytest.raises(TerminalJobError) as caught:
        handler.handle(lease, lambda: False)

    assert caught.value.code == "REFRESH_SOURCE_CHANGED"
    assert caught.value.retryable is False
    assert env.version(version) == version_before
    assert _active(env, version) == source
    assert env.generation(source)[0] == "READY"
    assert len(_failed_generations(env, version)) == 1


# -- already current, lease loss and tenant isolation ---------------------------------------


def test_already_current_generation_completes_without_creating_a_generation(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    env.publish(env.stage_version(doc, version))
    active = _active(env, version)
    generations = _generations_of(env, version)
    chunks = env.scalar("SELECT count(*) FROM chunks WHERE tenant_id = :t", {"t": tenant})

    job = env.add_job(doc, version, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True

    assert env.job(job) == ("SUCCEEDED", None, None)
    assert _active(env, version) == active
    assert _generations_of(env, version) == generations
    assert env.scalar("SELECT count(*) FROM chunks WHERE tenant_id = :t", {"t": tenant}) == chunks


def test_lease_lost_at_the_first_fenced_step_writes_nothing(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    env.publish(env.stage_version(doc, version))
    generations = _generations_of(env, version)
    job = env.add_job(doc, version, kind=REFRESH)
    lease = env.queue.claim("w-1", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    env.expire_lease(job)
    assert env.queue.claim("w-2", lease_seconds=300) is not None

    with pytest.raises(LeaseLost):
        RefreshLexicalService(env.uow, env.queue, env.settings, env.store).stage(
            lease, lambda: False
        )

    assert _generations_of(env, version) == generations


def test_source_of_another_tenant_is_never_read(env: Env) -> None:
    tenant_a = f"tenant-a-{uuid4().hex[:8]}"
    tenant_b = f"tenant-b-{uuid4().hex[:8]}"
    doc_a = _add_document(env, tenant_a, BODY_A)
    _stage_legacy(env, doc_a, _version_of(doc_a))
    doc_b = _add_document(env, tenant_b, BODY_B)
    staged_b = _stage_legacy(env, doc_b, _version_of(doc_b))
    b_before = env.snapshot(tenant_b)

    captured: list[Any] = []

    def _capture(*args: Any) -> None:
        # before_cursor_execute: (conn, cursor, statement, parameters, context, executemany)
        captured.append(args[3])

    store = _CountingStore(env.store)
    event.listen(env.engine, "before_cursor_execute", _capture)
    try:
        env.add_job(doc_a, _version_of(doc_a), kind=REFRESH)
        assert _run_once(env.queue, _handler(env, store=store)) is True
    finally:
        event.remove(env.engine, "before_cursor_execute", _capture)

    seen = " ".join(str(parameters) for parameters in captured)
    assert captured, "the refresh must have run statements"
    assert tenant_b not in seen
    assert str(staged_b.receipt.generation_id) not in seen
    assert str(doc_b.versions[0]) not in seen
    # The object store sees only tenant A's keys: its hashed tenant segment never appears for B.
    tenant_b_segment = hashlib.sha256(tenant_b.encode("utf-8")).hexdigest()
    assert store.calls and all(tenant_b_segment not in key for _, key in store.calls)
    assert env.snapshot(tenant_b) == b_before


def test_forged_lease_naming_another_tenants_version_is_refused_without_reading_it(
    env: Env,
) -> None:
    tenant_a = f"tenant-a-{uuid4().hex[:8]}"
    tenant_b = f"tenant-b-{uuid4().hex[:8]}"
    doc_a = _add_document(env, tenant_a, BODY_A)
    _stage_legacy(env, doc_a, _version_of(doc_a))
    doc_b = _add_document(env, tenant_b, BODY_B)
    staged_b = _stage_legacy(env, doc_b, _version_of(doc_b))
    source_b = staged_b.receipt.generation_id

    env.add_job(doc_a, _version_of(doc_a), kind=REFRESH)
    lease = env.queue.claim("w-forge", lease_seconds=300)
    assert lease is not None
    forged = dataclasses.replace(lease, document_id=doc_b.document_id, version_id=doc_b.versions[0])

    with pytest.raises(TerminalJobError) as caught:
        RefreshLexicalService(env.uow, env.queue, env.settings, env.store).stage(
            forged, lambda: False
        )

    assert caught.value.code == REFRESH_SOURCE_INVALID
    assert _active(env, doc_b.versions[0]) == source_b
    assert env.generation(source_b)[0] == "READY"


# -- the extraction read of a refreshed version (documents a blocker) -------------------------


def _extraction_read(env: Env, doc: Doc, version: UUID, tenant: str) -> Any:
    reads = ReadService(build_sessionmaker(env.engine), env.store, env.settings)
    return reads.extraction(_identity(tenant), doc.document_id, version, after=None, limit=10)


def test_extraction_read_of_a_freshly_indexed_version_returns_its_blocks(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    env.publish(env.stage_version(doc, version))

    record = _extraction_read(env, doc, version, tenant)

    assert record.blocks.items


def test_extraction_read_of_a_refreshed_version_returns_the_same_blocks(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    before = _extraction_read(env, doc, version, tenant)
    env.add_job(doc, version, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True

    after = _extraction_read(env, doc, version, tenant)

    assert after.generation_id == _active(env, version) != source
    assert after.extraction_id != before.extraction_id
    assert after.blocks.items
    assert [block.text for block in after.blocks.items] == [
        block.text for block in before.blocks.items
    ]


def test_refreshed_extraction_has_its_own_key_under_the_new_generation(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    env.add_job(doc, version, kind=REFRESH)
    assert _run_once(env.queue, _handler(env)) is True
    new = _active(env, version)

    source_key = _key_of(env, source)
    new_key = _key_of(env, new)
    assert new_key != source_key
    assert new_key == derived_artifact_key(tenant, doc.document_id, version, new)
    assert new_key.startswith(derived_generation_prefix(tenant, doc.document_id, version, new))
    # Both artifacts exist: the source's is untouched and the refreshed one is its own copy.
    assert env.store.stat(source_key).key == source_key
    assert env.store.stat(new_key).key == new_key


def test_a_missing_source_artifact_refuses_the_refresh_and_creates_no_generation(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    env.store.delete(_key_of(env, source))
    job = env.add_job(doc, version, kind=REFRESH)
    generations = _generations_of(env, version)

    assert _run_once(env.queue, _handler(env)) is True

    assert env.job(job)[0::2] == ("DEAD", "REFRESH_SOURCE_INVALID")
    assert _generations_of(env, version) == generations
    assert _active(env, version) == source


def test_a_corrupt_source_artifact_refuses_the_refresh(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    key = _key_of(env, source)
    env.store.delete(key)
    data = b"{not an artifact"
    env.store.put_stream(
        key,
        io.BytesIO(data),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type="application/json",
    )
    job = env.add_job(doc, version, kind=REFRESH)
    generations = _generations_of(env, version)

    assert _run_once(env.queue, _handler(env)) is True

    assert env.job(job)[0::2] == ("DEAD", "REFRESH_SOURCE_INVALID")
    assert _generations_of(env, version) == generations
    assert _active(env, version) == source


def test_a_store_outage_reading_the_source_is_retryable_and_creates_nothing(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    job = env.add_job(doc, version, kind=REFRESH)
    generations = _generations_of(env, version)
    store = _FaultyStore(env.store, read_error=StorageUnavailable("store is down"))

    assert _run_once(env.queue, _handler(env, store=store)) is True

    assert env.job(job)[0::2] == ("RETRY_WAIT", "STORAGE_UNAVAILABLE")
    assert _generations_of(env, version) == generations
    assert _active(env, version) == source


def test_a_store_outage_writing_the_new_artifact_marks_the_generation_failed(env: Env) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    job = env.add_job(doc, version, kind=REFRESH)
    store = _FaultyStore(env.store, write_error=StorageUnavailable("write refused"))

    assert _run_once(env.queue, _handler(env, store=store)) is True

    assert env.job(job)[0::2] == ("RETRY_WAIT", "STORAGE_UNAVAILABLE")
    failed = _failed_generations(env, version)
    assert len(failed) == 1
    assert _active(env, version) == source
    assert env.generation(source)[0] == "READY"


def test_a_failed_claim_that_wrote_its_artifact_is_cleaned_by_the_reconciler(
    env: Env, owner_dsn: str
) -> None:
    """The orphan rule: an object under a FAILED generation's prefix is removed by the sweep."""
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, LONG_BODY, title="Expediente largo")
    version = _version_of(doc)
    source = _stage_legacy(env, doc, version).receipt.generation_id
    source_key = _key_of(env, source)
    queue = _queue(env, retry_now=True)
    job = env.add_job(doc, version, kind=REFRESH)

    crashing = _handler(env, queue=queue, batch_size=2, repository_factory=_crashing_repository(2))
    assert _run_once(queue, crashing) is True

    assert env.job(job)[0::2] == ("RETRY_WAIT", "INTERNAL_ERROR")
    failed = _failed_generations(env, version)
    assert len(failed) == 1
    orphan_key = _key_of(env, failed[0])
    assert env.store.stat(orphan_key).key == orphan_key  # written before the crash

    _age_generation(owner_dsn, failed[0])
    report = GenerationReconciler(
        build_sessionmaker(env.engine), env.store, grace=timedelta(hours=1)
    ).sweep_generations(apply=True)

    assert report.counts.errors == 0
    with pytest.raises(StorageNotFound):
        env.store.stat(orphan_key)
    assert env.store.stat(source_key).key == source_key
    assert _active(env, version) == source
    assert env.generation(source)[0] == "READY"
    assert env.generation(failed[0])[0] == "FAILED"
