"""Reciprocal rank fusion for hybrid search (plan section 8.4; MVP-026; S11-014d). Pure, no I/O.

Three branches (design v0.3.0 section 7.6, S11-014d):

``RRF = w_kw/(k + r_kw) + w_vec/(k + r_vec) + w_id/(k + r_id)``, ranks starting at 1, ``k = 60``.

* keyword (lexical) branch, weight ``keyword_weight`` (default 1.0);
* vector (semantic) branch, weight ``vector_weight`` (default 1.0);
* identifier branch, weight ``identifier_weight`` (default ``w_id = 2.0``): exact normalized
  identifiers first, trigram fallbacks after them (postgres_search.identifier_candidates).

A branch that does not contain a chunk contributes 0 for that chunk. Chunks are deduplicated by ID,
so a chunk present in several branches appears once. Ordering is score DESC, then chunk ID ASC
(UUID order, the same order PostgreSQL uses for UUID). With only one branch populated, the order is
the branch order, so a single-branch call keeps its input ranking.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

RRF_K: Final = 60
DEFAULT_KEYWORD_WEIGHT: Final = 1.0
DEFAULT_VECTOR_WEIGHT: Final = 1.0
# Design 7.6: boosts exact identifier hits so a query with GP-2026-0142 ranks the chunk first.
DEFAULT_IDENTIFIER_WEIGHT: Final = 2.0


@dataclass(frozen=True)
class FusedChunk:
    chunk_id: UUID
    score: float


def validate_branch_weight(name: str, weight: float) -> float:
    """A branch weight must be a finite number greater than zero; anything else raises."""
    if not math.isfinite(weight) or weight <= 0:
        raise ValueError(f"{name} weight must be a finite number greater than zero")
    return float(weight)


def fuse_rrf(
    keyword_ids: Sequence[UUID],
    vector_ids: Sequence[UUID],
    *,
    limit: int,
    k: int = RRF_K,
    identifier_ids: Sequence[UUID] = (),
    keyword_weight: float = DEFAULT_KEYWORD_WEIGHT,
    vector_weight: float = DEFAULT_VECTOR_WEIGHT,
    identifier_weight: float = DEFAULT_IDENTIFIER_WEIGHT,
) -> list[FusedChunk]:
    """Fuse up to three ranked lists (best first) into at most ``limit`` chunks.

    Each input list must not repeat a chunk ID: a repeat inside one branch is a caller bug and
    raises ``ValueError`` rather than being silently summed. Branch weights must be finite and
    positive. Defaults give the two-branch arithmetic of Stage 1 plus the identifier boost.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if k < 1:
        raise ValueError("k must be at least 1")
    branches: tuple[tuple[str, Sequence[UUID], float], ...] = (
        ("keyword", keyword_ids, validate_branch_weight("keyword", keyword_weight)),
        ("vector", vector_ids, validate_branch_weight("vector", vector_weight)),
        ("identifier", identifier_ids, validate_branch_weight("identifier", identifier_weight)),
    )
    for name, branch, _ in branches:
        if len(set(branch)) != len(branch):
            raise ValueError(f"{name} ranking repeats a chunk id")

    scores: dict[UUID, float] = {}
    for _, branch, weight in branches:
        for rank, chunk_id in enumerate(branch, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + weight * (1.0 / (k + rank))

    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [FusedChunk(chunk_id=chunk_id, score=score) for chunk_id, score in ordered[:limit]]
