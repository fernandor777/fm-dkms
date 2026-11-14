"""Exact identifiers for lexical search (design v0.3.0 sections 5.2 and 7.6; DKMS-014; S11-014b).

Pure: standard library only, no I/O, no adapters. The module provides:

* ``normalize_identifier``: the one normalization rule used at index time (``chunk_identifiers``)
  and at query time. It folds accents, upper-cases and keeps only ``A-Z`` and ``0-9``, so
  ``GP-2026-0142``, ``gp 2026/0142``, ``GP20260142`` and ``gp–2026–0142`` all give ``GP20260142``.
* ``extract_identifiers`` and ``extract_query_identifiers``: find identifier spans in text or in a
  query with the pattern set ``DEFAULT_PATTERNS``.
* ``pattern_set_fingerprint``: a stable hash of the pattern set. ``pipeline_fingerprint``
  (S11-014c) includes it, so changing any pattern forces a ``REFRESH_LEXICAL`` run.

Kinds and precedence. A span that several patterns match is reported once, under the first kind
in ``_PRECEDENCE``: ``BOE_ID`` > ``PERMIT_CASE`` > ``CADASTRAL_REF`` > ``ARTICLE_REF`` >
``GENERIC_CODE``. Overlapping spans are resolved the same way, then by length (longer wins). The
kinds ``TITLE`` and ``DOCUMENT_REF`` are not pattern kinds: they come from document titles and
``document_references.ref_id`` and are never extracted from text.

Bounds and linearity. Each call scans at most ``MAX_TEXT_CHARS`` characters. A match that ends
within one character of that cut is dropped, because the text after the cut could extend it. At
most ``MAX_MATCHES`` results are returned.
Every pattern uses bounded or possessive quantifiers and token-boundary lookarounds, so matching
takes time linear in its input.

Deliberate trade-offs:

* ``ARTICLE_REF`` ``art. 12.3`` has the norm ``ART123``. The dot separator is dropped on purpose,
  so ``art. 12.3`` and ``art. 123`` share a norm. Exact search can then return both.
* ``GENERIC_CODE`` is intentionally loose. Tokens such as ``No.12`` match because they mix
  letters, digits and a connector. Dates in numeric form (``2026-05-12``), version
  numbers (``v1.2.3``), decimal amounts (``USD250.00``) and month-name dates are excluded.
* ``PERMIT_CASE`` allows space separators, so ``Plan 2026 0142`` matches, and a year-then-serial
  pair after a word, such as ``Ejercicio 2024/2025``, can match as well. A two-digit serial is
  refused when a dash or slash and a digit follow it, so ``Fecha 2026-05-12`` does not match. A
  bare year-month such as ``Fecha 2026-05`` still matches.
"""

from __future__ import annotations

import hashlib
import re
import string
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

__all__ = [
    "DEFAULT_PATTERNS",
    "EXTRACTION_KINDS",
    "MAX_MATCHES",
    "MAX_TEXT_CHARS",
    "NORMALIZATION_RULE",
    "PATTERN_SET_VERSION",
    "IdentifierKind",
    "IdentifierMatch",
    "extract_identifiers",
    "extract_query_identifiers",
    "normalize_identifier",
    "parse_identifier_kinds",
    "pattern_set_fingerprint",
]


class IdentifierKind(StrEnum):
    """Kinds of ``chunk_identifiers.identifier_kind`` (migration 0008 CHECK; same values)."""

    PERMIT_CASE = "PERMIT_CASE"
    ARTICLE_REF = "ARTICLE_REF"
    BOE_ID = "BOE_ID"
    CADASTRAL_REF = "CADASTRAL_REF"
    GENERIC_CODE = "GENERIC_CODE"
    TITLE = "TITLE"
    DOCUMENT_REF = "DOCUMENT_REF"


