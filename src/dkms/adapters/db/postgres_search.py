"""Lexical and exact-identifier candidates on PostgreSQL (plan sections 8.4; MVP-025).

Every candidate row comes from ``eligible_chunks_stmt(scope)`` (MVP-024). This module adds only
lexical predicates, the exact-identifier flag, the keyword score and the ordering. It never writes
its own tenant, owner, visibility, lifecycle, generation or collection predicate.

Two branches are combined with ``UNION ALL``, each built on the shared eligible statement:

* lexical: an eligible chunk matches FTS in its own fixed language config, or the ``simple``
  identifier vector, or its document title, authorized version filename or reference ID equals
  the normalized query literally;
* anchor: an eligible exact-only document hit (title, filename or reference equal, no lexical hit
  anywhere in its active generation) returns the generation's first chunk (lowest ordinal) as its
  citation anchor.

The branches are disjoint, so each chunk appears at most once. ``LIMIT`` is applied to the union
of already-scoped rows, never before the scope predicate.

Query text, normalized terms and config names are bound parameters. The only SQL constants are the
fixed config names in ``_LEXICAL_CONFIGS``. Nothing uses ``LIKE``, regex or string concatenation
with client input. Websearch and phrase tsquery parsers do not raise on arbitrary text; a query
without lexemes matches nothing.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Float,
    Select,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
    union_all,
)
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from dkms.adapters.db.models import (
    ChunkRow,
    DocumentReferenceRow,
    DocumentRow,
    DocumentVersionRow,
)
from dkms.adapters.db.scope import SearchScope, eligible_chunks_stmt

__all__ = [
    "KEYWORD_CANDIDATE_LIMIT",
    "KeywordCandidate",
    "keyword_candidates",
    "is_identifier_like",
    "keyword_candidates_stmt",
    "normalize_exact_term",
]

KEYWORD_CANDIDATE_LIMIT: Final = 50
MAX_EXACT_TERM_CHARS: Final = 512  # DocumentRow.title is bounded to 512 characters.

# Fixed allowlist of text search configurations (plan 8.4). Same values as language_config_for:
# en->english, es->spanish, und->simple. Never client input.
_LEXICAL_CONFIGS: Final = ("english", "spanish", "simple")
_IDENTIFIER_CONFIG: Final = "simple"

# Chunk-like entities: ``ChunkRow`` or an alias of it. Typed Any because SQLAlchemy column
# attributes on aliases are not visible to mypy.
ChunkEntity = Any


@dataclass(frozen=True)
class KeywordCandidate:
    """One lexical candidate for RRF fusion (MVP-026). Plain values, no ORM objects."""

    chunk_id: UUID
    rank_position: int  # 1-based position after ordering
    keyword_score: float  # ts_rank_cd of the best matching vector; 0.0 for anchors
    exact_match: bool  # title, original filename, reference or literal identifier in content


def normalize_exact_term(value: str) -> str:
    """Bounded normalization for literal title/filename/reference equality.

    NFC, runs of whitespace collapsed, leading/trailing whitespace removed, then lower-cased. The
    SQL side compares ``lower(btrim(column))`` with this value. Returns "" when the term is empty
    or longer than any stored title, so no exact match is attempted.
    """
    collapsed = " ".join(unicodedata.normalize("NFC", value).split())
    if not collapsed or len(collapsed) > MAX_EXACT_TERM_CHARS:
        return ""
    return collapsed.lower()


def _config(name: str) -> ColumnElement[Any]:
    if name not in _LEXICAL_CONFIGS:
        raise ValueError("text search config must be in the fixed allowlist")
    return cast(literal(name), REGCONFIG)


def _websearch(config_name: str, query: str) -> ColumnElement[Any]:
    return func.websearch_to_tsquery(_config(config_name), literal(query))


def _phrase(config_name: str, query: str) -> ColumnElement[Any]:
    return func.phraseto_tsquery(_config(config_name), literal(query))


def _fts_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    """FTS hit using the chunk's own config only (a foreign-config query never matches)."""
    return or_(
        *[
            and_(
                chunk.language_config == config_name,
                chunk.search_vector.op("@@", return_type=Boolean)(_websearch(config_name, query)),
            )
            for config_name in _LEXICAL_CONFIGS
        ]
    )


def _identifier_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    match: ColumnElement[bool] = chunk.identifier_vector.op("@@", return_type=Boolean)(
        _websearch(_IDENTIFIER_CONFIG, query)
    )
    return match


def _lexical_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    return or_(_fts_match(chunk, query), _identifier_match(chunk, query))


def _keyword_score(chunk: ChunkEntity, query: str) -> ColumnElement[float]:
    """Best of the chunk's own-config FTS rank and its identifier rank; 0 when unmatched."""
    own_config = case(
        *[
            (
                chunk.language_config == config_name,
                func.ts_rank_cd(chunk.search_vector, _websearch(config_name, query)),
            )
            for config_name in _LEXICAL_CONFIGS
        ],
        else_=literal(0.0),
    )
    identifier = func.ts_rank_cd(chunk.identifier_vector, _websearch(_IDENTIFIER_CONFIG, query))
    return cast(func.greatest(own_config, identifier), Float)


