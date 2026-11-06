"""Pipeline fingerprint: deterministic, and sensitive to every input it claims to cover."""

from __future__ import annotations

import pytest

from dkms.application.pipeline import (
    CHUNK_MAX_TOKENS,
    CHUNK_OVERLAP_TOKENS,
    EMBEDDING_DIMENSIONS,
    compute_pipeline_fingerprint,
    pipeline_identity,
)
from dkms.cli.models import preprocessing_hash
from dkms.config import Settings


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
    assert identity["schema"] == 1
    assert identity["chunking"] == {"max_tokens": 512, "overlap_tokens": 64}
    assert identity["embedding"]["model_id"] == "BAAI/bge-m3"
    assert identity["embedding"]["dimensions"] == 1024
    assert identity["embedding"]["preprocessing_hash"] == preprocessing_hash()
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
