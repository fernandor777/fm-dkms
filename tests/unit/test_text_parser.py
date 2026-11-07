"""TXT and Markdown parsing into canonical text (MVP-017, plan 8.3)."""

from __future__ import annotations

import unicodedata
from pathlib import Path
from uuid import UUID

import pytest

from dkms.adapters.parsing import (
    ParseError,
    ParseErrorCode,
    TextDocumentParser,
    parse_text_bytes,
    serialize_artifact,
)
from dkms.domain.indexing import ParsedDocument

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "parsing"
TXT_FIXTURES = [
    "spanish.txt",
    "combining.txt",
    "crlf.txt",
    "lone_cr.txt",
    "bom.txt",
    "blank_lines.txt",
]
MD_FIXTURES = ["nested.md", "setext.md", "code.md", "links.md"]
ALL_FIXTURES = TXT_FIXTURES + MD_FIXTURES
IDS = {
    "version_id": UUID(int=1),
    "generation_id": UUID(int=2),
    "extraction_id": UUID(int=3),
}
SHA = "a" * 64


def _parse_fixture(name: str, *, max_chars: int = 1_000_000) -> ParsedDocument:
    mime = "text/markdown" if name.endswith(".md") else "text/plain"
    parser = TextDocumentParser(max_chars=max_chars)
    return parser.parse(FIXTURES / name, mime, language_hint="es", timeout_seconds=5)


def _texts(parsed: ParsedDocument) -> list[str]:
    return [block.text for block in parsed.blocks]


def _path_and_text(parsed: ParsedDocument) -> list[tuple[tuple[str, ...], str]]:
    return [(block.section_path, block.text) for block in parsed.blocks]


@pytest.mark.parametrize("name", ALL_FIXTURES)
def test_parse_twice_gives_identical_artifact_bytes(name: str) -> None:
    first = serialize_artifact(_parse_fixture(name), source_sha256=SHA, **IDS)
    second = serialize_artifact(_parse_fixture(name), source_sha256=SHA, **IDS)
    assert first == second


@pytest.mark.parametrize("name", ALL_FIXTURES)
def test_offset_invariant_holds_for_every_block(name: str) -> None:
    parsed = _parse_fixture(name)
    text = parsed.canonical_text
    assert unicodedata.is_normalized("NFC", text)
    assert "\r" not in text
    assert text == "\n\n".join(_texts(parsed))
    source_lines = (FIXTURES / name).read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    source_lines_count = len(source_lines.decode("utf-8").split("\n"))
    for block in parsed.blocks:
        start = block.source_locator["char_start"]
        end = block.source_locator["char_end"]
        assert isinstance(start, int) and isinstance(end, int)
        assert 0 <= start < end <= len(text)
        assert text[start:end] == block.text
        assert 1 <= block.source_locator["line_start"] <= block.source_locator["line_end"]
        assert block.source_locator["line_end"] <= source_lines_count
        assert block.page_start is None and block.page_end is None
    for previous, current in zip(parsed.blocks, parsed.blocks[1:], strict=False):
        assert current.source_locator["char_start"] == previous.source_locator["char_end"] + 2


@pytest.mark.parametrize("name", ALL_FIXTURES)
def test_no_invented_pages_and_text_identity(name: str) -> None:
    parsed = _parse_fixture(name)
    assert parsed.page_count is None
    assert parsed.parser_id == "dkms-text"
    assert parsed.parser_version == "1"
    assert len(parsed.options_hash) == 64


def test_spanish_accents_are_preserved() -> None:
    parsed = _parse_fixture("spanish.txt")
    assert _texts(parsed) == [
        "Canción de cuna",
        "El niño canta en el año nuevo.",
        "Señor, ¿dónde está la mañana?",
    ]
    assert "ñ" in parsed.canonical_text  # precomposed ñ
    assert parsed.language == "es"


