"""Authorized search candidates and ranking (plan sections 2, 8.4; MVP-026).

Flow for ``SearchService.search``:

1. ``validate_search_command`` (no DB, no provider).
2. For semantic/hybrid only: embed the query OUTSIDE any DB transaction, with a bounded wait and a
   validated result (dimensions, finite values, unit norm). Keyword mode never calls the provider.
3. One ``search_read_transaction`` (REPEATABLE READ, READ ONLY): ``resolve_scope``, lexical
   candidates and identifier candidates (keyword/hybrid), then the active-profile check and exact
   cosine candidates (semantic/hybrid). All branches share the same snapshot and the same scope.
4. Pure ranking outside the transaction: keyword order (identifier and lexical branches fused by
   RRF with ``w_id``), cosine order, or three-branch RRF (hybrid, S11-014d).

``select_candidates`` takes an OPEN session so MVP-027 can hydrate under the same snapshot. There is
no hidden fallback between modes, no cache and no fake vector in this module.
"""

from __future__ import annotations

import logging
import math
import queue
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Final, cast
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.currency import add_currency, currency_from_mapping
from dkms.adapters.db.models import ChunkRow, DocumentRow, DocumentVersionRow
from dkms.adapters.db.postgres_search import (
    IDENTIFIER_CANDIDATE_LIMIT,
    KEYWORD_CANDIDATE_LIMIT,
    IdentifierCandidate,
    KeywordCandidate,
    identifier_candidates,
    keyword_candidates,
)
from dkms.adapters.db.postgres_vector import (
    VECTOR_CANDIDATE_LIMIT,
    VectorCandidate,
    count_other_profile_generations,
    load_active_profile,
    vector_candidates,
)
from dkms.adapters.db.scope import (
    ScopeNotFound,
    SearchScope,
    hydrate_chunks_stmt,
    resolve_scope,
    search_read_transaction,
)
from dkms.adapters.embeddings.bge_m3 import EMBEDDING_DIMENSIONS, NORM_TOLERANCE
from dkms.application.audit_recorder import AuditRecorder
from dkms.application.tenant_calendar import TenantCalendar
from dkms.domain import JsonValue, ValidationError, audit
from dkms.domain.audit import query_hash
from dkms.domain.currency import CurrencyBlock, effective_as_of
from dkms.domain.fusion import (
    DEFAULT_IDENTIFIER_WEIGHT,
    DEFAULT_KEYWORD_WEIGHT,
    DEFAULT_VECTOR_WEIGHT,
    fuse_rrf,
    validate_branch_weight,
)
from dkms.domain.identifiers import EXTRACTION_KINDS, IdentifierKind
from dkms.domain.identity import IdentityContext
from dkms.domain.search import ScoreType, SearchCommand, SearchMode, validate_search_command
from dkms.ports.embeddings import (
    EmbeddingError,
    EmbeddingInputError,
    EmbeddingProvider,
    EmbeddingUnavailable,
    check_profile_matches,
)
from dkms.telemetry.metrics import SEARCH_FAILURES_TOTAL, SEARCH_LATENCY_SECONDS

__all__ = [
    "CandidateSet",
    "CitedChunk",
    "InvalidQueryVector",
    "SearchHit",
    "SearchService",
    "fuse_candidates",
    "select_candidates",
    "validate_query_vector",
]

# Mirrors ``Settings.embedding_query_timeout_seconds`` (the provider's own query wait).
DEFAULT_PROVIDER_QUERY_TIMEOUT_SECONDS: Final = 10.0
# Extra time the service waits beyond the provider's query timeout, so the provider's own
# ``EmbeddingUnavailable`` (lock busy) arrives before the service's generic timeout fires.
EMBEDDING_TIMEOUT_MARGIN_SECONDS: Final = 1.0
DEFAULT_EMBEDDING_MAX_INFLIGHT: Final = 2


