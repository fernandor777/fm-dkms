"""MVP-026: compiled SQL structure of the exact vector candidate query (no database).

The vector statement must be built on ``eligible_chunks_stmt`` (MVP-024): its compiled FROM/JOIN
chain and WHERE predicates are a prefix of the vector statement, so no candidate row, LIMIT or
ORDER BY can run before the shared scope predicate.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from dkms.adapters.db.postgres_vector import (
    VECTOR_CANDIDATE_LIMIT,
    other_profile_generations_stmt,
    vector_candidates_stmt,
)
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope, eligible_chunks_stmt
from dkms.domain.identity import IdentityContext

pytestmark = [pytest.mark.security]

TENANT = "tenant-one"
PROFILE = uuid.UUID(int=77)


def _scope(*, collections: bool) -> SearchScope:
    identity = IdentityContext(tenant_id=TENANT, user_id="alice", roles=frozenset(), request_id="r")
    return SearchScope(
        identity=identity,
        collection_ids=(uuid.UUID(int=5),) if collections else None,
        document_types=("permit",),
        reference=("PERMIT", "REF-1"),
        version_scope="published",
        version_ids=(),
        _resolved=RESOLVED,
    )


def _sql(stmt: Any) -> str:
    compiled = stmt.compile(dialect=postgresql.psycopg.dialect())
    # Bound parameter names differ between statements; compare structure only.
    flat = re.sub(r"\s+", " ", str(compiled))
    return re.sub(r"%\(\w+\)s", "?", flat)


def _section(sql: str, start: str, end: str | None) -> str:
    begin = sql.index(start)
    return sql[begin:] if end is None else sql[begin : sql.index(end, begin)]


@pytest.mark.parametrize("collections", [True, False])
def test_vector_query_reuses_eligible_from_and_where_verbatim(collections: bool) -> None:
    scope = _scope(collections=collections)
    eligible = _sql(eligible_chunks_stmt(scope))
    vector = _sql(vector_candidates_stmt(scope, [0.0] * 1024, embedding_profile_id=PROFILE))

    eligible_from = _section(eligible, " FROM ", " WHERE ")
    vector_from_head = _section(vector, " FROM ", " JOIN chunk_embeddings ")
    assert eligible_from == vector_from_head

    eligible_where = _section(eligible, " WHERE ", None)
    vector_where = _section(vector, " WHERE ", " ORDER BY ")
    assert vector_where.startswith(eligible_where)


def test_vector_query_orders_by_cosine_distance_then_chunk_id_and_limits_fifty() -> None:
    scope = _scope(collections=True)
    compiled = vector_candidates_stmt(scope, [0.0] * 1024, embedding_profile_id=PROFILE)
    sql = _sql(compiled)
    assert "<=>" in sql
    assert " ORDER BY " in sql
    order = sql[sql.index(" ORDER BY ") :]
    assert order.index("<=>") < order.index("chunks.id ASC")
    assert " LIMIT ?" in sql
    assert VECTOR_CANDIDATE_LIMIT == 50


def test_vector_query_binds_every_client_value_and_avoids_text_or_like() -> None:
    scope = _scope(collections=True)
    vector = [0.25] * 4 + [0.0] * 1020
    compiled = vector_candidates_stmt(scope, vector, embedding_profile_id=PROFILE)
    rendered = str(compiled.compile(dialect=postgresql.psycopg.dialect()))
    params = compiled.compile(dialect=postgresql.psycopg.dialect()).params
    assert TENANT in params.values()
    assert PROFILE in params.values()
    assert vector in params.values()
    assert str(PROFILE) not in rendered
    assert TENANT not in rendered
    assert "LIKE" not in rendered.upper()
    assert "text(" not in rendered.lower()


def test_profile_filter_is_present_on_both_embedding_and_generation() -> None:
    sql = _sql(
        vector_candidates_stmt(
            _scope(collections=False), [0.0] * 1024, embedding_profile_id=PROFILE
        )
    )
    assert "chunk_embeddings.embedding_profile_id = ?" in sql
    assert "index_generations.embedding_profile_id = ?" in sql
    assert "chunk_embeddings.tenant_id = chunks.tenant_id" in sql


@pytest.mark.parametrize("collections", [True, False])
def test_other_profile_count_reuses_eligible_scope_and_binds_the_active_profile(
    collections: bool,
) -> None:
    scope = _scope(collections=collections)
    eligible = _sql(eligible_chunks_stmt(scope))
    count_stmt = other_profile_generations_stmt(scope, embedding_profile_id=PROFILE)
    count = _sql(count_stmt)

    # Same FROM/JOIN chain as the eligible statement, so the shared scope applies before the count.
    assert _section(count, " FROM ", " WHERE ") == _section(eligible, " FROM ", " WHERE ")
    assert "count(DISTINCT index_generations.id)" in count
    assert "index_generations.embedding_profile_id != ?" in count
    assert "ORDER BY" not in count
    assert "LIMIT" not in count

    compiled = count_stmt.compile(dialect=postgresql.psycopg.dialect())
    assert str(PROFILE) not in str(compiled)  # the profile is a bound value, never inlined
    assert PROFILE in compiled.params.values()
