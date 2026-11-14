"""S11-014b: identifier normalization, extraction, query identifiers and pattern fingerprint.

Pure tests: no database, no network, no model. The corpus checks read ``eval/corpus/manifest.json``
and ``eval/queries.json`` (identifier shapes the golden corpus really uses) and compare the domain
extraction with ``adapters.db.postgres_search.is_identifier_like`` (the same connector set).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dkms.adapters.db.postgres_search import is_identifier_like
from dkms.config import Settings
from dkms.domain import identifiers as ident
from dkms.domain.identifiers import (
    DEFAULT_PATTERNS,
    EXTRACTION_KINDS,
    MAX_MATCHES,
    MAX_TEXT_CHARS,
    IdentifierKind,
    IdentifierMatch,
    extract_identifiers,
    extract_query_identifiers,
    normalize_identifier,
    parse_identifier_kinds,
    pattern_set_fingerprint,
)

ROOT = Path(__file__).resolve().parents[2]
PERMIT = IdentifierKind.PERMIT_CASE
ARTICLE = IdentifierKind.ARTICLE_REF
BOE = IdentifierKind.BOE_ID
CADASTRAL = IdentifierKind.CADASTRAL_REF
GENERIC = IdentifierKind.GENERIC_CODE
ONE_MB = 1_000_000

ACCEPTANCE_VARIANTS = ["GP-2026-0142", "gp 2026/0142", "GP20260142", "gp–2026–0142"]


def _summary(matches: list[IdentifierMatch]) -> list[tuple[str, str, str]]:
    return [(m.kind.value, m.raw, m.norm) for m in matches]


# -- kinds and the migration CHECK ----------------------------------------------------------------


def test_kind_values_match_migration_0008_check() -> None:
    sql = (ROOT / "migrations/sql/0008_lexical_search.sql").read_text(encoding="utf-8")
    block = re.search(
        r"ck_chunk_identifiers_identifier_kind\s+CHECK \(identifier_kind IN \((.*?)\)\)",
        sql,
        re.S,
    )
    assert block is not None
    assert set(re.findall(r"'([A-Z_]+)'", block.group(1))) == {k.value for k in IdentifierKind}


def test_default_patterns_cover_exactly_the_extraction_kinds() -> None:
    assert set(DEFAULT_PATTERNS) == set(EXTRACTION_KINDS)
    assert EXTRACTION_KINDS == frozenset({PERMIT, ARTICLE, BOE, CADASTRAL, GENERIC})
    assert IdentifierKind.TITLE not in EXTRACTION_KINDS
    assert IdentifierKind.DOCUMENT_REF not in EXTRACTION_KINDS


# -- normalize_identifier -------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ACCEPTANCE_VARIANTS)
def test_acceptance_variants_normalize_to_the_same_norm(raw: str) -> None:
    assert normalize_identifier(raw) == "GP20260142"


@pytest.mark.parametrize(
    "raw",
    [
        "GP.2026.0142",
        "GP_2026_0142",
        "GP\\2026\\0142",
        "GP—2026—0142",  # em dash
        "GP−2026−0142",  # minus sign
        "GP‑2026‑0142",  # non-breaking hyphen
        "GP⁄2026⁄0142",  # fraction slash
        "GP 2026 0142",  # no-break space
        "  gp  2026 / 0142  \t",
        "GP-2026-0142\n",
        "GP:2026#0142",
        "Gp-2026-0142",
    ],
)
def test_separators_and_look_alikes_are_removed(raw: str) -> None:
    assert normalize_identifier(raw) == "GP20260142"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Edificación", "EDIFICACION"),
        ("edificacion", "EDIFICACION"),
        ("Niño-12", "NINO12"),
        ("Órden 3", "ORDEN3"),
        ("Straße 1", "STRASSE1"),
        ("é ñ", "EN"),
        ("ＢＰ－２０２４", "BP2024"),  # fullwidth letters and digits (NFKD)
        ("ﬁle-2026-1", "FILE20261"),  # ligature folds to letters (NFKD)
        ("ı-7", "I7"),  # dotless i upper-cases to I
        ("art. 12.3", "ART123"),
        ("Art 5 bis", "ART5BIS"),
        ("artículo 12", "ARTICULO12"),
        ("boe-a-2015-10565", "BOEA201510565"),
        ("1234567vk1313e0001fg", "1234567VK1313E0001FG"),
    ],
)
def test_accents_case_and_compat_forms_fold(raw: str, expected: str) -> None:
    assert normalize_identifier(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "---", "./ \\", "!!!", "¿?"])
def test_nothing_left_gives_empty_norm(raw: str) -> None:
    assert normalize_identifier(raw) == ""


@pytest.mark.parametrize(
    "raw",
    [
        "GP-2026-0142",
        "gp 2026/0142",
        "Edificación ÑANDÚ 12.3",
        "art. 12.3 bis",
        "BOE-A-2015-10565",
        "1234567VK1313E0001FG",
        "ﬁ２０２６",
        "",
        "  ..  ",
    ],
)
def test_normalize_is_idempotent_and_alphanumeric_only(raw: str) -> None:
    once = normalize_identifier(raw)
    assert normalize_identifier(once) == once
    assert all(ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for ch in once)


# -- positive extraction: each kind ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "raw", "norm"),
    [
        ("Permit BP-2024-00417 covers", "BP-2024-00417", "BP202400417"),
        ("La licencia LIC-ES-2023-0098 autoriza", "LIC-ES-2023-0098", "LICES20230098"),
        ("Final inspection INS-2024-00733 passed", "INS-2024-00733", "INS202400733"),
        ("Zonificación ZON-ES-2025-0310", "ZON-ES-2025-0310", "ZONES20250310"),
        ("# Plan de revisión PR-ES-2026-0042", "PR-ES-2026-0042", "PRES20260042"),
        ("# Fee Schedule FEE-2026-0007", "FEE-2026-0007", "FEE20260007"),
        ("Inspection checklist CHK-2025-00582", "CHK-2025-00582", "CHK202500582"),
        ("código GP-2026-0142", "GP-2026-0142", "GP20260142"),
        ("gp 2026/0142", "gp 2026/0142", "GP20260142"),
        ("GP20260142", "GP20260142", "GP20260142"),
        ("gp–2026–0142", "gp–2026–0142", "GP20260142"),
        ("GP-2026-0142-2", "GP-2026-0142", "GP20260142"),
        ("ZON-2024-001", "ZON-2024-001", "ZON2024001"),
    ],
)
def test_permit_case_positive(text: str, raw: str, norm: str) -> None:
    matches = extract_identifiers(text)
    assert [(m.kind, m.raw, m.norm) for m in matches] == [(PERMIT, raw, norm)]


@pytest.mark.parametrize(
    ("text", "raw", "norm"),
    [
        ("art. 12.3", "art. 12.3", "ART123"),
        ("Art. 12.3", "Art. 12.3", "ART123"),
        ("artículo 12", "artículo 12", "ARTICULO12"),
        ("articulo 12", "articulo 12", "ARTICULO12"),
        ("ARTÍCULO 7", "ARTÍCULO 7", "ARTICULO7"),
        ("Art 5 bis", "Art 5 bis", "ART5BIS"),
        ("artículo 45 quater", "artículo 45 quater", "ARTICULO45QUATER"),
        ("art 12 terrazas", "art 12", "ART12"),
        ("artículo 12.3.4", "artículo 12.3.4", "ARTICULO1234"),
        ("art.12", "art.12", "ART12"),
        ("véase el artículo 12, apartado 3", "artículo 12", "ARTICULO12"),
        ("art 12", "art 12", "ART12"),
    ],
)
def test_article_ref_positive(text: str, raw: str, norm: str) -> None:
    matches = extract_identifiers(text)
    assert [(m.kind, m.raw, m.norm) for m in matches] == [(ARTICLE, raw, norm)]


@pytest.mark.parametrize(
    ("text", "raw", "norm"),
    [
        ("BOE-A-2015-10565", "BOE-A-2015-10565", "BOEA201510565"),
        ("BOE-B-2001-1234", "BOE-B-2001-1234", "BOEB20011234"),
        ("BOE-S-1999-00001", "BOE-S-1999-00001", "BOES199900001"),
        ("BOE-T-2020-7", "BOE-T-2020-7", "BOET20207"),
        ("según boe-a-2015-10565.", "boe-a-2015-10565", "BOEA201510565"),
    ],
)
def test_boe_id_positive(text: str, raw: str, norm: str) -> None:
    matches = extract_identifiers(text)
    assert [(m.kind, m.raw, m.norm) for m in matches] == [(BOE, raw, norm)]


@pytest.mark.parametrize(
    ("text", "raw"),
    [
        ("1234567VK1313E", "1234567VK1313E"),  # 14: parcel reference
        ("1234567VK1313E0001", "1234567VK1313E0001"),  # 18: parcel plus 4 digits
        ("1234567VK1313E0001FG", "1234567VK1313E0001FG"),  # 20: full reference
        ("1234567vk1313e0001fg", "1234567vk1313e0001fg"),  # case-insensitive
        ("ref 1234567VK1313E0001FG.", "1234567VK1313E0001FG"),
    ],
)
def test_cadastral_ref_positive(text: str, raw: str) -> None:
    matches = extract_identifiers(text)
    assert len(matches) == 1
    assert matches[0].kind is CADASTRAL
    assert matches[0].raw == raw
    assert matches[0].norm == raw.upper()


@pytest.mark.parametrize(
    ("text", "raw", "norm"),
    [
        ("A/12", "A/12", "A12"),
        ("PERMIT_REF-1", "PERMIT_REF-1", "PERMITREF1"),
        ("BP.2026", "BP.2026", "BP2026"),
        ("X-99", "X-99", "X99"),
        ("ab12cd34", "ab12cd34", "AB12CD34"),
        ("REF.A-7", "REF.A-7", "REFA7"),
        ("Z9/Y8", "Z9/Y8", "Z9Y8"),
        ("ABC_2025/01234", "ABC_2025/01234", "ABC202501234"),
    ],
)
def test_generic_code_positive(text: str, raw: str, norm: str) -> None:
    matches = extract_identifiers(text)
    assert [(m.kind, m.raw, m.norm) for m in matches] == [(GENERIC, raw, norm)]


# -- negative extraction: non-identifiers ---------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "2026",
        "in 2026 we",
        "año 2026",
        "600 123 456",
        "+34 600 123 456",
        "tel. 915-123-456",
        "1 234 567",
        "2026-05-12",
        "Fecha 2026-05-12",
        "Fecha 2026/05/12",
        "12/05/2026",
        "12.05.2026",
        "12-May-2026",
        "2026-May-12",
        "v1.2.3",
        "v2.0",
        "Rev. 3.1",
        "v1.2.3-beta",
        "USD250.00",
        "250.00EUR",
        "EUR 250,00",
        "€250",
        "$1,250.00",
        "250 USD por revisión",
        "ISO 9001:2015",
        "setbacks",
        "What are the setbacks?",
        "Administracion",
        "ABCDEFGHIJKLMN",
        "12345678901234567890",
        "AB12CD",
        "artificial 12",
        "party 12",
        "Plan 12",
        "What is ZON 2024",
        "XYZ 1234 5678",
        "GP-",
        "",
    ],
)
def test_non_identifiers_yield_nothing(text: str) -> None:
    assert extract_identifiers(text) == []


@pytest.mark.parametrize(
    "text",
    ["2026-05-12", "Fecha 2026-05-12", "12-05-2026", "entre 2026-05-12 y 2026-06-30"],
)
def test_dates_are_never_permit_cases_or_generic_codes(text: str) -> None:
    kinds = {m.kind for m in extract_identifiers(text)}
    assert PERMIT not in kinds and GENERIC not in kinds


@pytest.mark.parametrize("text", ["600 123 456", "+34 600 123 456", "915-123-456"])
def test_phone_numbers_are_not_identifiers(text: str) -> None:
    assert extract_identifiers(text) == []


@pytest.mark.parametrize("text", ["v1.2.3", "v2.0", "Rev3.1", "v1.2.3-rc1"])
def test_version_numbers_are_not_generic_codes(text: str) -> None:
    assert extract_identifiers(text) == []


@pytest.mark.parametrize("text", ["USD250.00", "250.00EUR", "EUR250.00"])
def test_decimal_amounts_are_not_generic_codes(text: str) -> None:
    assert extract_identifiers(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "ABCDEFGHIJKLMN",  # 14 letters, no digit
        "12345678901234",  # 14 digits, no letter
        "1234567VK1313E0001FG9",  # 21 characters: not a cadastral length
        "1234567VK1313E00",  # 16 characters
        "ABC1234567890123456789012345",  # too long
    ],
)
def test_cadastral_lengths_and_letter_digit_mix_are_enforced(text: str) -> None:
    assert all(m.kind is not CADASTRAL for m in extract_identifiers(text))


def test_cadastral_is_not_matched_inside_a_longer_token() -> None:
    assert all(m.kind is not CADASTRAL for m in extract_identifiers("x1234567VK1313E0001FGy"))


# -- precedence and overlap -----------------------------------------------------------------------


def test_boe_id_beats_permit_and_generic_on_the_same_span() -> None:
    matches = extract_identifiers("BOE-A-2015-10565")
    assert [m.kind for m in matches] == [BOE]


def test_permit_beats_generic_on_the_same_span() -> None:
    matches = extract_identifiers("ZON-2024-001")
    assert [m.kind for m in matches] == [PERMIT]


def test_precedence_beats_length_when_spans_overlap() -> None:
    # The GENERIC token ZON-2024-001/A is longer, but PERMIT outranks GENERIC.
    matches = extract_identifiers("ZON-2024-001/A")
    assert _summary(matches) == [("PERMIT_CASE", "ZON-2024-001", "ZON2024001")]


def test_article_beats_generic_on_the_same_span() -> None:
    matches = extract_identifiers("Art.12.3")
    assert [(m.kind, m.norm) for m in matches] == [(ARTICLE, "ART123")]


def test_cadastral_beats_generic_on_the_same_span() -> None:
    matches = extract_identifiers("1234567VK1313E")
    assert [m.kind for m in matches] == [CADASTRAL]


@pytest.mark.parametrize(
    ("text", "expected_kinds"),
    [
        ("BOE-A-2015-10565 y GP-2026-0142", [BOE, PERMIT]),
        ("art. 12.3 de GP-2026-0142", [ARTICLE, PERMIT]),
        ("1234567VK1313E junto a A/12", [CADASTRAL, GENERIC]),
    ],
)
def test_non_overlapping_kinds_are_all_reported(
    text: str, expected_kinds: list[IdentifierKind]
) -> None:
    assert [m.kind for m in extract_identifiers(text)] == expected_kinds


def test_overlap_keeps_the_higher_precedence_span_only() -> None:
    matches = extract_identifiers("Ref:GP-2026-0142")
    assert _summary(matches) == [("PERMIT_CASE", "GP-2026-0142", "GP20260142")]


def test_enabled_kinds_restrict_what_is_reported() -> None:
    text = "BP-2024-00417 y art. 12.3"
    only_article = extract_identifiers(text, kinds={ARTICLE})
    assert [m.kind for m in only_article] == [ARTICLE]
    # With PERMIT disabled, its span is free for the next enabled kind (GENERIC covers it).
    without_permit = extract_identifiers("ZON-2024-001", kinds={GENERIC})
    assert [m.kind for m in without_permit] == [GENERIC]


def test_custom_pattern_mapping_is_honoured() -> None:
    custom = {PERMIT: re.compile(r"XX\d{3}")}
    matches = extract_identifiers("ok XX123 and GP-2026-0142", patterns=custom)
    assert _summary(matches) == [("PERMIT_CASE", "XX123", "XX123")]


# -- dedup, ordering, cap -------------------------------------------------------------------------


def test_same_norm_and_kind_is_reported_once_at_first_occurrence() -> None:
    matches = extract_identifiers("GP-2026-0142 y luego gp 2026/0142 y GP20260142")
    assert _summary(matches) == [("PERMIT_CASE", "GP-2026-0142", "GP20260142")]


def test_same_norm_under_different_kinds_is_kept_twice() -> None:
    # Two non-overlapping spans with the same norm under different kinds: the dedup key is
    # (norm, kind), so both are kept. A custom mapping keeps the spans apart.
    custom = {ARTICLE: re.compile(r"art 12"), GENERIC: re.compile(r"ART-12")}
    matches = extract_identifiers("art 12 y ART-12", patterns=custom)
    assert [(m.kind, m.norm) for m in matches] == [(ARTICLE, "ART12"), (GENERIC, "ART12")]


def test_results_are_ordered_by_start_then_kind() -> None:
    text = "A/12 y art. 3 y GP-2026-0142 y BOE-A-2015-10565"
    matches = extract_identifiers(text)
    starts = [m.start for m in matches]
    assert starts == sorted(starts)
    assert [m.kind for m in matches] == [GENERIC, ARTICLE, PERMIT, BOE]


def test_extraction_is_deterministic() -> None:
    text = "BP-2024-00417 A/12 art 4 BOE-A-2015-10565 " * 20
    assert extract_identifiers(text) == extract_identifiers(text)


def test_offsets_index_the_original_text() -> None:
    text = "Permit BP-2024-00417 covers"
    (match,) = extract_identifiers(text)
    assert text[match.start : match.end] == match.raw == "BP-2024-00417"


def test_cap_limits_results_to_max_matches() -> None:
    text = " ".join(f"GP-2026-{index:04d}" for index in range(MAX_MATCHES + 50))
    matches = extract_identifiers(text)
    assert len(matches) == MAX_MATCHES
    assert matches[0].norm == "GP20260000"
    assert [m.start for m in matches] == sorted(m.start for m in matches)


def test_text_beyond_the_scan_cap_is_not_scanned() -> None:
    text = " " * MAX_TEXT_CHARS + "GP-2026-0142"
    assert extract_identifiers(text) == []


def test_match_touching_the_scan_cut_is_dropped() -> None:
    # The identifier ends exactly at the cut, so it could be truncated and is dropped.
    text = " " * (MAX_TEXT_CHARS - len("GP-2026-0142")) + "GP-2026-0142" + " " * 10
    assert extract_identifiers(text) == []


def test_match_ending_just_before_the_cut_connector_is_dropped() -> None:
    # The scan ends inside the token GP-2026-0 (the cut is one character after the last dash):
    # the GENERIC match GP-2026-0 touches the cut and is dropped; nothing else is reported.
    text = " " * (MAX_TEXT_CHARS - 9) + "GP-2026-" + "0142" + " " * 10
    assert extract_identifiers(text) == []


def test_identifier_before_the_cut_is_found_in_a_long_text() -> None:
    text = "GP-2026-0142" + " " * MAX_TEXT_CHARS
    assert _summary(extract_identifiers(text)) == [("PERMIT_CASE", "GP-2026-0142", "GP20260142")]


def test_identifier_split_by_the_cut_does_not_yield_a_partial_match() -> None:
    text = " " * (MAX_TEXT_CHARS - 8) + "GP-2026-0142" + " " * 4
    assert extract_identifiers(text) == []


# -- adversarial input: time bounds ---------------------------------------------------------------

_ADVERSARIAL: dict[str, str] = {
    "letters": "a" * ONE_MB,
    "digits": "1" * ONE_MB,
    "connectors": "-" * ONE_MB,
    "prefixed connectors": "GP-" + "-" * ONE_MB,
    "alnum hyphen pairs": "A-" * (ONE_MB // 2),
    "double connector runs": "A--" * (ONE_MB // 3),
    "digit dot chain": "1." * (ONE_MB // 2),
    "version chain": "v1." * (ONE_MB // 3),
    "article spaces": "art" + " " * ONE_MB + "1",
    "article repeats": "art " * (ONE_MB // 4),
    "permit prefix chain": "AB-" * (ONE_MB // 3),
    "year chain": "2026-" * (ONE_MB // 5),
    "date chain": "12-May-" * (ONE_MB // 7),
    "alnum mix": "A1B2" * (ONE_MB // 4),
    "spaces": " " * ONE_MB,
    "amount chain": "USD250." * (ONE_MB // 8),
    "cadastral runs": "1234567VK1313E" * (ONE_MB // 14),
    "boe chain": "BOE-A-" * (ONE_MB // 6),
    "mixed sentence": "GP-2026-0142 art. 12.3 v1.2.3 2026-05-12 " * (ONE_MB // 40),
}


@pytest.mark.parametrize("name", sorted(_ADVERSARIAL))
def test_one_megabyte_adversarial_text_finishes_quickly(name: str) -> None:
    text = _ADVERSARIAL[name]
    started = time.perf_counter()
    extract_identifiers(text)
    extract_query_identifiers(text)
    assert time.perf_counter() - started < 5.0


@pytest.mark.parametrize("name", sorted(_ADVERSARIAL))
def test_every_pattern_is_linear_on_one_megabyte(name: str) -> None:
    # Run each regex over the full megabyte, not just the capped scan, so a backtracking regex
    # fails here even though extract_identifiers would only see the first 64 KiB.
    text = _ADVERSARIAL[name]
    for kind, pattern in DEFAULT_PATTERNS.items():
        started = time.perf_counter()
        for _ in pattern.finditer(text):
            pass
        assert time.perf_counter() - started < 5.0, f"{kind.value} is slow on {name}"


# -- query extraction -----------------------------------------------------------------------------


@pytest.mark.parametrize("query", ACCEPTANCE_VARIANTS)
def test_query_variants_yield_the_same_identifier(query: str) -> None:
    (match,) = extract_query_identifiers(query)
    assert match.kind is PERMIT
    assert match.norm == "GP20260142"
    assert match.start == 0 and match.end == len(query)


def test_query_identifier_keeps_offsets_of_the_untrimmed_query() -> None:
    query = "  GP 2026/0142  "
    (match,) = extract_query_identifiers(query)
    assert (match.start, match.end) == (2, 14)
    assert query[match.start : match.end] == match.raw == "GP 2026/0142"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("A/12", [(GENERIC, "A/12", "A12")]),
        ("XYZ-99", [(GENERIC, "XYZ-99", "XYZ99")]),
        ("Art 12", [(ARTICLE, "Art 12", "ART12")]),
        ("LIC-ES-2023-0098", [(PERMIT, "LIC-ES-2023-0098", "LICES20230098")]),
        ("1234567VK1313E0001FG", [(CADASTRAL, "1234567VK1313E0001FG", "1234567VK1313E0001FG")]),
        ("BOE-A-2015-10565", [(BOE, "BOE-A-2015-10565", "BOEA201510565")]),
    ],
)
def test_query_identifier_shapes(query: str, expected: list[tuple[str, str, str]]) -> None:
    assert [(m.kind, m.raw, m.norm) for m in extract_query_identifiers(query)] == expected


@pytest.mark.parametrize(
    "query",
    [
        "What is ZON 2024",
        "Plan 12",
        "XYZ 1234 5678",
        "How many working days until my application gets checked?",
        "¿Cuántos días tienen los inspectores eléctricos para revisar una obra?",
        "setbacks",
        "",
        "   ",
    ],
)
def test_plain_queries_are_not_identifiers(query: str) -> None:
    assert extract_query_identifiers(query) == []


def test_query_with_two_identifiers_returns_both_in_order() -> None:
    query = "BP-2024-00417 y art. 12"
    assert _summary(extract_query_identifiers(query)) == [
        ("PERMIT_CASE", "BP-2024-00417", "BP202400417"),
        ("ARTICLE_REF", "art. 12", "ART12"),
    ]


def test_whole_query_is_one_identifier_even_when_it_has_other_shapes() -> None:
    (match,) = extract_query_identifiers("gp–2026–0142")
    assert match.norm == "GP20260142"


# -- corpus agreement -----------------------------------------------------------------------------


def _corpus_queries() -> list[dict[str, Any]]:
    data = json.loads((ROOT / "eval/queries.json").read_text(encoding="utf-8"))
    queries: list[dict[str, Any]] = data["queries"]
    return queries


# Kind each non-permit identifier of the golden corpus is extracted as. The S11-014b pin was
# "every corpus identifier is a permit case", true for the Stage 1 corpus. S11-014f (MVP-031 corpus
# extension, eval/corpus/build.py _lexical_specs) adds BOE, article, cadastral and generic
# identifiers. Every other identifier is still expected to be a permit case.
_CORPUS_KINDS = {
    "BOE-A-2015-10565": BOE,
    "art. 12.3": ARTICLE,
    "artículo 12": ARTICLE,
    "1234567VK3413E0001JH": CADASTRAL,
    "1234567VK3413E0001JX": CADASTRAL,
    "EXP-7KQ-93": GENERIC,
}


def _corpus_identifiers() -> list[str]:
    manifest = json.loads((ROOT / "eval/corpus/manifest.json").read_text(encoding="utf-8"))
    # Documents without an identifier (accent and English cases, the date and version document)
    # have nothing to extract.
    return sorted(
        {document["identifier"] for document in manifest["documents"] if document["identifier"]}
    )


@pytest.mark.parametrize("query", _corpus_queries(), ids=lambda q: str(q["id"]))
def test_extraction_agrees_with_is_identifier_like_on_corpus_queries(query: dict[str, Any]) -> None:
    text = str(query["text"])
    if not is_identifier_like(text):
        assert extract_query_identifiers(text) == []
    if extract_query_identifiers(text):
        # is_identifier_like is the looser check (any digit): extraction implies it.
        assert is_identifier_like(text)


@pytest.mark.parametrize(
    "query",
    [q for q in _corpus_queries() if str(q["id"]).startswith("exact-") or q["id"] == "iso-01"],
    ids=lambda q: str(q["id"]),
)
def test_exact_id_corpus_queries_are_identifiers(query: dict[str, Any]) -> None:
    text = str(query["text"])
    assert is_identifier_like(text)
    matches = extract_query_identifiers(text)
    assert len(matches) == 1
    assert matches[0].norm == normalize_identifier(text)
    assert matches[0].kind in {PERMIT, GENERIC}


@pytest.mark.parametrize("identifier", _corpus_identifiers())
def test_corpus_identifiers_extract_from_text_and_query_with_the_same_norm(identifier: str) -> None:
    (in_text,) = extract_identifiers(f"Reference {identifier} is on file.")
    (in_query,) = extract_query_identifiers(identifier)
    assert in_text.norm == in_query.norm == normalize_identifier(identifier)
    assert in_text.kind is _CORPUS_KINDS.get(identifier, PERMIT)


@pytest.mark.parametrize(
    ("text", "norm"),
    [
        ("Permit BP-2024-00417 covers a single-family home addition.", "BP202400417"),
        ("La licencia LIC-ES-2023-0098 autoriza la reforma de una vivienda.", "LICES20230098"),
        ("Final inspection INS-2024-00733 passed", "INS202400733"),
        ("Inspección aprobada LIC-ES-2023-0455", "LICES20230455"),
        ("Zoning verification ZON-2025-00112 confirms the parcel", "ZON202500112"),
        ("Inspection checklist CHK-2025-00582", "CHK202500582"),
        ("Zonificación ZON-ES-2025-0310", "ZONES20250310"),
        ("# Fee Schedule FEE-2026-0007", "FEE20260007"),
        ("# Plan de revisión PR-ES-2026-0042", "PRES20260042"),
    ],
)
def test_corpus_document_lines_yield_their_identifier(text: str, norm: str) -> None:
    assert [m.norm for m in extract_identifiers(text)] == [norm]


# -- pattern fingerprint --------------------------------------------------------------------------


def test_fingerprint_is_stable_lowercase_sha256() -> None:
    first = pattern_set_fingerprint()
    assert first == pattern_set_fingerprint()
    assert re.fullmatch(r"[0-9a-f]{64}", first)


def test_fingerprint_ignores_mapping_order() -> None:
    reordered = dict(reversed(list(DEFAULT_PATTERNS.items())))
    assert pattern_set_fingerprint(reordered) == pattern_set_fingerprint()


@pytest.mark.parametrize("kind", sorted(DEFAULT_PATTERNS, key=lambda k: k.value))
def test_fingerprint_changes_when_one_pattern_changes(kind: IdentifierKind) -> None:
    copy = dict(DEFAULT_PATTERNS)
    source = DEFAULT_PATTERNS[kind].pattern
    copy[kind] = re.compile(source + "(?!)|" + source)  # same language, different source
    assert pattern_set_fingerprint(copy) != pattern_set_fingerprint()


def test_fingerprint_changes_when_flags_change() -> None:
    copy = dict(DEFAULT_PATTERNS)
    copy[PERMIT] = re.compile(DEFAULT_PATTERNS[PERMIT].pattern, re.IGNORECASE)
    assert pattern_set_fingerprint(copy) != pattern_set_fingerprint()


def test_fingerprint_changes_when_a_kind_is_removed() -> None:
    copy = {kind: pat for kind, pat in DEFAULT_PATTERNS.items() if kind is not GENERIC}
    assert pattern_set_fingerprint(copy) != pattern_set_fingerprint()


def test_fingerprint_changes_when_the_pattern_set_version_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = pattern_set_fingerprint()
    monkeypatch.setattr(ident, "PATTERN_SET_VERSION", "identifiers-v2")
    assert pattern_set_fingerprint() != before


def test_fingerprint_changes_when_the_norm_rule_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    before = pattern_set_fingerprint()
    monkeypatch.setattr(ident, "NORMALIZATION_RULE", "normalize: other")
    assert pattern_set_fingerprint() != before


def test_pattern_set_version_is_the_documented_string() -> None:
    assert ident.PATTERN_SET_VERSION == "identifiers-v1"


# -- settings: DKMS_IDENTIFIER_PATTERNS -----------------------------------------------------------

_ALL_FIVE = "PERMIT_CASE,ARTICLE_REF,BOE_ID,CADASTRAL_REF,GENERIC_CODE"


def test_identifier_patterns_default_enables_all_five_extraction_kinds() -> None:
    settings = Settings(_env_file=None)
    assert settings.identifier_patterns == _ALL_FIVE
    assert parse_identifier_kinds(settings.identifier_patterns) == EXTRACTION_KINDS


def test_identifier_patterns_env_var_is_read_with_the_dkms_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DKMS_IDENTIFIER_PATTERNS", " BOE_ID , GENERIC_CODE ")
    settings = Settings(_env_file=None)
    assert parse_identifier_kinds(settings.identifier_patterns) == frozenset({BOE, GENERIC})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("BOE_ID", {BOE}),
        ("BOE_ID,PERMIT_CASE", {BOE, PERMIT}),
        (" GENERIC_CODE ,, ", {GENERIC}),
        ("BOE_ID,BOE_ID", {BOE}),  # repeated names collapse
        ("PERMIT_CASE, ARTICLE_REF ", {PERMIT, ARTICLE}),
    ],
)
def test_identifier_patterns_accepts_subsets_and_ignores_blanks(
    raw: str, expected: set[IdentifierKind]
) -> None:
    assert parse_identifier_kinds(raw) == frozenset(expected)


@pytest.mark.parametrize(
    "raw",
    [
        "FOO",
        "BOE_ID,FOO",
        "TITLE",
        "DOCUMENT_REF",
        "PERMIT_CASE,TITLE",
        "permit_case",  # names are case-sensitive, as stored
        "",
        " , ",
    ],
)
def test_identifier_patterns_rejects_unknown_and_non_extraction_kinds(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_identifier_kinds(raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, identifier_patterns=raw)


def test_settings_identifier_patterns_validation_error_names_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DKMS_IDENTIFIER_PATTERNS", "NOT_A_KIND")
    with pytest.raises(ValidationError, match="DKMS_IDENTIFIER_PATTERNS"):
        Settings(_env_file=None)


# -- trade-offs pinned on purpose -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected_norm"),
    [
        ("art. 123", "ART123"),  # same norm as art. 12.3: the dot is dropped on purpose
        ("No.12", "NO12"),  # GENERIC is intentionally loose
        ("Plan 2026 0142", "PLAN20260142"),  # space separator allowed for PERMIT_CASE
    ],
)
def test_documented_false_positive_trade_offs(text: str, expected_norm: str) -> None:
    assert [m.norm for m in extract_identifiers(text)] == [expected_norm]


def test_article_12_3_and_12_share_norm_by_design() -> None:
    assert normalize_identifier("art. 12.3") == normalize_identifier("art. 123") == "ART123"


# -- import isolation -----------------------------------------------------------------------------

_PROBE = """
import importlib, sys
importlib.import_module("dkms.domain.identifiers")
forbidden = ("fastapi", "starlette", "pydantic", "pydantic_core", "pydantic_settings",
             "sqlalchemy", "alembic", "psycopg", "boto3", "botocore", "httpx",
             "dkms.api", "dkms.adapters", "dkms.worker", "dkms.application", "dkms.config")
bad = sorted(name for name in sys.modules
             if any(name == root or name.startswith(root + ".") for root in forbidden))
print("\\n".join(bad))
"""


def test_domain_identifiers_imports_no_framework_or_adapter() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
