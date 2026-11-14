"""Lexical and identifier candidates on PostgreSQL (plan sections 8.4, 7.6; MVP-025; S11-014d).

Every candidate row comes from ``eligible_chunks_stmt(scope)`` (MVP-024). This module adds only
lexical predicates, identifier joins, the exact-identifier flag, the keyword score and the ordering.
It never writes its own tenant, owner, visibility, lifecycle, generation or collection predicate.

Lexical branch (``keyword_candidates_stmt``). Two families of chunks, decided per row:

* new chunks (``search_vector_simple`` IS NOT NULL, indexed by S11-014c): the FTS vector
  ``search_vector`` matches the OR of ``websearch_to_tsquery('dkms_es')`` and
  ``websearch_to_tsquery('dkms_en')``, or ``search_vector_simple`` matches
  ``websearch_to_tsquery('dkms_simple')`` (design 7.6). Accent folding comes from the configs.
* legacy chunks (``search_vector_simple`` IS NULL, indexed before S11-014c, until REFRESH_LEXICAL):
  the Stage 1 predicate, unchanged: FTS in the chunk's own config (``language_config``) or the
  ``identifier_vector`` simple branch.

Both families also match a document-level literal (title, authorized filename, reference ID) through
the anchor branch. The branches are disjoint, so each chunk appears at most once.

Identifier branch (``identifier_candidates``). Normalized identifiers of the query (domain
``extract_query_identifiers``) are matched exactly against ``chunk_identifiers`` (B-tree on
``(tenant_id, identifier_norm)``). A norm with no exact row in the scope may fall back to trigram
similarity ``>= 0.6`` (``%`` operator, threshold set LOCAL in the snapshot), only when the stored
norm is longer and starts with the query norm (partial input). Exact matches come before trigram
matches. Every identifier statement joins ``chunk_identifiers`` to eligible chunks.

``LIMIT`` is applied to the union of already-scoped rows, never before the scope predicate.

Query text, normalized identifier values and config names are bound parameters. The only SQL
constants are the fixed config names in ``_SEARCH_CONFIGS`` and the threshold ``SET LOCAL``.
Nothing uses ``LIKE``, regex, or string concatenation with client input. Websearch and phrase
tsquery parsers do not raise on arbitrary text; a query without lexemes matches nothing.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Float,
    Select,
    Text,
    and_,
    any_,
    case,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY, REGCONFIG
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from dkms.adapters.db.models import (
    ChunkIdentifierRow,
    ChunkRow,
    DocumentReferenceRow,
    DocumentRow,
    DocumentVersionRow,
)
from dkms.adapters.db.scope import (
    SearchScope,
    eligible_chunks_stmt,
    eligible_identifier_chunks_stmt,
)
from dkms.domain.identifiers import EXTRACTION_KINDS, IdentifierKind, extract_query_identifiers

__all__ = [
    "IDENTIFIER_CANDIDATE_LIMIT",
    "KEYWORD_CANDIDATE_LIMIT",
    "TRIGRAM_MIN_NORM_CHARS",
    "TRIGRAM_SIMILARITY_THRESHOLD",
    "IdentifierCandidate",
    "KeywordCandidate",
    "identifier_candidates",
    "identifier_norms",
    "is_identifier_like",
    "keyword_candidates",
    "keyword_candidates_stmt",
    "normalize_exact_term",
    "trigram_fallback_norms",
]

KEYWORD_CANDIDATE_LIMIT: Final = 50
IDENTIFIER_CANDIDATE_LIMIT: Final = 50
MAX_EXACT_TERM_CHARS: Final = 512  # DocumentRow.title is bounded to 512 characters.

# Identifier bounds (S11-014d). Exact lookup takes the first distinct query norms (query order).
MAX_QUERY_IDENTIFIER_NORMS: Final = 32
# Norms shorter than this never fall back to trigram: short strings share many trigrams by chance.
TRIGRAM_MIN_NORM_CHARS: Final = 5
# At most this many trigram statements per query (one statement per fallback norm).
MAX_TRIGRAM_NORMS: Final = 4
# pg_trgm threshold for the % operator (design 7.6: similarity >= 0.6 for partial input).
TRIGRAM_SIMILARITY_THRESHOLD: Final = 0.6
# Fixed statement, no interpolation. The value must equal TRIGRAM_SIMILARITY_THRESHOLD (unit test).
# SET LOCAL lasts until the snapshot transaction ends. It is allowed in a READ ONLY transaction
# (it changes session state, not data), which the S11-014d integration test proves.
_TRIGRAM_THRESHOLD_SQL: Final = text("SET LOCAL pg_trgm.similarity_threshold = 0.6")

# Fixed allowlist of text search configurations. ``_LEXICAL_CONFIGS`` are the Stage 1 names used
# by legacy chunks (same values as language_config_for: en->english, es->spanish, und->simple).
# ``dkms_*`` are the accent-folding configurations of migration 0008 (design 7.6). Never client
# input.
_LEXICAL_CONFIGS: Final = ("english", "spanish", "simple")
_IDENTIFIER_CONFIG: Final = "simple"
_ACCENT_ES_CONFIG: Final = "dkms_es"
_ACCENT_EN_CONFIG: Final = "dkms_en"
_ACCENT_SIMPLE_CONFIG: Final = "dkms_simple"
_SEARCH_CONFIGS: Final = (
    *_LEXICAL_CONFIGS,
    _ACCENT_ES_CONFIG,
    _ACCENT_EN_CONFIG,
    _ACCENT_SIMPLE_CONFIG,
)
_TEXT_ARRAY = ARRAY(Text())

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


@dataclass(frozen=True)
class IdentifierCandidate:
    """One identifier candidate for RRF fusion (S11-014d). Plain values, no ORM objects.

    ``exact_match`` is True for an equal normalized identifier (``similarity`` is 1.0). False marks
    a trigram fallback; ``similarity`` is then the best pg_trgm similarity of the chunk (>= 0.6).
    """

    chunk_id: UUID
    rank_position: int  # 1-based position in the identifier ranking
    exact_match: bool
    similarity: float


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
    if name not in _SEARCH_CONFIGS:
        raise ValueError("text search config must be in the fixed allowlist")
    return cast(literal(name), REGCONFIG)


def _websearch(config_name: str, query: str) -> ColumnElement[Any]:
    return func.websearch_to_tsquery(_config(config_name), literal(query))


def _phrase(config_name: str, query: str) -> ColumnElement[Any]:
    return func.phraseto_tsquery(_config(config_name), literal(query))


def _accent_query(query: str) -> ColumnElement[Any]:
    """``websearch(dkms_es) || websearch(dkms_en)``: the query for a chunk's ``search_vector``.

    The chunk vector was built with one of dkms_es, dkms_en or dkms_simple, chosen by language, so
    the query side ORs the two language configurations (design 7.6). ``||`` on tsquery is OR.
    """
    return _websearch(_ACCENT_ES_CONFIG, query).op("||")(_websearch(_ACCENT_EN_CONFIG, query))


def _legacy_fts_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    """Legacy FTS hit using the chunk's own config only (a foreign-config query never matches)."""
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