def service_embedding_timeout(provider_query_timeout_seconds: float) -> float:
    """Service wait for one query embedding: the provider's query timeout plus a small margin.

    Derived, never a second independent constant: callers pass the provider timeout from settings.
    The service timeout is therefore always strictly greater than the provider timeout.
    """
    if provider_query_timeout_seconds <= 0:
        raise ValueError("provider query timeout must be positive")
    return provider_query_timeout_seconds + EMBEDDING_TIMEOUT_MARGIN_SECONDS


DEFAULT_EMBEDDING_TIMEOUT_SECONDS: Final = service_embedding_timeout(
    DEFAULT_PROVIDER_QUERY_TIMEOUT_SECONDS
)


class InvalidQueryVector(EmbeddingError):
    """The provider returned a query vector that violates the 1024-dim unit-norm contract."""


@dataclass(frozen=True)
class SearchHit:
    """One ranked chunk. ``score`` is always named by ``score_type``; never a bare score."""

    chunk_id: UUID
    rank: int  # 1-based final position
    score_type: ScoreType
    score: float


@dataclass(frozen=True)
class CandidateSet:
    """Candidates from one snapshot. Every list is already ordered and scope-filtered.

    ``identifier`` (S11-014d) holds exact identifier matches first, then trigram fallbacks.
    """

    scope: SearchScope
    keyword: tuple[KeywordCandidate, ...] = field(default=())
    vector: tuple[VectorCandidate, ...] = field(default=())
    identifier: tuple[IdentifierCandidate, ...] = field(default=())


@dataclass(frozen=True)
class CitedChunk:
    """One ranked result hydrated under the same snapshot and scope as its candidates (MVP-027).

    Every field is a plain value copied inside the transaction, so no ORM object outlives it.
    ``content`` is the chunk's canonical text; the API derives the snippet from it.
    """

    rank: int  # 1-based, contiguous in the final order
    score_type: ScoreType
    score: float
    chunk_id: UUID
    document_id: UUID
    version_id: UUID
    version_number: int
    extraction_id: UUID
    title: str
    content: str
    page_start: int | None
    page_end: int | None
    section_path: tuple[str, ...]
    source_locator: dict[str, JsonValue]
    # S11-015b: the currency block of this hit, fetched in the same hydration statement.
    currency: CurrencyBlock


def validate_query_vector(
    vector: Sequence[float], *, dimensions: int = EMBEDDING_DIMENSIONS
) -> tuple[float, ...]:
    """Return the vector as floats, or raise ``InvalidQueryVector``. Nothing is repaired."""
    try:
        values = tuple(float(x) for x in vector)
    except (TypeError, ValueError) as exc:
        raise InvalidQueryVector("query embedding is not a numeric vector") from exc
    if len(values) != dimensions:
        raise InvalidQueryVector(
            f"query embedding has {len(values)} dimensions, expected {dimensions}"
        )
    if not all(math.isfinite(x) for x in values):
        raise InvalidQueryVector("query embedding contains non-finite values")
    norm = math.sqrt(sum(x * x for x in values))
    if norm == 0.0 or abs(norm - 1.0) > NORM_TOLERANCE:
        raise InvalidQueryVector("query embedding is not unit-normalized")
    return values


