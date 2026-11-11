"""Exact dense (cosine) candidates on PostgreSQL (plan sections 5.1, 8.4; MVP-026).

Every candidate row comes from ``eligible_chunks_stmt(scope)`` (MVP-024), so tenant, owner,
visibility, lifecycle, READY generation, published/explicit version, reference and collection
predicates are applied BEFORE the LIMIT. This module adds only the join to ``chunk_embeddings`` for
the tenant's active embedding profile, the cosine distance and the ordering. No ANN index is used.

The query vector is a bound parameter. Its dimensions, finiteness and norm are validated by the
search service before this function runs; this function does not repair or substitute vectors.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from sqlalchemy import Select, Text, and_, column, func, select, table, true
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Session

from dkms.adapters.db.models import (
    ChunkEmbeddingRow,
    ChunkRow,
    DocumentVersionRow,
    EmbeddingProfileRow,
    IndexGenerationRow,
)
from dkms.adapters.db.scope import SearchScope, eligible_chunks_stmt
from dkms.ports.embeddings import ProfileMismatchError, ProfileValues

__all__ = [
    "VECTOR_CANDIDATE_LIMIT",
    "VectorCandidate",
    "count_other_profile_generations",
    "load_active_profile",
    "other_profile_generations_stmt",
    "vector_candidates",
    "vector_candidates_stmt",
]

VECTOR_CANDIDATE_LIMIT: Final = 50

# Read-only column view of ``generation_embedding_status`` (migration 0005). Only the columns the
# semantic join needs are named; there is no ORM mapping for the table in this ticket.
_GENERATION_STATUS = table(
    "generation_embedding_status",
    column("tenant_id", Text),
    column("index_generation_id", PgUUID(as_uuid=True)),
    column("embedding_profile_id", PgUUID(as_uuid=True)),
    column("state", Text),
)


@dataclass(frozen=True)
class VectorCandidate:
    """One semantic candidate. ``cosine_similarity = 1 - cosine_distance`` (pgvector ``<=>``)."""

    chunk_id: UUID
    rank_position: int  # 1-based position after ordering
    cosine_distance: float
    cosine_similarity: float


def load_active_profile(session: Session, tenant_id: str) -> tuple[UUID, ProfileValues]:
    """The tenant's single active embedding profile (id and identity values).

    Read on the caller's snapshot session. A tenant without an active profile cannot use semantic
    retrieval, so this raises ``ProfileMismatchError`` (no provider can match a missing profile).
    """
    row = session.execute(
        select(
            EmbeddingProfileRow.id,
            EmbeddingProfileRow.model_id,
            EmbeddingProfileRow.model_revision,
            EmbeddingProfileRow.dimensions,
            EmbeddingProfileRow.preprocessing_hash,
        ).where(
            EmbeddingProfileRow.tenant_id == tenant_id,
            EmbeddingProfileRow.active == true(),
        )
    ).one_or_none()
    if row is None:
        raise ProfileMismatchError("tenant has no active embedding profile")
    return (
        row.id,
        ProfileValues(
            model_id=row.model_id,
            model_revision=row.model_revision,
            dimensions=row.dimensions,
            preprocessing_hash=row.preprocessing_hash.strip(),
        ),
    )


def vector_candidates_stmt(
    scope: SearchScope,
    query_vector: Sequence[float],
    *,
    embedding_profile_id: UUID,
    limit: int = VECTOR_CANDIDATE_LIMIT,
) -> Select[tuple[UUID, float]]:
    """Exact cosine nearest chunks inside ``scope`` under one embedding profile.

    Built on ``eligible_chunks_stmt(scope)``. The join to ``chunk_embeddings`` requires the same
    tenant, chunk and profile, and the generation must have been built with that profile. The join
    to ``generation_embedding_status`` (S11-012c, ADR-014 decision 2) requires the COMPLETE row of
    the active generation for that profile, so a READY generation without a COMPLETE row is never
    a semantic candidate. Keyword and identifier branches do not use this join. Ordering is
    ``distance ASC, chunk_id ASC``; the LIMIT applies to already-scoped rows only.
    """
    distance = ChunkEmbeddingRow.embedding.cosine_distance(list(query_vector))
    return (
        eligible_chunks_stmt(scope)
        .join(
            ChunkEmbeddingRow,
            and_(
                ChunkEmbeddingRow.tenant_id == ChunkRow.tenant_id,
                ChunkEmbeddingRow.chunk_id == ChunkRow.id,
                ChunkEmbeddingRow.embedding_profile_id == embedding_profile_id,
            ),
        )
        .join(
            _GENERATION_STATUS,
            and_(
                _GENERATION_STATUS.c.tenant_id == ChunkRow.tenant_id,
                _GENERATION_STATUS.c.tenant_id == DocumentVersionRow.tenant_id,
                _GENERATION_STATUS.c.index_generation_id
                == DocumentVersionRow.active_index_generation_id,
                _GENERATION_STATUS.c.embedding_profile_id == embedding_profile_id,
                _GENERATION_STATUS.c.state == "COMPLETE",
            ),
        )
        .where(IndexGenerationRow.embedding_profile_id == embedding_profile_id)
        .with_only_columns(
            ChunkRow.id.label("chunk_id"),
            distance.label("distance"),
        )
        .order_by(distance.asc(), ChunkRow.id.asc())
        .limit(limit)
    )


def other_profile_generations_stmt(
    scope: SearchScope, *, embedding_profile_id: UUID
) -> Select[tuple[int]]:
    """Distinct READY generations in ``scope`` built under a profile other than the active one.

    Built on ``eligible_chunks_stmt(scope)``, so it counts only generations that are visible to the
    scope and carry chunks. The active profile is a bound parameter. The result is one integer.
    Observability only: these generations are excluded from the vector branch, never compared.
    """
    return (
        eligible_chunks_stmt(scope)
        .with_only_columns(func.count(IndexGenerationRow.id.distinct()))
        .where(IndexGenerationRow.embedding_profile_id != embedding_profile_id)
    )


def count_other_profile_generations(
    session: Session, scope: SearchScope, *, embedding_profile_id: UUID
) -> int:
    """Number of in-scope READY generations built under another profile (one aggregate query)."""
    value: int = session.execute(
        other_profile_generations_stmt(scope, embedding_profile_id=embedding_profile_id)
    ).scalar_one()
    return value


def vector_candidates(
    session: Session,
    scope: SearchScope,
    query_vector: Sequence[float],
    *,
    embedding_profile_id: UUID,
    limit: int = VECTOR_CANDIDATE_LIMIT,
) -> list[VectorCandidate]:
    """Semantic candidates for one resolved scope, on the caller's snapshot session."""
    rows = session.execute(
        vector_candidates_stmt(
            scope, query_vector, embedding_profile_id=embedding_profile_id, limit=limit
        )
    ).all()
    return [
        VectorCandidate(
            chunk_id=row.chunk_id,
            rank_position=position,
            cosine_distance=float(row.distance),
            cosine_similarity=1.0 - float(row.distance),
        )
        for position, row in enumerate(rows, start=1)
    ]