def test_combining_marks_are_composed_before_offsets_are_computed() -> None:
    raw = (FIXTURES / "combining.txt").read_bytes().decode("utf-8")
    parsed = _parse_fixture("combining.txt")
    assert _texts(parsed) == ["Café con leche", "Niño pequeño"]
    assert parsed.canonical_text == "Café con leche\n\nNiño pequeño"
    # NFC removes one code point per decomposed mark. Offsets computed on the decoded but
    # un-normalized text would put the second block at 17 (raw first block + separator), not 16.
    naive_second_start = len("Cafe\u0301 con leche") + 2
    second = parsed.blocks[1].source_locator
    assert naive_second_start == 17
    assert second["char_start"] == 16
    assert naive_second_start - second["char_start"] == 1
    assert len(raw.rstrip("\n")) - len(parsed.canonical_text) == 3  # one per é, ñ, ñ
    assert parsed.canonical_text[second["char_start"] : second["char_end"]] == "Niño pequeño"


def test_crlf_and_lone_cr_normalize_to_lf() -> None:
    crlf = _parse_fixture("crlf.txt")
    assert _texts(crlf) == ["Primera línea\nsegunda línea", "Tercer párrafo"]
    assert "line_endings_normalized" in crlf.warnings
    assert "\r" not in crlf.canonical_text

    lone = _parse_fixture("lone_cr.txt")
    assert _texts(lone) == ["Alpha\nBeta", "Gamma"]
    assert lone.blocks[1].source_locator["line_start"] == 4  # normalized line numbering


def test_utf8_bom_is_stripped_and_reported() -> None:
    parsed = _parse_fixture("bom.txt")
    assert not parsed.canonical_text.startswith("﻿")
    assert _texts(parsed)[0] == "Texto con BOM."
    assert "bom_stripped" in parsed.warnings


def test_bom_not_present_produces_no_warning() -> None:
    assert "bom_stripped" not in _parse_fixture("spanish.txt").warnings


def test_txt_blank_lines_with_spaces_and_tabs_split_paragraphs() -> None:
    parsed = _parse_fixture("blank_lines.txt")
    assert _texts(parsed) == [
        "Parrafo uno",
        "Parrafo dos linea 1\nlinea 2",
        "Parrafo tres",
    ]


def test_txt_blocks_have_empty_section_path() -> None:
    parsed = _parse_fixture("blank_lines.txt")
    assert all(block.section_path == () for block in parsed.blocks)


@pytest.mark.parametrize(
    ("hint", "expected"),
    [("en", "en"), ("es", "es"), ("und", "und"), ("fr", "und"), ("", "und")],
)
def test_language_comes_from_hint_or_und(hint: str, expected: str) -> None:
    parsed = parse_text_bytes(b"Hello world", markdown=False, language_hint=hint)
    assert parsed.language == expected


def test_options_hash_is_deterministic_and_depends_on_options() -> None:
    base = parse_text_bytes(b"Hello", markdown=False, language_hint="en")
    again = parse_text_bytes(b"Hello", markdown=False, language_hint="en")
    assert base.options_hash == again.options_hash
    other_mode = parse_text_bytes(b"Hello", markdown=True, language_hint="en")
    other_limit = parse_text_bytes(b"Hello", markdown=False, language_hint="en", max_chars=99)
    assert base.options_hash != other_mode.options_hash
    assert base.options_hash != other_limit.options_hash


def test_markdown_heading_paths_reset_on_shallower_heading() -> None:
    parsed = _parse_fixture("nested.md")
    assert _path_and_text(parsed) == [
        (("Plan general",), "# Plan general"),
        (("Plan general",), "Introducción del plan."),
        (("Plan general", "Alcance"), "## Alcance ##"),
        (("Plan general", "Alcance"), "Texto del alcance."),
        (("Plan general", "Alcance", "Detalle uno"), "### Detalle uno"),
        (("Plan general", "Alcance", "Detalle uno"), "Detalle."),
        (("Plan general", "Calendario"), "## Calendario"),
        (("Plan general", "Calendario"), "Fechas del calendario."),
        (("Plan general", "Calendario", "Hitos"), "### Hitos"),
        (("Plan general", "Calendario", "Hitos"), "Hito uno."),
    ]


def test_heading_locator_points_at_heading_line() -> None:
    parsed = _parse_fixture("nested.md")
    heading = parsed.blocks[2]
    assert heading.source_locator["line_start"] == heading.source_locator["line_end"] == 5


