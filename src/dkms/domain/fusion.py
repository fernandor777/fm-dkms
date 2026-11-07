"""Reciprocal rank fusion for hybrid search (plan section 8.4; MVP-026). Pure, no I/O.

``RRF = 1/(k + r_keyword) + 1/(k + r_vector)`` with ranks starting at 1 and ``k = 60``. A branch
that does not contain a chunk contributes 0 for that chunk. Chunks are deduplicated by ID, so a
chunk present in both branches (or matched through several collections upstream) appears once.
Ordering is score DESC, then chunk ID ASC (UUID order, the same order PostgreSQL uses for UUID).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

RRF_K: Final = 60


@dataclass(frozen=True)
class FusedChunk:
    chunk_id: UUID
    score: float


def fuse_rrf(
    keyword_ids: Sequence[UUID],
    vector_ids: Sequence[UUID],
    *,
    limit: int,
    k: int = RRF_K,
) -> list[FusedChunk]:
    """Fuse two ranked lists (best first) into at most ``limit`` chunks.

    Each input list must not repeat a chunk ID: a repeat inside one branch is a caller bug and
    raises ``ValueError`` rather than being silently summed.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if k < 1:
        raise ValueError("k must be at least 1")
    for name, branch in (("keyword", keyword_ids), ("vector", vector_ids)):
        if len(set(branch)) != len(branch):
            raise ValueError(f"{name} ranking repeats a chunk id")

    scores: dict[UUID, float] = {}
    for branch in (keyword_ids, vector_ids):
        for rank, chunk_id in enumerate(branch, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)

    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [FusedChunk(chunk_id=chunk_id, score=score) for chunk_id, score in ordered[:limit]]
