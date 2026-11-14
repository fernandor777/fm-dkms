"""S11-014e1: the lexical fingerprint stored on every index generation (migration 0009).

Pure checks, no database and no manifest:
  - pipeline_identity()["lexical"] is unchanged by the refactor (pinned block and pinned hash);
  - compute_lexical_fingerprint() is the SHA-256 of the canonical JSON of that block, in the same
    canonical form as compute_pipeline_fingerprint();
  - it changes with the enabled identifier kinds, the pattern set version, the normalization rule,
    the lexical version and the configuration list;
  - it does not change with parser, chunking, limit or embedding settings, and it reads no manifest.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import dkms.application.pipeline as pipeline
import dkms.domain.identifiers as identifiers_module
from dkms.application.pipeline import (
    compute_lexical_fingerprint,
    compute_pipeline_fingerprint,
    lexical_identity,
    pipeline_identity,
)
from dkms.config import Settings
from dkms.model_artifacts.manifest import ManifestError

# Pinned before the refactor (S11-014e1) from the S11-014c/d code, with default settings.
PINNED_LEXICAL_BLOCK: dict[str, Any] = {
    "version": "lexical-v1",
    "configs": ["dkms_es", "dkms_en", "dkms_simple"],
    "identifier_kinds": ["ARTICLE_REF", "BOE_ID", "CADASTRAL_REF", "GENERIC_CODE", "PERMIT_CASE"],
    "patterns": "0a31bcb345099549ddf6a227032838d48e3aa834936eb3c350ae224e87a0e1bf",
}
PINNED_LEXICAL_FINGERPRINT = "430171be099042ef94ba6344eeaa1246e23905b4956faed3275a766ea41e5494"


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, environment="test", **overrides)  # type: ignore[arg-type]


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# -- the refactor keeps the identity block byte-for-byte ----------------------------------------


def test_lexical_block_of_the_pipeline_identity_is_unchanged() -> None:
    assert pipeline_identity(_settings())["lexical"] == PINNED_LEXICAL_BLOCK
    assert lexical_identity(_settings()) == PINNED_LEXICAL_BLOCK


def test_pipeline_fingerprint_still_hashes_the_whole_identity_in_canonical_form() -> None:
    settings = _settings()
    assert compute_pipeline_fingerprint(settings) == _sha256(
        _canonical(pipeline_identity(settings))
    )


# -- the lexical fingerprint ----------------------------------------------------------------------


def test_lexical_fingerprint_is_64_lowercase_hex_and_deterministic() -> None:
    first = compute_lexical_fingerprint(_settings())
    assert first == compute_lexical_fingerprint(_settings())
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


def test_lexical_fingerprint_equals_the_hash_of_the_lexical_identity_block() -> None:
    settings = _settings()
    expected = _sha256(_canonical(pipeline_identity(settings)["lexical"]))
    assert compute_lexical_fingerprint(settings) == expected


def test_lexical_fingerprint_is_pinned_for_the_default_settings() -> None:
    assert compute_lexical_fingerprint(_settings()) == PINNED_LEXICAL_FINGERPRINT


@pytest.mark.parametrize(
    "patterns",
    ["BOE_ID", "PERMIT_CASE", "BOE_ID,PERMIT_CASE", "BOE_ID,PERMIT_CASE,GENERIC_CODE"],
)
def test_lexical_fingerprint_changes_with_the_enabled_identifier_kinds(patterns: str) -> None:
    default = compute_lexical_fingerprint(_settings())
    assert compute_lexical_fingerprint(_settings(identifier_patterns=patterns)) != default


def test_lexical_fingerprint_ignores_the_order_and_spacing_of_the_kinds() -> None:
    forward = compute_lexical_fingerprint(_settings(identifier_patterns="BOE_ID,PERMIT_CASE"))
    reverse = compute_lexical_fingerprint(_settings(identifier_patterns="PERMIT_CASE,BOE_ID"))
    spaced = compute_lexical_fingerprint(_settings(identifier_patterns=" PERMIT_CASE , BOE_ID "))
    assert forward == reverse == spaced


def test_lexical_fingerprint_changes_with_the_pattern_set_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_lexical_fingerprint(_settings())
    monkeypatch.setattr(identifiers_module, "PATTERN_SET_VERSION", "identifiers-v2")
    assert compute_lexical_fingerprint(_settings()) != baseline


def test_lexical_fingerprint_changes_with_the_normalization_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_lexical_fingerprint(_settings())
    monkeypatch.setattr(identifiers_module, "NORMALIZATION_RULE", "normalize: other rule")
    assert compute_lexical_fingerprint(_settings()) != baseline


def test_lexical_fingerprint_changes_with_the_lexical_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_lexical_fingerprint(_settings())
    monkeypatch.setattr(pipeline, "LEXICAL_VERSION", "lexical-v2")
    assert compute_lexical_fingerprint(_settings()) != baseline


def test_lexical_fingerprint_changes_with_the_configuration_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = compute_lexical_fingerprint(_settings())
    monkeypatch.setattr(pipeline, "LEXICAL_CONFIGS", ("dkms_es", "dkms_en"))
    assert compute_lexical_fingerprint(_settings()) != baseline


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_pdf_pages": 7},
        {"max_upload_bytes": 1},
        {"worker_max_attempts": 9},
        {"max_chunks": 11},
        {"embedding_model_revision": "1" * 40},
    ],
)
def test_lexical_fingerprint_ignores_parser_chunking_limit_and_embedding_settings(
    overrides: dict[str, object],
) -> None:
    baseline = compute_lexical_fingerprint(_settings())
    assert compute_lexical_fingerprint(_settings(**overrides)) == baseline


def test_lexical_fingerprint_reads_no_manifest(tmp_path: Path) -> None:
    """The pipeline fingerprint needs the manifest; the lexical fingerprint must not."""
    missing = tmp_path / "missing-manifest.json"
    settings = _settings(embedding_manifest_path=missing)
    assert compute_lexical_fingerprint(settings) == PINNED_LEXICAL_FINGERPRINT
    with pytest.raises(ManifestError):
        compute_pipeline_fingerprint(settings)
