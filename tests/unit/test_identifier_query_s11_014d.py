"""S11-014d: identifier query helpers, lexical SQL shape, threshold constant and settings (no DB).

The statements are compiled with the psycopg PostgreSQL dialect and checked for structure only:
bound parameters, fixed config allowlist, shared eligibility predicates, B-tree and trigram
operators. Index usability is proven on PostgreSQL in the S11-014d integration test.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from dkms.adapters.db import postgres_search as ps
from dkms.adapters.db.postgres_search import (
    IDENTIFIER_CANDIDATE_LIMIT,
    MAX_QUERY_IDENTIFIER_NORMS,
    MAX_TRIGRAM_NORMS,
    TRIGRAM_MIN_NORM_CHARS,
    TRIGRAM_SIMILARITY_THRESHOLD,
    exact_identifier_chunks_stmt,
    exact_identifier_norms_stmt,
    identifier_norms,
    keyword_candidates_stmt,
    trigram_fallback_norms,
    trigram_identifier_chunks_stmt,
)
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope, eligible_chunks_stmt
from dkms.config import Settings
from dkms.domain.identifiers import EXTRACTION_KINDS, IdentifierKind
from dkms.domain.identity import IdentityContext

pytestmark = [pytest.mark.unit, pytest.mark.security]

TENANT = "tenant-one"
PAYLOAD = "x' OR '1'='1; DROP TABLE chunks;--"


def _scope() -> SearchScope:
    identity = IdentityContext(tenant_id=TENANT, user_id="alice", roles=frozenset(), request_id="r")
    return SearchScope(
        identity=identity,
        collection_ids=(uuid.uuid4(),),
        document_types=("permit",),
        reference=("PERMIT", "REF-1"),
        version_scope="published",
        version_ids=(),
        _resolved=RESOLVED,
    )


def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=postgresql.psycopg.dialect())
    return str(compiled), dict(compiled.params)


# -- query norms ---------------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["GP 2026/0142", "gp-2026-0142", "GP20260142", "gp–2026–0142"])
def test_three_forms_of_one_permit_number_share_one_norm(query: str) -> None:
    assert identifier_norms(query, kinds=EXTRACTION_KINDS) == ("GP20260142",)


def test_norms_are_distinct_in_query_order_and_bounded() -> None:
    query = "GP-2026-0142 BOE-A-2015-10565 GP-2026-0142"
    assert identifier_norms(query, kinds=EXTRACTION_KINDS) == ("GP20260142", "BOEA201510565")
    many = " ".join(f"AB-{n:04d}" for n in range(1000, 1000 + 2 * MAX_QUERY_IDENTIFIER_NORMS))
    assert len(identifier_norms(many, kinds=EXTRACTION_KINDS)) == MAX_QUERY_IDENTIFIER_NORMS


def test_only_enabled_kinds_read_identifiers_from_the_query() -> None:
    # GP-2026-0142 is a PERMIT_CASE or a GENERIC_CODE. With only BOE_ID enabled it is not read.
    assert identifier_norms("GP-2026-0142", kinds={IdentifierKind.BOE_ID}) == ()
    assert identifier_norms("GP-2026-0142", kinds={IdentifierKind.GENERIC_CODE}) == ("GP20260142",)


def test_plain_words_and_punctuation_have_no_norms() -> None:
    for query in ("setbacks", "!!! ???", "...", "--", "What are the setbacks?"):
        assert identifier_norms(query, kinds=EXTRACTION_KINDS) == (), query


# -- trigram fallback rules ----------------------------------------------------------------------


def test_threshold_and_norm_length_constants() -> None:
    assert TRIGRAM_SIMILARITY_THRESHOLD == 0.6
    assert TRIGRAM_MIN_NORM_CHARS == 5
    assert MAX_TRIGRAM_NORMS == 4
    assert IDENTIFIER_CANDIDATE_LIMIT == 50


def test_threshold_sql_is_the_fixed_set_local_of_the_constant() -> None:
    statement = ps._TRIGRAM_THRESHOLD_SQL.text
    assert statement == f"SET LOCAL pg_trgm.similarity_threshold = {TRIGRAM_SIMILARITY_THRESHOLD}"


def test_norms_with_an_exact_row_never_fall_back() -> None:
    assert trigram_fallback_norms(["GP2026014", "ZON2024001"], ["GP2026014"]) == ("ZON2024001",)


def test_short_norms_never_fall_back_to_trigram() -> None:
    assert trigram_fallback_norms(["AB12", "AB123", "ABCDE"], []) == ("AB123", "ABCDE")
    assert trigram_fallback_norms(["AB1"], []) == ()


def test_fallback_is_capped_per_query() -> None:
    norms = [f"GP20260{n:03d}" for n in range(10)]
    assert len(trigram_fallback_norms(norms, [])) == MAX_TRIGRAM_NORMS


# -- SQL structure -------------------------------------------------------------------------------


def test_exact_lookup_is_a_bound_btree_probe_on_the_tenant_norm() -> None:
    sql, params = _compile(exact_identifier_chunks_stmt(_scope(), ("GP20260142", PAYLOAD)))
    assert "chunk_identifiers.tenant_id = " in sql
    assert "chunk_identifiers.identifier_norm = ANY" in sql
    assert "GP20260142" not in sql and PAYLOAD not in sql
    assert any(value == ["GP20260142", PAYLOAD] for value in params.values())
    assert "GROUP BY chunks.id" in sql
    assert "count(DISTINCT chunk_identifiers.identifier_norm)" in sql


def test_exact_norm_probe_is_distinct_and_joined_to_the_eligible_scope() -> None:
    sql, _ = _compile(exact_identifier_norms_stmt(_scope(), ("GP20260142",)))
    assert sql.lstrip().startswith("SELECT DISTINCT")
    assert "documents.search_version_id = document_versions.id" in sql


def test_trigram_probe_uses_the_percent_operator_bound_and_not_like() -> None:
    sql, params = _compile(trigram_identifier_chunks_stmt(_scope(), "GP2026014"))
    assert "identifier_norm %% " in sql  # escaped % for the psycopg driver
    assert "similarity(chunk_identifiers.identifier_norm" in sql
    assert "starts_with(chunk_identifiers.identifier_norm, " in sql  # partial input only
    assert "char_length(chunk_identifiers.identifier_norm) > char_length(" in sql  # strictly longer
    assert "GP2026014" not in sql
    assert "GP2026014" in params.values()
    upper = sql.upper()
    for forbidden in (" LIKE ", " ILIKE ", " ~ ", " SIMILAR TO "):
        assert forbidden not in upper, forbidden


def test_every_identifier_statement_reuses_the_eligibility_predicates_once() -> None:
    scope = _scope()
    eligible_sql, _ = _compile(eligible_chunks_stmt(scope))
    assert "documents.search_version_id = document_versions.id" in eligible_sql
    for stmt in (
        exact_identifier_chunks_stmt(scope, ("GP20260142",)),
        exact_identifier_norms_stmt(scope, ("GP20260142",)),
        trigram_identifier_chunks_stmt(scope, "GP2026014"),
    ):
        sql, _ = _compile(stmt)
        assert sql.count("index_generations.status = ") == 1
        assert sql.count("documents.search_version_id = document_versions.id") == 1
        assert "chunk_identifiers.tenant_id = " in sql
        assert "JOIN chunk_identifiers" in sql


def test_lexical_statement_has_the_accent_and_legacy_branches_with_bound_configs() -> None:
    sql, params = _compile(keyword_candidates_stmt(_scope(), "edificacion"))
    assert "chunks.search_vector_simple IS NOT NULL" in sql
    assert "chunks.search_vector_simple IS NULL" in sql
    assert " || " in sql  # websearch(dkms_es) || websearch(dkms_en)
    assert "dkms_es" not in sql and "dkms_en" not in sql and "dkms_simple" not in sql
    values = [str(value) for value in params.values()]
    assert all(name in values for name in ("dkms_es", "dkms_en", "dkms_simple"))
    assert "@@" in sql


def test_lexical_statement_still_refuses_a_config_outside_the_allowlist() -> None:
    with pytest.raises(ValueError):
        ps._config("dkms_unknown")
    assert ps._config("dkms_simple") is not None


def test_adversarial_payload_is_a_bound_value_in_every_statement() -> None:
    scope = _scope()
    for stmt in (
        keyword_candidates_stmt(scope, PAYLOAD),
        exact_identifier_chunks_stmt(scope, (PAYLOAD,)),
        trigram_identifier_chunks_stmt(scope, PAYLOAD),
    ):
        sql, params = _compile(stmt)
        assert PAYLOAD not in sql
        assert any(value == PAYLOAD or value == [PAYLOAD] for value in params.values())


# -- settings ------------------------------------------------------------------------------------


def test_identifier_weight_default_is_two_and_is_positive() -> None:
    assert Settings(_env_file=None, environment="test").search_identifier_weight == 2.0


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf"])
def test_identifier_weight_must_be_finite_and_positive(
    raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DKMS_SEARCH_IDENTIFIER_WEIGHT", raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test")


def test_identifier_weight_reads_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_SEARCH_IDENTIFIER_WEIGHT", "3.5")
    assert Settings(_env_file=None, environment="test").search_identifier_weight == 3.5
