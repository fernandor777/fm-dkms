"""Real Docling native-text PDF and DOCX parsing (marker `ml`, MVP-018a). Run only in test-ml.

They convert generated native-text fixtures with the pinned, hash-verified Docling artifacts from
DKMS_MODELS_DIR, with the network disabled (compose `network_mode: none`, plus an in-process
socket guard). Missing or corrupt artifacts FAIL here; they are never skipped. OCR is enabled for
PDF (MVP-018b); scanned fixtures are in test_docling_ocr.py. Wall time and peak RSS are printed; run
with `pytest -s`.
"""

from __future__ import annotations

import resource
import socket
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest

from dkms.adapters.parsing import ParseError, ParseErrorCode, build_artifact, load_artifact
from dkms.adapters.parsing.artifact import serialize_artifact
from dkms.adapters.parsing.docling import (
    DOCLING_VERSION,
    MIME_DOCX,
    MIME_PDF,
    DoclingDocumentParser,
)
from dkms.config import Settings
from dkms.domain.indexing import ParsedDocument
from dkms.model_artifacts.manifest import (
    ModelArtifactError,
    ModelManifest,
    default_docling_dir,
    load_manifest,
)
from fixtures.documents.builders import (
    DOCX_HEADING_1,
    DOCX_HEADING_2,
    DOCX_PARAGRAPH_2,
    ENGLISH_PHRASE,
    PAGE1_HEADING,
    PAGE2_HEADING,
    SPANISH_PHRASE,
    build_blank_pdf,
    build_bomb_docx,
    build_encrypted_looking_pdf,
    build_garbage_pdf,
    build_native_pdf,
    build_structured_docx,
    build_truncated_pdf,
)

pytestmark = pytest.mark.ml

HASH = "b" * 64
IDS: dict[str, UUID] = {
    "version_id": UUID("00000000-0000-4000-8000-0000000000a1"),
    "generation_id": UUID("00000000-0000-4000-8000-0000000000a2"),
    "extraction_id": UUID("00000000-0000-4000-8000-0000000000a3"),
}


def _peak_rss_mib() -> float:
    # ru_maxrss is KiB on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


@pytest.fixture(scope="module")
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture(scope="module")
def manifest(settings: Settings) -> ModelManifest:
    return load_manifest(settings.embedding_manifest_path)


@pytest.fixture(scope="module")
def parser(settings: Settings, manifest: ModelManifest) -> Iterator[DoclingDocumentParser]:
    original_socket = socket.socket

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access attempted during the ML test")

    socket.socket = refuse  # type: ignore[misc,assignment]
    try:
        yield DoclingDocumentParser(
            manifest=manifest,
            artifacts_dir=default_docling_dir(settings.models_dir),
            max_pdf_pages=settings.max_pdf_pages,
            max_extracted_chars=settings.max_extracted_chars,
            max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
            max_docx_entries=settings.max_docx_entries,
            max_compression_ratio=settings.max_compression_ratio,
            docling_version=DOCLING_VERSION,
        )
    finally:
        socket.socket = original_socket  # type: ignore[misc]


@pytest.fixture(scope="module")
def pdf_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("docling") / "native.pdf"
    path.write_bytes(build_native_pdf())
    return path


@pytest.fixture(scope="module")
def docx_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("docling-docx") / "structured.docx"
    path.write_bytes(build_structured_docx())
    return path


def _assert_offsets(parsed: ParsedDocument) -> None:
    for block in parsed.blocks:
        start = block.source_locator["char_start"]
        end = block.source_locator["char_end"]
        assert isinstance(start, int) and isinstance(end, int)
        assert 0 <= start < end <= len(parsed.canonical_text)
        assert parsed.canonical_text[start:end] == block.text
    assert "\r" not in parsed.canonical_text
    assert unicodedata.is_normalized("NFC", parsed.canonical_text)


def test_native_pdf_text_tables_pages_and_bboxes(
    parser: DoclingDocumentParser, pdf_path: Path
) -> None:
    started = time.perf_counter()
    parsed = parser.parse(pdf_path, MIME_PDF, language_hint="en", timeout_seconds=300)
    elapsed = time.perf_counter() - started
    print(
        f"\ndocling native pdf (2 pages, cold incl. model load): {elapsed:.2f}s wall, "
        f"peak RSS {_peak_rss_mib():.0f} MiB"
    )
    warm_started = time.perf_counter()
    parser.parse(pdf_path, MIME_PDF, language_hint="en", timeout_seconds=300)
    print(f"docling native pdf (2 pages, warm): {time.perf_counter() - warm_started:.2f}s wall")

    assert parsed.parser_id == "docling"
    assert parsed.parser_version == DOCLING_VERSION
    assert parsed.page_count == 2
    assert ENGLISH_PHRASE in parsed.canonical_text
    assert SPANISH_PHRASE in parsed.canonical_text
    assert "canción" in parsed.canonical_text and "niño" in parsed.canonical_text
    _assert_offsets(parsed)

    page1 = [b for b in parsed.blocks if b.page_start == 1]
    page2 = [b for b in parsed.blocks if b.page_start == 2]
    assert any(PAGE1_HEADING in b.text for b in page1)
    assert any(ENGLISH_PHRASE in b.text for b in page1)
    assert any(PAGE2_HEADING in b.text for b in page2)
    table_blocks = [b for b in page2 if "Building | 150" in b.text]
    assert table_blocks, "the page-2 fee table must be linearized as pipe-separated rows"
    assert "Electrical | 75" in table_blocks[0].text
    for block in parsed.blocks:
        assert block.page_end is not None and block.page_end <= 2
        assert block.source_locator["page"] == block.page_start
        bbox = block.source_locator["bbox"]
        assert isinstance(bbox, list) and len(bbox) == 4
        assert block.source_locator["origin"] in {"TOPLEFT", "BOTTOMLEFT"}


