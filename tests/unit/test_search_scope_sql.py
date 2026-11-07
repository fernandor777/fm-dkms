"""MVP-024: SQL structure of the shared authorized search scope (no database).

Compiles ``eligible_chunks_stmt`` and ``hydrate_chunks_stmt`` with the psycopg PostgreSQL dialect
that the runtime uses, and checks the tenant term placement, the per-table tenant equality, that
client filter values only ever appear as bound parameters, the typed array binds, and the admin
versus member difference (which must be exactly the documented one).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList

from dkms.adapters.db.models import DocumentRow
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import (
    SearchScope,
    eligible_chunk_ids_subquery,
    eligible_chunks_stmt,
    hydrate_chunks_stmt,
)
from dkms.domain.identity import IdentityContext, Role

pytestmark = [pytest.mark.security]

TENANT = "tenant-one"
USER = "alice"
PAYLOADS = ("'; DROP TABLE chunks;--", "x' OR '1'='1")


def _identity(*, admin: bool = False) -> IdentityContext:
    roles = frozenset({Role.DKMS_ADMIN.value}) if admin else frozenset()
    return IdentityContext(tenant_id=TENANT, user_id=USER, roles=roles, request_id="req-1")


def _scope(
    *,
    admin: bool = False,
    collections: bool = True,
    document_types: tuple[str, ...] = ("permit",),
    reference: tuple[str, str] | None = ("PERMIT", "REF-1"),
    explicit: bool = False,
) -> SearchScope:
    return SearchScope(
        identity=_identity(admin=admin),
        collection_ids=(uuid.uuid4(), uuid.uuid4()) if collections else None,
        document_types=document_types,
        reference=reference,
        version_scope="explicit" if explicit else "published",
        version_ids=(uuid.uuid4(),) if explicit else (),
        _resolved=RESOLVED,
    )


def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(
        dialect=postgresql.psycopg.dialect(), compile_kwargs={"literal_binds": False}
    )
    return str(compiled), dict(compiled.params)


def test_scope_cannot_be_constructed_outside_resolve_scope() -> None:
    with pytest.raises(TypeError, match="resolve_scope"):
        SearchScope(
            identity=_identity(),
            collection_ids=None,
            document_types=(),
            reference=None,
            version_scope="published",
            version_ids=(),
        )


def test_tenant_comparison_is_a_top_level_and_term() -> None:
    stmt = eligible_chunks_stmt(_scope())
    where = stmt.whereclause
    assert isinstance(where, BooleanClauseList)
    top_level = [c for c in where.clauses if isinstance(c, BinaryExpression)]
    tenant_terms = [
        c for c in top_level if str(c.left) == "chunks.tenant_id" and c.right.value == TENANT
    ]
    assert len(tenant_terms) == 1, "chunks.tenant_id = :tenant must be a top-level AND term"
    sql, _ = _compile(stmt)
    assert "WHERE chunks.tenant_id = %(tenant_id_1)s::VARCHAR AND documents.tenant_id" in sql


def test_every_joined_table_is_equated_on_tenant() -> None:
    sql, _ = _compile(eligible_chunks_stmt(_scope()))
    for needle in (
        "index_generations.tenant_id = chunks.tenant_id",
        "document_versions.tenant_id = chunks.tenant_id",
        "documents.tenant_id = chunks.tenant_id",
        "document_references.tenant_id = documents.tenant_id",
        "collection_documents.tenant_id = documents.tenant_id",
        "collections.tenant_id = collection_documents.tenant_id",
        "collections.tenant_id = %(tenant_id_3)s::VARCHAR",
    ):
        assert needle in sql, needle


def test_composite_lineage_joins_and_pointer_are_present() -> None:
    sql, _ = _compile(eligible_chunks_stmt(_scope()))
    for needle in (
        "index_generations.document_id = chunks.document_id",
        "index_generations.document_version_id = chunks.document_version_id",
        "index_generations.id = chunks.index_generation_id",
        "document_versions.active_index_generation_id = chunks.index_generation_id",
        "documents.lifecycle_status = %(lifecycle_status_1)s::VARCHAR",
        "index_generations.status = %(status_1)s::VARCHAR",
        "documents.search_version_id = document_versions.id",
    ):
        assert needle in sql, needle


def test_filter_payloads_are_bound_parameters_only() -> None:
    scope = _scope(document_types=PAYLOADS, reference=(PAYLOADS[1], PAYLOADS[0]))
    sql, params = _compile(eligible_chunks_stmt(scope))
    for payload in PAYLOADS:
        assert payload not in sql
        assert payload in params.values()
    assert "DROP" not in sql
    assert "OR '1'" not in sql


def test_hydration_payloads_and_ids_are_bound() -> None:
    ids = [uuid.uuid4(), uuid.uuid4()]
    stmt = hydrate_chunks_stmt(_scope(document_types=PAYLOADS), ids)
    sql, params = _compile(stmt)
    assert "chunks.id = ANY (%(param_" in sql
    assert "::UUID[]" in sql
    assert ids[0] in params.values() or [ids[0], ids[1]] in params.values()
    for payload in PAYLOADS:
        assert payload not in sql


def test_arrays_are_typed_binds() -> None:
    sql, _ = _compile(eligible_chunks_stmt(_scope()))
    assert "documents.doc_type = ANY (%(param_1)s::TEXT[])" in sql
    assert "collection_documents.collection_id = ANY (%(param_2)s::UUID[])" in sql


def test_explicit_version_scope_uses_typed_uuid_array() -> None:
    sql, _ = _compile(eligible_chunks_stmt(_scope(explicit=True, collections=False)))
    assert "document_versions.id = ANY (%(param_1)s::UUID[])" in sql
    assert "documents.search_version_id = document_versions.id" not in sql


def test_no_collection_predicate_without_collection_filter() -> None:
    sql, _ = _compile(eligible_chunks_stmt(_scope(collections=False)))
    assert "collection_documents" not in sql
    assert "collections" not in sql


def test_ids_subquery_is_a_named_cte_with_the_same_predicates() -> None:
    scope = _scope()
    full, _ = _compile(eligible_chunks_stmt(scope))
    cte_sql, _ = _compile(eligible_chunk_ids_subquery(scope).element)
    assert cte_sql.startswith("SELECT chunks.id")
    assert full.split("WHERE", 1)[1] == cte_sql.split("WHERE", 1)[1]


def test_admin_differs_from_member_only_by_documented_disjunctions() -> None:
    member_sql, _ = _compile(eligible_chunks_stmt(_scope(admin=False)))
    admin_sql, _ = _compile(eligible_chunks_stmt(_scope(admin=True)))
    member_only = (
        "(documents.owner_user_id = %(owner_user_id_1)s::VARCHAR OR "
        "documents.visibility = %(visibility_1)s::VARCHAR)"
    )
    assert member_only in member_sql
    assert member_only not in admin_sql
    assert "documents.owner_user_id" not in admin_sql
    assert "documents.visibility" not in admin_sql
    assert "collections.owner_user_id" not in admin_sql
    assert "collections.owner_user_id = %(owner_user_id_2)s::VARCHAR" in member_sql
    # Tenant, lifecycle, READY, pointer and filter terms are identical for both roles.
    for needle in (
        "chunks.tenant_id = %(tenant_id_1)s::VARCHAR AND documents.tenant_id",
        "documents.lifecycle_status",
        "index_generations.status",
        "documents.search_version_id = document_versions.id",
        "documents.doc_type = ANY (%(param_1)s::TEXT[])",
        "document_references.ref_type",
        "collections.tenant_id",
    ):
        assert needle in admin_sql, needle
        assert needle in member_sql, needle


def test_admin_identity_is_python_side_only() -> None:
    assert _identity(admin=True).is_admin is True
    assert _identity(admin=False).is_admin is False
    assert DocumentRow.__tablename__ == "documents"