def _new_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    """S11-014c chunk: accent-folded FTS over both language configs, or the simple vector."""
    return and_(
        chunk.search_vector_simple.is_not(None),
        or_(
            chunk.search_vector.op("@@", return_type=Boolean)(_accent_query(query)),
            chunk.search_vector_simple.op("@@", return_type=Boolean)(
                _websearch(_ACCENT_SIMPLE_CONFIG, query)
            ),
        ),
    )


def _legacy_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    """Pre-S11-014c chunk (``search_vector_simple`` IS NULL): the Stage 1 predicate, unchanged."""
    return and_(
        chunk.search_vector_simple.is_(None),
        or_(_legacy_fts_match(chunk, query), _identifier_match(chunk, query)),
    )


def _lexical_match(chunk: ChunkEntity, query: str) -> ColumnElement[bool]:
    return or_(_new_match(chunk, query), _legacy_match(chunk, query))


def _keyword_score(chunk: ChunkEntity, query: str) -> ColumnElement[float]:
    """Rank of the matched vectors, as ``greatest(ts_rank_cd(...))``; 0 when unmatched.

    Legacy chunks: the Stage 1 value (own-config FTS rank or identifier rank, the greater). New
    chunks: the greater of the accent-folded FTS rank and the simple vector rank. Default
    normalization in both, as before.
    """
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
    legacy = func.greatest(own_config, identifier)
    current = func.greatest(
        func.ts_rank_cd(chunk.search_vector, _accent_query(query)),
        func.ts_rank_cd(chunk.search_vector_simple, _websearch(_ACCENT_SIMPLE_CONFIG, query)),
    )
    return cast(case((chunk.search_vector_simple.is_(None), legacy), else_=current), Float)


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
    text_value = query.strip()
    if any(ch.isdigit() for ch in text_value):
        return True
    return any(
        ch in _IDENTIFIER_CONNECTORS
        and 0 < index < len(text_value) - 1
        and text_value[index - 1].isalnum()
        and text_value[index + 1].isalnum()
        for index, ch in enumerate(text_value)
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


# -- identifier branch (S11-014d) ------------------------------------------------------------


def identifier_norms(
    query: str, *, kinds: Collection[IdentifierKind] = EXTRACTION_KINDS
) -> tuple[str, ...]:
    """Distinct normalized identifiers of the query, in query order, at most the bound.

    Built from the domain extraction with the enabled kinds (``DKMS_IDENTIFIER_PATTERNS``). Pure.
    """
    distinct: dict[str, None] = {}
    for match in extract_query_identifiers(query, kinds=kinds):
        distinct.setdefault(match.norm, None)
    return tuple(list(distinct)[:MAX_QUERY_IDENTIFIER_NORMS])


def trigram_fallback_norms(norms: Collection[str], exact_norms: Collection[str]) -> tuple[str, ...]:
    """Norms that may fall back to trigram: no exact row in scope, and long enough. Pure.

    A norm that has an exact row in scope never falls back, so partial input cannot push a
    similar identifier above (or next to) a true exact hit. Norms under
    ``TRIGRAM_MIN_NORM_CHARS`` never fall back. At most ``MAX_TRIGRAM_NORMS`` are kept, in order.
    The fallback itself only accepts longer stored norms that start with the query norm (partial
    input); see ``trigram_identifier_chunks_stmt``.
    """
    exact = set(exact_norms)
    eligible = [n for n in norms if n not in exact and len(n) >= TRIGRAM_MIN_NORM_CHARS]
    return tuple(eligible[:MAX_TRIGRAM_NORMS])


def exact_identifier_norms_stmt(scope: SearchScope, norms: Collection[str]) -> Select[Any]:
    """Distinct norms of ``norms`` that have at least one row in the eligible scope."""
    return (
        eligible_identifier_chunks_stmt(scope)
        .where(
            ChunkIdentifierRow.identifier_norm == any_(literal(list(norms), _TEXT_ARRAY)),
        )
        .with_only_columns(ChunkIdentifierRow.identifier_norm.label("norm"))
        .distinct()
    )


def exact_identifier_chunks_stmt(
    scope: SearchScope, norms: Collection[str], *, limit: int = IDENTIFIER_CANDIDATE_LIMIT
) -> Select[Any]:
    """Eligible chunks with an identifier row equal to one of ``norms`` (B-tree lookup).

    Columns: ``chunk_id``, ``matched`` (number of distinct query norms the chunk carries).
    Ordering: matched DESC, chunk_id ASC. A chunk that carries two query identifiers ranks first.
    """
    matched = func.count(ChunkIdentifierRow.identifier_norm.distinct())
    return (
        eligible_identifier_chunks_stmt(scope)
        .where(
            ChunkIdentifierRow.identifier_norm == any_(literal(list(norms), _TEXT_ARRAY)),
        )
        .with_only_columns(ChunkRow.id.label("chunk_id"), matched.label("matched"))
        .group_by(ChunkRow.id)
        .order_by(matched.desc(), ChunkRow.id.asc())
        .limit(limit)
    )


def trigram_identifier_chunks_stmt(
    scope: SearchScope, norm: str, *, limit: int = IDENTIFIER_CANDIDATE_LIMIT
) -> Select[Any]:
    """Eligible chunks with a LONGER identifier row that starts with ``norm`` and is similar to it.

    Partial input only (S11-014d driver decision, option B). Three predicates, all on bound values:
    ``starts_with(identifier_norm, :norm)`` (prefix, no LIKE), ``char_length(identifier_norm)``
    greater than ``char_length(:norm)`` (strictly longer stored norm) and
    ``identifier_norm % :norm``
    (similarity at the threshold set in the snapshot). A full-length sibling identifier, for
    example MVP030CENV2 against MVP030CENV1, never matches, because equal length is refused.

    Columns: ``chunk_id``, ``similarity`` (best pg_trgm similarity of the chunk).
    Ordering: similarity DESC, chunk_id ASC. Run after ``_TRIGRAM_THRESHOLD_SQL`` in the same
    snapshot.
    """
    probe = literal(norm, Text)
    stored = ChunkIdentifierRow.identifier_norm
    best = func.max(func.similarity(stored, probe))
    return (
        eligible_identifier_chunks_stmt(scope)
        .where(
            func.starts_with(stored, probe),
            func.char_length(stored) > func.char_length(probe),
            stored.op("%", return_type=Boolean)(probe),
        )
        .with_only_columns(ChunkRow.id.label("chunk_id"), best.label("similarity"))
        .group_by(ChunkRow.id)
        .order_by(best.desc(), ChunkRow.id.asc())
        .limit(limit)
    )


def identifier_candidates(
    session: Session,
    scope: SearchScope,
    query: str,
    *,
    kinds: Collection[IdentifierKind] = EXTRACTION_KINDS,
    limit: int = IDENTIFIER_CANDIDATE_LIMIT,
) -> list[IdentifierCandidate]:
    """Identifier candidates for one resolved scope: exact matches first, trigram fallbacks after.

    Runs on the scope's snapshot session. Step 1: exact norm lookup (one statement) and the set of
    query norms that have a row in scope. Step 2: trigram fallback, only for norms without an exact
    row and with at least ``TRIGRAM_MIN_NORM_CHARS`` characters. A chunk appears once: an exact
    chunk is never repeated as a trigram candidate. No identifier in the query gives no candidate.
    """
    norms = identifier_norms(query, kinds=kinds)
    if not norms:
        return []
    exact_rows = session.execute(exact_identifier_chunks_stmt(scope, norms, limit=limit)).all()
    exact_norms = set(session.scalars(exact_identifier_norms_stmt(scope, norms)).all())
    fallback = trigram_fallback_norms(norms, exact_norms)

    ordered: list[tuple[UUID, bool, float]] = [(row.chunk_id, True, 1.0) for row in exact_rows]
    seen = {row.chunk_id for row in exact_rows}
    if fallback:
        session.execute(_TRIGRAM_THRESHOLD_SQL)
        best: dict[UUID, float] = {}
        for norm in fallback:
            for row in session.execute(trigram_identifier_chunks_stmt(scope, norm, limit=limit)):
                if row.chunk_id in seen:
                    continue
                best[row.chunk_id] = max(best.get(row.chunk_id, 0.0), float(row.similarity))
        ordered.extend(
            (chunk_id, False, similarity)
            for chunk_id, similarity in sorted(best.items(), key=lambda item: (-item[1], item[0]))
        )
    return [
        IdentifierCandidate(
            chunk_id=chunk_id,
            rank_position=position,
            exact_match=exact,
            similarity=similarity,
        )
        for position, (chunk_id, exact, similarity) in enumerate(ordered[:limit], start=1)
    ]
