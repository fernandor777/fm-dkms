"""MVP-028b2: keyed, tenant-scoped query hash and the audit hash-key configuration."""

from __future__ import annotations

import hashlib
import hmac
from uuid import UUID

import pytest
from pydantic import SecretStr, ValidationError

from dkms.config import MIN_AUDIT_HASH_KEY_BYTES, Settings
from dkms.domain.audit import normalise_query, query_hash

KEY = b"k" * 32
TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
QUERY = "Permiso de construccion"


def test_digest_is_64_lowercase_hex_and_does_not_contain_the_query() -> None:
    digest = query_hash(KEY, TENANT_A, QUERY)
    assert len(digest) == 64
    assert digest == digest.lower()
    assert int(digest, 16) >= 0
    assert "permiso" not in digest.lower()


def test_same_query_in_two_tenants_gives_different_hashes() -> None:
    assert query_hash(KEY, TENANT_A, QUERY) != query_hash(KEY, TENANT_B, QUERY)


def test_tenant_text_is_bound_not_just_a_prefix() -> None:
    # The subkey context ends with the tenant bytes; a tenant that extends another must differ.
    assert query_hash(KEY, "tenant", QUERY) != query_hash(KEY, "tenant-a", QUERY)


def test_different_key_gives_a_different_hash() -> None:
    assert query_hash(KEY, TENANT_A, QUERY) != query_hash(b"j" * 32, TENANT_A, QUERY)


def test_normalisation_collapses_case_whitespace_and_compatibility_forms() -> None:
    base = query_hash(KEY, TENANT_A, "Permit Guide")
    assert query_hash(KEY, TENANT_A, "  permit   GUIDE \n") == base
    assert query_hash(KEY, TENANT_A, "Ｐｅｒｍｉｔ Guide") == base  # fullwidth -> NFKC
    assert normalise_query("  A\tb  ") == "a b"


def test_different_queries_give_different_hashes() -> None:
    assert query_hash(KEY, TENANT_A, "fence") != query_hash(KEY, TENANT_A, "fences")


def test_digest_matches_the_documented_construction() -> None:
    subkey = hmac.new(KEY, b"dkms-audit-query-v1|" + TENANT_A.encode(), hashlib.sha256).digest()
    expected = hmac.new(subkey, b"permiso de construccion", hashlib.sha256).hexdigest()
    assert query_hash(KEY, TENANT_A, "  PERMISO   de construccion ") == expected


def test_uuid_tenant_is_hashed_as_its_canonical_text() -> None:
    tenant = UUID("12345678-1234-5678-1234-567812345678")
    assert query_hash(KEY, tenant, QUERY) == query_hash(KEY, str(tenant), QUERY)


def test_empty_key_is_rejected() -> None:
    with pytest.raises(ValueError):
        query_hash(b"", TENANT_A, QUERY)


def test_settings_have_no_audit_key_by_default() -> None:
    settings = Settings(_env_file=None)
    assert settings.audit_hash_key is None


def test_settings_accept_a_long_enough_key_and_mask_it() -> None:
    key = "x" * MIN_AUDIT_HASH_KEY_BYTES
    settings = Settings(_env_file=None, audit_hash_key=key)
    assert settings.audit_hash_key is not None
    assert settings.redacted()["audit_hash_key"] == "**********"
    assert key not in repr(settings)


def test_short_audit_key_is_rejected_outside_production_too() -> None:
    with pytest.raises(ValidationError, match="DKMS_AUDIT_HASH_KEY must be at least"):
        Settings(_env_file=None, audit_hash_key=SecretStr("too-short"))


def test_production_requires_the_audit_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    with pytest.raises(ValidationError, match="DKMS_AUDIT_HASH_KEY is required"):
        Settings(_env_file=None)


def test_production_accepts_the_audit_key_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DKMS_ENVIRONMENT", "production")
    monkeypatch.setenv("DKMS_AUDIT_HASH_KEY", "y" * 40)
    assert Settings(_env_file=None).audit_hash_key is not None
