"""Authorized search candidates and ranking (plan sections 2, 8.4; MVP-026).

Flow for ``SearchService.search``:

1. ``validate_search_command`` (no DB, no provider).
2. For semantic/hybrid only: embed the query OUTSIDE any DB transaction, with a bounded wait and a
   validated result (dimensions, finite values, unit norm). Keyword mode never calls the provider.
3. One ``search_read_transaction`` (REPEATABLE READ, READ ONLY): ``resolve_scope``, lexical
   candidates (keyword/hybrid), then the active-profile check and exact cosine candidates
   (semantic/hybrid). Both branches share the same snapshot and the same scope.
4. Pure ranking outside the transaction: keyword order, cosine order, or RRF (hybrid).

``select_candidates`` takes an OPEN session so MVP-027 can hydrate under the same snapshot. There is
no hidden fallback between modes, no cache and no fake vector in this module.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.postgres_search import (
    KEYWORD_CANDIDATE_LIMIT,
    KeywordCandidate,
    keyword_candidates,
)
from dkms.adapters.db.postgres_vector import (
    VECTOR_CANDIDATE_LIMIT,
    VectorCandidate,
    load_active_profile,
    vector_candidates,
)
from dkms.adapters.db.scope import SearchScope, resolve_scope, search_read_transaction
from dkms.adapters.embeddings.bge_m3 import EMBEDDING_DIMENSIONS, NORM_TOLERANCE
from dkms.domain.fusion import fuse_rrf
from dkms.domain.identity import IdentityContext
from dkms.domain.search import ScoreType, SearchCommand, SearchMode, validate_search_command
from dkms.ports.embeddings import (
    EmbeddingError,
    EmbeddingProvider,
    EmbeddingUnavailable,
    check_profile_matches,
)

__all__ = [
    "CandidateSet",
    "InvalidQueryVector",
    "SearchHit",
    "SearchService",
    "fuse_candidates",
    "select_candidates",
    "validate_query_vector",
]

DEFAULT_EMBEDDING_TIMEOUT_SECONDS: Final = 10.0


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
    """Candidates from one snapshot. Both lists are already ordered and scope-filtered."""

    scope: SearchScope
    keyword: tuple[KeywordCandidate, ...] = field(default=())
    vector: tuple[VectorCandidate, ...] = field(default=())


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
) -> CandidateSet:
    """Authorize and select both branches on an OPEN REPEATABLE READ READ ONLY session.

    Keyword mode uses only the lexical branch and never touches ``provider``. Semantic and hybrid
    need ``provider`` (its identity must match the tenant's active profile) and a validated
    ``query_vector`` computed before the transaction. Mode never changes silently.
    """
    scope = resolve_scope(session, identity, command, command.version_scope)
    mode = SearchMode(command.mode)

    keyword: tuple[KeywordCandidate, ...] = ()
    if mode in (SearchMode.KEYWORD, SearchMode.HYBRID):
        keyword = tuple(
            keyword_candidates(session, scope, command.query, limit=KEYWORD_CANDIDATE_LIMIT)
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
    return CandidateSet(scope=scope, keyword=keyword, vector=vector)


def fuse_candidates(mode: str, candidates: CandidateSet, *, limit: int) -> list[SearchHit]:
    """Rank candidates for the requested mode and apply the user limit last."""
    selected = SearchMode(mode)
    if selected is SearchMode.KEYWORD:
        return [
            SearchHit(c.chunk_id, rank, ScoreType.KEYWORD_RANK, c.keyword_score)
            for rank, c in enumerate(candidates.keyword[:limit], start=1)
        ]
    if selected is SearchMode.SEMANTIC:
        return [
            SearchHit(c.chunk_id, rank, ScoreType.COSINE_SIMILARITY, c.cosine_similarity)
            for rank, c in enumerate(candidates.vector[:limit], start=1)
        ]
    fused = fuse_rrf(
        [c.chunk_id for c in candidates.keyword],
        [c.chunk_id for c in candidates.vector],
        limit=limit,
    )
    return [
        SearchHit(item.chunk_id, rank, ScoreType.RRF, item.score)
        for rank, item in enumerate(fused, start=1)
    ]


class _QueryEmbedding:
    """Outcome slot shared with the embedding thread."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.vector: list[float] | None = None
        self.error: BaseException | None = None


class SearchService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        embedder: EmbeddingProvider | None,
        embedding_timeout_seconds: float = DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
    ) -> None:
        if embedding_timeout_seconds <= 0:
            raise ValueError("embedding_timeout_seconds must be positive")
        self._sessions = session_factory
        self._embedder = embedder
        self._timeout = embedding_timeout_seconds

    def search(self, identity: IdentityContext, command: SearchCommand) -> list[SearchHit]:
        validate_search_command(command)
        mode = SearchMode(command.mode)
        query_vector: tuple[float, ...] | None = None
        if mode is not SearchMode.KEYWORD:
            if self._embedder is None:
                raise EmbeddingUnavailable("semantic search has no embedding provider")
            query_vector = self._embed_query(command.query)  # no DB transaction is open here

        with search_read_transaction(self._sessions) as session:
            candidates = select_candidates(
                session,
                identity,
                command,
                provider=self._embedder,
                query_vector=query_vector,
            )
        return fuse_candidates(command.mode, candidates, limit=command.limit)

    def _embed_query(self, query: str) -> tuple[float, ...]:
        provider = self._embedder
        if provider is None:  # pragma: no cover - guarded by search()
            raise EmbeddingUnavailable("semantic search has no embedding provider")
        slot = _QueryEmbedding()

        def run() -> None:
            try:
                slot.vector = list(provider.embed_query(query))
            except BaseException as exc:
                slot.error = exc
            finally:
                slot.done.set()

        threading.Thread(target=run, name="dkms-query-embed", daemon=True).start()
        if not slot.done.wait(self._timeout):
            # The provider cannot be interrupted; its own lock bounds the work. The request stops.
            raise EmbeddingUnavailable("query embedding timed out")
        if slot.error is not None:
            raise slot.error
        if slot.vector is None:  # pragma: no cover - set on success
            raise InvalidQueryVector("query embedding returned no vector")
        return validate_query_vector(slot.vector)
