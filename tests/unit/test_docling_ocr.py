"""Pure Tesseract/OCR logic (MVP-018b). No Docling, no Tesseract binary, no network.

Covers the OCR option payload and options hash, traineddata and binary probes (with fake files
and fake executables in tmp_path), OCR provenance in blocks, the ``ocr_used`` warning and the
artifact locator extension.
"""

from __future__ import annotations

import hashlib
import json
import logging
import stat
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from dkms.adapters.parsing import ParseError, ParseErrorCode, build_artifact, load_artifact
from dkms.adapters.parsing.artifact import ArtifactError, serialize_artifact
from dkms.adapters.parsing.docling import (
    DoclingDocumentParser,
    SourceItem,
    _ocr_pages,
    _options_payload,
    _TesseractFailureCounter,
    build_parsed_document,
    options_hash_for,
)
from dkms.adapters.parsing.tesseract import (
    OCR_LANGUAGES,
    OCR_SCALE,
    TESSERACT_VERSION_LINE,
    TRAINEDDATA_SHA256,
    ocr_options_payload,
    probe_tesseract,
    verify_traineddata,
)
from dkms.model_artifacts.manifest import ModelArtifactError, ModelIdentity, ModelManifest

HASH = "b" * 64
IDS = {
    "version_id": UUID("00000000-0000-4000-8000-000000000001"),
    "generation_id": UUID("00000000-0000-4000-8000-000000000002"),
    "extraction_id": UUID("00000000-0000-4000-8000-000000000003"),
}
BBOX = (48.0, 692.0, 475.0, 673.0)


def _manifest() -> ModelManifest:
    return ModelManifest(
        model=ModelIdentity(
            id="test/model",
            revision="a" * 40,
            license="MIT",
            license_source="unit test",
            source_host="huggingface.co",
        ),
        files=(),
        docling=(),
        docling_sources=(),
    )


def _ocr_item(text: str = "The quarterly permit review was approved", page: int = 1) -> SourceItem:
    return SourceItem("paragraph", text, 1, (page,), BBOX, "BOTTOMLEFT", ocr=True)


def _native_item(text: str = "Residential Permit Guide", page: int = 1) -> SourceItem:
    return SourceItem("paragraph", text, 1, (page,), BBOX, "BOTTOMLEFT", ocr=False)


def _build(items: list[SourceItem]):  # type: ignore[no-untyped-def]
    return build_parsed_document(
        items,
        page_count=2,
        language_hint="en",
        parser_version="2.147.0",
        options_hash=HASH,
        max_chars=100_000,
    )


# OCR option payload and options hash ----------------------------------------------------------


def test_ocr_payload_records_engine_languages_version_and_traineddata_hashes() -> None:
    payload = ocr_options_payload()
    assert payload["engine"] == "tesseract-cli"
    assert payload["languages"] == ["eng", "spa"] == list(OCR_LANGUAGES)
    assert payload["tesseract_version"] == TESSERACT_VERSION_LINE
    assert payload["traineddata_sha256"] == {
        "eng": TRAINEDDATA_SHA256["eng"],
        "spa": TRAINEDDATA_SHA256["spa"],
    }
    assert payload["scale"] == OCR_SCALE
    assert payload["mode"] == "default"
    assert payload["force_full_page_ocr"] is False
    assert payload["replace_broken_text_layer"] is False
    json.dumps(payload, allow_nan=False)  # canonical JSON values only


def test_options_hash_includes_ocr_and_differs_from_the_018a_no_ocr_hash() -> None:
    payload = _options_payload(
        manifest=_manifest(),
        docling_version="2.147.0",
        max_pdf_pages=10,
        max_extracted_chars=1000,
        max_docx_uncompressed_bytes=1000,
        max_docx_entries=10,
        max_compression_ratio=100,
    )
    assert payload["do_ocr"] is True
    assert payload["ocr"] == ocr_options_payload()
    # The MVP-018a fingerprint: do_ocr false and no OCR settings.
    legacy = dict(payload)
    legacy["do_ocr"] = False
    del legacy["ocr"]
    assert options_hash_for(payload) != options_hash_for(legacy)


def test_options_hash_changes_when_languages_or_pins_change(tmp_path: Path) -> None:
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
        return DoclingDocumentParser(**values)  # type: ignore[arg-type]

    base = make().options_hash
    assert make(tessdata_dir=tmp_path).options_hash == base  # location is not an OCR pin
    changed = dict(
        _options_payload(
            manifest=_manifest(),
            docling_version="2.147.0",
            max_pdf_pages=10,
            max_extracted_chars=1000,
            max_docx_uncompressed_bytes=1000,
            max_docx_entries=10,
            max_compression_ratio=100,
        )
    )
    changed["ocr"] = ocr_options_payload(languages=("eng",))
    assert options_hash_for(changed) != base