def select_candidates(
    session: Session,
    identity: IdentityContext,
    command: SearchCommand,
    *,
    provider: EmbeddingProvider | None,
    query_vector: Sequence[float] | None,
    identifier_kinds: Collection[IdentifierKind] = EXTRACTION_KINDS,
) -> CandidateSet:
    """Authorize and select the branches on an OPEN REPEATABLE READ READ ONLY session.

    Keyword mode uses the lexical and identifier branches and never touches ``provider``. Semantic
    and hybrid need ``provider`` (its identity must match the tenant's active profile) and a
    validated ``query_vector`` computed before the transaction. Hybrid adds the identifier branch
    to the lexical and vector branches; semantic uses the vector branch alone. Mode never changes
    silently.
    """
    scope = resolve_scope(session, identity, command, command.version_scope)
    mode = SearchMode(command.mode)

    keyword: tuple[KeywordCandidate, ...] = ()
    identifier: tuple[IdentifierCandidate, ...] = ()
    if mode in (SearchMode.KEYWORD, SearchMode.HYBRID):
        keyword = tuple(
            keyword_candidates(session, scope, command.query, limit=KEYWORD_CANDIDATE_LIMIT)
        )
        identifier = tuple(
            identifier_candidates(
                session,
                scope,
                command.query,
                kinds=identifier_kinds,
                limit=IDENTIFIER_CANDIDATE_LIMIT,
            )
        )

    vector: tuple[VectorCandidate, ...] = ()
    if mode in (SearchMode.SEMANTIC, SearchMode.HYBRID):
        if provider is None or query_vector is None:
            raise EmbeddingUnavailable("semantic search has no embedding provider")
        profile_id, profile_values = load_active_profile(session, identity.tenant_id)
        check_profile_matches(provider, profile_values)
        vector = tuple(
            vector_candidates(
                session,
                scope,
                query_vector,
                embedding_profile_id=profile_id,
                limit=VECTOR_CANDIDATE_LIMIT,
            )
        )
        # Generations built under another profile are excluded from the vector branch only (they
        # stay keyword-searchable). Count them in the same snapshot; log the integer only.
        excluded = count_other_profile_generations(session, scope, embedding_profile_id=profile_id)
        if excluded > 0:
            logger.warning(
                "vector search excluded %d READY generation(s) built under a non-active "
                "embedding profile",
                excluded,
            )
    return CandidateSet(scope=scope, keyword=keyword, vector=vector, identifier=identifier)


def fuse_candidates(
    mode: str,
    candidates: CandidateSet,
    *,
    limit: int,
    identifier_weight: float = DEFAULT_IDENTIFIER_WEIGHT,
) -> list[SearchHit]:
    """Rank candidates for the requested mode and apply the user limit last.

    Keyword mode orders the identifier and lexical branches by RRF (``w_id`` boosts identifiers),
    but keeps ``keyword_rank`` as the score type. Its score is the chunk's lexical ``ts_rank_cd``,
    or 0.0 for a chunk matched only by its identifier. Hybrid is the three-branch RRF with
    ``score_type`` ``rrf``. Semantic is the cosine order and is not changed.
    """
    selected = SearchMode(mode)
    if selected is SearchMode.SEMANTIC:
        return [
            SearchHit(c.chunk_id, rank, ScoreType.COSINE_SIMILARITY, c.cosine_similarity)
            for rank, c in enumerate(candidates.vector[:limit], start=1)
        ]
    identifier_ids = [c.chunk_id for c in candidates.identifier]
    if selected is SearchMode.KEYWORD:
        fused_keyword = fuse_rrf(
            [c.chunk_id for c in candidates.keyword],
            [],
            limit=limit,
            identifier_ids=identifier_ids,
            keyword_weight=DEFAULT_KEYWORD_WEIGHT,
            identifier_weight=identifier_weight,
        )
        lexical_by_id = {c.chunk_id: c for c in candidates.keyword}
        return [
            SearchHit(
                item.chunk_id,
                rank,
                ScoreType.KEYWORD_RANK,
                lexical_by_id[item.chunk_id].keyword_score
                if item.chunk_id in lexical_by_id
                else 0.0,
            )
            for rank, item in enumerate(fused_keyword, start=1)
        ]
    fused = fuse_rrf(
        [c.chunk_id for c in candidates.keyword],
        [c.chunk_id for c in candidates.vector],
        limit=limit,
        identifier_ids=identifier_ids,
        keyword_weight=DEFAULT_KEYWORD_WEIGHT,
        vector_weight=DEFAULT_VECTOR_WEIGHT,
        identifier_weight=identifier_weight,
    )
    return [
        SearchHit(item.chunk_id, rank, ScoreType.RRF, item.score)
        for rank, item in enumerate(fused, start=1)
    ]


