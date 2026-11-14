"""S11-011c unit tests: TENANT visibility API surface, sharing gate and settings (no database).

Covers the enum values, the request DTOs, the domain validation of visibility and list scope, the
sharing gate policy, the settings defaults and validation, the audit vocabulary, the OpenAPI
additions, and the route checks that run before any service call (If-Match 428/412, body 422).
Behaviour over real PostgreSQL and HTTP lives in tests/integration/test_tenant_visibility_api.py.
"""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError

from dkms.api.schemas.collections import CollectionCreate, CollectionListQuery, CollectionPatch
from dkms.api.schemas.documents import DocumentVisibilityPatch
from dkms.api.services import ServiceContainer
from dkms.config import Settings
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain import audit
from dkms.domain.collections import (
    PATCHABLE_COLLECTION_FIELDS,
    CollectionListScope,
    CollectionVisibility,
    CreateCollectionCommand,
    PatchCollectionCommand,
    validate_create_collection,
    validate_patch_collection,
)
from dkms.domain.documents import DocumentVisibility
from dkms.domain.identity import IdentityContext
from dkms.domain.visibility import TenantSharingPolicy, is_tenant_value, parse_sharing_roles
from dkms.main import create_app

pytestmark = pytest.mark.unit

DOC_ID = UUID("33333333-3333-4333-8333-333333333333")
HEADERS = {"X-User-Id": "user-bob", "X-Tenant-Id": "tenant-a"}


def _identity(*roles: str) -> IdentityContext:
    return IdentityContext(
        tenant_id="tenant-a", user_id="user-bob", roles=frozenset(roles), request_id="req-1"
    )


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, environment="test", **overrides)


# ----------------------------------------------------------------------- enums and vocabulary


def test_visibility_and_list_scope_values() -> None:
    assert {member.value for member in CollectionVisibility} == {"PRIVATE", "TENANT"}
    assert {member.value for member in CollectionListScope} == {"mine", "shared", "all"}
    assert {member.value for member in DocumentVisibility} == {"PRIVATE", "TENANT"}


def test_visibility_is_patchable_and_the_tenant_helper_matches_only_tenant() -> None:
    assert "visibility" in PATCHABLE_COLLECTION_FIELDS
    assert is_tenant_value("TENANT")
    assert not is_tenant_value("PRIVATE")
    assert not is_tenant_value("tenant")


def test_audit_vocabulary_has_the_two_visibility_actions() -> None:
    assert audit.DOCUMENT_VISIBILITY_CHANGED == "DOCUMENT_VISIBILITY_CHANGED"
    assert audit.COLLECTION_VISIBILITY_CHANGED == "COLLECTION_VISIBILITY_CHANGED"
    assert len(audit.DOCUMENT_VISIBILITY_CHANGED) <= 64
    assert len(audit.COLLECTION_VISIBILITY_CHANGED) <= 64


# ----------------------------------------------------------------------- request DTOs


def test_collection_create_defaults_to_private_and_accepts_tenant() -> None:
    default = CollectionCreate.model_validate({"name": "Permits"}).to_domain()
    assert default.visibility == "PRIVATE"
    shared = CollectionCreate.model_validate({"name": "Permits", "visibility": "TENANT"})
    assert shared.to_domain().visibility == "TENANT"


@pytest.mark.parametrize("value", [None, "SHARED", "tenant", ""])
def test_collection_create_rejects_null_and_unknown_visibility(value: object) -> None:
    with pytest.raises(PydanticValidationError):
        CollectionCreate.model_validate({"name": "Permits", "visibility": value})


def test_collection_patch_visibility_is_optional_and_never_cleared() -> None:
    omitted = CollectionPatch.model_validate({"name": "x"}).to_domain()
    assert "visibility" not in omitted.changed_fields
    set_tenant = CollectionPatch.model_validate({"visibility": "TENANT"}).to_domain()
    assert set_tenant.changed_fields == frozenset({"visibility"})
    assert set_tenant.visibility == "TENANT"
    with pytest.raises(PydanticValidationError):
        CollectionPatch.model_validate({"visibility": None})
    with pytest.raises(PydanticValidationError):
        CollectionPatch.model_validate({"visibility": "SHARED"})


def test_collection_list_query_scope_defaults_to_all_and_rejects_unknown() -> None:
    assert CollectionListQuery.model_validate({}).scope is CollectionListScope.ALL
    mine = CollectionListQuery.model_validate({"scope": "mine"})
    assert mine.scope is CollectionListScope.MINE
    shared = CollectionListQuery.model_validate({"scope": "shared"})
    assert shared.scope is CollectionListScope.SHARED
    with pytest.raises(PydanticValidationError):
        CollectionListQuery.model_validate({"scope": "everyone"})


