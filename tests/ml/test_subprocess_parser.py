"""Real isolated parsing through the child process (marker `ml`, MVP-018c). Run only in test-ml.

The subprocess parser runs ``dkms.worker.parse_child`` with the real Docling/Tesseract stack, the
pinned local artifacts and the network disabled (compose `network_mode: none`). Results are
compared with the in-process parser where the output must be identical. Missing artifacts FAIL
here; they are never skipped. Wall time is printed; run with `pytest -s`.
"""

from __future__ import annotations

import os
import threading
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest

from dkms.adapters.parsing import ParseError, ParseErrorCode
from dkms.adapters.parsing.docling import MIME_DOCX, MIME_PDF, DoclingDocumentParser
from dkms.config import Settings
from dkms.domain.indexing import ParsedDocument
from dkms.model_artifacts.manifest import default_docling_dir, load_manifest
from dkms.worker.subprocess_parser import ParseCaps, ParseInterrupted, SubprocessDocumentParser
from fixtures.documents.builders import (
    ENGLISH_PHRASE,
    OCR_SPANISH_PHRASE,
    build_blank_pdf,
    build_bomb_docx,
    build_encrypted_looking_pdf,
    build_garbage_pdf,
    build_native_pdf,
    build_scanned_pdf,
    build_structured_docx,
    build_truncated_pdf,
)

pytestmark = pytest.mark.ml

BOUND = 300.0


@pytest.fixture(scope="module")
def settings() -> Settings:
    return Settings(_env_file=None)


def _caps(settings: Settings) -> ParseCaps:
    return ParseCaps(
        max_chars=settings.max_extracted_chars,
        max_pdf_pages=settings.max_pdf_pages,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
    )


@pytest.fixture(scope="module")
def base_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("isolated-parse")


@pytest.fixture(scope="module")
def subprocess_parser(settings: Settings, base_dir: Path) -> SubprocessDocumentParser:
    return SubprocessDocumentParser(
        caps=_caps(settings),
        memory_limit_mb=settings.parser_memory_limit_mb,
        models_dir=settings.models_dir,
        manifest_path=settings.embedding_manifest_path,
        temp_base_dir=base_dir,
    )


@pytest.fixture(scope="module")
def in_process(settings: Settings) -> DoclingDocumentParser:
    return DoclingDocumentParser(
        manifest=load_manifest(settings.embedding_manifest_path),
        artifacts_dir=default_docling_dir(settings.models_dir),
        max_pdf_pages=settings.max_pdf_pages,
        max_extracted_chars=settings.max_extracted_chars,
        max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
        max_docx_entries=settings.max_docx_entries,
        max_compression_ratio=settings.max_compression_ratio,
    )


@pytest.fixture
def source(tmp_path: Path) -> Callable[[str, bytes], Path]:
    def make(name: str, data: bytes) -> Path:
        path = tmp_path / name
        path.write_bytes(data)
        return path

    return make


def _assert_base_empty(base_dir: Path) -> None:
    assert os.listdir(base_dir) == []


