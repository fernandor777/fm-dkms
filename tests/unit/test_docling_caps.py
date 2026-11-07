"""DOCX expansion pre-scan and parse-flow guards (MVP-018a). Docling is never imported here."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.parsing import ParseError, ParseErrorCode
from dkms.adapters.parsing.docling import (
    MIME_DOCX,
    DoclingDocumentParser,
    SourceItem,
    scan_docx_package,
)
from dkms.model_artifacts.manifest import (
    DoclingSource,
    ManifestFile,
    ModelIdentity,
    ModelManifest,
)
from fixtures.documents.builders import (
    build_bomb_docx,
    build_many_entries_docx,
    build_structured_docx,
)

MiB = 1024 * 1024
LIMITS: dict[str, int] = {
    "max_entries": 50,
    "max_uncompressed_bytes": 64 * MiB,
    "max_compression_ratio": 100,
}


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _manifest_with_docling(tmp_path: Path) -> tuple[ModelManifest, Path]:
    """A manifest whose one Docling entry exists on disk, so artifact verification passes."""
    payload = b"artifact-bytes"
    artifacts = tmp_path / "docling"
    (artifacts / "test--docling").mkdir(parents=True)
    (artifacts / "test--docling" / "x.bin").write_bytes(payload)
    manifest = ModelManifest(
        model=ModelIdentity(
            id="test/model",
            revision="a" * 40,
            license="MIT",
            license_source="unit test",
            source_host="huggingface.co",
        ),
        files=(ManifestFile("config.json", 2, hashlib.sha256(b"{}").hexdigest()),),
        docling=(
            ManifestFile("test--docling/x.bin", len(payload), hashlib.sha256(payload).hexdigest()),
        ),
        docling_sources=(
            DoclingSource(
                id="test/docling",
                revision="c" * 40,
                license="MIT",
                license_source="unit test",
                source_host="huggingface.co",
            ),
        ),
    )
    return manifest, artifacts


def _parser(manifest: ModelManifest, artifacts: Path, **overrides: int) -> DoclingDocumentParser:
    values: dict[str, int] = {
        "max_pdf_pages": 200,
        "max_extracted_chars": 1_000_000,
        "max_docx_uncompressed_bytes": LIMITS["max_uncompressed_bytes"],
        "max_docx_entries": LIMITS["max_entries"],
        "max_compression_ratio": LIMITS["max_compression_ratio"],
    }
    values.update(overrides)
    return DoclingDocumentParser(
        manifest=manifest,
        artifacts_dir=artifacts,
        docling_version="2.147.0",
        **values,
    )


def test_structured_docx_passes_the_pre_scan(tmp_path: Path) -> None:
    path = _write(tmp_path, "ok.docx", build_structured_docx())
    scan_docx_package(path, **LIMITS)


def test_zip_bomb_is_rejected_by_the_compression_ratio(tmp_path: Path) -> None:
    path = _write(tmp_path, "bomb.docx", build_bomb_docx(uncompressed_mib=8))
    with pytest.raises(ParseError) as caught:
        scan_docx_package(path, **LIMITS)
    assert caught.value.code is ParseErrorCode.DOCX_LIMIT_EXCEEDED


def test_too_many_entries_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "many.docx", build_many_entries_docx(entries=60))
    with pytest.raises(ParseError) as caught:
        scan_docx_package(path, **LIMITS)
    assert caught.value.code is ParseErrorCode.DOCX_LIMIT_EXCEEDED


def test_declared_uncompressed_total_over_the_cap_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "ok.docx", build_structured_docx())
    with pytest.raises(ParseError) as caught:
        scan_docx_package(
            path,
            max_entries=50,
            max_uncompressed_bytes=10,
            max_compression_ratio=100,
        )
    assert caught.value.code is ParseErrorCode.DOCX_LIMIT_EXCEEDED


def test_non_zip_bytes_are_corrupt_not_a_limit(tmp_path: Path) -> None:
    path = _write(tmp_path, "bad.docx", b"this is not a zip archive at all" * 10)
    with pytest.raises(ParseError) as caught:
        scan_docx_package(path, **LIMITS)
    assert caught.value.code is ParseErrorCode.CORRUPT_DOCUMENT


def test_bomb_is_rejected_before_docling_is_ever_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, artifacts = _manifest_with_docling(tmp_path)

    def must_not_convert(self: object, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("Docling was called before the DOCX pre-scan")

    monkeypatch.setattr(DoclingDocumentParser, "_extract", must_not_convert)
    path = _write(tmp_path, "bomb.docx", build_bomb_docx(uncompressed_mib=8))
    with pytest.raises(ParseError) as caught:
        _parser(manifest, artifacts).parse(path, MIME_DOCX, language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.DOCX_LIMIT_EXCEEDED


def test_parse_flow_builds_a_document_from_extracted_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, artifacts = _manifest_with_docling(tmp_path)
    items = [
        SourceItem("heading", "Permit Procedure", level=1),
        SourceItem("paragraph", "La canción del niño."),
        SourceItem("table", "Document | Required\nSite plan | Yes"),
    ]

    def fake_extract(self: object, input_file: Path, mime_type: str) -> tuple[Any, None]:
        assert mime_type == MIME_DOCX
        return items, None

    monkeypatch.setattr(DoclingDocumentParser, "_extract", fake_extract)
    path = _write(tmp_path, "ok.docx", build_structured_docx())
    parsed = _parser(manifest, artifacts).parse(
        path, MIME_DOCX, language_hint="es", timeout_seconds=30
    )
    assert parsed.page_count is None
    assert parsed.language == "es"
    assert parsed.parser_id == "docling"
    assert parsed.parser_version == "2.147.0"
    assert len(parsed.options_hash) == 64
    assert "Site plan | Yes" in parsed.canonical_text
    assert all(block.page_start is None for block in parsed.blocks)