def test_setext_headings_are_headings_with_nested_paths() -> None:
    parsed = _parse_fixture("setext.md")
    assert _path_and_text(parsed) == [
        (("Título principal",), "Título principal\n================"),
        (("Título principal",), "Párrafo bajo el título."),
        (("Título principal", "Subtítulo"), "Subtítulo\n---------"),
        (("Título principal", "Subtítulo"), "Texto del subtítulo."),
        (("Título principal", "Subtítulo", "Ya no setext"), "### Ya no setext"),
        (("Título principal", "Subtítulo", "Ya no setext"), "Final."),
    ]


def test_hash_inside_fenced_code_is_not_a_heading_and_fence_is_one_block() -> None:
    parsed = _parse_fixture("code.md")
    assert _path_and_text(parsed) == [
        ((("Ejemplo",)), "# Ejemplo"),
        (("Ejemplo",), "Antes del código."),
        (
            ("Ejemplo",),
            "```python\n# esto no es un encabezado\nx = 1\n\ny = 2\n```",
        ),
        (("Ejemplo",), "~~~\n## tampoco\n~~~"),
        (("Ejemplo",), "Después."),
    ]


def test_unclosed_fence_runs_to_end_of_document() -> None:
    parsed = parse_text_bytes(
        b"# A\n\n```\n# inside\n\nstill code\n", markdown=True, language_hint="en"
    )
    assert _path_and_text(parsed)[-1] == (("A",), "```\n# inside\n\nstill code")


def test_markdown_links_and_images_stay_literal() -> None:
    parsed = _parse_fixture("links.md")
    texts = _texts(parsed)
    assert texts == [
        "# Enlaces",
        "Visita [el sitio](https://example.com/docs) y mira ![logo](https://example.com/logo.png).",
        '<img src="http://example.com/x.png"> texto literal.',
    ]


def test_atx_closing_hashes_are_not_part_of_heading_path() -> None:
    parsed = parse_text_bytes(
        "## Sección con cierre ##\n\n### Sin cierre #no\n\n# \n\n#notheading\n".encode(),
        markdown=True,
        language_hint="es",
    )
    paths = [block.section_path for block in parsed.blocks]
    assert paths[0] == ("Sección con cierre",)
    assert paths[1] == ("Sección con cierre", "Sin cierre #no")
    # An empty ATX heading pops the open level-2 and level-3 headings and contributes "".
    assert paths[2] == ("",)
    assert _texts(parsed)[3] == "#notheading"  # no space after '#': a paragraph, not a heading


def test_markdown_indentation_limits_for_headings() -> None:
    parsed = parse_text_bytes(
        b"# Top\n\n    # indented code-ish\n\n   ## three spaces ok\n",
        markdown=True,
        language_hint="en",
    )
    assert _path_and_text(parsed)[1] == (("Top",), "# indented code-ish")
    assert _path_and_text(parsed)[2] == (("Top", "three spaces ok"), "## three spaces ok")


def test_markdown_only_fixture_has_no_pages() -> None:
    parsed = _parse_fixture("nested.md")
    assert all(block.page_start is None for block in parsed.blocks)


def test_markdown_flag_is_selected_from_mime_type(tmp_path: Path) -> None:
    source = tmp_path / "doc.txt"
    source.write_bytes(b"# Not a heading in txt\n")
    parser = TextDocumentParser()
    parsed = parser.parse(source, "text/plain", language_hint="en", timeout_seconds=5)
    assert parsed.blocks[0].section_path == ()