def test_document_visibility_patch_requires_a_value_and_forbids_extras() -> None:
    tenant = DocumentVisibilityPatch.model_validate({"visibility": "TENANT"})
    assert tenant.visibility == DocumentVisibility.TENANT
    private = DocumentVisibilityPatch.model_validate({"visibility": "PRIVATE"})
    assert private.visibility == DocumentVisibility.PRIVATE
    for bad in ({}, {"visibility": None}, {"visibility": "SHARED"}):
        with pytest.raises(PydanticValidationError):
            DocumentVisibilityPatch.model_validate(bad)
    with pytest.raises(PydanticValidationError):
        DocumentVisibilityPatch.model_validate({"visibility": "TENANT", "title": "x"})


# ----------------------------------------------------------------------- domain validation


def test_validate_create_accepts_both_visibilities_and_rejects_others() -> None:
    for value in ("PRIVATE", "TENANT"):
        command = CreateCollectionCommand("Permits", None, None, None, None, visibility=value)
        validate_create_collection(command)
    with pytest.raises(DomainValidationError):
        validate_create_collection(
            CreateCollectionCommand("Permits", None, None, None, None, visibility="SHARED")
        )


def test_create_command_visibility_defaults_to_private() -> None:
    assert CreateCollectionCommand("Permits", None, None, None, None).visibility == "PRIVATE"


def test_validate_patch_visibility_rules() -> None:
    validate_patch_collection(
        PatchCollectionCommand(changed_fields=frozenset({"visibility"}), visibility="TENANT")
    )
    with pytest.raises(DomainValidationError, match="cannot be cleared"):
        validate_patch_collection(
            PatchCollectionCommand(changed_fields=frozenset({"visibility"}), visibility=None)
        )
    with pytest.raises(DomainValidationError):
        validate_patch_collection(
            PatchCollectionCommand(changed_fields=frozenset({"visibility"}), visibility="SHARED")
        )
    with pytest.raises(DomainValidationError, match="set without being marked changed"):
        validate_patch_collection(
            PatchCollectionCommand(
                changed_fields=frozenset({"name"}), name="x", visibility="TENANT"
            )
        )


# ----------------------------------------------------------------------- sharing gate


def test_parse_sharing_roles_accepts_known_roles_and_rejects_unknown() -> None:
    assert parse_sharing_roles("") == frozenset()
    assert parse_sharing_roles("DKMS_ADMIN") == frozenset({"DKMS_ADMIN"})
    assert parse_sharing_roles(" DKMS_ADMIN , ") == frozenset({"DKMS_ADMIN"})
    for bad in ("dkms_admin", "DKMS_PUBLISHER", "DKMS_ADMIN,nope"):
        with pytest.raises(ValueError, match="unknown role"):
            parse_sharing_roles(bad)


def test_default_policy_lets_any_owner_share() -> None:
    policy = TenantSharingPolicy()
    assert policy.requires_role is False
    assert policy.permits(_identity()) is True
    assert policy.permits(_identity("DKMS_ADMIN")) is True


def test_required_role_policy_permits_only_holders_of_a_listed_role() -> None:
    policy = TenantSharingPolicy(requires_role=True, roles=frozenset({"DKMS_ADMIN"}))
    assert policy.permits(_identity()) is False
    assert policy.permits(_identity("DKMS_ADMIN")) is True


# ----------------------------------------------------------------------- settings


def test_settings_defaults_keep_the_gate_off_and_admin_as_the_role() -> None:
    settings = Settings(_env_file=None)
    assert settings.tenant_visibility_requires_role is False
    assert settings.tenant_sharing_roles == "DKMS_ADMIN"
    assert settings.tenant_sharing_policy() == TenantSharingPolicy()


def test_settings_read_the_gate_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_TENANT_VISIBILITY_REQUIRES_ROLE", "true")
    monkeypatch.setenv("DKMS_TENANT_SHARING_ROLES", "DKMS_ADMIN")
    policy = Settings(_env_file=None).tenant_sharing_policy()
    assert policy.requires_role is True
    assert policy.roles == frozenset({"DKMS_ADMIN"})


def test_settings_reject_an_unknown_sharing_role_even_when_the_gate_is_off() -> None:
    with pytest.raises(PydanticValidationError, match="unknown role"):
        Settings(_env_file=None, tenant_sharing_roles="DKMS_PUBLISHER")