# traineddata and binary probes -------------------------------------------------------------


def _fake_tessdata(directory: Path, eng: bytes, spa: bytes, osd: bool = True) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "eng.traineddata").write_bytes(eng)
    (directory / "spa.traineddata").write_bytes(spa)
    if osd:
        (directory / "osd.traineddata").write_bytes(b"osd")
    return directory


def test_verify_traineddata_accepts_matching_pins(tmp_path: Path) -> None:
    eng, spa = b"english data", b"spanish data"
    tessdata = _fake_tessdata(tmp_path / "tessdata", eng, spa)
    expected = {
        "eng": hashlib.sha256(eng).hexdigest(),
        "spa": hashlib.sha256(spa).hexdigest(),
    }
    verify_traineddata(tessdata, expected_sha256=expected)  # no exception


def test_verify_traineddata_mismatch_is_a_model_artifact_error_without_paths(
    tmp_path: Path,
) -> None:
    tessdata = _fake_tessdata(tmp_path / "tessdata", b"tampered", b"spanish data")
    expected = {"eng": "0" * 64, "spa": hashlib.sha256(b"spanish data").hexdigest()}
    with pytest.raises(ModelArtifactError) as caught:
        verify_traineddata(tessdata, expected_sha256=expected)
    assert str(tmp_path) not in str(caught.value)
    assert "eng" in str(caught.value)


def test_verify_traineddata_missing_file_is_non_retryable_ocr_unavailable(tmp_path: Path) -> None:
    eng, spa = b"english data", b"spanish data"
    expected = {"eng": hashlib.sha256(eng).hexdigest(), "spa": hashlib.sha256(spa).hexdigest()}
    no_osd = _fake_tessdata(tmp_path / "no-osd", eng, spa, osd=False)
    with pytest.raises(ParseError) as caught:
        verify_traineddata(no_osd, expected_sha256=expected)
    assert caught.value.code is ParseErrorCode.OCR_UNAVAILABLE
    assert caught.value.retryable is False
    no_eng = tmp_path / "no-eng"
    _fake_tessdata(no_eng, eng, spa)
    (no_eng / "eng.traineddata").unlink()
    with pytest.raises(ParseError) as missing:
        verify_traineddata(no_eng, expected_sha256=expected)
    assert missing.value.code is ParseErrorCode.OCR_UNAVAILABLE


