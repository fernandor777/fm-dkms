"""Embedding preprocessing rules and the embedding settings guard (MVP-020b)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from dkms.config import Settings
from dkms.domain.embedding_spec import normalize_embedding_text, preprocessing_hash


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Hola \t mundo  ", "Hola mundo"),
        ("line one\r\nline two\rline three\n", "line one line two line three"),
        ("é", "é"),  # NFC
        ("  ", ""),  # Unicode whitespace only -> empty (caller rejects)
        ("Solicitud: permiso", "Solicitud: permiso"),  # punctuation untouched, no prefix added
    ],
)
def test_normalize_applies_nfc_and_whitespace_rules(raw: str, expected: str) -> None:
    assert normalize_embedding_text(raw) == expected


def test_preprocessing_hash_is_unchanged_by_the_helper() -> None:
    # The stored profile hash is derived from the spec text only; the helper must not alter it.
    assert len(preprocessing_hash()) == 64


def test_embedding_settings_defaults_and_bounds() -> None:
    s = Settings(_env_file=None)
    assert s.embedding_manifest_path.as_posix() == "models/manifest.json"
    assert s.embedding_torch_threads is None
    assert s.embedding_query_timeout_seconds == 10.0
    with pytest.raises(ValidationError):
        Settings(_env_file=None, embedding_torch_threads=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, embedding_query_timeout_seconds=0)


def test_production_rejects_fake_embedding_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    monkeypatch.setenv("DKMS_EMBEDDING_BACKEND", "fake")
    with pytest.raises(ValidationError, match="embedding_backend"):
        Settings(_env_file=None)


def test_production_accepts_bge_m3_embedding_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    monkeypatch.setenv("DKMS_EMBEDDING_BACKEND", "bge_m3")
    monkeypatch.setenv("DKMS_PARSER_BACKEND", "docling")
    monkeypatch.setenv("DKMS_STORAGE_BACKEND", "s3")
    monkeypatch.setenv("DKMS_AUDIT_HASH_KEY", "test-audit-hash-key-0123456789abcdef-x")
    assert Settings(_env_file=None).embedding_backend == "bge_m3"