def test_settings_require_at_least_one_role_when_the_gate_is_on() -> None:
    with pytest.raises(PydanticValidationError, match="at least one role"):
        Settings(_env_file=None, tenant_visibility_requires_role=True, tenant_sharing_roles=" , ")
    ok = Settings(_env_file=None, tenant_visibility_requires_role=True)
    assert ok.tenant_sharing_policy().requires_role is True


def test_redacted_view_includes_the_gate_settings_unmasked() -> None:
    view = Settings(_env_file=None, database_url=SecretStr("postgresql://u:pw@h/d")).redacted()
    assert view["tenant_visibility_requires_role"] is False
    assert view["tenant_sharing_roles"] == "DKMS_ADMIN"


# ----------------------------------------------------------------------- service gate (no DB)


def test_collection_create_refused_for_tenant_without_a_role_before_any_sql() -> None:
    """The gate runs before a session is opened, so no database is needed to prove the refusal."""
    from sqlalchemy.orm import Session, sessionmaker

    from dkms.application.collection_service import CollectionError, CollectionService

    policy = TenantSharingPolicy(requires_role=True, roles=frozenset({"DKMS_ADMIN"}))
    service = CollectionService(cast("sessionmaker[Session]", None), sharing=policy)
    command = CreateCollectionCommand("Permits", None, None, None, None, visibility="TENANT")
    with pytest.raises(CollectionError) as info:
        service.create(_identity(), command)
    assert info.value.status == 403
    assert info.value.code == "HTTP_ERROR"


# ----------------------------------------------------------------------- routes and OpenAPI (no DB)


class _FakeVisibility:
    """Records calls. Any call means a precondition check let the request through."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def set_visibility(self, identity: Any, document_id: UUID, **kwargs: Any) -> None:
        self.calls.append("set_visibility")


@pytest.fixture
def visibility_client() -> tuple[TestClient, _FakeVisibility]:
    fake = _FakeVisibility()
    settings = _settings()
    app: FastAPI = create_app(
        settings,
        services=ServiceContainer(
            settings,
            document_visibility_service=fake,  # type: ignore[arg-type]
        ),
    )
    return TestClient(app, raise_server_exceptions=False), fake


def test_document_patch_without_if_match_is_428_before_the_service(
    visibility_client: tuple[TestClient, _FakeVisibility],
) -> None:
    client, fake = visibility_client
    response = client.patch(
        f"/v1/documents/{DOC_ID}", json={"visibility": "TENANT"}, headers=HEADERS
    )
    assert response.status_code == 428
    assert response.json()["code"] == "PRECONDITION_REQUIRED"
    assert fake.calls == []


@pytest.mark.parametrize("value", ['W/"1"', "*", "1", '"0"', '"1", "2"', '""'])
def test_document_patch_malformed_if_match_is_412_before_the_service(
    visibility_client: tuple[TestClient, _FakeVisibility], value: str
) -> None:
    client, fake = visibility_client
    response = client.patch(
        f"/v1/documents/{DOC_ID}",
        json={"visibility": "TENANT"},
        headers={**HEADERS, "If-Match": value},
    )
    assert response.status_code == 412
    assert response.json()["code"] == "PRECONDITION_FAILED"
    assert fake.calls == []


def test_document_patch_invalid_body_is_422_before_the_service(
    visibility_client: tuple[TestClient, _FakeVisibility],
) -> None:
    client, fake = visibility_client
    headers = {**HEADERS, "If-Match": '"1"'}
    for body in ({"visibility": None}, {"visibility": "SHARED"}, {}):
        response = client.patch(f"/v1/documents/{DOC_ID}", json=body, headers=headers)
        assert response.status_code == 422, body
        assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []


def test_openapi_documents_the_document_patch_and_the_scope_parameter() -> None:
    spec = create_app(_settings()).openapi()
    operation = spec["paths"]["/v1/documents/{document_id}"]["patch"]
    assert set(operation["responses"]) >= {"200", "403", "404", "412", "422", "428"}
    headers = [p for p in operation["parameters"] if p["in"] == "header"]
    assert [p["name"] for p in headers] == ["If-Match"]
    # Documented as required; the runtime still answers an absent header with 428, not 422
    # (test_document_patch_without_if_match_is_428_before_the_service pins that).
    assert headers[0]["required"] is True

    scope = next(
        p for p in spec["paths"]["/v1/collections"]["get"]["parameters"] if p["name"] == "scope"
    )
    assert scope["schema"]["$ref"] == "#/components/schemas/CollectionListScope"
    assert spec["components"]["schemas"]["CollectionListScope"]["enum"] == ["mine", "shared", "all"]
