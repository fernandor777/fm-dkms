"""Object key builder (MVP-010, plan section 8.1): shape and no user-derived inputs."""

from __future__ import annotations

import hashlib
import uuid

import pytest

from dkms.adapters.storage.keys import (
    DERIVED_PREFIX,
    ORIGINALS_PREFIX,
    ParsedOriginalKey,
    derived_artifact_key,
    derived_generation_prefix,
    object_key_prefix_for_cleanup,
    original_key_matches,
    original_object_key,
    parse_original_key,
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


# ---------------------------------------------------------------- MVP-029a: parsing and matching


def test_parse_original_key_round_trips_builder_output() -> None:
    key = original_object_key(TENANT, DOC, VER)
    assert parse_original_key(key) == ParsedOriginalKey(
        tenant_hash=_digest(TENANT), document_id=DOC, version_id=VER
    )


@pytest.mark.parametrize(
    "key",
    [
        "",
        "originals/",
        "originals",
        "/originals/x",
        # traversal and empty segments
        f"originals/{_digest(TENANT)}/{DOC}/{VER}/../{VER}",
        f"originals/../{DOC}/{VER}",
        f"originals//{DOC}/{VER}",
        f"originals/{_digest(TENANT)}//{VER}",
        f"originals/{_digest(TENANT)}/{DOC}/",
        # trailing slash, extra segment, whitespace and newline
        f"originals/{_digest(TENANT)}/{DOC}/{VER}/",
        f"originals/{_digest(TENANT)}/{DOC}/{VER}/extra",
        f"originals/{_digest(TENANT)}/{DOC}/{VER} ",
        f" originals/{_digest(TENANT)}/{DOC}/{VER}",
        f"originals/{_digest(TENANT)}/{DOC}/{VER}\n",
        # wrong hash length (63 and 65 hex characters)
        f"originals/{_digest(TENANT)[:63]}/{DOC}/{VER}",
        f"originals/{_digest(TENANT)}0/{DOC}/{VER}",
        # uppercase hash, uppercase UUIDs, braces, urn form, no hyphens
        f"originals/{_digest(TENANT).upper()}/{DOC}/{VER}",
        f"originals/{_digest(TENANT)}/{str(DOC).upper()}/{VER}",
        f"originals/{_digest(TENANT)}/{DOC}/{str(VER).upper()}",
        f"originals/{_digest(TENANT)}/{{{DOC}}}/{VER}",
        f"originals/{_digest(TENANT)}/{DOC.hex}/{VER}",
        f"originals/{_digest(TENANT)}/urn:uuid:{DOC}/{VER}",
        # non-UUID document or version segment
        f"originals/{_digest(TENANT)}/not-a-uuid/{VER}",
        f"originals/{_digest(TENANT)}/{DOC}/invoice.pdf",
        # non-hex hash characters
        f"originals/{'g' * 64}/{DOC}/{VER}",
        # other prefixes and derived keys
        f"derived/{_digest(TENANT)}/{DOC}/{VER}/{GEN}/extraction.json",
        f"derived/{_digest(TENANT)}/{DOC}/{VER}",
        f"original/{_digest(TENANT)}/{DOC}/{VER}",
        f"public/originals/{_digest(TENANT)}/{DOC}/{VER}",
        f"xoriginals/{_digest(TENANT)}/{DOC}/{VER}",
        f"originals/{_digest(TENANT)}/{DOC}/{VER}/extraction.json",
    ],
)
def test_parse_original_key_rejects_everything_but_the_canonical_shape(key: str) -> None:
    assert parse_original_key(key) is None


def test_parse_original_key_rejects_non_string_values() -> None:
    assert parse_original_key(None) is None  # type: ignore[arg-type]
    assert parse_original_key(123) is None  # type: ignore[arg-type]


def test_original_key_matches_only_the_builder_output_for_those_inputs() -> None:
    key = original_object_key(TENANT, DOC, VER)
    assert original_key_matches(key, TENANT, DOC, VER)
    assert original_key_matches(key, TENANT, str(DOC).upper(), str(VER))
    assert not original_key_matches(key, "tenant-b", DOC, VER)
    assert not original_key_matches(key, TENANT, VER, DOC)
    other = uuid.UUID(int=VER.int + 1)
    assert not original_key_matches(key, TENANT, DOC, other)
    assert not original_key_matches(key + "/", TENANT, DOC, VER)
    assert not original_key_matches(key.upper(), TENANT, DOC, VER)


def test_original_key_matches_is_false_for_invalid_inputs_without_raising() -> None:
    key = original_object_key(TENANT, DOC, VER)
    assert not original_key_matches(key, "", DOC, VER)
    assert not original_key_matches(key, TENANT, "not-a-uuid", VER)
    assert not original_key_matches(None, TENANT, DOC, VER)  # type: ignore[arg-type]


def test_derived_generation_prefix_is_exact_trailing_slash_prefix_of_derived_key() -> None:
    prefix = derived_generation_prefix(TENANT, DOC, VER, GEN)
    assert prefix == f"derived/{_digest(TENANT)}/{DOC}/{VER}/{GEN}/"
    assert prefix.startswith(DERIVED_PREFIX)
    assert derived_artifact_key(TENANT, DOC, VER, GEN) == f"{prefix}extraction.json"


def test_derived_generation_prefix_normalizes_and_rejects_like_the_key_builder() -> None:
    assert derived_generation_prefix(TENANT, str(DOC).upper(), str(VER), str(GEN)) == (
        derived_generation_prefix(TENANT, DOC, VER, GEN)
    )
    with pytest.raises(ValueError):
        derived_generation_prefix("", DOC, VER, GEN)
    with pytest.raises(ValueError):
        derived_generation_prefix(TENANT, DOC, VER, "../gen")


def test_generation_prefix_does_not_match_a_longer_sibling_generation() -> None:
    sibling = uuid.UUID(int=GEN.int + 1)
    sibling_key = derived_artifact_key(TENANT, DOC, VER, sibling)
    assert not sibling_key.startswith(derived_generation_prefix(TENANT, DOC, VER, GEN))


def test_derived_document_prefix_covers_every_generation_of_a_document() -> None:
    """S11-016d (F-08): one document-level prefix over all versions and generations."""
    from dkms.adapters.storage.keys import derived_document_prefix

    prefix = derived_document_prefix(TENANT, DOC)
    assert prefix == f"derived/{_digest(TENANT)}/{DOC}/"
    other_version = uuid.UUID("e0000000-0000-4000-8000-000000000009")
    other_generation = uuid.UUID("f0000000-0000-4000-8000-00000000000a")
    key = derived_artifact_key(TENANT, DOC, other_version, other_generation)
    assert key.startswith(prefix)
    assert derived_generation_prefix(TENANT, DOC, VER, other_generation).startswith(prefix)
    # The trailing slash keeps a longer sibling document ID from matching.
    sibling = uuid.UUID(str(DOC)[:-1] + "0")
    assert not derived_artifact_key(TENANT, sibling, VER, other_generation).startswith(prefix)
    assert TENANT not in prefix


def test_derived_document_prefix_rejects_non_uuid_document_id() -> None:
    from dkms.adapters.storage.keys import derived_document_prefix

    with pytest.raises(ValueError):
        derived_document_prefix(TENANT, "../etc")
    with pytest.raises(ValueError):
        derived_document_prefix("", DOC)