def _document_exact(term: str) -> ColumnElement[bool]:
    """Literal equality on the document title, the authorized version filename or a reference.

    ``DocumentVersionRow`` is the chunk's own version (the published one under the shared scope),
    so the filename is matched only through authorized version metadata.
    """
    return or_(
        func.lower(func.btrim(DocumentRow.title)) == term,
        func.lower(func.btrim(DocumentVersionRow.original_filename)) == term,
        exists(
            select(DocumentReferenceRow.document_id)
            .where(
                DocumentReferenceRow.tenant_id == DocumentRow.tenant_id,
                DocumentReferenceRow.document_id == DocumentRow.id,
                func.lower(func.btrim(DocumentReferenceRow.ref_id)) == term,
            )
            .correlate_except(DocumentReferenceRow)
        ),
    )


_IDENTIFIER_CONNECTORS: Final = frozenset("-_/.:#")


def is_identifier_like(query: str) -> bool:
    """True when the query is an identifier: a digit, or a connector between alphanumerics.

    Examples that are identifier-like: ``ZON-2024-001``, ``A/12``, ``PERMIT_REF-1``, ``BP.2026``.
    Examples that are not: ``setbacks``, ``What are the setbacks?``, ``setbacks.``, ``-foo-``,
    ``a, b``, ``"setbacks"``. Connectors are ``- _ / . : #`` and count only when both neighbours
    are alphanumeric (Unicode letters included); a leading or trailing connector does not count.
    The function is pure. Only identifier-like queries can make a chunk an exact in-content
    identifier hit, so sentence punctuation no longer enables the phrase boost.
    """
    text = query.strip()
    if any(ch.isdigit() for ch in text):
        return True
    return any(
        ch in _IDENTIFIER_CONNECTORS
        and 0 < index < len(text) - 1
        and text[index - 1].isalnum()
        and text[index + 1].isalnum()
        for index, ch in enumerate(text)
    )


def _identifier_phrase(query: str) -> ColumnElement[bool]:
    """The query tokens occur adjacently in the chunk (identifier-like queries only)."""
    if not is_identifier_like(query):
        return literal(False)
    return ChunkRow.identifier_vector.op("@@", return_type=Boolean)(
        _phrase(_IDENTIFIER_CONFIG, query)
    )


def keyword_candidates_stmt(
    scope: SearchScope, query: str, *, limit: int = KEYWORD_CANDIDATE_LIMIT
) -> Select[Any]:
    """Ordered, limited lexical candidates over ``scope``. Run on the scope's snapshot session.

    Columns: ``chunk_id``, ``exact`` (1 or 0), ``score`` (float). Ordering: exact DESC, score DESC,
    chunk_id ASC. An empty normalized query with no lexemes yields no rows.
    """
    term = normalize_exact_term(query)
    doc_exact: ColumnElement[bool] = _document_exact(term) if term else literal(False)

    lexical_branch = (
        eligible_chunks_stmt(scope)
        .where(_lexical_match(ChunkRow, query))
        .with_only_columns(
            ChunkRow.id.label("chunk_id"),
            case((or_(doc_exact, _identifier_phrase(query)), 1), else_=0).label("exact"),
            _keyword_score(ChunkRow, query).label("score"),
        )
    )

    # First chunk of the chunk's own generation (lowest ordinal). Scoped by the outer row's
    # tenant and generation, so it only ever reads rows the eligible scope already admits.
    gen_peer = aliased(ChunkRow)
    first_ordinal = (
        select(func.min(gen_peer.ordinal))
        .where(
            gen_peer.tenant_id == ChunkRow.tenant_id,
            gen_peer.index_generation_id == ChunkRow.index_generation_id,
        )
        .correlate_except(gen_peer)
        .scalar_subquery()
    )
    lexical_peer = aliased(ChunkRow)
    generation_has_lexical_hit = exists(
        select(lexical_peer.id)
        .where(
            lexical_peer.tenant_id == ChunkRow.tenant_id,
            lexical_peer.index_generation_id == ChunkRow.index_generation_id,
            _lexical_match(lexical_peer, query),
        )
        .correlate_except(lexical_peer)
    )
    anchor_branch = (
        eligible_chunks_stmt(scope)
        .where(
            doc_exact,
            ChunkRow.ordinal == first_ordinal,
            ~generation_has_lexical_hit,
        )
        .with_only_columns(
            ChunkRow.id.label("chunk_id"),
            literal(1).label("exact"),
            cast(literal(0.0), Float).label("score"),
        )
    )

    candidates = union_all(lexical_branch, anchor_branch).subquery("lexical_candidates")
    return (
        select(candidates.c.chunk_id, candidates.c.exact, candidates.c.score)
        .order_by(candidates.c.exact.desc(), candidates.c.score.desc(), candidates.c.chunk_id.asc())
        .limit(limit)
    )


def keyword_candidates(
    session: Session,
    scope: SearchScope,
    query: str,
    *,
    limit: int = KEYWORD_CANDIDATE_LIMIT,
) -> list[KeywordCandidate]:
    """Lexical candidates for one resolved scope, ready for MVP-026 fusion.

    No total count is computed and nothing outside the scope reaches the LIMIT.
    """
    rows = session.execute(keyword_candidates_stmt(scope, query, limit=limit)).all()
    return [
        KeywordCandidate(
            chunk_id=row.chunk_id,
            rank_position=position,
            keyword_score=float(row.score),
            exact_match=bool(row.exact),
        )
        for position, row in enumerate(rows, start=1)
    ]
