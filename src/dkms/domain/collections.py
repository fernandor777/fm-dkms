"""Flat, private collections (plan sections 5.1, 6, 7.1).

Collections are flat: no parent, no nesting, no inherited document permission.
``PatchCollectionCommand`` carries an explicit changed-field set so an omitted field
(leave unchanged) differs from an explicit null (clear).
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from dkms.domain import ValidationError, validate_opaque_id, validate_text

MAX_COLLECTION_NAME_CHARS: Final = 200
MAX_COLLECTION_DESCRIPTION_CHARS: Final = 4000
PATCHABLE_COLLECTION_FIELDS: Final = frozenset(
    {"name", "description", "context_type", "context_id", "context_system"}
)


class CollectionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"


class CollectionVisibility(StrEnum):
    PRIVATE = "PRIVATE"


@dataclass(frozen=True)
class CreateCollectionCommand:
    name: str
    description: str | None
    context_type: str | None
    context_id: str | None
    context_system: str | None


@dataclass(frozen=True)
class PatchCollectionCommand:
    changed_fields: frozenset[str]
    name: str | None = None
    description: str | None = None
    context_type: str | None = None
    context_id: str | None = None
    context_system: str | None = None


@dataclass(frozen=True)
class CollectionView:
    id: UUID
    owner_user_id: str
    name: str
    description: str | None
    visibility: CollectionVisibility
    context_type: str | None
    context_id: str | None
    context_system: str | None
    status: CollectionStatus
    row_revision: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class MembershipResult:
    collection_id: UUID
    document_id: UUID
    created: bool


def validate_context(
    context_type: str | None, context_id: str | None, context_system: str | None
) -> None:
    """Type and ID are null together or both present; system requires the pair."""
    if (context_type is None) != (context_id is None):
        raise ValidationError(
            "context_type and context_id must be supplied together", field="context_type"
        )
    if context_type is not None and context_id is not None:
        validate_opaque_id(context_type, field="context_type")
        validate_opaque_id(context_id, field="context_id")
    if context_system is not None:
        if context_type is None or context_id is None:
            raise ValidationError(
                "context_system requires context_type and context_id", field="context_system"
            )
        validate_opaque_id(context_system, field="context_system")


def validate_create_collection(command: CreateCollectionCommand) -> None:
    validate_text(command.name, field="name", max_chars=MAX_COLLECTION_NAME_CHARS)
    if command.description is not None:
        validate_text(
            command.description,
            field="description",
            max_chars=MAX_COLLECTION_DESCRIPTION_CHARS,
            multiline=True,
        )
    validate_context(command.context_type, command.context_id, command.context_system)


def validate_patch_collection(command: PatchCollectionCommand) -> None:
    """Validate a patch in isolation.

    Context fields changed one at a time are checked against the merged row by the
    service; here only the explicit pair (both changed) and coherence are enforced.
    """
    unknown = command.changed_fields - PATCHABLE_COLLECTION_FIELDS
    if unknown:
        raise ValidationError(
            f"field not patchable: {sorted(unknown)[0]}", field=sorted(unknown)[0]
        )
    values: dict[str, str | None] = {
        "name": command.name,
        "description": command.description,
        "context_type": command.context_type,
        "context_id": command.context_id,
        "context_system": command.context_system,
    }
    for name, value in values.items():
        if name not in command.changed_fields and value is not None:
            raise ValidationError(f"{name} set without being marked changed", field=name)
    if "name" in command.changed_fields:
        if command.name is None:
            raise ValidationError("name cannot be cleared", field="name")
        validate_text(command.name, field="name", max_chars=MAX_COLLECTION_NAME_CHARS)
    if "description" in command.changed_fields and command.description is not None:
        validate_text(
            command.description,
            field="description",
            max_chars=MAX_COLLECTION_DESCRIPTION_CHARS,
            multiline=True,
        )
    # A single changed context field is validated for content (same rules as create);
    # pairing against the stored row is checked by the service on the merged state.
    if {"context_type", "context_id"} <= command.changed_fields:
        validate_context(command.context_type, command.context_id, command.context_system)
    else:
        if command.context_type is not None:
            validate_opaque_id(command.context_type, field="context_type")
        if command.context_id is not None:
            validate_opaque_id(command.context_id, field="context_id")
        if command.context_system is not None:
            validate_opaque_id(command.context_system, field="context_system")