QUERY_EMBEDDING_FAILED_MESSAGE: Final = "query embedding failed"
QUERY_EMBEDDING_BUSY_MESSAGE: Final = "query embedding capacity is busy; retry later"

logger = logging.getLogger("dkms.application.search")

_warned_missing_audit_key = False
_warned_lock = threading.Lock()


def _warn_missing_audit_key_once() -> None:
    """One WARNING per process when no audit hash key is configured (search rows lack a hash)."""
    global _warned_missing_audit_key
    with _warned_lock:
        if _warned_missing_audit_key:
            return
        _warned_missing_audit_key = True
    logger.warning("DKMS_AUDIT_HASH_KEY is not set: SEARCH_EXECUTED audit rows carry no query_hash")


def _failure_class(exc: Exception) -> tuple[str, str, str | None]:
    """``(outcome, outcome_code, failure_reason)`` for a search that raised.

    The reason is one of the closed ``dkms_search_failures_total`` values, or None for a scope
    denial (audited as DENIED, not counted as a failure).
    """
    if isinstance(exc, ScopeNotFound):
        return audit.DENIED, "NOT_FOUND", None
    if isinstance(exc, EmbeddingInputError):
        return audit.FAILURE, "VALIDATION_ERROR", "invalid"
    if isinstance(exc, ValidationError):
        return audit.FAILURE, "VALIDATION_ERROR", "invalid"
    if isinstance(exc, EmbeddingError):
        return audit.FAILURE, "EMBEDDING_UNAVAILABLE", "embedding_unavailable"
    return audit.FAILURE, "INTERNAL_ERROR", "internal"


_MODE_VALUES: Final = frozenset(mode.value for mode in SearchMode)
_COUNT_KEYS: Final = ("collection_ids", "document_types", "reference", "version_ids")


def _list_len(value: object) -> int:
    return len(value) if isinstance(value, list) else 0


def _filter_counts(command: SearchCommand) -> dict[str, int]:
    """Integer counts of each filter, never the filter values themselves."""
    filters = command.filters
    return {
        "collection_ids": len(filters.collection_ids or ()),
        "document_types": len(filters.document_types),
        "reference": 1 if filters.reference_type is not None else 0,
        "version_ids": len(filters.version_ids),
    }