def test_unsupported_mime_type_is_typed_error(tmp_path: Path) -> None:
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF-1.4")
    with pytest.raises(ParseError) as info:
        TextDocumentParser().parse(source, "application/pdf", language_hint="en", timeout_seconds=5)
    assert info.value.code is ParseErrorCode.UNSUPPORTED_MIME_TYPE


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"Hola \xff mundo", ParseErrorCode.INVALID_UTF8),
        (b"\xed\xa0\x80", ParseErrorCode.INVALID_UTF8),  # encoded surrogate is not UTF-8
        (b"abc\x00def", ParseErrorCode.NUL_BYTE),
        (b"abc\x01def", ParseErrorCode.CONTROL_CHARACTER),
        (b"abc\x0bdef", ParseErrorCode.CONTROL_CHARACTER),
        (b"", ParseErrorCode.EMPTY_TEXT),
        (b" \n\t \r\n", ParseErrorCode.EMPTY_TEXT),
        (b"\xef\xbb\xbf", ParseErrorCode.EMPTY_TEXT),
    ],
)
def test_rejections_are_typed_and_do_not_echo_content(data: bytes, code: ParseErrorCode) -> None:
    with pytest.raises(ParseError) as info:
        parse_text_bytes(data, markdown=False, language_hint="en")
    assert info.value.code is code
    assert "Hola" not in str(info.value)
    assert "abc" not in str(info.value)


def test_control_character_rules_match_upload_validator() -> None:
    from dkms.adapters.parsing import text as parser_module
    from dkms.api.upload import validation

    assert parser_module._TEXT_CONTROL.pattern == validation._TEXT_CONTROL.pattern
    # tab, LF, FF, CR and NEL are content; the rest of C0 and DEL are not.
    for allowed in ("\t", "\n", "\x0c", "\r", "\x85"):
        parse_text_bytes(f"a{allowed}b".encode(), markdown=False, language_hint="en")
    with pytest.raises(ParseError) as info:
        parse_text_bytes(b"a\x7fb", markdown=False, language_hint="en")
    assert info.value.code is ParseErrorCode.CONTROL_CHARACTER


def test_invalid_utf8_from_file_is_typed_error(tmp_path: Path) -> None:
    source = tmp_path / "bad.txt"
    source.write_bytes(b"ok \xc3 bad")
    with pytest.raises(ParseError) as info:
        TextDocumentParser().parse(source, "text/plain", language_hint="en", timeout_seconds=5)
    assert info.value.code is ParseErrorCode.INVALID_UTF8


def test_oversized_text_with_small_limit() -> None:
    assert parse_text_bytes(b"a" * 50, markdown=False, language_hint="en", max_chars=50)
    with pytest.raises(ParseError) as info:
        parse_text_bytes(b"a" * 51, markdown=False, language_hint="en", max_chars=50)
    assert info.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_oversized_text_from_file_with_small_limit(tmp_path: Path) -> None:
    source = tmp_path / "big.txt"
    source.write_bytes(b"a" * 51)
    parser = TextDocumentParser(max_chars=50)
    with pytest.raises(ParseError) as info:
        parser.parse(source, "text/plain", language_hint="en", timeout_seconds=5)
    assert info.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_oversized_check_counts_characters_not_bytes() -> None:
    # 50 two-byte characters are 100 bytes but exactly 50 characters: accepted at max_chars=50.
    parsed = parse_text_bytes("é".encode() * 50, markdown=False, language_hint="en", max_chars=50)
    assert parsed.canonical_text == "é" * 50


def test_nfc_growth_is_checked_after_normalization() -> None:
    # U+0344 is one code point; NFC maps it to U+0308 U+0301 (two code points).
    assert len(unicodedata.normalize("NFC", "\u0344")) == 2
    with pytest.raises(ParseError) as info:
        parse_text_bytes("\u0344".encode(), markdown=False, language_hint="en", max_chars=1)
    assert info.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_default_limit_boundary() -> None:
    at_limit = parse_text_bytes(b"a" * 1_000_000, markdown=False, language_hint="en")
    assert len(at_limit.canonical_text) == 1_000_000
    with pytest.raises(ParseError) as info:
        parse_text_bytes(b"a" * 1_000_001, markdown=False, language_hint="en")
    assert info.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_default_limit_boundary_with_multibyte_characters() -> None:
    at_limit = parse_text_bytes("ñ".encode() * 1_000_000, markdown=False, language_hint="es")
    assert len(at_limit.canonical_text) == 1_000_000
    with pytest.raises(ParseError) as info:
        parse_text_bytes("ñ".encode() * 1_000_001, markdown=False, language_hint="es")
    assert info.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_parser_rejects_nonpositive_limit() -> None:
    with pytest.raises(ValueError):
        TextDocumentParser(max_chars=0)
