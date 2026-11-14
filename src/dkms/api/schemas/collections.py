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

from pydantic import Field, model_validator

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
    name: str = Field(min_length=1, max_length=MAX_COLLECTION_NAME_CHARS)
    description: str | None = Field(default=None, max_length=MAX_COLLECTION_DESCRIPTION_CHARS)
    visibility: CollectionVisibility = CollectionVisibility.PRIVATE
    context_type: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    context_id: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    context_system: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)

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

    name: str | None = Field(default=None, min_length=1, max_length=MAX_COLLECTION_NAME_CHARS)
    description: str | None = Field(default=None, max_length=MAX_COLLECTION_DESCRIPTION_CHARS)
    # Nullable in the type so an explicit null reaches the domain rule and is a 422.
    visibility: CollectionVisibility | None = None
    context_type: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    context_id: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    context_system: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)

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
    owner_user_id: str
    name: str
    description: str | None
    visibility: CollectionVisibility
    context_type: str | None
    context_id: str | None
    context_system: str | None
    status: CollectionStatus
    row_revision: int = Field(ge=1)
    created_at: UtcDateTime
    updated_at: UtcDateTime


class CollectionListQuery(ListQuery):
    """``GET /v1/collections`` filters: optional context pair (type and ID together), and an
    optional system that requires the pair. Only ACTIVE collections are listed. ``scope`` is
    ``mine`` (owned by you), ``shared`` (TENANT, owned by others) or ``all`` (the default)."""

    context_type: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    context_id: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    context_system: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    scope: CollectionListScope = CollectionListScope.ALL

    @model_validator(mode="after")
    def _check_context_pair(self) -> Self:
        with domain_validation():
            validate_context(self.context_type, self.context_id, self.context_system)
        return self


class AttachDocument(StrictModel):
    """``POST /v1/collections/{id}/documents`` body."""

    document_id: UUID


class MembershipView(StrictModel):
    """``POST /v1/collections/{id}/documents`` response: 201 when created, 200 on replay."""

    collection_id: UUID
    document_id: UUID
    added_at: UtcDateTime
    created: bool