class _QueryEmbedding:
    """Outcome slot shared between the requester and its embedding job."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.vector: list[float] | None = None
        self.error: Exception | None = None


class _QueryEmbeddingPool:
    """Bounded, shared runner for query embedding calls (one per ``SearchService``).

    At most ``max_inflight`` calls are admitted at once; a call beyond that fails at once with
    ``EmbeddingUnavailable``. A call keeps its slot until the provider call really returns or
    raises, not when its requester stops waiting, so abandoned calls keep counting until they end.

    Workers are daemon threads, started lazily, never more than ``max_inflight`` alive, and reused.
    ``ThreadPoolExecutor`` is deliberately not used: its workers are joined at interpreter exit,
    so a call blocked on a cold model load could hang shutdown. Daemon workers never block exit.
    """

    def __init__(self, max_inflight: int) -> None:
        if max_inflight < 1:
            raise ValueError("embedding_max_inflight must be at least 1")
        self._max = max_inflight
        self._lock = threading.Lock()
        self._jobs: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._inflight = 0  # admitted and not yet released (queued or running)
        self._workers = 0  # live worker threads

    @property
    def max_inflight(self) -> int:
        return self._max

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def submit(self, job: Callable[[], None]) -> None:
        """Admit ``job`` or raise ``EmbeddingUnavailable`` immediately when every slot is busy."""
        with self._lock:
            if self._inflight >= self._max:
                raise EmbeddingUnavailable(QUERY_EMBEDDING_BUSY_MESSAGE)
            self._inflight += 1
            self._jobs.put(job)
            self._ensure_workers_locked()

    def release(self) -> None:
        """Free one slot. Called by the job itself when the provider call has ended."""
        with self._lock:
            self._inflight -= 1

    def _ensure_workers_locked(self) -> None:
        if self._workers < self._inflight:
            self._workers += 1
            threading.Thread(target=self._work, name="dkms-query-embed", daemon=True).start()

    def _work(self) -> None:
        try:
            while True:
                job = self._jobs.get()
                job()
        finally:
            # Reached only when a BaseException ends this worker. Replace it if work is queued.
            with self._lock:
                self._workers -= 1
                self._ensure_workers_locked()


class SearchService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        embedder: EmbeddingProvider | None,
        embedding_timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
        embedding_max_inflight: int = DEFAULT_EMBEDDING_MAX_INFLIGHT,
        audit_hash_key: bytes | None = None,
        identifier_kinds: Collection[IdentifierKind] = EXTRACTION_KINDS,
        identifier_weight: float = DEFAULT_IDENTIFIER_WEIGHT,
        calendar: TenantCalendar | None = None,
    ) -> None:
        """``embedding_timeout_seconds`` is the SERVICE wait; build it with
        :func:`service_embedding_timeout` from the provider's query timeout so it always exceeds it.

        ``audit_hash_key`` keys the query hash in SEARCH_EXECUTED rows. Without it those rows carry
        no hash (one WARNING per process).

        ``identifier_kinds`` are the enabled kinds (``DKMS_IDENTIFIER_PATTERNS``) used to read
        identifiers from the query. ``identifier_weight`` is ``w_id`` of the RRF (setting
        ``DKMS_SEARCH_IDENTIFIER_WEIGHT``, default 2.0). Both come from ``api/services.py``.
        """
        if embedding_timeout_seconds <= 0:
            raise ValueError("embedding_timeout_seconds must be positive")
        self._identifier_weight = validate_branch_weight("identifier", identifier_weight)
        self._identifier_kinds = frozenset(identifier_kinds)
        # "Today" when a search gives no as_of (S11-015e). The API resolves it first (echoed).
        self._calendar = calendar if calendar is not None else TenantCalendar.utc()
        self._sessions = session_factory
        self._embedder = embedder
        self._timeout = embedding_timeout_seconds
        self._pool = _QueryEmbeddingPool(embedding_max_inflight)
        self._recorder = AuditRecorder(session_factory)
        self._audit_key = audit_hash_key
        if audit_hash_key is None:
            _warn_missing_audit_key_once()

    @property
    def embedding_timeout_seconds(self) -> float:
        return self._timeout

    @property
    def embedding_inflight(self) -> int:
        """Query embedding calls admitted and not yet finished (abandoned calls included)."""
        return self._pool.inflight

    @contextmanager
    def _ranked_snapshot(
        self, identity: IdentityContext, command: SearchCommand
    ) -> Generator[tuple[Session, CandidateSet, list[SearchHit]]]:
        """Validate, embed (outside any transaction), then select and fuse in one snapshot.

        Yields the open REPEATABLE READ session, the candidates and the fused hits. Both public
        entry points share this path, so validation, embedding, scope and ranking cannot diverge.
        """
        validate_search_command(command)
        query_vector = self._query_vector_for(command)  # no DB transaction is open here
        with search_read_transaction(self._sessions) as session:
            candidates = select_candidates(
                session,
                identity,
                command,
                provider=self._embedder,
                query_vector=query_vector,
                identifier_kinds=self._identifier_kinds,
            )
            hits = fuse_candidates(
                command.mode,
                candidates,
                limit=command.limit,
                identifier_weight=self._identifier_weight,
            )
            yield session, candidates, hits

    def search(self, identity: IdentityContext, command: SearchCommand) -> list[SearchHit]:
        """Ranked hits only (MVP-026 surface). The API uses :meth:`search_cited`."""
        with self._ranked_snapshot(identity, command) as (_, _, hits):
            return hits

    def search_cited(self, identity: IdentityContext, command: SearchCommand) -> list[CitedChunk]:
        """Authorize, select, fuse and hydrate in ONE REPEATABLE READ READ ONLY transaction.

        Hydration re-applies the same scope through ``hydrate_chunks_stmt``, so a chunk that left
        the scope between candidate selection and hydration cannot appear (it is dropped), and
        nothing else changes. The fused order is kept and each chunk appears once.

        Every call ends with one SEARCH_EXECUTED audit (its own short transaction, never raising),
        a latency observation and, on failure, a failure count. The reply is never changed by them.

        ``as_of`` is resolved first (``effective_as_of``: the request date, else ``valid_on``, else
        today in the tenant zone) and is the date of every hit's ``validity_status``.
        """
        started = time.perf_counter()
        try:
            as_of = effective_as_of(command.as_of, command.filters.valid_on, self._calendar.today())
            cited = self._search_cited(identity, replace(command, as_of=as_of), as_of)
        except Exception as exc:
            outcome, code, reason = _failure_class(exc)
            self._finish(identity, command, started, outcome, code, reason, result_count=0)
            raise
        self._finish(identity, command, started, audit.SUCCESS, "OK", None, result_count=len(cited))
        return cited

    def _finish(
        self,
        identity: IdentityContext,
        command: SearchCommand,
        started: float,
        outcome: str,
        code: str,
        reason: str | None,
        *,
        result_count: int,
    ) -> None:
        """Metrics and the SEARCH_EXECUTED audit for one request. Never raises."""
        elapsed = time.perf_counter() - started
        try:
            SEARCH_LATENCY_SECONDS.observe(elapsed, {"mode": command.mode})
        except ValueError:  # a mode outside the declared label set was rejected upstream
            pass
        if reason is not None:
            SEARCH_FAILURES_TOTAL.inc({"reason": reason})
        try:
            digest = (
                query_hash(self._audit_key, identity.tenant_id, command.query)
                if self._audit_key is not None
                else None
            )
        except Exception:
            digest = None
        self._recorder.record_search(
            identity,
            mode=command.mode,
            limit=command.limit,
            result_count=result_count,
            outcome=outcome,
            outcome_code=code,
            query_len=len(command.query),
            query_hash=digest,
            filter_counts=_filter_counts(command),
        )

    def record_invalid_request(self, identity: IdentityContext, body: Mapping[str, object]) -> None:
        """SEARCH_EXECUTED FAILURE (VALIDATION_ERROR) for a body rejected before the service (422).

        The route calls this when schema validation fails, so the raw body is only read defensively:
        the query is hashed or counted, never stored, and every other field is coerced to a safe
        value (unknown modes become ``invalid``). Never raises.
        """
        try:
            query = body.get("query")
            query_text = query if isinstance(query, str) else ""
            raw_mode = body.get("mode", SearchMode.HYBRID.value)
            mode = raw_mode if raw_mode in _MODE_VALUES else "invalid"
            raw_limit = body.get("limit")
            limit = (
                raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 0
            )
            filters = body.get("filters")
            filters = filters if isinstance(filters, Mapping) else {}
            counts = {
                "collection_ids": _list_len(filters.get("collection_ids")),
                "document_types": _list_len(filters.get("document_types")),
                "reference": 1 if filters.get("reference_type") else 0,
                "version_ids": _list_len(filters.get("version_ids")),
            }
            digest = (
                query_hash(self._audit_key, identity.tenant_id, query_text)
                if self._audit_key is not None
                else None
            )
        except Exception:
            digest = None
            mode, limit, query_text, counts = "invalid", 0, "", dict.fromkeys(_COUNT_KEYS, 0)
        SEARCH_FAILURES_TOTAL.inc({"reason": "invalid"})
        self._recorder.record_search(
            identity,
            mode=mode,
            limit=limit,
            result_count=0,
            outcome=audit.FAILURE,
            outcome_code="VALIDATION_ERROR",
            query_len=len(query_text),
            query_hash=digest,
            filter_counts=counts,
        )

    def _search_cited(
        self, identity: IdentityContext, command: SearchCommand, as_of: date
    ) -> list[CitedChunk]:
        with self._ranked_snapshot(identity, command) as (session, candidates, hits):
            if not hits:
                return []
            rows = session.execute(
                add_currency(
                    hydrate_chunks_stmt(candidates.scope, [h.chunk_id for h in hits]).add_columns(
                        DocumentRow.title, DocumentVersionRow.version_number
                    ),
                    candidates.scope.identity,
                )
            ).all()
            by_id = {row[0].id: row for row in rows}
            cited: list[CitedChunk] = []
            for hit in hits:
                row = by_id.get(hit.chunk_id)
                if row is None:  # outside the scope now: never returned
                    continue
                chunk: ChunkRow = row[0]
                cited.append(
                    CitedChunk(
                        rank=len(cited) + 1,
                        score_type=hit.score_type,
                        score=hit.score,
                        chunk_id=chunk.id,
                        document_id=chunk.document_id,
                        version_id=chunk.document_version_id,
                        version_number=int(row[2]),
                        extraction_id=chunk.extraction_id,
                        title=str(row[1]),
                        content=chunk.content,
                        page_start=chunk.page_start,
                        page_end=chunk.page_end,
                        section_path=tuple(chunk.section_path),
                        source_locator=cast("dict[str, JsonValue]", dict(chunk.source_locator)),
                        currency=currency_from_mapping(
                            chunk.document_version_id, row._mapping, as_of=as_of
                        ),
                    )
                )
            return cited

    def _query_vector_for(self, command: SearchCommand) -> tuple[float, ...] | None:
        if SearchMode(command.mode) is SearchMode.KEYWORD:
            return None
        if self._embedder is None:
            raise EmbeddingUnavailable("semantic search has no embedding provider")
        return self._embed_query(command.query)

    def _embed_query(self, query: str) -> tuple[float, ...]:
        provider = self._embedder
        if provider is None:  # pragma: no cover - guarded by search()
            raise EmbeddingUnavailable("semantic search has no embedding provider")
        slot = _QueryEmbedding()
        pool = self._pool

        def job() -> None:
            # Exception only: BaseException (KeyboardInterrupt, SystemExit) is never captured here.
            # The slot is released before the requester is woken, and also when a BaseException
            # ends this worker, so the in-flight count is exact even if the requester gave up.
            try:
                slot.vector = list(provider.embed_query(query))
            except Exception as exc:
                slot.error = exc
            finally:
                pool.release()
                slot.done.set()

        pool.submit(job)  # raises EmbeddingUnavailable at once when all slots are busy
        if not slot.done.wait(self._timeout):
            # The provider cannot be interrupted. The job keeps its slot until it really ends.
            raise EmbeddingUnavailable("query embedding timed out")
        if slot.error is not None:
            if isinstance(slot.error, EmbeddingError):
                raise slot.error
            # Any other provider failure (torch, OOM, loader) becomes the typed unavailable error.
            # The message is fixed; only the exception class name is logged, never the query.
            logger.warning("query embedding failed: %s", type(slot.error).__name__)
            raise EmbeddingUnavailable(QUERY_EMBEDDING_FAILED_MESSAGE) from slot.error
        if slot.vector is None:  # the job ended without a result (BaseException): fixed failure
            raise EmbeddingUnavailable(QUERY_EMBEDDING_FAILED_MESSAGE)
        return validate_query_vector(slot.vector)
