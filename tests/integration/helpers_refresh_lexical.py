"""Shared helpers of the S11-014e3 REFRESH_LEXICAL tests (moved in S11-017b).

_stage_legacy no longer takes the test's monkeypatch fixture: it patches in its own context.
"""

from __future__ import annotations

import hashlib
import math
import random
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO
from uuid import UUID

import pytest
from sqlalchemy import text

from dkms.adapters.db.repositories import indexing as indexing_repository
from dkms.adapters.db.repositories.indexing import IndexingRepository, language_config_for
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.application.indexing_service import IndexingService
from dkms.application.job_queue import JobQueue
from dkms.application.publication_service import (
    PublicationService,
)
from dkms.application.refresh_lexical_service import (
    RefreshLexicalService,
)
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain.jobs import JobKind, JobLease
from dkms.ports.object_store import ObjectStore
from dkms.worker.dispatch import KindDispatchHandler
from dkms.worker.pause_seam import NoPause
from dkms.worker.refresh_lexical import RefreshLexicalHandler
from dkms.worker.scheduler import Scheduler
from fixtures.tokenizers import WordTokenizer
from integration.helpers_indexing import (
    Doc,
    Env,
    FakeEmbedder,
    RealTextParsingStep,
    Staged,
    db_engine,  # noqa: F401
)

REFRESH = "REFRESH_LEXICAL"


ALICE = "alice"


BODY_A = (
    "# Obra\n\n"
    "La edificación principal requiere licencia previa.\n\n"
    "El expediente GP-2026-0142 queda en trámite municipal.\n\n"
    "Las obras de retiro lateral respetan la ordenanza local."
)


BODY_B = (
    "# Ordenanza\n\n"
    "La ordenanza ZON-2024-001 regula los retiros laterales de la edificación.\n\n"
    "Ningun expediente de este documento figura en tramite."
)


LEGACY_INSERT_CHUNK_SQL = """
INSERT INTO chunks (
    id, tenant_id, document_id, document_version_id, index_generation_id, extraction_id,
    ordinal, content, content_hash, page_start, page_end, section_path,
    char_start, char_end, token_count, source_locator, language_config,
    search_vector, identifier_vector
) VALUES (
    :id, :tenant_id, :document_id, :version_id, :generation_id, :extraction_id,
    :ordinal, :content, :content_hash, :page_start, :page_end,
    CAST(:section_path AS jsonb),
    :char_start, :char_end, :token_count, CAST(:source_locator AS jsonb), :language_config,
    to_tsvector(CAST(:search_config AS regconfig), :content),
    to_tsvector('simple', :content)
)
"""


LEGACY_INSERT_GENERATION_SQL = """
INSERT INTO index_generations (
    id, tenant_id, document_id, document_version_id, job_id, claim_generation,
    pipeline_fingerprint, embedding_profile_id, status
) VALUES (
    :id, :tenant_id, :document_id, :version_id, :job_id, :claim_generation,
    :pipeline_fingerprint, :embedding_profile_id, 'BUILDING'
)
"""


def _unit_vector(text: str) -> list[float]:
    seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed)
    raw = [rng.uniform(-1.0, 1.0) for _ in range(1024)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


class VaryingEmbedder(FakeEmbedder):
    """Per-text unit vectors, same profile as the fake. Ordering checks only, not quality."""

    def embed_documents(self, texts: Any) -> list[list[float]]:
        return [_unit_vector(text) for text in texts]

    def embed_query(self, query: str) -> list[float]:
        return _unit_vector(query)


class _CountingStore:
    """Delegates to the real store and records every object call, to assert them exactly."""

    def __init__(self, inner: ObjectStore) -> None:
        self._inner = inner
        self.calls: list[tuple[str, str]] = []

    @contextmanager
    def open_stream(self, key: str) -> Iterator[BinaryIO]:
        self.calls.append(("open_stream", key))
        with self._inner.open_stream(key) as stream:
            yield stream

    def put_stream(self, key: str, stream: Any, **kwargs: Any) -> Any:
        self.calls.append(("put_stream", key))
        return self._inner.put_stream(key, stream, **kwargs)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        target = getattr(self._inner, name)

        def _record(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, str(args[0]) if args else ""))
            return target(*args, **kwargs)

        return _record


class _FaultyStore(_CountingStore):
    """Like the counting store, but the read or the write fails with the given error."""

    def __init__(
        self,
        inner: ObjectStore,
        *,
        read_error: Exception | None = None,
        write_error: Exception | None = None,
    ) -> None:
        super().__init__(inner)
        self._read_error = read_error
        self._write_error = write_error

    @contextmanager
    def open_stream(self, key: str) -> Iterator[BinaryIO]:
        self.calls.append(("open_stream", key))
        if self._read_error is not None:
            raise self._read_error
        with self._inner.open_stream(key) as stream:
            yield stream

    def put_stream(self, key: str, stream: Any, **kwargs: Any) -> Any:
        self.calls.append(("put_stream", key))
        if self._write_error is not None:
            raise self._write_error
        return self._inner.put_stream(key, stream, **kwargs)


