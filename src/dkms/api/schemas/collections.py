"""Collection DTOs (plan sections 5.1, 7.1).

Collections are flat. ``visibility`` is ``PRIVATE`` (the default) or ``TENANT`` (S11-011c). It is
accepted on create and PATCH; an explicit ``null`` is 422 because it cannot be cleared.
``parent_id``, ``tenant_id``, ``owner_user_id`` and any other unlisted field are rejected by
``StrictModel``.
``CollectionPatch`` uses ``model_fields_set``: an omitted field means "leave unchanged",
an explicit ``null`` means "clear" (``name`` and ``visibility`` cannot be cleared).
"""

from typing import Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from dkms.api.schemas.common import ListQuery, StrictModel, UtcDateTime, domain_validation
from dkms.domain import MAX_OPAQUE_ID_CHARS
from dkms.domain.collections import (
    MAX_COLLECTION_DESCRIPTION_CHARS,
    MAX_COLLECTION_NAME_CHARS,
    CollectionListScope,
    CollectionStatus,
    CollectionVisibility,
    CreateCollectionCommand,
    PatchCollectionCommand,
    validate_context,
    validate_create_collection,
    validate_patch_collection,
)

__all__ = [
    "AttachDocument",
    "CollectionCreate",
    "CollectionListQuery",
    "CollectionPatch",
    "CollectionView",
    "MembershipView",
]


class CollectionCreate(StrictModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "name": "Zoning permits",
                    "visibility": "PRIVATE",
                    "context_type": "permit",
                    "context_id": "GP-2026-0142",
                }
            ]
        }
    )

    name: str = Field(min_length=1, max_length=MAX_COLLECTION_NAME_CHARS)
    """Collection name."""
    description: str | None = Field(default=None, max_length=MAX_COLLECTION_DESCRIPTION_CHARS)
    """Free text description."""
    visibility: CollectionVisibility = CollectionVisibility.PRIVATE
    """PRIVATE, or TENANT for everyone in the tenant."""
    context_type: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """Kind of external context. Goes together with context_id."""
    context_id: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """ID of the external context."""
    context_system: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """System that owns the context. Needs context_type and context_id."""

    def to_domain(self) -> CreateCollectionCommand:
        return CreateCollectionCommand(
            name=self.name,
            description=self.description,
            context_type=self.context_type,
            context_id=self.context_id,
            context_system=self.context_system,
            visibility=self.visibility.value,
        )

    @model_validator(mode="after")
    def _check_domain_rules(self) -> Self:
        with domain_validation():
            validate_create_collection(self.to_domain())
        return self


class CollectionPatch(StrictModel):
    """Whitelisted PATCH body. Use ``model_fields_set`` to tell omitted from null."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"description": "Permits under review"}]}
    )

    name: str | None = Field(default=None, min_length=1, max_length=MAX_COLLECTION_NAME_CHARS)
    """New name. Cannot be null."""
    description: str | None = Field(default=None, max_length=MAX_COLLECTION_DESCRIPTION_CHARS)
    """Free text description."""
    # Nullable in the type so an explicit null reaches the domain rule and is a 422.
    visibility: CollectionVisibility | None = None
    """PRIVATE, or TENANT for everyone in the tenant."""
    context_type: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """Kind of external context. Goes together with context_id."""
    context_id: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """ID of the external context."""
    context_system: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """System that owns the context. Needs context_type and context_id."""

    def to_domain(self) -> PatchCollectionCommand:
        return PatchCollectionCommand(
            changed_fields=frozenset(self.model_fields_set),
            name=self.name,
            description=self.description,
            visibility=None if self.visibility is None else self.visibility.value,
            context_type=self.context_type,
            context_id=self.context_id,
            context_system=self.context_system,
        )

    @model_validator(mode="after")
    def _check_domain_rules(self) -> Self:
        with domain_validation():
            validate_patch_collection(self.to_domain())
        return self


class CollectionView(StrictModel):
    id: UUID
    """Identifier."""
    owner_user_id: str
    """User who owns it."""
    name: str
    """Collection name."""
    description: str | None
    """Free text description."""
    visibility: CollectionVisibility
    """PRIVATE, or TENANT for everyone in the tenant."""
    context_type: str | None
    """Kind of external context. Goes together with context_id."""
    context_id: str | None
    """ID of the external context."""
    context_system: str | None
    """System that owns the context. Needs context_type and context_id."""
    status: CollectionStatus
    """ACTIVE or ARCHIVED."""
    row_revision: int = Field(ge=1)
    """Revision number. The ETag is this value in double quotes."""
    created_at: UtcDateTime
    """Creation time (UTC)."""
    updated_at: UtcDateTime
    """Last change time (UTC)."""


class CollectionListQuery(ListQuery):
    """``GET /v1/collections`` filters: optional context pair (type and ID together), and an
    optional system that requires the pair. Only ACTIVE collections are listed. ``scope`` is
    ``mine`` (owned by you), ``shared`` (TENANT, owned by others) or ``all`` (the default)."""

    context_type: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """Kind of external context. Goes together with context_id."""
    context_id: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """ID of the external context."""
    context_system: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    """System that owns the context. Needs context_type and context_id."""
    scope: CollectionListScope = CollectionListScope.ALL

    @model_validator(mode="after")
    def _check_context_pair(self) -> Self:
        with domain_validation():
            validate_context(self.context_type, self.context_id, self.context_system)
        return self


class AttachDocument(StrictModel):
    """``POST /v1/collections/{id}/documents`` body."""

    model_config = ConfigDict(
        json_schema_extra={"examples": [{"document_id": "00000000-0000-0000-0000-000000000000"}]}
    )

    document_id: UUID
    """Document to add to the collection."""


class MembershipView(StrictModel):
    """``POST /v1/collections/{id}/documents`` response: 201 when created, 200 on replay."""

    collection_id: UUID
    """Collection ID."""
    document_id: UUID
    """Document ID."""
    added_at: UtcDateTime
    """When the document was added."""
    created: bool
    """False when the document was already a member."""
