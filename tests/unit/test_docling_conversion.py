"""Pure Docling conversion logic (MVP-018a). Runs without Docling: no ML import, no network."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path
from uuid import UUID

import pytest

from dkms.adapters.parsing import ParseError, ParseErrorCode, build_artifact, load_artifact
from dkms.adapters.parsing.artifact import ArtifactError, serialize_artifact
from dkms.adapters.parsing.docling import (
    MIME_PDF,
    DoclingDocumentParser,
    SourceItem,
    TableCellRecord,
    build_parsed_document,
    classify_conversion_failure,
    linearize_table,
)
from dkms.domain.indexing import ParsedDocument
from dkms.model_artifacts.manifest import (
    ManifestFile,
    ModelArtifactError,
    ModelIdentity,
    ModelManifest,
)

HASH = "b" * 64
OPTIONS = hashlib.sha256(b"options").hexdigest()
IDS = {
    "version_id": UUID("00000000-0000-4000-8000-000000000001"),
    "generation_id": UUID("00000000-0000-4000-8000-000000000002"),
    "extraction_id": UUID("00000000-0000-4000-8000-000000000003"),
}


def _build(
    items: list[SourceItem], *, page_count: int | None = 2, language: str = "en"
) -> ParsedDocument:
    return build_parsed_document(
        items,
        page_count=page_count,
        language_hint=language,
        parser_version="2.147.0",
        options_hash=OPTIONS,
        max_chars=100_000,
    )


def _manifest() -> ModelManifest:
    return ModelManifest(
        model=ModelIdentity(
            id="test/model",
            revision="a" * 40,
            license="MIT",
            license_source="unit test",
            source_host="huggingface.co",
        ),
        files=(ManifestFile("config.json", 2, hashlib.sha256(b"{}").hexdigest()),),
    )


# linearize_table ----------------------------------------------------------------------------


def test_linearize_table_joins_cells_with_pipes_and_rows_with_newlines() -> None:
    cells = [
        TableCellRecord(0, 0, "Permit type"),
        TableCellRecord(0, 1, "Fee (USD)"),
        TableCellRecord(1, 0, "Building"),
        TableCellRecord(1, 1, "150"),
    ]
    assert linearize_table(cells) == "Permit type | Fee (USD)\nBuilding | 150"


def test_linearize_table_keeps_empty_cells_and_never_invents_values() -> None:
    cells = [
        TableCellRecord(0, 0, "A"),
        TableCellRecord(0, 2, "C"),
        TableCellRecord(1, 0, ""),
        TableCellRecord(1, 1, ""),
        TableCellRecord(1, 2, "9"),
    ]
    # A missing grid position is not padded: row 0 has only the cells that exist.
    assert linearize_table(cells) == "A | C\n |  | 9"


def test_linearize_table_drops_rows_with_only_empty_cells_and_flattens_newlines() -> None:
    cells = [
        TableCellRecord(0, 0, "x\ny"),
        TableCellRecord(0, 1, "  "),
        TableCellRecord(1, 0, ""),
        TableCellRecord(1, 1, ""),
    ]
    assert linearize_table(cells) == "x y |   "
    assert linearize_table([]) == ""


def test_linearize_table_orders_cells_by_column_not_input_order() -> None:
    cells = [TableCellRecord(0, 1, "right"), TableCellRecord(0, 0, "left")]
    assert linearize_table(cells) == "left | right"


# build_parsed_document ----------------------------------------------------------------------


def test_headings_nest_and_body_blocks_carry_the_nearest_heading_path() -> None:
    parsed = _build(
        [
            SourceItem("heading", "Permit Procedure", level=1),
            SourceItem("paragraph", "Intro text."),
            SourceItem("heading", "Required Documents", level=2),
            SourceItem("list_item", "Site plan"),
            SourceItem("heading", "Fees", level=1),
            SourceItem("table", "A | B"),
        ]
    )
    paths = [block.section_path for block in parsed.blocks]
    assert paths == [
        ("Permit Procedure",),
        ("Permit Procedure",),
        ("Permit Procedure", "Required Documents"),
        ("Permit Procedure", "Required Documents"),
        ("Fees",),
        ("Fees",),
    ]


def test_pdf_blocks_keep_page_bbox_and_origin_and_offsets_match_text() -> None:
    parsed = _build(
        [
            SourceItem(
                "heading",
                "Residential Permit Guide",
                pages=(1,),
                bbox=(72.0, 734.4, 293.2, 715.9),
                origin="BOTTOMLEFT",
            ),
            SourceItem("paragraph", "Second page text.", pages=(2,)),
        ]
    )
    first, second = parsed.blocks
    assert (first.page_start, first.page_end) == (1, 1)
    assert first.source_locator["page"] == 1
    assert first.source_locator["bbox"] == [72.0, 734.4, 293.2, 715.9]
    assert first.source_locator["origin"] == "BOTTOMLEFT"
    assert (second.page_start, second.page_end) == (2, 2)
    for block in parsed.blocks:
        start = block.source_locator["char_start"]
        end = block.source_locator["char_end"]
        assert isinstance(start, int) and isinstance(end, int)
        assert parsed.canonical_text[start:end] == block.text


def test_docx_blocks_have_no_pages_and_no_spatial_locator() -> None:
    parsed = _build(
        [SourceItem("heading", "Title"), SourceItem("paragraph", "Body.")],
        page_count=None,
    )
    assert parsed.page_count is None
    for block in parsed.blocks:
        assert block.page_start is None and block.page_end is None
        assert set(block.source_locator) == {"char_start", "char_end"}


def test_canonical_text_is_nfc_and_joined_with_blank_lines() -> None:
    decomposed = unicodedata.normalize("NFD", "canción")
    parsed = _build([SourceItem("paragraph", decomposed), SourceItem("paragraph", "niño")])
    assert unicodedata.is_normalized("NFC", parsed.canonical_text)
    assert parsed.canonical_text == "canción\n\nniño"


def test_crlf_in_source_text_normalizes_to_lf() -> None:
    parsed = _build([SourceItem("paragraph", "line one\r\nline two")])
    assert parsed.canonical_text == "line one\nline two"


def test_control_characters_become_spaces_with_a_warning() -> None:
    parsed = _build([SourceItem("paragraph", "a\x00b\x07c")])
    assert parsed.canonical_text == "a b c"
    assert "control_characters_replaced" in parsed.warnings


def test_empty_and_whitespace_items_are_skipped_and_nothing_left_is_terminal() -> None:
    with pytest.raises(ParseError) as caught:
        _build([SourceItem("paragraph", "   "), SourceItem("table", "")])
    assert caught.value.code is ParseErrorCode.NO_EXTRACTABLE_TEXT
    with pytest.raises(ParseError) as empty:
        _build([])
    assert empty.value.code is ParseErrorCode.NO_EXTRACTABLE_TEXT


def test_text_over_the_limit_is_text_too_large() -> None:
    with pytest.raises(ParseError) as caught:
        build_parsed_document(
            [SourceItem("paragraph", "x" * 50)],
            page_count=1,
            language_hint="en",
            parser_version="2.147.0",
            options_hash=OPTIONS,
            max_chars=10,
        )
    assert caught.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_spanish_accents_and_language_hint_are_preserved() -> None:
    parsed = _build([SourceItem("paragraph", "La canción del niño")], language="es")
    assert parsed.canonical_text == "La canción del niño"
    assert parsed.language == "es"
    assert parsed.parser_id == "docling"


def test_pdf_page_range_across_provenance_uses_first_page_for_bbox() -> None:
    parsed = _build(
        [SourceItem("table", "A | B", pages=(2, 3), bbox=(1, 2, 3, 4), origin="TOPLEFT")]
    )
    (block,) = parsed.blocks
    assert (block.page_start, block.page_end) == (2, 3)
    assert block.source_locator["page"] == 2


# failure classification ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("messages", "code"),
    [
        (
            ["Failed to load document: the document is encrypted and requires a password"],
            ParseErrorCode.ENCRYPTED_DOCUMENT,
        ),
        (
            ["Document has 300 pages, exceeding the max_num_pages limit of 200."],
            ParseErrorCode.TOO_MANY_PAGES,
        ),
        (
            ["DefaultCPUAllocator: can't allocate memory: Error code 12 (Cannot allocate memory)"],
            ParseErrorCode.PARSE_RESOURCE_LIMIT,
        ),
        (["Page 1 failed to parse."], ParseErrorCode.CORRUPT_DOCUMENT),
        (["something unexpected"], ParseErrorCode.CORRUPT_DOCUMENT),
        ([], ParseErrorCode.CORRUPT_DOCUMENT),
    ],
)
def test_conversion_failures_map_to_public_codes(messages: list[str], code: ParseErrorCode) -> None:
    assert classify_conversion_failure(messages) is code


# parser guards that run before Docling ------------------------------------------------------


def test_missing_artifacts_raise_model_artifact_error_before_any_conversion(tmp_path: Path) -> None:
    parser = DoclingDocumentParser(
        manifest=_manifest(),
        artifacts_dir=tmp_path / "absent",
        max_pdf_pages=10,
        max_extracted_chars=1000,
        max_docx_uncompressed_bytes=1000,
        max_docx_entries=10,
        max_compression_ratio=100,
        docling_version="2.147.0",
    )
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"%PDF-1.4")
    with pytest.raises(ModelArtifactError):
        parser.parse(source, MIME_PDF, language_hint="en", timeout_seconds=5)


def test_unsupported_mime_is_rejected_without_touching_artifacts(tmp_path: Path) -> None:
    parser = DoclingDocumentParser(
        manifest=_manifest(),
        artifacts_dir=tmp_path,
        max_pdf_pages=10,
        max_extracted_chars=1000,
        max_docx_uncompressed_bytes=1000,
        max_docx_entries=10,
        max_compression_ratio=100,
        docling_version="2.147.0",
    )
    with pytest.raises(ParseError) as caught:
        parser.parse(tmp_path / "x.txt", "text/plain", language_hint="en", timeout_seconds=5)
    assert caught.value.code is ParseErrorCode.UNSUPPORTED_MIME_TYPE


def test_options_hash_is_stable_and_changes_with_caps_and_version(tmp_path: Path) -> None:
    def make(**overrides: object) -> DoclingDocumentParser:
        values: dict[str, object] = {
            "manifest": _manifest(),
            "artifacts_dir": tmp_path,
            "max_pdf_pages": 10,
            "max_extracted_chars": 1000,
            "max_docx_uncompressed_bytes": 1000,
            "max_docx_entries": 10,
            "max_compression_ratio": 100,
            "docling_version": "2.147.0",
        }
        values.update(overrides)
        return DoclingDocumentParser(**values)

    base = make().options_hash
    assert make().options_hash == base
    assert len(base) == 64
    assert make(max_pdf_pages=11).options_hash != base
    assert make(docling_version="2.148.0").options_hash != base


# artifact round trip -------------------------------------------------------------------------


def test_pdf_and_docx_parsed_documents_round_trip_through_the_artifact_loader() -> None:
    parsed = _build(
        [
            SourceItem(
                "heading",
                "Residential Permit Guide",
                pages=(1,),
                bbox=(1, 2, 3, 4),
                origin="TOPLEFT",
            ),
            SourceItem(
                "paragraph", "La canción del niño.", pages=(1,), bbox=(1, 2, 3, 4), origin="TOPLEFT"
            ),
            SourceItem("table", "A | B\n1 | 2", pages=(2,), bbox=(5, 6, 7, 8), origin="BOTTOMLEFT"),
        ]
    )
    raw = serialize_artifact(parsed, source_sha256=HASH, **IDS)
    loaded = load_artifact(raw)
    assert loaded.document == parsed
    assert loaded.document.blocks[2].source_locator["origin"] == "BOTTOMLEFT"
    assert serialize_artifact(loaded.document, source_sha256=HASH, **IDS) == raw


def test_docx_document_without_pages_round_trips_with_null_pages() -> None:
    parsed = _build(
        [SourceItem("heading", "Title"), SourceItem("paragraph", "Body")], page_count=None
    )
    loaded = load_artifact(serialize_artifact(parsed, source_sha256=HASH, **IDS))
    assert loaded.document.page_count is None
    assert all(block.page_start is None for block in loaded.document.blocks)


def test_artifact_rejects_page_locator_that_disagrees_with_page_start() -> None:
    parsed = _build(
        [SourceItem("paragraph", "Text.", pages=(1,), bbox=(1, 2, 3, 4), origin="TOPLEFT")]
    )
    mapping = build_artifact(parsed, source_sha256=HASH, **IDS)
    blocks = mapping["blocks"]
    assert isinstance(blocks, list)
    block = blocks[0]
    assert isinstance(block, dict)
    block["page_start"] = 2
    with pytest.raises(ArtifactError) as caught:
        load_artifact(json.dumps(mapping).encode("utf-8"))
    assert caught.value.code == "ARTIFACT_SCHEMA_INVALID"