# Highest precedence first. Only these kinds have patterns.
_PRECEDENCE: Final = (
    IdentifierKind.BOE_ID,
    IdentifierKind.PERMIT_CASE,
    IdentifierKind.CADASTRAL_REF,
    IdentifierKind.ARTICLE_REF,
    IdentifierKind.GENERIC_CODE,
)
EXTRACTION_KINDS: Final[frozenset[IdentifierKind]] = frozenset(_PRECEDENCE)

PATTERN_SET_VERSION: Final = "identifiers-v1"
NORMALIZATION_RULE: Final = (
    "normalize: NFKD, upper-case, keep only A-Z and 0-9 (separators and accents removed)"
)
MAX_TEXT_CHARS: Final = 65_536
MAX_MATCHES: Final = 200

_KEEP: Final = frozenset(string.ascii_uppercase + string.digits)


@dataclass(frozen=True)
class IdentifierMatch:
    """One identifier span. ``start`` and ``end`` index the text or query it was found in."""

    kind: IdentifierKind
    raw: str
    norm: str
    start: int
    end: int


def normalize_identifier(raw: str) -> str:
    """The shared identifier norm: NFKD, upper-case, then only ``A-Z`` and ``0-9`` survive.

    Separators (spaces, dots, hyphens, slashes, underscores, Unicode dashes and slash look-alikes,
    backslash) and any other character are removed. Returns "" when nothing remains. Idempotent.
    """
    folded = unicodedata.normalize("NFKD", raw).upper()
    return "".join(ch for ch in folded if ch in _KEEP)


# -- pattern sources -----------------------------------------------------------------------------
# Hyphen-minus, hyphen, non-breaking hyphen, figure and en/em dashes, horizontal bar, minus sign.
_HYPHENS: Final = "\\-\u2010-\u2015\u2212"
# Solidus, fraction slash, backslash (the last is escaped for the regex character class).
_SLASHES: Final = "/\u2044\\\\"
_SPACES: Final = " \u00a0"
# The GENERIC_CODE connector set: the same characters as postgres_search.is_identifier_like,
# plus the Unicode dash and slash look-alikes that normalize_identifier also treats as separators.
_CONNECTORS: Final = f"{_HYPHENS}{_SLASHES}_.:#"

_NOT_ALNUM_BEFORE: Final = r"(?<![A-Za-z0-9])"
_NOT_ALNUM_AFTER: Final = r"(?![A-Za-z0-9])"
_DASH: Final = f"[{_HYPHENS}]"
_PERMIT_SEP: Final = f"[{_HYPHENS}{_SLASHES}{_SPACES}]"
_GENERIC_CONNECTOR: Final = f"[{_CONNECTORS}]"

# BOE-A-2015-10565 (BOE-A, -B, -S or -T; four-digit year; 1 to 10 digits).
_BOE_ID: Final = (
    _NOT_ALNUM_BEFORE
    + "(?i:boe)"
    + _DASH
    + "[ABSTabst]"
    + _DASH
    + "[0-9]{4}"
    + _DASH
    + "[0-9]{1,10}"
    + _NOT_ALNUM_AFTER
)

# Permit case: 2-6 letter prefix, optionally one hyphenated 2-3 letter segment (LIC-ES-2023-0098),
# a year 1900-2099, and a 2-8 digit serial. Separators are optional and may be a space, slash or
# dash. A two-digit serial is refused when a dash or slash and a digit follow it, which keeps
# dates such as Fecha 2026-05-12 out. A longer serial (GP-2026-0142-2) is still accepted.
_PERMIT_CASE: Final = (
    _NOT_ALNUM_BEFORE
    + "[A-Za-z]{2,6}"
    + "(?:"
    + _DASH
    + "[A-Za-z]{2,3})?"
    + _PERMIT_SEP
    + "?"
    + "(?:19|20)[0-9]{2}"
    + _PERMIT_SEP
    + "?"
    + "(?:[0-9]{3,8}|[0-9]{2}(?!["
    + _HYPHENS
    + _SLASHES
    + "][0-9]))"
    + _NOT_ALNUM_AFTER
)

