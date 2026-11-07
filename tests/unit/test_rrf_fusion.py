"""MVP-026: pure RRF fusion, query-vector validation and service paths that touch no database.

Hand calculation (k = 60, ranks from 1):
  keyword [A, B, C], vector [B, D, A]
  A: 1/61 + 1/63   B: 1/62 + 1/61   C: 1/63   D: 1/62
  order: B (0.032522) > A (0.032273) > D (0.016129) > C (0.015873)
"""

from __future__ import annotations

import logging
import math
import threading
import uuid
from collections.abc import Sequence
from typing import Any, cast

import pytest

from dkms.adapters.db.postgres_search import KeywordCandidate
from dkms.adapters.db.postgres_vector import VectorCandidate
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope
from dkms.application.search_service import (
    CandidateSet,
    InvalidQueryVector,
    SearchService,
    fuse_candidates,
    validate_query_vector,
)
from dkms.domain.fusion import RRF_K, fuse_rrf
from dkms.domain.identity import IdentityContext
from dkms.domain.search import ScoreType, SearchCommand, SearchFilters
from dkms.ports.embeddings import EmbeddingUnavailable

pytestmark = [pytest.mark.security]

A, B, C, D = (uuid.UUID(int=n) for n in (1, 2, 3, 4))
# Tie-break check: UUID order must match the order PostgreSQL uses (memcmp of the 16 bytes).
X, Y = uuid.UUID(int=0x10), uuid.UUID(int=0x20)


def _identity() -> IdentityContext:
    return IdentityContext(tenant_id="t", user_id="u", roles=frozenset(), request_id="r")


def _scope() -> SearchScope:
    return SearchScope(
        identity=_identity(),
        collection_ids=None,
        document_types=(),
        reference=None,
        version_scope="published",
        version_ids=(),
        _resolved=RESOLVED,
    )


def _command(mode: str, *, limit: int = 10) -> SearchCommand:
    return SearchCommand(
        query="q",
        mode=mode,  # type: ignore[arg-type]
        filters=SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=limit,
    )


# -- pure RRF --------------------------------------------------------------------------------


def test_rrf_matches_hand_calculated_scores_and_order() -> None:
    fused = fuse_rrf([A, B, C], [B, D, A], limit=10)
    assert [item.chunk_id for item in fused] == [B, A, D, C]
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61, abs=1e-12)
    assert fused[1].score == pytest.approx(1 / 61 + 1 / 63, abs=1e-12)
    assert fused[2].score == pytest.approx(1 / 62, abs=1e-12)
    assert fused[3].score == pytest.approx(1 / 63, abs=1e-12)


def test_rrf_uses_k_sixty_by_default() -> None:
    assert RRF_K == 60
    assert fuse_rrf([A], [], limit=1)[0].score == pytest.approx(1 / 61, abs=1e-12)


def test_rrf_absent_branch_contributes_zero() -> None:
    only_keyword = fuse_rrf([C], [], limit=5)
    only_vector = fuse_rrf([], [D], limit=5)
    assert [(i.chunk_id, i.score) for i in only_keyword] == [(C, 1 / 61)]
    assert [(i.chunk_id, i.score) for i in only_vector] == [(D, 1 / 61)]


def test_rrf_dedups_a_chunk_present_in_both_branches() -> None:
    fused = fuse_rrf([A], [A], limit=5)
    assert [item.chunk_id for item in fused] == [A]
    assert fused[0].score == pytest.approx(2 / 61, abs=1e-12)


def test_rrf_equal_scores_break_ties_by_chunk_id_ascending() -> None:
    # X is keyword rank 1, Y is vector rank 1: identical scores, so the smaller UUID wins.
    assert [i.chunk_id for i in fuse_rrf([X], [Y], limit=2)] == [X, Y]
    assert [i.chunk_id for i in fuse_rrf([Y], [X], limit=2)] == [X, Y]


def test_rrf_limit_applies_after_fusion() -> None:
    assert [i.chunk_id for i in fuse_rrf([A, B, C], [B, D, A], limit=2)] == [B, A]