def test_docx_headings_paragraphs_table_without_pages(
    parser: DoclingDocumentParser, docx_path: Path
) -> None:
    started = time.perf_counter()
    parsed = parser.parse(docx_path, MIME_DOCX, language_hint="es", timeout_seconds=300)
    elapsed = time.perf_counter() - started
    print(f"\ndocling docx: {elapsed:.2f}s wall, peak RSS {_peak_rss_mib():.0f} MiB")

    assert parsed.page_count is None
    assert parsed.language == "es"
    assert DOCX_PARAGRAPH_2 in parsed.canonical_text
    assert all(b.page_start is None and b.page_end is None for b in parsed.blocks)
    assert all("bbox" not in b.source_locator for b in parsed.blocks)
    _assert_offsets(parsed)

    heading_two = [b for b in parsed.blocks if b.text == DOCX_HEADING_2]
    assert heading_two and heading_two[0].section_path == (DOCX_HEADING_1, DOCX_HEADING_2)
    body = [b for b in parsed.blocks if b.text == DOCX_PARAGRAPH_2]
    assert body and body[0].section_path == (DOCX_HEADING_1, DOCX_HEADING_2)
    assert any("Site plan | Yes" in b.text for b in parsed.blocks)


def test_artifact_round_trip_preserves_pdf_and_docx_provenance(
    parser: DoclingDocumentParser, pdf_path: Path, docx_path: Path
) -> None:
    for path, mime in ((pdf_path, MIME_PDF), (docx_path, MIME_DOCX)):
        parsed = parser.parse(path, mime, language_hint="en", timeout_seconds=300)
        raw = serialize_artifact(parsed, source_sha256=HASH, **IDS)
        loaded = load_artifact(raw)
        assert loaded.document == parsed
        assert serialize_artifact(loaded.document, source_sha256=HASH, **IDS) == raw
        mapping = build_artifact(parsed, source_sha256=HASH, **IDS)
        assert mapping["parser"] == {
            "id": "docling",
            "version": DOCLING_VERSION,
            "options_hash": parsed.options_hash,
        }


@pytest.mark.parametrize(
    ("data", "name", "mime", "code"),
    [
        (
            build_encrypted_looking_pdf(),
            "encrypted.pdf",
            MIME_PDF,
            ParseErrorCode.ENCRYPTED_DOCUMENT,
        ),
        (build_truncated_pdf(), "truncated.pdf", MIME_PDF, ParseErrorCode.CORRUPT_DOCUMENT),
        (build_garbage_pdf(), "garbage.pdf", MIME_PDF, ParseErrorCode.CORRUPT_DOCUMENT),
        (build_blank_pdf(), "blank.pdf", MIME_PDF, ParseErrorCode.NO_EXTRACTABLE_TEXT),
        (
            build_bomb_docx(uncompressed_mib=24),
            "bomb.docx",
            MIME_DOCX,
            ParseErrorCode.DOCX_LIMIT_EXCEEDED,
        ),
    ],
)
def test_terminal_errors_are_typed_and_never_empty_successes(
    parser: DoclingDocumentParser,
    tmp_path: Path,
    data: bytes,
    name: str,
    mime: str,
    code: ParseErrorCode,
) -> None:
    path = tmp_path / name
    path.write_bytes(data)
    with pytest.raises(ParseError) as caught:
        parser.parse(path, mime, language_hint="en", timeout_seconds=300)
    assert caught.value.code is code
    assert str(caught.value) and name not in str(caught.value)


def test_page_limit_is_enforced_by_docling(
    settings: Settings, manifest: ModelManifest, pdf_path: Path
) -> None:
    limited = DoclingDocumentParser(
        manifest=manifest,
        artifacts_dir=default_docling_dir(settings.models_dir),
        max_pdf_pages=1,
        max_extracted_chars=settings.max_extracted_chars,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
        docling_version=DOCLING_VERSION,
    )
    with pytest.raises(ParseError) as caught:
        limited.parse(pdf_path, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert caught.value.code is ParseErrorCode.TOO_MANY_PAGES


def test_text_limit_is_enforced_after_extraction(
    settings: Settings, manifest: ModelManifest, pdf_path: Path
) -> None:
    small = DoclingDocumentParser(
        manifest=manifest,
        artifacts_dir=default_docling_dir(settings.models_dir),
        max_pdf_pages=settings.max_pdf_pages,
        max_extracted_chars=40,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
        docling_version=DOCLING_VERSION,
    )
    with pytest.raises(ParseError) as caught:
        small.parse(pdf_path, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert caught.value.code is ParseErrorCode.TEXT_TOO_LARGE


def test_missing_artifacts_fail_closed_without_any_download(
    settings: Settings, manifest: ModelManifest, pdf_path: Path, tmp_path: Path
) -> None:
    empty = DoclingDocumentParser(
        manifest=manifest,
        artifacts_dir=tmp_path / "no-artifacts-here",
        max_pdf_pages=settings.max_pdf_pages,
        max_extracted_chars=settings.max_extracted_chars,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
        docling_version=DOCLING_VERSION,
    )
    with pytest.raises(ModelArtifactError):
        empty.parse(pdf_path, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert not (tmp_path / "no-artifacts-here").exists()


def test_installed_docling_matches_the_fingerprint_version() -> None:
    """The fingerprint records DOCLING_VERSION; the installed package must be that release."""
    import importlib.metadata

    assert importlib.metadata.version("docling") == DOCLING_VERSION