# Article: art. / artículo / articulo / art, then a number of up to 4 digits with optional
# dotted subsections, then an optional bis, ter or quater. The norm drops the dot on purpose.
_ARTICLE_REF: Final = (
    _NOT_ALNUM_BEFORE
    + r"(?i:art(?:[íi]\u0301?culos?)?)"
    + r"\.?"
    + r"[ \u00a0]*"
    + r"[0-9]{1,4}"
    + r"(?:\.[0-9]{1,3})*+"
    + r"(?:[ \u00a0]*+(?i:bis|ter|quater))?"
    + _NOT_ALNUM_AFTER
)

# Spanish cadastral reference: a compact alphanumeric run of 14, 18 or 20 characters with at least
# one letter and one digit. Runs of letters only (ordinary words) and of digits only do not match.
_CADASTRAL_REF: Final = (
    _NOT_ALNUM_BEFORE
    + "(?=[A-Za-z0-9]*?[A-Za-z])(?=[A-Za-z0-9]*?[0-9])"
    + "(?:[A-Za-z0-9]{20}|[A-Za-z0-9]{18}|[A-Za-z0-9]{14})"
    + _NOT_ALNUM_AFTER
)

# Generic code: a token of letters, digits and connectors with at least one letter and one digit,
# and either at least one connector or at least two digit groups without a connector. Tokens that
# look like version numbers, decimal amounts or month-name dates are excluded by the lookaheads.
_GENERIC_EXCLUSIONS: Final = (
    "(?![A-Za-z]{0,3}[0-9]++(?:\\.[0-9]++)++"
    + _NOT_ALNUM_AFTER
    + ")"  # v1.2.3, Rev3.1
    + "(?![A-Za-z]{1,3}[0-9]++\\.[0-9]{2}"
    + _NOT_ALNUM_AFTER
    + ")"  # USD250.00
    + "(?![0-9]++\\.[0-9]{2}[A-Za-z]{1,3}"
    + _NOT_ALNUM_AFTER
    + ")"  # 250.00EUR
    + "(?![0-9]{1,2}[-/.][A-Za-z]{3,9}[-/.][0-9]{2,4}"
    + _NOT_ALNUM_AFTER
    + ")"  # 12-May-2026
    + "(?![0-9]{4}[-/.][A-Za-z]{3,9}[-/.][0-9]{1,2}"
    + _NOT_ALNUM_AFTER
    + ")"  # 2026-May-12
)
# One character of a token: a letter or digit, or a connector that is followed by a letter or digit.
# Lookaheads that scan a token stop at its end, so each token is scanned once (linear overall).
_GENERIC_TOKEN_CHAR: Final = "(?:[A-Za-z0-9]|" + _GENERIC_CONNECTOR + "(?=[A-Za-z0-9]))"
_GENERIC_CODE: Final = (
    # A token starts at a maximal run: not after an alphanumeric, nor after a connector that
    # follows one (so the tail of 12-May-2026 is never a token of its own).
    _NOT_ALNUM_BEFORE
    + "(?<![A-Za-z0-9]"
    + _GENERIC_CONNECTOR
    + ")"
    + "(?=[A-Za-z0-9])"
    + _GENERIC_EXCLUSIONS
    + "(?="
    + _GENERIC_TOKEN_CHAR
    + "*?[A-Za-z])"
    + "(?="
    + _GENERIC_TOKEN_CHAR
    + "*?[0-9])"
    + "(?:"
    + "[A-Za-z0-9]++(?:"
    + _GENERIC_CONNECTOR
    + "[A-Za-z0-9]++)++"
    + "|"
    + "[A-Za-z]*+[0-9]++[A-Za-z]++[0-9]++[A-Za-z0-9]*+"
    + ")"
    + _NOT_ALNUM_AFTER
)

