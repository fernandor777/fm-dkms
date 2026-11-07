"""Object key builder (MVP-010, plan section 8.1): shape and no user-derived inputs."""

from __future__ import annotations

import hashlib
import uuid

import pytest

from dkms.adapters.storage.keys import (
    DERIVED_PREFIX,
    ORIGINALS_PREFIX,
    derived_artifact_key,
    object_key_prefix_for_cleanup,
    original_object_key,
)

TENANT = "tenant-a-raw-id"
DOC = uuid.UUID("d0000000-0000-4000-8000-000000000001")
VER = uuid.UUID("e0000000-0000-4000-8000-000000000002")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def test_original_key_shape_uses_tenant_digest_and_uuids() -> None:
    key = original_object_key(TENANT, DOC, VER)
    assert key == f"originals/{_digest(TENANT)}/{DOC}/{VER}"
    assert key.startswith(ORIGINALS_PREFIX)


def test_original_key_never_contains_raw_tenant_id() -> None:
    key = original_object_key(TENANT, DOC, VER)
    assert TENANT not in key
    assert len(key.split("/")) == 4


def test_original_key_accepts_uuid_strings_and_normalizes_case() -> None:
    key = original_object_key(TENANT, str(DOC).upper(), str(VER))
    assert key == original_object_key(TENANT, DOC, VER)


@pytest.mark.parametrize("bad", ["", "   ", None, 7])
def test_tenant_id_must_be_non_empty_string(bad: object) -> None:
    with pytest.raises(ValueError):
        original_object_key(bad, DOC, VER)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["not-a-uuid", "", "../../etc", "invoice.pdf"])
def test_document_and_version_ids_must_be_uuids(bad: str) -> None:
    with pytest.raises(ValueError):
        original_object_key(TENANT, bad, VER)
    with pytest.raises(ValueError):
        original_object_key(TENANT, DOC, bad)


def test_cleanup_prefix_covers_tenant_and_document_with_trailing_slash() -> None:
    tenant_prefix = object_key_prefix_for_cleanup(TENANT)
    assert tenant_prefix == f"originals/{_digest(TENANT)}/"
    key = original_object_key(TENANT, DOC, VER)
    assert key.startswith(tenant_prefix)
    doc_prefix = object_key_prefix_for_cleanup(TENANT, DOC)
    assert doc_prefix == f"{tenant_prefix}{DOC}/"
    assert key.startswith(doc_prefix)
    assert not original_object_key(TENANT, DOC, VER).startswith(
        object_key_prefix_for_cleanup(TENANT, uuid.UUID(int=DOC.int + 1))
    )


def test_different_tenants_get_different_segments() -> None:
    assert original_object_key("tenant-a", DOC, VER) != original_object_key("tenant-b", DOC, VER)


GEN = uuid.UUID("a0000000-0000-4000-8000-000000000001")


def test_derived_key_shape_uses_tenant_digest_and_all_uuids() -> None:
    key = derived_artifact_key(TENANT, DOC, VER, GEN)
    assert key == f"derived/{_digest(TENANT)}/{DOC}/{VER}/{GEN}/extraction.json"
    assert key.startswith(DERIVED_PREFIX)
    assert DERIVED_PREFIX != ORIGINALS_PREFIX


def test_derived_key_never_contains_raw_tenant_and_has_six_segments() -> None:
    key = derived_artifact_key(TENANT, DOC, VER, GEN)
    assert TENANT not in key
    assert len(key.split("/")) == 6


def test_derived_key_differs_per_generation_so_attempts_never_overwrite() -> None:
    other = uuid.UUID(int=GEN.int + 1)
    assert derived_artifact_key(TENANT, DOC, VER, GEN) != derived_artifact_key(
        TENANT, DOC, VER, other
    )


def test_derived_key_normalizes_uuid_case_and_accepts_strings() -> None:
    assert derived_artifact_key(TENANT, str(DOC).upper(), str(VER), str(GEN)) == (
        derived_artifact_key(TENANT, DOC, VER, GEN)
    )


@pytest.mark.parametrize("bad", ["", "   ", None, 7])
def test_derived_key_rejects_bad_tenant(bad: object) -> None:
    with pytest.raises(ValueError):
        derived_artifact_key(bad, DOC, VER, GEN)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", ["not-a-uuid", "", "../../etc", "extraction.json"])
def test_derived_key_rejects_non_uuid_segments(bad: str) -> None:
    with pytest.raises(ValueError):
        derived_artifact_key(TENANT, bad, VER, GEN)
    with pytest.raises(ValueError):
        derived_artifact_key(TENANT, DOC, bad, GEN)
    with pytest.raises(ValueError):
        derived_artifact_key(TENANT, DOC, VER, bad)
