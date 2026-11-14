"""Pipeline fingerprint: deterministic, and sensitive to every input it claims to cover."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import dkms.adapters.parsing.docling as docling_module
import dkms.adapters.parsing.tesseract as tesseract_module
import dkms.adapters.parsing.text as text_module
import dkms.domain.identifiers as identifiers_module
from dkms.adapters.parsing.docling import DOCLING_VERSION, DoclingDocumentParser
from dkms.application.pipeline import (
    CHUNK_MAX_TOKENS,
    CHUNK_OVERLAP_TOKENS,
    EMBEDDING_DIMENSIONS,
    compute_pipeline_fingerprint,
    pipeline_identity,
)
from dkms.cli.models import preprocessing_hash
from dkms.config import Settings
from dkms.domain.identifiers import pattern_set_fingerprint
from dkms.model_artifacts.manifest import ManifestError, ModelArtifactError, load_manifest


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, environment="test", **overrides)  # type: ignore[arg-type]


def test_fingerprint_is_64_lowercase_hex_and_deterministic() -> None:
    first = compute_pipeline_fingerprint(_settings())
    second = compute_pipeline_fingerprint(_settings())
    assert first == second
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


def test_identity_has_the_planned_shape_and_pins() -> None:
    identity = pipeline_identity(_settings())
    assert identity["schema"] == 3
    assert identity["parsers"]["text"] == {"id": "dkms-text", "version": "1"}
    assert identity["parsers"]["docling"]["id"] == "docling"
    assert identity["parsers"]["docling"]["version"] == DOCLING_VERSION
    assert len(identity["parsers"]["docling"]["options_hash"]) == 64
    assert identity["chunking"] == {
        "algorithm_version": 1,
        "max_tokens": 512,
        "overlap_tokens": 64,
        "special_token_overhead": 2,
        "tokenizer": {
            "file": "tokenizer.json",
            "sha256": "21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08",
        },
    }
    assert identity["embedding"]["model_id"] == "BAAI/bge-m3"
    assert identity["embedding"]["dimensions"] == 1024
    assert identity["embedding"]["preprocessing_hash"] == preprocessing_hash()
    assert identity["lexical"] == {
        "version": "lexical-v1",
        "configs": ["dkms_es", "dkms_en", "dkms_simple"],
        "identifier_kinds": [
            "ARTICLE_REF",
            "BOE_ID",
            "CADASTRAL_REF",
            "GENERIC_CODE",
            "PERMIT_CASE",
        ],
        "patterns": pattern_set_fingerprint(),
    }
    assert (CHUNK_MAX_TOKENS, CHUNK_OVERLAP_TOKENS, EMBEDDING_DIMENSIONS) == (512, 64, 1024)


@pytest.mark.parametrize(
    "overrides",
    [
        {"parser_backend": "text_only"},
        {"max_pdf_pages": 201},
        {"max_docx_uncompressed_bytes": 100 * 1024 * 1024 + 1},
        {"max_docx_entries": 1001},
        {"max_compression_ratio": 101},
        {"max_extracted_chars": 1_000_001},
        {"max_chunks": 5001},
        {"embedding_model_revision": "0" * 40},
        {"embedding_model_id": "other/model"},
    ],
)
def test_fingerprint_changes_when_any_covered_input_changes(overrides: dict[str, object]) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    assert compute_pipeline_fingerprint(_settings(**overrides)) != baseline


def test_fingerprint_ignores_settings_it_does_not_cover() -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    assert compute_pipeline_fingerprint(_settings(max_upload_bytes=1)) == baseline
    assert compute_pipeline_fingerprint(_settings(worker_max_attempts=9)) == baseline
    assert compute_pipeline_fingerprint(_settings(metadata_max_bytes=1)) == baseline


def test_preprocessing_hash_is_part_of_the_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import dkms.application.pipeline as pipeline

    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(pipeline, "preprocessing_hash", lambda: "c" * 64)
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_identity_is_a_plain_mapping_that_round_trips_to_the_fingerprint() -> None:
    import hashlib
    import json

    settings = _settings()
    identity = pipeline_identity(settings)
    encoded = json.dumps(
        identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    assert hashlib.sha256(encoded.encode("utf-8")).hexdigest() == compute_pipeline_fingerprint(
        settings
    )


def test_preprocessing_hash_pinned_and_shared_with_cli() -> None:
    """The digest is a stored identity (embedding_profiles.preprocessing_hash): pin it."""
    from dkms.domain import embedding_spec

    pinned = "905f26d4d2c43c4a915ad8a52f03eb68938e9c32944f722752084b60beb1bbd9"
    assert embedding_spec.preprocessing_hash() == pinned
    assert preprocessing_hash() == pinned
    import dkms.cli.models as cli_models

    assert cli_models.preprocessing_hash is embedding_spec.preprocessing_hash
    assert cli_models.PREPROCESSING_SPEC is embedding_spec.PREPROCESSING_SPEC


def _manifest_with_tokenizer_sha(tmp_path: Path, sha: str) -> Path:
    manifest = json.loads(Path("models/manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == "tokenizer.json":
            entry["sha256"] = sha
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return path


def test_tokenizer_digest_comes_from_the_manifest(tmp_path: Path) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    other = _manifest_with_tokenizer_sha(tmp_path, "d" * 64)
    assert compute_pipeline_fingerprint(_settings(embedding_manifest_path=other)) != baseline


@pytest.mark.parametrize(
    "chunker_constant, value",
    [
        ("CHUNK_MAX_TOKENS", 480),
        ("CHUNK_OVERLAP_TOKENS", 32),
        ("CHUNK_SPECIAL_TOKEN_OVERHEAD", 1),
        ("CHUNKER_ALGORITHM_VERSION", 2),
    ],
)
def test_chunker_constants_are_part_of_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch, chunker_constant: str, value: int
) -> None:
    import dkms.application.pipeline as pipeline

    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(pipeline, chunker_constant, value)
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_text_parser_version_is_part_of_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(text_module, "PARSER_VERSION", "2")
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_docling_version_is_part_of_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(docling_module, "DOCLING_VERSION", "2.148.0")
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_tesseract_version_line_is_part_of_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(tesseract_module, "TESSERACT_VERSION_LINE", "tesseract 5.4.0")
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_traineddata_pin_is_part_of_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    pins = dict(tesseract_module.TRAINEDDATA_SHA256)
    pins["spa"] = "0" * 64
    monkeypatch.setattr(tesseract_module, "TRAINEDDATA_SHA256", pins)
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_docling_manifest_digest_is_part_of_the_fingerprint(tmp_path: Path) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    manifest = json.loads(Path("models/manifest.json").read_text(encoding="utf-8"))
    manifest["docling"][0]["sha256"] = "e" * 64
    path = tmp_path / "docling-manifest.json"
    path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    assert compute_pipeline_fingerprint(_settings(embedding_manifest_path=path)) != baseline


def test_docling_version_constant_matches_the_pyproject_pin() -> None:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    pins = re.findall(r'"docling==([^"]+)"', pyproject)
    assert pins == [DOCLING_VERSION]


def test_docling_constructor_refuses_a_different_installed_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = load_manifest(Path("models/manifest.json"))

    def make() -> DoclingDocumentParser:
        return DoclingDocumentParser(
            manifest=manifest,
            artifacts_dir=tmp_path,
            max_pdf_pages=200,
            max_extracted_chars=1_000_000,
            max_docx_uncompressed_bytes=100 * 1024 * 1024,
            max_docx_entries=1000,
            max_compression_ratio=100,
        )

    monkeypatch.setattr(docling_module, "_docling_version", lambda: "9.9.9")
    with pytest.raises(ModelArtifactError):
        make()
    monkeypatch.setattr(docling_module, "_docling_version", lambda: DOCLING_VERSION)
    parser = make()
    assert parser.parser_version == DOCLING_VERSION


def test_unreadable_or_incomplete_manifest_fails_loudly(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        compute_pipeline_fingerprint(_settings(embedding_manifest_path=tmp_path / "missing.json"))
    manifest = json.loads(Path("models/manifest.json").read_text(encoding="utf-8"))
    manifest["files"] = [e for e in manifest["files"] if e["path"] != "tokenizer.json"]
    path = tmp_path / "no-tokenizer.json"
    path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    with pytest.raises(ManifestError):
        compute_pipeline_fingerprint(_settings(embedding_manifest_path=path))


# -- S11-014c: the lexical block -----------------------------------------------------------------


@pytest.mark.parametrize(
    "patterns",
    ["BOE_ID", "PERMIT_CASE", "BOE_ID,PERMIT_CASE", "BOE_ID,PERMIT_CASE,GENERIC_CODE"],
)
def test_fingerprint_changes_when_the_enabled_identifier_kinds_change(patterns: str) -> None:
    default = compute_pipeline_fingerprint(_settings())
    assert compute_pipeline_fingerprint(_settings(identifier_patterns=patterns)) != default


def test_fingerprint_ignores_the_order_of_the_identifier_kinds() -> None:
    forward = compute_pipeline_fingerprint(_settings(identifier_patterns="BOE_ID,PERMIT_CASE"))
    reverse = compute_pipeline_fingerprint(_settings(identifier_patterns="PERMIT_CASE,BOE_ID"))
    spaced = compute_pipeline_fingerprint(_settings(identifier_patterns=" PERMIT_CASE , BOE_ID "))
    assert forward == reverse == spaced


def test_identifier_kinds_in_the_identity_are_sorted_and_enabled_only() -> None:
    identity = pipeline_identity(_settings(identifier_patterns="PERMIT_CASE, BOE_ID"))
    assert identity["lexical"]["identifier_kinds"] == ["BOE_ID", "PERMIT_CASE"]


def test_fingerprint_changes_when_the_identifier_pattern_version_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(identifiers_module, "PATTERN_SET_VERSION", "identifiers-v2")
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_fingerprint_changes_when_the_normalization_rule_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(identifiers_module, "NORMALIZATION_RULE", "normalize: other rule")
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_lexical_configs_are_part_of_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    import dkms.application.pipeline as pipeline

    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(pipeline, "LEXICAL_CONFIGS", ("dkms_es", "dkms_en"))
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_lexical_version_is_part_of_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    import dkms.application.pipeline as pipeline

    baseline = compute_pipeline_fingerprint(_settings())
    monkeypatch.setattr(pipeline, "LEXICAL_VERSION", "lexical-v2")
    assert compute_pipeline_fingerprint(_settings()) != baseline


def test_identifier_kinds_that_are_not_extracted_are_refused_before_any_fingerprint() -> None:
    with pytest.raises(ValueError, match="identifier_patterns|DKMS_IDENTIFIER_PATTERNS|TITLE"):
        _settings(identifier_patterns="TITLE")
