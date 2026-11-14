"""Domain vocabulary and command validation (plan sections 5, 6, 8.4)."""

from __future__ import annotations

import typing
from dataclasses import fields
from enum import StrEnum
from pathlib import Path
from uuid import UUID

import pytest

import factories
from dkms.domain import ValidationError
from dkms.domain.collections import (
    CollectionStatus,
    CollectionVisibility,
    CreateCollectionCommand,
    PatchCollectionCommand,
    validate_create_collection,
    validate_patch_collection,
)
from dkms.domain.documents import (
    CreateDocumentCommand,
    DocumentLifecycleStatus,
    DocumentVisibility,
    Language,
    UploadOperationStatus,
    ValidatedUpload,
    validate_create_document,
)
from dkms.domain.identity import (
    HEADER_TENANT_ID,
    HEADER_USER_ID,
    HEADER_USER_ROLES,
    IdentityContext,
    Role,
    parse_roles,
)
from dkms.domain.indexing import (
    PARSER_ARTIFACT_SCHEMA_VERSION,
    GenerationStatus,
    VersionIndexStatus,
)
from dkms.domain.jobs import JobKind, JobStatus
from dkms.domain.search import (
    ScoreType,
    SearchMode,
    VersionScope,
    validate_search_command,
)


def _values(enum_type: type[StrEnum]) -> set[str]:
    return {member.value for member in enum_type}


def test_state_vocabularies_match_plan_sections_5_1_to_5_3() -> None:
    assert _values(VersionIndexStatus) == {
        "STORED",
        "QUEUED",
        "PROCESSING",
        "READY",
        "RETRY_WAIT",
        "FAILED",
        "SUPERSEDED",
    }
    assert _values(GenerationStatus) == {"BUILDING", "READY", "FAILED"}
    assert _values(JobStatus) == {"PENDING", "LEASED", "RETRY_WAIT", "SUCCEEDED", "DEAD"}
    assert _values(JobKind) == {"INDEX_VERSION", "REINDEX_VERSION", "REFRESH_LEXICAL"}
    assert _values(UploadOperationStatus) == {"IN_PROGRESS", "COMMITTED", "ABANDONED"}
    assert _values(CollectionStatus) == {"ACTIVE", "ARCHIVED"}
    assert _values(DocumentLifecycleStatus) == {"ACTIVE", "ARCHIVED"}
    assert _values(DocumentVisibility) == {"PRIVATE", "TENANT"}
    assert _values(CollectionVisibility) == {"PRIVATE", "TENANT"}
    assert _values(Language) == {"en", "es", "und"}
    assert _values(Role) == {"DKMS_ADMIN"}
    assert _values(SearchMode) == {"keyword", "semantic", "hybrid"}
    assert _values(VersionScope) == {"published", "explicit"}
    assert _values(ScoreType) == {"keyword_rank", "cosine_similarity", "rrf"}


def test_command_literals_agree_with_enum_values() -> None:
    hints = typing.get_type_hints(CreateDocumentCommand)
    assert set(typing.get_args(hints["language"])) == _values(Language)
    assert set(typing.get_args(hints["visibility"])) == _values(DocumentVisibility)
    search_hints = typing.get_type_hints(factories.make_search_command().__class__)
    assert set(typing.get_args(search_hints["mode"])) == _values(SearchMode)
    assert set(typing.get_args(search_hints["version_scope"])) == _values(VersionScope)


def test_parser_artifact_schema_version_is_one() -> None:
    assert PARSER_ARTIFACT_SCHEMA_VERSION == 1


def test_identity_headers_and_role_allowlist() -> None:
    assert (HEADER_USER_ID, HEADER_TENANT_ID, HEADER_USER_ROLES) == (
        "X-User-Id",
        "X-Tenant-Id",
        "X-User-Roles",
    )
    assert parse_roles("DKMS_ADMIN, SUPERUSER ,") == frozenset({"DKMS_ADMIN"})
    assert parse_roles(None) == frozenset()
    assert factories.tenant_a_admin().is_admin
    assert not factories.tenant_a_alice().is_admin


def test_identity_rejects_blank_or_control_character_ids() -> None:
    with pytest.raises(ValidationError):
        IdentityContext(tenant_id="", user_id="u", roles=frozenset(), request_id="r")
    with pytest.raises(ValidationError):
        IdentityContext(tenant_id="t\x00", user_id="u", roles=frozenset(), request_id="r")
    with pytest.raises(ValidationError):
        IdentityContext(tenant_id="t" * 129, user_id="u", roles=frozenset(), request_id="r")


def test_create_document_default_command_is_valid() -> None:
    validate_create_document(factories.make_create_document_command())


@pytest.mark.parametrize("language", ["en", "es", "und"])
def test_create_document_accepts_all_languages(language: str) -> None:
    validate_create_document(factories.make_create_document_command(language=language))


def test_create_document_rejects_unknown_language_and_visibility() -> None:
    with pytest.raises(ValidationError):
        validate_create_document(factories.make_create_document_command(language="fr"))
    with pytest.raises(ValidationError):
        validate_create_document(factories.make_create_document_command(visibility="PUBLIC"))


@pytest.mark.parametrize("title", ["", "   ", "x" * 513, "bad\ntitle"])
def test_create_document_title_bounds(title: str) -> None:
    with pytest.raises(ValidationError):
        validate_create_document(factories.make_create_document_command(title=title))