def _fake_binary(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "tesseract"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_probe_missing_binary_is_non_retryable(tmp_path: Path) -> None:
    with pytest.raises(ParseError) as caught:
        probe_tesseract(str(tmp_path / "no-such-tesseract"))
    assert caught.value.code is ParseErrorCode.OCR_UNAVAILABLE
    assert caught.value.retryable is False
    assert str(tmp_path) not in str(caught.value)


def test_probe_accepts_the_pinned_version_line_from_stderr(tmp_path: Path) -> None:
    binary = _fake_binary(tmp_path / "bin", 'echo "tesseract 5.3.0" >&2\nexit 0')
    probe_tesseract(str(binary))


def test_probe_wrong_version_is_a_model_artifact_error(tmp_path: Path) -> None:
    binary = _fake_binary(tmp_path / "bin", 'echo "tesseract 5.4.0" >&2\nexit 0')
    with pytest.raises(ModelArtifactError):
        probe_tesseract(str(binary))


def test_probe_failing_binary_is_retryable_and_hides_stderr(tmp_path: Path) -> None:
    binary = _fake_binary(tmp_path / "bin", 'echo "secret /private/path" >&2\nexit 3')
    with pytest.raises(ParseError) as caught:
        probe_tesseract(str(binary))
    assert caught.value.code is ParseErrorCode.OCR_UNAVAILABLE
    assert caught.value.retryable is True
    assert "secret" not in str(caught.value)


# OCR provenance, warnings and locator -------------------------------------------------------


def test_ocr_block_carries_page_bbox_and_marker_without_invented_confidence() -> None:
    parsed = _build([_native_item(), _ocr_item()])
    native, ocr = parsed.blocks
    assert "ocr" not in native.source_locator
    assert ocr.source_locator["ocr"] is True
    assert ocr.source_locator["page"] == 1
    assert ocr.source_locator["bbox"] == list(BBOX)
    assert ocr.source_locator["origin"] == "BOTTOMLEFT"
    assert "ocr_confidence" not in ocr.source_locator
    assert "ocr_used" in parsed.warnings


def test_no_ocr_blocks_means_no_ocr_warning() -> None:
    parsed = _build([_native_item()])
    assert "ocr_used" not in parsed.warnings
    assert all("ocr" not in block.source_locator for block in parsed.blocks)


def test_ocr_warning_is_recorded_once_and_after_control_character_warning() -> None:
    parsed = _build(
        [
            SourceItem("paragraph", "Bad\x01 text", 1, (1,), BBOX, "BOTTOMLEFT", ocr=True),
            _ocr_item("Second region"),
        ]
    )
    assert parsed.warnings == ("control_characters_replaced", "ocr_used")


def test_ocr_flag_without_bbox_is_not_recorded_as_ocr_locator() -> None:
    item = SourceItem("paragraph", "Text", 1, (1,), None, None, ocr=True)
    parsed = _build([item])
    assert "ocr" not in parsed.blocks[0].source_locator
    assert "ocr_used" not in parsed.warnings


def test_ocr_artifact_round_trips_and_keeps_the_marker() -> None:
    parsed = _build([_native_item(), _ocr_item()])
    raw = serialize_artifact(parsed, source_sha256=HASH, **IDS)
    loaded = load_artifact(raw)
    assert loaded.document == parsed
    assert serialize_artifact(loaded.document, source_sha256=HASH, **IDS) == raw
    mapping = build_artifact(parsed, source_sha256=HASH, **IDS)
    assert mapping["schema_version"] == 1
    assert mapping["warnings"] == ["ocr_used"]


def _ocr_artifact(mutate: dict[str, object | None]) -> bytes:
    """Serialized artifact whose single OCR block locator is changed by ``mutate``.

    A value of ``None`` removes the key.
    """
    parsed = _build([_ocr_item()])
    mapping = build_artifact(parsed, source_sha256=HASH, **IDS)
    blocks = mapping["blocks"]
    assert isinstance(blocks, list)
    block = blocks[0]
    assert isinstance(block, dict)
    locator = dict(block["source_locator"])  # type: ignore[arg-type]
    for key, value in mutate.items():
        if value is None:
            locator.pop(key, None)
        else:
            locator[key] = value
    block["source_locator"] = locator
    return json.dumps(mapping, sort_keys=True, ensure_ascii=False).encode("utf-8")


def test_loader_accepts_the_real_ocr_locator() -> None:
    parsed = _build([_ocr_item()])
    loaded = load_artifact(serialize_artifact(parsed, source_sha256=HASH, **IDS))
    assert loaded.document.blocks[0].source_locator["ocr"] is True


@pytest.mark.parametrize(
    "mutate",
    [
        {"ocr": False},  # the marker is written only as true
        {"ocr": "yes"},
        {"page": None, "bbox": None, "origin": None},  # ocr without a PDF page
    ],
)
def test_loader_rejects_invalid_ocr_locators(mutate: dict[str, object | None]) -> None:
    with pytest.raises(ArtifactError) as caught:
        load_artifact(_ocr_artifact(mutate))
    assert caught.value.code == "ARTIFACT_SCHEMA_INVALID"


# Failure classification and per-page OCR signals --------------------------------------------


def test_parse_error_retryable_defaults_to_false() -> None:
    assert ParseError(ParseErrorCode.CORRUPT_DOCUMENT).retryable is False
    assert ParseError(ParseErrorCode.OCR_UNAVAILABLE).retryable is False
    assert ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=True).retryable is True


def test_tesseract_failure_counter_counts_only_region_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    counter = _TesseractFailureCounter()
    logger = logging.getLogger("unit.test.tesseract")
    logger.addHandler(counter)
    try:
        logger.error("OSD failed (doc %s): %s", "/private/file.pdf", "stderr")
        logger.error("tesseract OCR failed (doc %s): %s", "/private/file.pdf", "stderr")
        logger.error("tesseract OCR failed (doc %s): %s", "/private/file.pdf", "stderr")
    finally:
        logger.removeHandler(counter)
    assert counter.failed_regions == 2


def test_ocr_pages_reads_only_pages_with_a_real_ocr_score() -> None:
    confidence = SimpleNamespace(
        pages={
            1: SimpleNamespace(ocr_score=float("nan")),
            2: SimpleNamespace(ocr_score=0.93),
            3: SimpleNamespace(ocr_score=None),
        }
    )
    assert _ocr_pages(SimpleNamespace(confidence=confidence)) == frozenset({2})