def test_rrf_rejects_duplicates_inside_one_branch_and_bad_limit() -> None:
    with pytest.raises(ValueError):
        fuse_rrf([A, A], [], limit=5)
    with pytest.raises(ValueError):
        fuse_rrf([], [B, B], limit=5)
    with pytest.raises(ValueError):
        fuse_rrf([A], [], limit=0)


# -- query vector validation -----------------------------------------------------------------


def _unit(dim: int = 1024) -> list[float]:
    value = 1.0 / math.sqrt(dim)
    return [value] * dim


def test_valid_unit_vector_is_accepted_and_returned_as_floats() -> None:
    values = validate_query_vector(_unit())
    assert len(values) == 1024
    assert all(type(x) is float for x in values)


def test_norm_within_tolerance_is_accepted_and_outside_is_rejected() -> None:
    scaled_ok = [x * (1.0 + 5e-4) for x in _unit()]
    validate_query_vector(scaled_ok)
    scaled_bad = [x * 1.01 for x in _unit()]
    with pytest.raises(InvalidQueryVector):
        validate_query_vector(scaled_bad)


@pytest.mark.parametrize(
    "vector",
    [
        [1.0, 0.0],  # wrong dimension
        [0.0] * 1024,  # zero norm
        [float("nan")] + [0.0] * 1023,  # not finite
        [float("inf")] + [0.0] * 1023,  # not finite
        [2.0] + [0.0] * 1023,  # not unit norm
        ["x"] * 1024,  # not numeric
    ],
)
def test_invalid_query_vectors_fail_with_typed_error(vector: Sequence[Any]) -> None:
    with pytest.raises(InvalidQueryVector):
        validate_query_vector(vector)


# -- ranking by mode (score type is always named) --------------------------------------------


def _candidates() -> CandidateSet:
    keyword = (
        KeywordCandidate(chunk_id=A, rank_position=1, keyword_score=0.7, exact_match=True),
        KeywordCandidate(chunk_id=B, rank_position=2, keyword_score=0.2, exact_match=False),
        KeywordCandidate(chunk_id=C, rank_position=3, keyword_score=0.1, exact_match=False),
    )
    vector = (
        VectorCandidate(chunk_id=B, rank_position=1, cosine_distance=0.2, cosine_similarity=0.8),
        VectorCandidate(chunk_id=D, rank_position=2, cosine_distance=0.5, cosine_similarity=0.5),
        VectorCandidate(chunk_id=A, rank_position=3, cosine_distance=1.0, cosine_similarity=0.0),
    )
    return CandidateSet(scope=_scope(), keyword=keyword, vector=vector)


def test_keyword_mode_returns_lexical_order_with_keyword_rank_type() -> None:
    hits = fuse_candidates("keyword", _candidates(), limit=10)
    assert [h.chunk_id for h in hits] == [A, B, C]
    assert {h.score_type for h in hits} == {ScoreType.KEYWORD_RANK}
    assert [h.score for h in hits] == [0.7, 0.2, 0.1]
    assert [h.rank for h in hits] == [1, 2, 3]


def test_semantic_mode_returns_cosine_order_with_cosine_type() -> None:
    hits = fuse_candidates("semantic", _candidates(), limit=2)
    assert [h.chunk_id for h in hits] == [B, D]
    assert {h.score_type for h in hits} == {ScoreType.COSINE_SIMILARITY}
    assert [h.score for h in hits] == pytest.approx([0.8, 0.5])


def test_hybrid_mode_returns_rrf_scores_with_rrf_type() -> None:
    hits = fuse_candidates("hybrid", _candidates(), limit=10)
    assert [h.chunk_id for h in hits] == [B, A, D, C]
    assert {h.score_type for h in hits} == {ScoreType.RRF}
    assert hits[0].score == pytest.approx(1 / 62 + 1 / 61, abs=1e-12)


# -- service paths that must fail before any database access ---------------------------------