def test_create_document_title_at_512_is_accepted() -> None:
    validate_create_document(factories.make_create_document_command(title="x" * 512))


def test_metadata_limit_is_16_kib_serialized() -> None:
    fits = {"k": "a" * (16 * 1024 - len('{"k":""}'))}
    validate_create_document(factories.make_create_document_command(metadata=fits))
    too_big = {"k": "a" * (16 * 1024 - len('{"k":""}') + 1)}
    with pytest.raises(ValidationError):
        validate_create_document(factories.make_create_document_command(metadata=too_big))


def test_metadata_key_count_and_non_finite_numbers() -> None:
    many = {f"k{i}": i for i in range(51)}
    with pytest.raises(ValidationError):
        validate_create_document(factories.make_create_document_command(metadata=many))
    with pytest.raises(ValidationError):
        validate_create_document(
            factories.make_create_document_command(metadata={"x": float("nan")})
        )


def test_collection_ids_capped_at_20_and_unique() -> None:
    ids = tuple(UUID(int=i + 1) for i in range(20))
    validate_create_document(factories.make_create_document_command(collection_ids=ids))
    with pytest.raises(ValidationError):
        validate_create_document(
            factories.make_create_document_command(collection_ids=(*ids, UUID(int=99)))
        )
    with pytest.raises(ValidationError):
        validate_create_document(
            factories.make_create_document_command(collection_ids=(ids[0], ids[0]))
        )


def test_duplicate_reference_rejected_but_relation_kind_default_applies() -> None:
    ref = factories.make_external_reference()
    with pytest.raises(ValidationError):
        validate_create_document(factories.make_create_document_command(references=(ref, ref)))
    assert factories.make_external_reference(relation_kind="RELATED").relation_kind == "RELATED"


def test_reference_text_bounds() -> None:
    with pytest.raises(ValidationError):
        validate_create_document(
            factories.make_create_document_command(
                references=(factories.make_external_reference(ref_id="x" * 257),)
            )
        )


def test_validated_upload_rejects_bad_digest_and_path_separators(tmp_path: Path) -> None:
    base = tmp_path
    upload = factories.make_validated_upload(base)
    assert len(upload.sha256) == 64
    with pytest.raises(ValidationError):
        ValidatedUpload(
            local_path=base,
            original_filename="a.txt",
            mime_type="text/plain",
            size_bytes=1,
            sha256="ABC",
        )
    with pytest.raises(ValidationError):
        ValidatedUpload(
            local_path=base,
            original_filename="../a.txt",
            mime_type="text/plain",
            size_bytes=1,
            sha256="a" * 64,
        )


def test_collection_context_pairs() -> None:
    validate_create_collection(
        CreateCollectionCommand("Regulations", None, "PROCESS", "BUILDING_PERMIT", "CITYHALL")
    )
    validate_create_collection(CreateCollectionCommand("Plain", None, None, None, None))
    with pytest.raises(ValidationError):
        validate_create_collection(CreateCollectionCommand("X", None, "PROCESS", None, None))
    with pytest.raises(ValidationError):
        validate_create_collection(CreateCollectionCommand("X", None, None, None, "SYS"))


def test_patch_rejects_non_whitelisted_and_uncleared_name() -> None:
    # S11-011c: visibility is patchable now (see tests/unit/test_tenant_visibility_s11_011c.py);
    # the non-whitelisted probe moved to owner_user_id.
    with pytest.raises(ValidationError):
        validate_patch_collection(
            PatchCollectionCommand(changed_fields=frozenset({"owner_user_id"}))
        )
    with pytest.raises(ValidationError):
        validate_patch_collection(
            PatchCollectionCommand(changed_fields=frozenset({"name"}), name=None)
        )
    validate_patch_collection(
        PatchCollectionCommand(changed_fields=frozenset({"description"}), description=None)
    )


def test_patch_value_without_changed_marker_is_rejected() -> None:
    with pytest.raises(ValidationError):
        validate_patch_collection(PatchCollectionCommand(changed_fields=frozenset(), name="x"))


def test_search_command_validation_rules() -> None:
    validate_search_command(factories.make_search_command())
    with pytest.raises(ValidationError):
        validate_search_command(factories.make_search_command(query="   "))
    with pytest.raises(ValidationError):
        validate_search_command(factories.make_search_command(query="q" * 2001))
    with pytest.raises(ValidationError):
        validate_search_command(factories.make_search_command(limit=51))
    with pytest.raises(ValidationError):
        validate_search_command(factories.make_search_command(limit=0))
    with pytest.raises(ValidationError):
        validate_search_command(factories.make_search_command(collection_ids=()))
    with pytest.raises(ValidationError):
        validate_search_command(factories.make_search_command(version_ids=(UUID(int=1),)))
    with pytest.raises(ValidationError):
        validate_search_command(
            factories.make_search_command(version_scope="explicit", version_ids=())
        )
    validate_search_command(
        factories.make_search_command(version_scope="explicit", version_ids=(UUID(int=1),))
    )


def test_domain_dataclasses_are_frozen() -> None:
    command = factories.make_search_command()
    with pytest.raises(AttributeError):
        command.limit = 3
    assert {f.name for f in fields(CreateDocumentCommand)} >= {"title", "collection_ids"}
    assert factories.make_identity() == factories.tenant_a_alice()
