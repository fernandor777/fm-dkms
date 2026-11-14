"""S11-014d: three-branch RRF with the identifier weight w_id, and keyword-mode ordering.

Hand calculations (k = 60, ranks from 1, default weights keyword 1.0, vector 1.0, identifier 2.0):

  keyword [A], vector [], identifier [B]     A: 1/61            B: 2/61          -> [B, A]
  keyword [A, B], vector [B, C], identifier [C]
    A: 1/61            B: 1/62 + 1/61    C: 1/62 + 2/61   -> [C, B, A]

Pure tests: no database. ``fuse_candidates`` is exercised with plain candidate values.
"""

from __future__ import annotations

import math
import uuid

import pytest

from dkms.adapters.db.postgres_search import (
    IDENTIFIER_CANDIDATE_LIMIT,
    IdentifierCandidate,
    KeywordCandidate,
)
from dkms.adapters.db.postgres_vector import VectorCandidate
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope
from dkms.application.search_service import CandidateSet, fuse_candidates
from dkms.domain.fusion import (
    DEFAULT_IDENTIFIER_WEIGHT,
    DEFAULT_KEYWORD_WEIGHT,
    DEFAULT_VECTOR_WEIGHT,
    RRF_K,
    fuse_rrf,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.search import ScoreType

pytestmark = [pytest.mark.unit]

A, B, C = (uuid.UUID(int=n) for n in (1, 2, 3))
# Tie-break: UUID order (smaller first), the same order PostgreSQL uses.
X, Y = uuid.UUID(int=0x10), uuid.UUID(int=0x20)


def _scope() -> SearchScope:
    identity = IdentityContext(tenant_id="t", user_id="u", roles=frozenset(), request_id="r")
    return SearchScope(
        identity=identity,
        collection_ids=None,
        document_types=(),
        reference=None,
        version_scope="published",
        version_ids=(),
        _resolved=RESOLVED,
    )


# -- defaults and validation -----------------------------------------------------------------


def test_default_weights_are_one_one_and_identifier_two() -> None:
    assert RRF_K == 60
    assert DEFAULT_KEYWORD_WEIGHT == 1.0
    assert DEFAULT_VECTOR_WEIGHT == 1.0
    assert DEFAULT_IDENTIFIER_WEIGHT == 2.0


def test_identifier_hit_at_rank_one_scores_two_over_sixty_one() -> None:
    fused = fuse_rrf([], [], identifier_ids=[B], limit=5)
    assert [(item.chunk_id, item.score) for item in fused] == [(B, 2 / 61)]


def test_identifier_rank_one_beats_keyword_rank_one_by_default() -> None:
    fused = fuse_rrf([A], [], identifier_ids=[B], limit=5)
    assert [item.chunk_id for item in fused] == [B, A]
    assert fused[1].score == pytest.approx(1 / 61, abs=1e-12)


def test_three_branches_match_the_hand_calculation_and_order() -> None:
    fused = fuse_rrf([A, B], [B, C], identifier_ids=[C], limit=10)
    assert [item.chunk_id for item in fused] == [C, B, A]
    assert fused[0].score == pytest.approx(1 / 62 + 2 / 61, abs=1e-12)
    assert fused[1].score == pytest.approx(1 / 62 + 1 / 61, abs=1e-12)
    assert fused[2].score == pytest.approx(1 / 61, abs=1e-12)


def test_the_same_chunk_in_all_three_branches_is_counted_once_per_branch() -> None:
    fused = fuse_rrf([A], [A], identifier_ids=[A], limit=5)
    assert [item.chunk_id for item in fused] == [A]
    assert fused[0].score == pytest.approx(1 / 61 + 1 / 61 + 2 / 61, abs=1e-12)


def test_missing_branches_contribute_zero() -> None:
    only_identifier = fuse_rrf([], [], identifier_ids=[A], limit=2)
    keyword_and_identifier = fuse_rrf([B], [], identifier_ids=[A], limit=2)
    assert only_identifier[0].score == pytest.approx(2 / 61, abs=1e-12)
    assert keyword_and_identifier[0].chunk_id == A
    assert keyword_and_identifier[1].score == pytest.approx(1 / 61, abs=1e-12)


def test_identifier_weight_one_makes_identifier_rank_one_tie_with_keyword_rank_one() -> None:
    # X is keyword rank 1, Y is identifier rank 1: equal scores, so the smaller UUID comes first.
    fused = fuse_rrf([X], [], identifier_ids=[Y], limit=2, identifier_weight=1.0)
    assert [item.chunk_id for item in fused] == [X, Y]
    assert fused[0].score == fused[1].score == pytest.approx(1 / 61, abs=1e-12)
    flipped = fuse_rrf([Y], [], identifier_ids=[X], limit=2, identifier_weight=1.0)
    assert [item.chunk_id for item in flipped] == [X, Y]


def test_identifier_weight_decides_between_keyword_rank_one_and_identifier_rank_two() -> None:
    # Keyword rank 1 is A. Identifier ranks are C then B.
    #   w_id = 1.0: A 1/61, C 1/61 (tie, UUID order A < C), B 1/62      -> [A, C, B]
    #   w_id = 2.0: C 2/61, B 2/62, A 1/61                               -> [C, B, A]
    low = fuse_rrf([A], [], identifier_ids=[C, B], limit=3, identifier_weight=1.0)
    high = fuse_rrf([A], [], identifier_ids=[C, B], limit=3, identifier_weight=2.0)
    assert [i.chunk_id for i in low] == [A, C, B]
    assert [i.chunk_id for i in high] == [C, B, A]


def test_identifier_weight_scales_only_the_identifier_term() -> None:
    base = fuse_rrf([A], [B], identifier_ids=[C], limit=5, identifier_weight=3.0)
    scores = {item.chunk_id: item.score for item in base}
    assert scores[C] == pytest.approx(3 / 61, abs=1e-12)
    assert scores[A] == pytest.approx(1 / 61, abs=1e-12)
    assert scores[B] == pytest.approx(1 / 61, abs=1e-12)


def test_limit_applies_after_three_branch_fusion() -> None:
    fused = fuse_rrf([A, B], [B, C], identifier_ids=[C], limit=1)
    assert [item.chunk_id for item in fused] == [C]


@pytest.mark.parametrize("weight", [0.0, -1.0, math.nan, math.inf, -math.inf])
def test_non_positive_or_non_finite_weights_are_refused(weight: float) -> None:
    with pytest.raises(ValueError):
        fuse_rrf([A], [B], identifier_ids=[C], limit=5, identifier_weight=weight)
    with pytest.raises(ValueError):
        fuse_rrf([A], [B], identifier_ids=[C], limit=5, keyword_weight=weight)
    with pytest.raises(ValueError):
        fuse_rrf([A], [B], identifier_ids=[C], limit=5, vector_weight=weight)


def test_repeated_chunk_inside_the_identifier_branch_is_refused() -> None:
    with pytest.raises(ValueError):
        fuse_rrf([], [], identifier_ids=[A, A], limit=5)


# -- keyword mode: identifier branch first, keyword_rank score type -------------------------


def _keyword(chunk: uuid.UUID, rank: int, score: float) -> KeywordCandidate:
    return KeywordCandidate(
        chunk_id=chunk, rank_position=rank, keyword_score=score, exact_match=False
    )


def _identifier(chunk: uuid.UUID, rank: int) -> IdentifierCandidate:
    return IdentifierCandidate(chunk_id=chunk, rank_position=rank, exact_match=True, similarity=1.0)


def _vector(chunk: uuid.UUID, rank: int) -> VectorCandidate:
    return VectorCandidate(
        chunk_id=chunk, rank_position=rank, cosine_distance=0.1, cosine_similarity=0.9
    )


def test_keyword_mode_without_identifiers_keeps_the_lexical_order_and_scores() -> None:
    candidates = CandidateSet(
        scope=_scope(), keyword=(_keyword(A, 1, 0.7), _keyword(B, 2, 0.2), _keyword(C, 3, 0.1))
    )
    hits = fuse_candidates("keyword", candidates, limit=10)
    assert [h.chunk_id for h in hits] == [A, B, C]
    assert [h.score for h in hits] == [0.7, 0.2, 0.1]
    assert {h.score_type for h in hits} == {ScoreType.KEYWORD_RANK}


def test_keyword_mode_places_the_identifier_match_first_with_keyword_rank_type() -> None:
    candidates = CandidateSet(
        scope=_scope(),
        keyword=(_keyword(A, 1, 0.9), _keyword(B, 2, 0.5)),
        identifier=(_identifier(C, 1),),
    )
    hits = fuse_candidates("keyword", candidates, limit=10)
    assert [h.chunk_id for h in hits] == [C, A, B]
    assert {h.score_type for h in hits} == {ScoreType.KEYWORD_RANK}
    # The keyword score is the lexical ts_rank; an identifier-only chunk reports 0.0.
    assert [h.score for h in hits] == [0.0, 0.9, 0.5]


def test_keyword_mode_identifier_weight_is_passed_through() -> None:
    candidates = CandidateSet(
        scope=_scope(),
        keyword=(_keyword(A, 1, 0.9),),
        identifier=(_identifier(B, 1),),
    )
    tied = fuse_candidates("keyword", candidates, limit=10, identifier_weight=1.0)
    assert [h.chunk_id for h in tied] == sorted([A, B])


def test_keyword_mode_limit_is_applied_after_fusion() -> None:
    candidates = CandidateSet(
        scope=_scope(),
        keyword=(_keyword(A, 1, 0.9), _keyword(B, 2, 0.5)),
        identifier=(_identifier(C, 1),),
    )
    hits = fuse_candidates("keyword", candidates, limit=1)
    assert [h.chunk_id for h in hits] == [C]


def test_hybrid_mode_adds_the_identifier_branch_with_rrf_type() -> None:
    candidates = CandidateSet(
        scope=_scope(),
        keyword=(_keyword(A, 1, 0.9),),
        vector=(_vector(B, 1), _vector(A, 2)),
        identifier=(_identifier(C, 1),),
    )
    hits = fuse_candidates("hybrid", candidates, limit=10)
    assert [h.chunk_id for h in hits] == [C, A, B]
    assert {h.score_type for h in hits} == {ScoreType.RRF}
    assert hits[0].score == pytest.approx(2 / 61, abs=1e-12)
    assert hits[1].score == pytest.approx(1 / 61 + 1 / 62, abs=1e-12)


def test_semantic_mode_ignores_the_identifier_branch() -> None:
    candidates = CandidateSet(
        scope=_scope(),
        keyword=(_keyword(A, 1, 0.9),),
        vector=(_vector(B, 1),),
        identifier=(_identifier(C, 1),),
    )
    hits = fuse_candidates("semantic", candidates, limit=10)
    assert [h.chunk_id for h in hits] == [B]
    assert {h.score_type for h in hits} == {ScoreType.COSINE_SIMILARITY}


def test_candidate_set_default_has_no_identifier_branch() -> None:
    candidates = CandidateSet(scope=_scope())
    assert candidates.identifier == ()
    assert IDENTIFIER_CANDIDATE_LIMIT == 50