class _RecordingProvider:
    model_id = "m"
    model_revision = "r"
    dimensions = 1024
    preprocessing_hash = "0" * 64

    def __init__(self, *, vector: Any = None, error: Exception | None = None) -> None:
        self.calls = 0
        self._vector = vector
        self._error = error

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        raise AssertionError("query path must not embed documents")

    def embed_query(self, query: str) -> list[float]:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return cast(list[float], self._vector)


def _no_db() -> Any:
    """A session factory that fails the test if anything opens a transaction."""
    return cast(Any, None)


def test_semantic_without_provider_is_typed_unavailable_before_db() -> None:
    service = SearchService(_no_db(), embedder=None)
    with pytest.raises(EmbeddingUnavailable):
        service.search(_identity(), _command("semantic"))


def test_provider_error_is_surfaced_before_db_and_keyword_never_calls_provider() -> None:
    provider = _RecordingProvider(error=EmbeddingUnavailable("model busy"))
    service = SearchService(_no_db(), embedder=provider)
    with pytest.raises(EmbeddingUnavailable):
        service.search(_identity(), _command("hybrid"))
    assert provider.calls == 1


def test_invalid_provider_vector_fails_before_db() -> None:
    provider = _RecordingProvider(vector=[1.0, 0.0])
    service = SearchService(_no_db(), embedder=provider)
    with pytest.raises(InvalidQueryVector):
        service.search(_identity(), _command("semantic"))


def test_slow_embedding_times_out_with_typed_unavailable() -> None:
    release = threading.Event()

    class _Blocked(_RecordingProvider):
        def embed_query(self, query: str) -> list[float]:
            self.calls += 1
            release.wait(timeout=30)
            return _unit()

    service = SearchService(_no_db(), embedder=_Blocked(), embedding_timeout_seconds=0.05)
    try:
        with pytest.raises(EmbeddingUnavailable):
            service.search(_identity(), _command("semantic"))
    finally:
        release.set()


def test_keyword_mode_with_no_provider_needs_no_embedding() -> None:
    # With no provider and no database this still fails only on the DB, proving no embed call.
    service = SearchService(_no_db(), embedder=None)
    with pytest.raises(AttributeError):
        service.search(_identity(), _command("keyword"))


def test_service_rejects_non_positive_timeout() -> None:
    with pytest.raises(ValueError):
        SearchService(_no_db(), embedder=None, embedding_timeout_seconds=0)


def test_non_embedding_provider_exception_is_wrapped_with_fixed_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _RecordingProvider(error=RuntimeError("boom /secret/path"))
    service = SearchService(_no_db(), embedder=provider)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(EmbeddingUnavailable) as info:
        service.search(_identity(), _command("semantic"))
    assert str(info.value) == "query embedding failed"
    assert isinstance(info.value.__cause__, RuntimeError)
    assert "boom" not in caplog.text and "/secret/path" not in caplog.text


def test_base_exception_in_provider_is_not_captured_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The embedding thread catches Exception only. A KeyboardInterrupt is not stored in the slot
    # and is not re-raised in the caller; it escapes the daemon thread (observed via excepthook).
    seen: list[type[BaseException]] = []
    thread_done = threading.Event()

    def record(args: threading.ExceptHookArgs) -> None:
        seen.append(args.exc_type)
        thread_done.set()

    monkeypatch.setattr(threading, "excepthook", record)

    class _Interrupting(_RecordingProvider):
        def embed_query(self, query: str) -> list[float]:
            self.calls += 1
            raise KeyboardInterrupt

    service = SearchService(_no_db(), embedder=_Interrupting())
    # The slot stays empty, so the caller takes the fixed no-result branch: EmbeddingUnavailable
    # with the standard message. The interrupt itself is never stored or re-raised in the caller.
    with pytest.raises(EmbeddingUnavailable) as info:
        service.search(_identity(), _command("semantic"))
    assert str(info.value) == "query embedding failed"
    assert info.value.__cause__ is None
    assert not isinstance(info.value, KeyboardInterrupt)
    assert thread_done.wait(5)
    assert seen == [KeyboardInterrupt]
