"""S11-014c pure rules of the lexical write path: config mapping and identifier rows (no DB).

``identifier_rows_for_batch`` is pure, so these tests need no session. The integration tests in
``tests/integration/test_lexical_indexing_s11_014c.py`` cover the same rules on real PostgreSQL.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

import factories
from dkms.adapters.db.repositories.indexing import (
    MAX_IDENTIFIER_CHARS,
    identifier_rows_for_batch,
    language_config_for,
    lexical_config_for,
)
from dkms.domain.identifiers import EXTRACTION_KINDS, IdentifierKind
from dkms.domain.indexing import IndexedChunk

FIRST = uuid.UUID("00000000-0000-4000-8000-000000000001")
SECOND = uuid.UUID("00000000-0000-4000-8000-000000000002")
CONTENT_EDIF = "La edificación requiere el expediente GP-2026-0142 según BOE-A-2015-10565."


def _chunk(content: str, ordinal: int, chunk_id: uuid.UUID) -> IndexedChunk:
    return factories.make_indexed_chunk(content, ordinal=ordinal, chunk_id=chunk_id)


def _rows(
    chunks: list[IndexedChunk],
    *,
    kinds: frozenset[IdentifierKind] = EXTRACTION_KINDS,
    title: str = "Permiso",
    refs: tuple[str, ...] = (),
) -> list[tuple[uuid.UUID, str, str, str]]:
    return identifier_rows_for_batch(
        chunks=chunks, kinds=kinds, document_title=title, reference_ids=refs
    )


# -- config mapping ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "expected"),
    [("en", "dkms_en"), ("es", "dkms_es"), ("und", "dkms_simple")],
)
def test_lexical_config_allowlist(language: str, expected: str) -> None:
    assert lexical_config_for(language) == expected


@pytest.mark.parametrize(
    "bad",
    ["", "EN", "fr", "dkms_es", "es'); DROP TABLE chunks; --", None, 1, "es "],
)
def test_lexical_config_rejects_everything_else(bad: Any) -> None:
    with pytest.raises(ValueError):
        lexical_config_for(bad)


@pytest.mark.parametrize(
    ("language", "language_config"),
    [("en", "english"), ("es", "spanish"), ("und", "simple")],
)
def test_language_config_column_values_are_unchanged(language: str, language_config: str) -> None:
    """chunks.language_config keeps the three CHECK values; only search_vector moves to dkms_*."""
    assert language_config_for(language) == language_config


# -- identifier rows ---------------------------------------------------------------------------


def test_pattern_matches_become_rows_with_the_shared_norm() -> None:
    rows = _rows([_chunk(CONTENT_EDIF, 0, FIRST)], title="Otro título", refs=())
    by_kind = {(kind, norm): raw for _, kind, raw, norm in rows}
    assert by_kind[("PERMIT_CASE", "GP20260142")] == "GP-2026-0142"
    assert by_kind[("BOE_ID", "BOEA201510565")] == "BOE-A-2015-10565"
    assert all(chunk_id == FIRST for chunk_id, *_ in rows)


def test_only_enabled_kinds_produce_pattern_rows() -> None:
    rows = _rows(
        [_chunk(CONTENT_EDIF, 0, FIRST)],
        kinds=frozenset({IdentifierKind.BOE_ID}),
        title="Otro título",
    )
    pattern_rows = [
        (kind, norm) for _, kind, _, norm in rows if kind not in {"TITLE", "DOCUMENT_REF"}
    ]
    assert pattern_rows == [("BOE_ID", "BOEA201510565")]
    assert ("TITLE", "OTROTITULO") in [(kind, norm) for _, kind, _, norm in rows]


def test_title_and_references_attach_to_the_ordinal_zero_chunk_only() -> None:
    chunks = [_chunk("Texto sin códigos.", 0, FIRST), _chunk("Más texto.", 1, SECOND)]
    rows = _rows(chunks, title="Permiso de edificación", refs=("GP-2026-0142", "EXP-77/2025"))
    anchored = [(kind, norm) for chunk_id, kind, _, norm in rows if chunk_id == FIRST]
    assert sorted(anchored) == [
        ("DOCUMENT_REF", "EXP772025"),
        ("DOCUMENT_REF", "GP20260142"),
        ("TITLE", "PERMISODEEDIFICACION"),
    ]
    assert all(chunk_id == FIRST for chunk_id, *_ in rows)


def test_a_batch_without_ordinal_zero_writes_no_title_or_reference_rows() -> None:
    rows = _rows([_chunk(CONTENT_EDIF, 3, SECOND)], title="Permiso", refs=("GP-2026-0142",))
    assert {kind for _, kind, _, _ in rows} <= {"PERMIT_CASE", "BOE_ID"}
    assert rows  # the pattern rows of the chunk are still written


def test_title_with_no_norm_is_skipped() -> None:
    rows = _rows([_chunk("Texto.", 0, FIRST)], title="--- ...", refs=())
    assert [kind for _, kind, _, _ in rows] == []


def test_norm_longer_than_the_bound_is_skipped_but_exactly_the_bound_is_kept() -> None:
    too_long = "A1" * (MAX_IDENTIFIER_CHARS // 2 + 1)  # 514 characters, norm 514
    exact = "A1" * (MAX_IDENTIFIER_CHARS // 2)  # 512 characters
    rows = _rows([_chunk("Texto.", 0, FIRST)], title=too_long, refs=(exact,))
    kept = [(kind, norm) for _, kind, _, norm in rows]
    assert kept == [("DOCUMENT_REF", exact)]


def test_control_character_in_a_value_is_skipped_not_repaired() -> None:
    rows = _rows([_chunk("Texto.", 0, FIRST)], title="Permiso\tGP-2026-0142", refs=())
    assert [kind for _, kind, _, _ in rows] == []


def test_duplicate_keys_keep_the_first_raw_value() -> None:
    rows = _rows(
        [_chunk("Texto.", 0, FIRST)],
        title="Permiso",
        refs=("GP-2026-0142", "gp 2026/0142"),
    )
    refs = [(raw, norm) for _, kind, raw, norm in rows if kind == "DOCUMENT_REF"]
    assert refs == [("GP-2026-0142", "GP20260142")]


def test_the_same_pattern_match_in_two_chunks_gives_one_row_per_chunk() -> None:
    chunks = [_chunk(CONTENT_EDIF, 0, FIRST), _chunk(CONTENT_EDIF, 1, SECOND)]
    rows = _rows(chunks, title="Permiso")
    permits = [(chunk_id, norm) for chunk_id, kind, _, norm in rows if kind == "PERMIT_CASE"]
    assert sorted(permits) == sorted([(FIRST, "GP20260142"), (SECOND, "GP20260142")])


def test_no_chunks_yields_no_rows() -> None:
    assert _rows([], title="Permiso", refs=("GP-2026-0142",)) == []


def test_identifier_kinds_of_the_rows_are_the_check_values() -> None:
    """Every kind the repository writes is one of the migration 0008 CHECK values."""
    allowed = {
        "PERMIT_CASE",
        "ARTICLE_REF",
        "BOE_ID",
        "CADASTRAL_REF",
        "GENERIC_CODE",
        "TITLE",
        "DOCUMENT_REF",
    }
    rows = _rows(
        [_chunk("Art. 12 y BOE-A-2015-10565 con GP-2026-0142.", 0, FIRST)],
        title="Permiso",
        refs=("EXP-1",),
    )
    assert {kind for _, kind, _, _ in rows} <= allowed