DEFAULT_PATTERNS: Final[Mapping[IdentifierKind, re.Pattern[str]]] = MappingProxyType(
    {
        IdentifierKind.BOE_ID: re.compile(_BOE_ID),
        IdentifierKind.PERMIT_CASE: re.compile(_PERMIT_CASE),
        IdentifierKind.CADASTRAL_REF: re.compile(_CADASTRAL_REF),
        IdentifierKind.ARTICLE_REF: re.compile(_ARTICLE_REF),
        IdentifierKind.GENERIC_CODE: re.compile(_GENERIC_CODE),
    }
)

# A whole query shaped like one identifier: two or three alphanumeric pieces joined by separators.
_WHOLE_QUERY_SHAPE: Final = re.compile(
    "[A-Za-z0-9]+(?:[" + _HYPHENS + _SLASHES + "_.:#" + _SPACES + "]++[A-Za-z0-9]+){1,2}"
)


def pattern_set_fingerprint(
    patterns: Mapping[IdentifierKind, re.Pattern[str]] = DEFAULT_PATTERNS,
) -> str:
    """Lowercase hex SHA-256 over the version, the norm rule and every pattern source.

    Any change to a regex source, flags, kind set or ``PATTERN_SET_VERSION`` changes the value.
    The order of kinds does not matter: they are sorted by value.
    """
    material = [PATTERN_SET_VERSION, NORMALIZATION_RULE]
    for kind in sorted(patterns, key=lambda item: item.value):
        pattern = patterns[kind]
        material.append(f"{kind.value}\x1f{pattern.flags}\x1f{pattern.pattern}")
    return hashlib.sha256("\n".join(material).encode("utf-8")).hexdigest()


def parse_identifier_kinds(raw: str) -> frozenset[IdentifierKind]:
    """Parse ``DKMS_IDENTIFIER_PATTERNS``: a comma list of extraction kinds (blanks ignored).

    Raises ``ValueError`` for an empty list, an unknown name, or a kind that has no pattern
    (``TITLE`` and ``DOCUMENT_REF``). Names are case-sensitive, as the values are stored.
    """
    names = [token.strip() for token in raw.split(",") if token.strip()]
    if not names:
        raise ValueError("DKMS_IDENTIFIER_PATTERNS must name at least one identifier kind")
    kinds: set[IdentifierKind] = set()
    for name in names:
        try:
            kind = IdentifierKind(name)
        except ValueError as error:
            raise ValueError(
                f"unknown identifier kind in DKMS_IDENTIFIER_PATTERNS: {name}"
            ) from error
        if kind not in EXTRACTION_KINDS:
            raise ValueError(f"identifier kind {name} is not extracted from text")
        kinds.add(kind)
    return frozenset(kinds)


def _candidates(
    scanned: str,
    *,
    cut: bool,
    patterns: Mapping[IdentifierKind, re.Pattern[str]],
    kinds: Collection[IdentifierKind],
) -> list[IdentifierMatch]:
    found: list[IdentifierMatch] = []
    for kind in _PRECEDENCE:
        pattern = patterns.get(kind)
        if pattern is None or kind not in kinds:
            continue
        for found_match in pattern.finditer(scanned):
            start, end = found_match.span()
            if cut and end >= len(scanned) - 1:
                continue  # the text after the scan cut could extend this identifier
            raw = found_match.group(0)
            norm = normalize_identifier(raw)
            if norm:
                found.append(IdentifierMatch(kind=kind, raw=raw, norm=norm, start=start, end=end))
    return found