def _live_processes(*names: str) -> list[int]:
    """Live, non-zombie processes whose command name or argv mentions one of ``names``."""
    found: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text()
            cmdline = Path(f"/proc/{entry}/cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            continue
        if any(name in cmdline for name in names):
            found.append(int(entry))
    return found


def test_native_pdf_through_the_child_matches_the_in_process_parser(
    subprocess_parser: SubprocessDocumentParser,
    in_process: DoclingDocumentParser,
    source: Callable[[str, bytes], Path],
    base_dir: Path,
) -> None:
    path = source("native.pdf", build_native_pdf())
    started = time.perf_counter()
    parsed = subprocess_parser.parse(path, MIME_PDF, language_hint="en", timeout_seconds=300)
    print(f"\nisolated native pdf (cold, incl. model load): {time.perf_counter() - started:.2f}s")
    expected = in_process.parse(path, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert parsed == expected
    assert parsed.page_count == 2
    assert ENGLISH_PHRASE in parsed.canonical_text
    _assert_base_empty(base_dir)


def test_docx_through_the_child_matches_the_in_process_parser(
    subprocess_parser: SubprocessDocumentParser,
    in_process: DoclingDocumentParser,
    source: Callable[[str, bytes], Path],
    base_dir: Path,
) -> None:
    path = source("structured.docx", build_structured_docx())
    parsed = subprocess_parser.parse(path, MIME_DOCX, language_hint="en", timeout_seconds=300)
    expected = in_process.parse(path, MIME_DOCX, language_hint="en", timeout_seconds=300)
    assert parsed == expected
    assert parsed.page_count is None
    _assert_base_empty(base_dir)


def test_spanish_scan_is_ocrd_through_the_child(
    subprocess_parser: SubprocessDocumentParser,
    source: Callable[[str, bytes], Path],
    base_dir: Path,
) -> None:
    path = source("scan-es.pdf", build_scanned_pdf(OCR_SPANISH_PHRASE))
    parsed: ParsedDocument = subprocess_parser.parse(
        path, MIME_PDF, language_hint="es", timeout_seconds=300
    )
    text = unicodedata.normalize("NFC", parsed.canonical_text).lower()
    assert "construcción" in text
    assert "niño" in text
    assert "ocr_used" in parsed.warnings
    _assert_base_empty(base_dir)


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
def test_bad_inputs_map_to_their_codes_through_the_child(
    subprocess_parser: SubprocessDocumentParser,
    source: Callable[[str, bytes], Path],
    base_dir: Path,
    data: bytes,
    name: str,
    mime: str,
    code: ParseErrorCode,
) -> None:
    path = source(name, data)
    with pytest.raises(ParseError) as caught:
        subprocess_parser.parse(path, mime, language_hint="en", timeout_seconds=300)
    assert caught.value.code is code
    assert caught.value.retryable is False
    assert path.exists()
    _assert_base_empty(base_dir)


def test_tiny_timeout_kills_the_real_parse_and_leaves_nothing_behind(
    settings: Settings,
    base_dir: Path,
    source: Callable[[str, bytes], Path],
) -> None:
    parser = SubprocessDocumentParser(
        caps=_caps(settings),
        memory_limit_mb=settings.parser_memory_limit_mb,
        models_dir=settings.models_dir,
        manifest_path=settings.embedding_manifest_path,
        temp_base_dir=base_dir,
        grace_seconds=2.0,
    )
    path = source("timeout.pdf", build_scanned_pdf(OCR_SPANISH_PHRASE))
    with pytest.raises(ParseError) as caught:
        parser.parse(path, MIME_PDF, language_hint="es", timeout_seconds=1)
    assert caught.value.code is ParseErrorCode.PARSE_TIMEOUT
    assert _live_processes("parse_child", "tesseract") == []
    assert path.exists()
    _assert_base_empty(base_dir)


def test_cancel_during_a_real_parse_leaves_no_child_or_tesseract(
    settings: Settings,
    source: Callable[[str, bytes], Path],
    tmp_path: Path,
) -> None:
    # A fresh parser: cancel() is sticky and must not affect the module-scoped fixture.
    base_dir = tmp_path / "cancel-base"
    base_dir.mkdir()
    subprocess_parser = SubprocessDocumentParser(
        caps=_caps(settings),
        memory_limit_mb=settings.parser_memory_limit_mb,
        models_dir=settings.models_dir,
        manifest_path=settings.embedding_manifest_path,
        temp_base_dir=base_dir,
    )
    path = source("cancel.pdf", build_scanned_pdf(OCR_SPANISH_PHRASE))
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            subprocess_parser.parse(path, MIME_PDF, language_hint="es", timeout_seconds=300)
            outcome.append(None)
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    end = time.monotonic() + BOUND
    while not _live_processes("parse_child") and time.monotonic() < end:
        time.sleep(0.01)
    subprocess_parser.cancel()
    worker.join(BOUND)
    assert not worker.is_alive()
    assert isinstance(outcome[0], ParseInterrupted)
    assert _live_processes("parse_child", "tesseract") == []
    _assert_base_empty(base_dir)


def test_memory_cap_below_the_working_set_is_a_typed_resource_limit(
    settings: Settings,
    source: Callable[[str, bytes], Path],
    tmp_path: Path,
) -> None:
    # Measured: the native PDF needs about 4.8 GiB of address space (VmPeak); 3 GiB is below that
    # and must fail as PARSE_RESOURCE_LIMIT (never as CORRUPT_DOCUMENT), leaving nothing behind.
    base_dir = tmp_path / "memcap-base"
    base_dir.mkdir()
    parser = SubprocessDocumentParser(
        caps=_caps(settings),
        memory_limit_mb=3072,
        models_dir=settings.models_dir,
        manifest_path=settings.embedding_manifest_path,
        temp_base_dir=base_dir,
    )
    path = source("memcap.pdf", build_native_pdf())
    with pytest.raises(ParseError) as caught:
        parser.parse(path, MIME_PDF, language_hint="en", timeout_seconds=300)
    assert caught.value.code is ParseErrorCode.PARSE_RESOURCE_LIMIT
    assert caught.value.retryable is False
    _assert_base_empty(base_dir)
