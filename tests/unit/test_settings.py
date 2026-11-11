from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dkms.config import EMBEDDING_MODEL_REVISION, REDACTED, Settings

DSN = "postgresql+psycopg://dkms:SuperSecretPw@db.internal:5432/dkms"


def test_defaults_are_safe_and_match_plan() -> None:
    s = Settings(_env_file=None)
    assert s.environment == "development"
    assert s.debug is False
    assert s.auth_mode == "trusted_headers"
    assert s.database_url is None
    assert s.max_upload_bytes == 25 * 1024 * 1024
    assert s.max_pdf_pages == 200
    assert s.max_docx_uncompressed_bytes == 100 * 1024 * 1024
    assert s.max_docx_entries == 1000
    assert s.max_compression_ratio == 100
    assert s.max_extracted_chars == 1_000_000
    assert s.max_chunks == 5000
    assert s.metadata_max_bytes == 16384
    assert s.max_collections_per_request == 20
    assert s.search_max_query_chars == 2000
    assert s.search_max_limit == 50
    assert s.worker_concurrency == 1
    assert s.embedding_backend == "bge_m3"
    assert s.parser_backend == "docling"
    assert s.storage_backend == "s3"
    assert s.embedding_model_revision == "5617a9f61b028005a4858fdac845db406aefb181"
    assert s.embedding_model_revision == EMBEDDING_MODEL_REVISION
    assert s.models_dir == Path("models/cache")


def test_env_vars_parse_with_dkms_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "test")
    monkeypatch.setenv("DKMS_MAX_UPLOAD_BYTES", "1234")
    monkeypatch.setenv("DKMS_DEBUG", "true")
    monkeypatch.setenv("DKMS_EMBEDDING_BACKEND", "fake")
    monkeypatch.setenv("DKMS_DATABASE_URL", DSN)
    monkeypatch.setenv("DKMS_S3_BUCKET", "dkms-test")
    s = Settings(_env_file=None)
    assert s.environment == "test"
    assert s.max_upload_bytes == 1234
    assert s.debug is True
    assert s.embedding_backend == "fake"
    assert s.s3_bucket == "dkms-test"


def test_invalid_literal_and_nonpositive_limits_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "staging")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.setenv("DKMS_ENVIRONMENT", "development")
    monkeypatch.setenv("DKMS_MAX_UPLOAD_BYTES", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_secrets_are_masked_in_repr_dump_and_redacted_view(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_DATABASE_URL", DSN)
    monkeypatch.setenv("DKMS_S3_ACCESS_KEY_ID", "AKIAEXAMPLEKEY")
    monkeypatch.setenv("DKMS_S3_SECRET_ACCESS_KEY", "s3-secret-value")
    s = Settings(_env_file=None)

    for text in (repr(s), str(s), repr(s.model_dump()), repr(s.model_dump(mode="json"))):
        assert "SuperSecretPw" not in text
        assert "AKIAEXAMPLEKEY" not in text
        assert "s3-secret-value" not in text

    view = s.redacted()
    assert view["database_url"] == REDACTED
    assert view["s3_secret_access_key"] == REDACTED
    assert view["s3_access_key_id"] == REDACTED
    assert "SuperSecretPw" not in repr(view)
    # The real value remains available to adapters only.
    assert s.database_url is not None
    assert s.database_url.get_secret_value() == DSN


def test_redacted_view_keeps_unset_secrets_as_none() -> None:
    view = Settings(_env_file=None).redacted()
    assert view["database_url"] is None
    assert view["s3_secret_access_key"] is None


def test_production_rejects_fake_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    for name, value in (
        ("DKMS_EMBEDDING_BACKEND", "fake"),
        ("DKMS_PARSER_BACKEND", "fake"),
        ("DKMS_STORAGE_BACKEND", "fake"),
    ):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValidationError, match="fake adapters"):
            Settings(_env_file=None)
        monkeypatch.delenv(name)


def test_production_rejects_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    monkeypatch.setenv("DKMS_DEBUG", "true")
    with pytest.raises(ValidationError, match="DKMS_DEBUG"):
        Settings(_env_file=None)


def test_production_accepts_real_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    monkeypatch.setenv("DKMS_AUDIT_HASH_KEY", "test-audit-hash-key-0123456789abcdef-x")
    s = Settings(_env_file=None)
    assert s.environment == "production"
    assert s.embedding_backend == "bge_m3"


def test_fake_backends_allowed_in_development_and_test(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_PARSER_BACKEND", "fake")
    monkeypatch.setenv("DKMS_STORAGE_BACKEND", "fake")
    assert Settings(_env_file=None).parser_backend == "fake"


def test_heartbeat_must_be_shorter_than_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_WORKER_LEASE_SECONDS", "30")
    monkeypatch.setenv("DKMS_WORKER_HEARTBEAT_SECONDS", "30")
    with pytest.raises(ValidationError, match="HEARTBEAT"):
        Settings(_env_file=None)


def test_worker_queue_defaults_match_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings(_env_file=None)
    assert s.worker_lease_seconds == 300
    assert s.worker_heartbeat_seconds == 30
    assert s.worker_max_attempts == 5
    assert s.worker_heartbeat_seconds < s.worker_lease_seconds
    # The validator still rejects heartbeat >= lease, including equality.
    monkeypatch.setenv("DKMS_WORKER_LEASE_SECONDS", "45")
    monkeypatch.setenv("DKMS_WORKER_HEARTBEAT_SECONDS", "45")
    with pytest.raises(ValidationError, match="HEARTBEAT"):
        Settings(_env_file=None)


def test_parser_timeout_must_be_shorter_than_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_WORKER_LEASE_SECONDS", "300")
    monkeypatch.setenv("DKMS_PARSER_TIMEOUT_SECONDS", "300")
    with pytest.raises(ValidationError, match="PARSER_TIMEOUT"):
        Settings(_env_file=None)
    monkeypatch.setenv("DKMS_PARSER_TIMEOUT_SECONDS", "301")
    with pytest.raises(ValidationError, match="PARSER_TIMEOUT"):
        Settings(_env_file=None)
    monkeypatch.setenv("DKMS_PARSER_TIMEOUT_SECONDS", "299")
    assert Settings(_env_file=None).parser_timeout_seconds == 299


def test_parser_timeout_default_is_240_and_passes_validation() -> None:
    s = Settings(_env_file=None)
    assert s.parser_timeout_seconds == 240
    assert s.worker_lease_seconds == 300
    assert s.parser_timeout_seconds < s.worker_lease_seconds


def test_worker_concurrency_is_pinned_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_WORKER_CONCURRENCY", "2")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_idempotency_ttl_defaults_to_48_hours_and_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings(_env_file=None).idempotency_ttl_hours == 48
    monkeypatch.setenv("DKMS_IDEMPOTENCY_TTL_HOURS", "2")
    assert Settings(_env_file=None).idempotency_ttl_hours == 2
    monkeypatch.setenv("DKMS_IDEMPOTENCY_TTL_HOURS", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    monkeypatch.setenv("DKMS_IDEMPOTENCY_TTL_HOURS", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
