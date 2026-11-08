"""MVP-025: SQL structure of the lexical candidate query (no database).

Compiles ``keyword_candidates_stmt`` with the psycopg PostgreSQL dialect and checks that every
branch reuses the MVP-024 eligibility predicates, that query text stays a bound parameter, that
the fixed config allowlist matches ``language_config_for``, and that term normalization is bounded.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from dkms.adapters.db.postgres_search import (
    _LEXICAL_CONFIGS,
    KEYWORD_CANDIDATE_LIMIT,
    _config,
    is_identifier_like,
    keyword_candidates_stmt,
    normalize_exact_term,
)
from dkms.adapters.db.repositories.indexing import language_config_for
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope, eligible_chunks_stmt
from dkms.domain.identity import IdentityContext

pytestmark = [pytest.mark.security]

TENANT = "tenant-one"
PAYLOADS = ("'; DROP TABLE chunks;--", "x' OR '1'='1", "%_\\", "a&b|!c:*")


def _scope(*, collections: bool = True) -> SearchScope:
    identity = IdentityContext(tenant_id=TENANT, user_id="alice", roles=frozenset(), request_id="r")
    return SearchScope(
        identity=identity,
        collection_ids=(uuid.uuid4(),) if collections else None,
        document_types=("permit",),
        reference=("PERMIT", "REF-1"),
        version_scope="published",
        version_ids=(),
        _resolved=RESOLVED,
    )


def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=postgresql.psycopg.dialect())
    return str(compiled), dict(compiled.params)


def test_config_allowlist_matches_language_mapping() -> None:
    mapped = {language_config_for(lang) for lang in ("en", "es", "und")}
    assert set(_LEXICAL_CONFIGS) == mapped == {"english", "spanish", "simple"}


def test_config_outside_allowlist_is_refused() -> None:
    with pytest.raises(ValueError):
        _config("pg_catalog.english")


def test_normalization_is_bounded_and_literal() -> None:
    assert normalize_exact_term("  ZON-2024-001 ") == "zon-2024-001"
    assert normalize_exact_term("Solicitud   de\tPermiso") == "solicitud de permiso"
    assert normalize_exact_term("") == ""
    assert normalize_exact_term("   ") == ""
    assert normalize_exact_term("x" * 513) == ""
    assert normalize_exact_term("x" * 512) == "x" * 512


def test_query_payloads_are_bound_parameters_only() -> None:
    for payload in PAYLOADS:
        sql, params = _compile(keyword_candidates_stmt(_scope(), payload))
        assert payload not in sql
        assert any(value == payload for value in params.values())


def test_no_pattern_matching_or_regex_operators_are_emitted() -> None:
    sql, _ = _compile(keyword_candidates_stmt(_scope(), "permiso"))
    upper = sql.upper()
    for forbidden in (" LIKE ", " ILIKE ", " ~ ", " ~* ", " SIMILAR TO "):
        assert forbidden not in upper, forbidden


def test_every_branch_reuses_the_shared_eligibility_predicates() -> None:
    sql, _ = _compile(keyword_candidates_stmt(_scope(), "permiso"))
    eligible_sql, _ = _compile(eligible_chunks_stmt(_scope()))
    # The published-pointer and tenant terms come from eligible_chunks_stmt, once per branch.
    assert "documents.search_version_id = document_versions.id" in eligible_sql
    assert sql.count("documents.search_version_id = document_versions.id") == 2
    assert sql.count("index_generations.status = ") == 2


def test_only_fixed_configs_are_cast_to_regconfig() -> None:
    sql, _ = _compile(keyword_candidates_stmt(_scope(), "permiso"))
    assert sql.count("AS REGCONFIG") > 0
    assert "spanish" not in sql and "english" not in sql  # names are bound, not inlined


def test_ordering_and_limit_follow_the_scope() -> None:
    sql, _ = _compile(keyword_candidates_stmt(_scope(), "permiso"))
    assert "ORDER BY lexical_candidates.exact DESC" in sql
    assert "lexical_candidates.chunk_id ASC" in sql
    # LIMIT is outside both scoped branches (after UNION ALL), never inside one of them.
    assert sql.index("UNION ALL") < sql.index("LIMIT")
    assert KEYWORD_CANDIDATE_LIMIT == 50


@pytest.mark.parametrize(
    "query",
    ["ZON-2024-001", "A/12", "PRM-778", "PERMIT_REF-1", "BP.2026", "12", "lote 3", "x#7", "a:b1"],
)
def test_identifier_like_queries_contain_a_digit_or_an_internal_connector(query: str) -> None:
    assert is_identifier_like(query)


@pytest.mark.parametrize(
    "query",
    [
        "setbacks",
        "Solicitud de permiso",
        "   ",
        "",
        "What are the setbacks?",
        "What are the setbacks",
        "setbacks.",
        "¿Qué es?",
        "a, b",
        '"setbacks"',
        "-foo-",
        "--",
        "!!! ??? ...",
        "de la y",
    ],
)
def test_plain_text_and_sentence_punctuation_are_not_identifier_like(query: str) -> None:
    assert not is_identifier_like(query)


def test_unicode_letters_count_as_alphanumeric_for_connectors() -> None:
    assert is_identifier_like("Año-B")  # not a digit, but a connector between letters
    assert not is_identifier_like("-año-")