def _indexing(env: Env, embedder: object) -> IndexingService:
    return IndexingService(
        env.uow,
        env.store,
        RealTextParsingStep(),
        TokenAwareChunker(WordTokenizer(), max_chunks=env.settings.max_chunks),
        embedder,  # type: ignore[arg-type]
        env.queue,
        env.settings,
        tokenizer_identity="fake-word-tokenizer-v1",
    )


def _stage_legacy(
    env: Env,
    doc: Doc,
    version: UUID,
    *,
    embedder: object | None = None,
) -> Staged:
    """Stage and publish one generation with the Stage 1 write shape.

    The Stage 1 SQL is patched in a MonkeyPatch context of this helper only. The context ends
    before publication, and it undoes exactly its own patches. It never calls ``undo()`` on a
    caller's MonkeyPatch, so a test's other patches and environment changes survive the call.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(indexing_repository, "_INSERT_GENERATION_SQL", LEGACY_INSERT_GENERATION_SQL)
        patch.setattr(indexing_repository, "_INSERT_CHUNK_SQL", LEGACY_INSERT_CHUNK_SQL)
        patch.setattr(indexing_repository, "lexical_config_for", language_config_for)
        patch.setattr(indexing_repository, "identifier_rows_for_batch", lambda **_: [])
        job = env.add_job(doc, version)
        lease = env.queue.claim("w-legacy", lease_seconds=300)
        assert lease is not None and lease.job_id == job
        receipt = _indexing(env, embedder or VaryingEmbedder()).stage(lease, lambda: False)
    staged = Staged(job, lease, receipt)
    env.publish(staged)
    return staged


def _add_document(env: Env, tenant: str, body: str, *, title: str = "Expediente") -> Doc:
    doc = env.new_document(tenant=tenant, owner=ALICE, title=title)
    env.add_version(doc, data=body.encode("utf-8"))
    return doc


def _version_of(doc: Doc) -> UUID:
    return doc.versions[-1]


def _active(env: Env, version: UUID) -> UUID:
    active = env.version(version)[1]
    assert active is not None
    return active


class _RetryNowQueue(JobQueue):
    """A queue whose retries are due at once: the backoff has a lower limit, so move the time."""

    def __init__(self, unit_of_work: UnitOfWork) -> None:
        super().__init__(unit_of_work)
        self._test_uow = unit_of_work

    def fail(self, lease: JobLease, *, code: str, retryable: bool) -> None:
        super().fail(lease, code=code, retryable=retryable)
        with self._test_uow.transaction() as session:
            session.execute(
                text(
                    "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() "
                    "WHERE id = :id AND status = 'RETRY_WAIT'"
                ),
                {"id": lease.job_id},
            )


def _queue(env: Env, *, retry_now: bool = False) -> JobQueue:
    """The environment queue, or one whose retries are due at once."""
    if not retry_now:
        return env.queue
    return _RetryNowQueue(env.uow)


def _handler(
    env: Env,
    *,
    queue: JobQueue | None = None,
    repository_factory: Callable[..., IndexingRepository] = IndexingRepository,
    batch_size: int = 100,
    pause: Any = None,
    service_wrapper: Callable[[RefreshLexicalService], Any] | None = None,
    store: Any = None,
) -> RefreshLexicalHandler:
    q = queue if queue is not None else env.queue
    service: Any = RefreshLexicalService(
        env.uow,
        q,
        env.settings,
        store if store is not None else env.store,
        repository_factory=repository_factory,
        batch_size=batch_size,
    )
    if service_wrapper is not None:
        service = service_wrapper(service)
    return RefreshLexicalHandler(
        service,
        q,
        publication=PublicationService(env.uow),
        pause=pause if pause is not None else NoPause(),
    )


def _run_once(queue: JobQueue, handler: RefreshLexicalHandler) -> bool:
    """One real scheduler cycle: claim, run the handler in its thread, record the outcome."""
    scheduler = Scheduler(
        queue,
        KindDispatchHandler({JobKind.REFRESH_LEXICAL: handler}),
        worker_id="w-refresh",
        lease_seconds=300,
        heartbeat_seconds=60.0,
        stop=threading.Event(),
        poll_seconds=0.01,
        supervise_tick_seconds=0.01,
    )
    return scheduler.run_once()
