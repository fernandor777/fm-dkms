"""Real bilingual Tesseract OCR through Docling (marker `ml`, MVP-018b). Run only in test-ml.

Scanned fixtures are image-only PDFs generated in code (tests/fixtures/documents/builders.py). They
are converted with the pinned, hash-verified Docling artifacts and the system Tesseract (eng+spa)
with the network disabled (compose `network_mode: none`, plus an in-process socket guard). Missing
or mismatched artifacts FAIL here; they are never skipped. Wall time and peak RSS are printed; run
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
from dkms.adapters.parsing import docling as docling_adapter
from dkms.adapters.parsing.artifact import serialize_artifact
from dkms.adapters.parsing.docling import (
    MIME_PDF,
    DoclingDocumentParser,
    _options_payload,
    options_hash_for,
)
from dkms.adapters.parsing.tesseract import SYSTEM_TESSDATA_DIR
from dkms.config import Settings
from dkms.domain.indexing import ParsedDocument
from dkms.model_artifacts.manifest import (
    ModelArtifactError,
    ModelManifest,
    default_docling_dir,
    load_manifest,
)
from fixtures.documents.builders import (
    MIXED_PAGE1_PHRASE,
    OCR_ENGLISH_PHRASE,
    OCR_SPANISH_PHRASE,
    build_blank_scan_pdf,
    build_mixed_pdf,
    build_scanned_pdf,
)

pytestmark = pytest.mark.ml

HASH = "b" * 64
IDS: dict[str, UUID] = {
    "version_id": UUID("00000000-0000-4000-8000-0000000000b1"),
    "generation_id": UUID("00000000-0000-4000-8000-0000000000b2"),
    "extraction_id": UUID("00000000-0000-4000-8000-0000000000b3"),
}
DOCLING_VERSION = "2.147.0"
ENGLISH_KEY_WORDS = ("quarterly", "permit", "review", "approved")


def _peak_rss_mib() -> float:
    # ru_maxrss is KiB on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _normalized(text: str) -> str:
    """Lowercase, NFC, whitespace collapsed: tolerates OCR case and spacing differences."""
    return " ".join(unicodedata.normalize("NFC", text).lower().split())


def _assert_offsets(parsed: ParsedDocument) -> None:
    for block in parsed.blocks:
        start = block.source_locator["char_start"]
        end = block.source_locator["char_end"]
        assert isinstance(start, int) and isinstance(end, int)
        assert 0 <= start < end <= len(parsed.canonical_text)
        assert parsed.canonical_text[start:end] == block.text
    assert "\r" not in parsed.canonical_text
    assert unicodedata.is_normalized("NFC", parsed.canonical_text)


def _make_parser(
    settings: Settings,
    manifest: ModelManifest,
    *,
    tessdata_dir: Path = SYSTEM_TESSDATA_DIR,
) -> DoclingDocumentParser:
    return DoclingDocumentParser(
        manifest=manifest,
        artifacts_dir=default_docling_dir(settings.models_dir),
        max_pdf_pages=settings.max_pdf_pages,
        max_extracted_chars=settings.max_extracted_chars,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
        docling_version=DOCLING_VERSION,
        tessdata_dir=tessdata_dir,
    )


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
        yield _make_parser(settings, manifest)
    finally:
        socket.socket = original_socket  # type: ignore[misc]


@pytest.fixture(scope="module")
def english_pdf(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("ocr") / "english-scan.pdf"
    path.write_bytes(build_scanned_pdf(OCR_ENGLISH_PHRASE))
    return path


def test_fixtures_are_deterministic_bytes() -> None:
    # Same input, same bytes: no timestamps or random IDs in the generated PDFs.
    assert build_scanned_pdf(OCR_SPANISH_PHRASE) == build_scanned_pdf(OCR_SPANISH_PHRASE)
    assert build_mixed_pdf() == build_mixed_pdf()


def test_english_scan_is_recovered_with_page_bbox_and_ocr_marker(
    parser: DoclingDocumentParser, english_pdf: Path
) -> None:
    started = time.perf_counter()
    parsed = parser.parse(english_pdf, MIME_PDF, language_hint="en", timeout_seconds=300)
    cold = time.perf_counter() - started
    warm_started = time.perf_counter()
    again = parser.parse(english_pdf, MIME_PDF, language_hint="en", timeout_seconds=300)
    warm = time.perf_counter() - warm_started
    print(
        f"\nocr english scan (1 page): cold {cold:.2f}s, warm {warm:.2f}s wall, "
        f"peak RSS {_peak_rss_mib():.0f} MiB"
    )

    assert parsed.parser_id == "docling"
    assert parsed.parser_version == DOCLING_VERSION
    assert parsed.page_count == 1
    assert "ocr_used" in parsed.warnings
    text = _normalized(parsed.canonical_text)
    for word in ENGLISH_KEY_WORDS:
        assert word in text, f"OCR did not recover {word!r}: {parsed.canonical_text!r}"
    assert len(parsed.blocks) >= 1
    for block in parsed.blocks:
        assert block.page_start == 1 and block.page_end == 1
        assert block.source_locator["page"] == 1
        bbox = block.source_locator["bbox"]
        assert isinstance(bbox, list) and len(bbox) == 4
        assert block.source_locator["origin"] in {"TOPLEFT", "BOTTOMLEFT"}
        assert block.source_locator["ocr"] is True
        assert "ocr_confidence" not in block.source_locator
    _assert_offsets(parsed)
    assert parsed.canonical_text == again.canonical_text  # determinism
    assert parsed.blocks == again.blocks


def test_spanish_scan_recovers_accented_words(
    parser: DoclingDocumentParser, tmp_path: Path
) -> None:
    path = tmp_path / "spanish-scan.pdf"
    path.write_bytes(build_scanned_pdf(OCR_SPANISH_PHRASE))
    parsed = parser.parse(path, MIME_PDF, language_hint="es", timeout_seconds=300)

    assert parsed.language == "es"
    assert "ocr_used" in parsed.warnings
    text = unicodedata.normalize("NFC", parsed.canonical_text)
    assert "construcción" in text.lower()
    assert "niño" in text.lower()
    assert all(block.source_locator["ocr"] is True for block in parsed.blocks)
    _assert_offsets(parsed)


def test_blank_scan_is_terminal_no_extractable_text(
    parser: DoclingDocumentParser, tmp_path: Path
) -> None:
    path = tmp_path / "blank-scan.pdf"
    path.write_bytes(build_blank_scan_pdf())
    with pytest.raises(ParseError) as caught:
        parser.parse(path, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert caught.value.code is ParseErrorCode.NO_EXTRACTABLE_TEXT
    assert caught.value.retryable is False


def test_mixed_pdf_native_page_has_no_ocr_marker_and_scanned_page_does(
    parser: DoclingDocumentParser, tmp_path: Path
) -> None:
    path = tmp_path / "mixed.pdf"
    path.write_bytes(build_mixed_pdf())
    parsed = parser.parse(path, MIME_PDF, language_hint="en", timeout_seconds=300)

    assert parsed.page_count == 2
    assert "ocr_used" in parsed.warnings
    native = [b for b in parsed.blocks if MIXED_PAGE1_PHRASE in b.text]
    assert native and native[0].page_start == 1
    assert "ocr" not in native[0].source_locator
    scanned = [b for b in parsed.blocks if "quarterly" in _normalized(b.text)]
    assert scanned and scanned[0].page_start == 2
    assert scanned[0].source_locator["page"] == 2
    assert scanned[0].source_locator["ocr"] is True
    _assert_offsets(parsed)

    raw = serialize_artifact(parsed, source_sha256=HASH, **IDS)
    loaded = load_artifact(raw)
    assert loaded.document == parsed
    assert serialize_artifact(loaded.document, source_sha256=HASH, **IDS) == raw
    assert build_artifact(parsed, source_sha256=HASH, **IDS)["schema_version"] == 1


def test_options_hash_records_ocr_languages_and_differs_from_the_no_ocr_fingerprint(
    settings: Settings, manifest: ModelManifest, parser: DoclingDocumentParser
) -> None:
    payload = _options_payload(
        manifest=manifest,
        docling_version=DOCLING_VERSION,
        max_pdf_pages=settings.max_pdf_pages,
        max_extracted_chars=settings.max_extracted_chars,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
    )
    assert parser.options_hash == options_hash_for(payload)
    ocr = payload["ocr"]
    assert isinstance(ocr, dict) and ocr["languages"] == ["eng", "spa"]
    legacy = dict(payload)
    legacy["do_ocr"] = False
    del legacy["ocr"]
    assert parser.options_hash != options_hash_for(legacy)


def test_tessdata_mismatch_fails_closed_before_any_conversion(
    settings: Settings, manifest: ModelManifest, tmp_path: Path, english_pdf: Path
) -> None:
    tampered = tmp_path / "tessdata"
    tampered.mkdir()
    for name in ("eng", "spa", "osd"):
        (tampered / f"{name}.traineddata").write_bytes(b"not the pinned data")
    bad = _make_parser(settings, manifest, tessdata_dir=tampered)
    with pytest.raises(ModelArtifactError) as caught:
        bad.parse(english_pdf, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert str(tmp_path) not in str(caught.value)


def test_missing_tesseract_binary_is_non_retryable_and_path_free(
    settings: Settings,
    manifest: ModelManifest,
    english_pdf: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    bad = _make_parser(settings, manifest)
    with pytest.raises(ParseError) as caught:
        bad.parse(english_pdf, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert caught.value.code is ParseErrorCode.OCR_UNAVAILABLE
    assert caught.value.retryable is False
    assert str(empty_path) not in str(caught.value)


def test_failing_tesseract_run_is_retryable_and_never_an_empty_success(
    settings: Settings,
    manifest: ModelManifest,
    english_pdf: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real Tesseract, pointed at an empty tessdata directory: `--list-langs` (default data path)
    # and the version probe succeed, but every OCR run exits 1 ("Error opening data file"). Docling
    # logs each failed region and skips it; the adapter must fail the whole document instead.
    # The pin check is bypassed only for this test, so the run-time failure path is what is tested.
    # (A fake executable would not work: --tmpfs mounts are noexec in the test containers.)
    empty = tmp_path / "empty-tessdata"
    empty.mkdir()
    monkeypatch.setattr(docling_adapter, "verify_traineddata", lambda *args, **kwargs: None)
    bad = _make_parser(settings, manifest, tessdata_dir=empty)
    with pytest.raises(ParseError) as caught:
        bad.parse(english_pdf, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert caught.value.code is ParseErrorCode.OCR_UNAVAILABLE
    assert caught.value.retryable is True
    assert str(empty) not in str(caught.value)