def extract_identifiers(
    text: str,
    *,
    patterns: Mapping[IdentifierKind, re.Pattern[str]] = DEFAULT_PATTERNS,
    kinds: Collection[IdentifierKind] = EXTRACTION_KINDS,
) -> list[IdentifierMatch]:
    """Identifier spans in ``text``, deterministic and bounded.

    Resolution: candidates are taken by precedence, then length (longer first), then start. A
    candidate that overlaps an accepted span is dropped. The accepted spans are sorted by start
    and kind, and a repeated ``(norm, kind)`` keeps its first occurrence. At most ``MAX_MATCHES``
    are returned. Only the first ``MAX_TEXT_CHARS`` characters are scanned, and a match within one
    character of that cut is dropped.
    """
    cut = len(text) > MAX_TEXT_CHARS
    scanned = text[:MAX_TEXT_CHARS]
    candidates = _candidates(scanned, cut=cut, patterns=patterns, kinds=kinds)
    candidates.sort(
        key=lambda item: (_PRECEDENCE.index(item.kind), -(item.end - item.start), item.start)
    )

    covered = bytearray(len(scanned))
    accepted: list[IdentifierMatch] = []
    for candidate in candidates:
        if covered.find(1, candidate.start, candidate.end) != -1:
            continue
        covered[candidate.start : candidate.end] = b"\x01" * (candidate.end - candidate.start)
        accepted.append(candidate)

    accepted.sort(key=lambda item: (item.start, item.kind.value))
    seen: set[tuple[str, IdentifierKind]] = set()
    unique: list[IdentifierMatch] = []
    for item in accepted:
        key = (item.norm, item.kind)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique[:MAX_MATCHES]


def _whole_query_match(
    query: str,
    *,
    patterns: Mapping[IdentifierKind, re.Pattern[str]],
    kinds: Collection[IdentifierKind],
) -> IdentifierMatch | None:
    """The whole stripped query as one identifier, when it is identifier-shaped.

    Shape: two or three alphanumeric pieces joined by separators, with at least one letter, one
    digit, and either a connector or a full match of an enabled pattern (so ``Plan 12`` is not an
    identifier). The kind is the first enabled kind whose pattern matches the whole query,
    otherwise ``GENERIC_CODE``.
    """
    if not query or len(query) > MAX_TEXT_CHARS or _WHOLE_QUERY_SHAPE.fullmatch(query) is None:
        return None
    if re.search("[A-Za-z]", query) is None or re.search("[0-9]", query) is None:
        return None

    kind: IdentifierKind | None = None
    for candidate_kind in _PRECEDENCE:
        pattern = patterns.get(candidate_kind)
        if pattern is None or candidate_kind not in kinds:
            continue
        if pattern.fullmatch(query) is not None:
            kind = candidate_kind
            break
    if kind is None:
        has_connector = re.search(_GENERIC_CONNECTOR, query) is not None
        if not has_connector or IdentifierKind.GENERIC_CODE not in kinds:
            return None
        kind = IdentifierKind.GENERIC_CODE

    norm = normalize_identifier(query)
    if not norm:
        return None
    return IdentifierMatch(kind=kind, raw=query, norm=norm, start=0, end=len(query))


def extract_query_identifiers(
    query: str,
    *,
    patterns: Mapping[IdentifierKind, re.Pattern[str]] = DEFAULT_PATTERNS,
    kinds: Collection[IdentifierKind] = EXTRACTION_KINDS,
) -> list[IdentifierMatch]:
    """Identifiers in a search query. A whole identifier-shaped query is one identifier.

    ``GP 2026/0142``, ``gp-2026-0142`` and ``GP20260142`` all give the norm ``GP20260142``. Offsets
    index the query as the caller passed it. Any other query goes through ``extract_identifiers``.
    """
    stripped = query.strip()
    whole = _whole_query_match(stripped, patterns=patterns, kinds=kinds)
    if whole is not None:
        offset = len(query) - len(query.lstrip())
        return [
            IdentifierMatch(
                kind=whole.kind,
                raw=whole.raw,
                norm=whole.norm,
                start=offset,
                end=offset + len(stripped),
            )
        ]
    return extract_identifiers(query, patterns=patterns, kinds=kinds)
