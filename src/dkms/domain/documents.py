"""Document, version and upload commands/views (plan sections 5.1, 6, 7.1, 8.1)."""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal
from uuid import UUID

from dkms.domain import (
    JsonValue,
    ValidationError,
    is_sha256_hex,
    validate_opaque_id,
    validate_text,
)
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobKind, JobStatus
from dkms.domain.validity import validate_validity_range

MAX_TITLE_CHARS: Final = 512
MAX_DESCRIPTION_CHARS: Final = 4000
MAX_DOC_TYPE_CHARS: Final = 64
MAX_REF_TYPE_CHARS: Final = 64
MAX_REF_ID_CHARS: Final = 256
MAX_RELATION_KIND_CHARS: Final = 64
MAX_FILENAME_CHARS: Final = 255
MAX_MIME_TYPE_CHARS: Final = 255
MAX_COLLECTION_IDS: Final = 20
MAX_METADATA_KEYS: Final = 50
MAX_METADATA_BYTES: Final = 16 * 1024
MAX_METADATA_DEPTH: Final = 16
_MIME_TYPE: Final = re.compile(
    r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*", re.IGNORECASE
)
DEFAULT_RELATION_KIND: Final = "RELATED"


class DocumentVisibility(StrEnum):
    PRIVATE = "PRIVATE"
    TENANT = "TENANT"


class DocumentLifecycleStatus(StrEnum):
    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"


class Language(StrEnum):
    EN = "en"
    ES = "es"
    UND = "und"


class UploadOperationStatus(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    COMMITTED = "COMMITTED"
    ABANDONED = "ABANDONED"


@dataclass(frozen=True)
class ExternalReference:
    ref_type: str
    ref_id: str
    relation_kind: str = DEFAULT_RELATION_KIND


@dataclass(frozen=True)
class CreateDocumentCommand:
    title: str
    description: str | None
    doc_type: str | None
    language: Literal["en", "es", "und"]
    visibility: Literal["PRIVATE", "TENANT"]
    metadata: dict[str, JsonValue]
    references: tuple[ExternalReference, ...]
    collection_ids: tuple[UUID, ...]
    source_client: str | None
    # Legal validity of the instrument (S11-015c). None means "not recorded" (the Stage 1 default).
    valid_from: date | None = None
    valid_to: date | None = None


# Fields a PATCH /v1/documents/{id} request may change (S11-011c visibility, S11-015c validity).
PATCHABLE_DOCUMENT_FIELDS: Final = frozenset({"visibility", "valid_from", "valid_to"})


@dataclass(frozen=True)
class DocumentPatchCommand:
    """The fields one PATCH request carried. A field not named in ``present`` is left unchanged.

    The route builds it from the request's set fields, so an explicit null (``valid_to: null``)
    is in ``present`` with value None, which clears the date. ``visibility`` is never None when
    present (the request DTO refuses null for it).
    """

    present: frozenset[str]
    visibility: Literal["PRIVATE", "TENANT"] | None = None
    valid_from: date | None = None
    valid_to: date | None = None


@dataclass(frozen=True)
class NewVersionCommand:
    expected_current_version_id: UUID
    source_client: str | None


@dataclass(frozen=True)
class ValidatedUpload:
    local_path: Path
    original_filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    # sha-256 of every received multipart body byte (Content-Digest, S11-013c). None when the
    # upload did not come from a streamed request body.
    body_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.size_bytes <= 0:
            raise ValidationError("size_bytes must be > 0", field="size_bytes")
        if not is_sha256_hex(self.sha256):
            raise ValidationError("sha256 must be lowercase hex", field="sha256")
        if self.body_sha256 is not None and not is_sha256_hex(self.body_sha256):
            raise ValidationError("body_sha256 must be lowercase hex", field="body_sha256")
        validate_text(
            self.original_filename, field="original_filename", max_chars=MAX_FILENAME_CHARS
        )
        if "/" in self.original_filename or "\\" in self.original_filename:
            raise ValidationError(
                "original_filename must not contain path separators", field="original_filename"
            )
        if self.original_filename in (".", ".."):
            raise ValidationError(
                "original_filename must not be '.' or '..'", field="original_filename"
            )
        validate_text(self.mime_type, field="mime_type", max_chars=MAX_MIME_TYPE_CHARS)
        if _MIME_TYPE.fullmatch(self.mime_type) is None:
            raise ValidationError("mime_type must be a type/subtype token", field="mime_type")


@dataclass(frozen=True)
class UploadAccepted:
    document_id: UUID
    version_id: UUID
    version_number: int
    job_id: UUID
    index_status: Literal["QUEUED"]


@dataclass(frozen=True)
class ProcessingSummary:
    current_version_index_status: VersionIndexStatus | None
    active_job_status: JobStatus | None


@dataclass(frozen=True)
class DocumentView:
    id: UUID
    owner_user_id: str
    title: str
    description: str | None
    doc_type: str | None
    language: Language
    metadata: dict[str, JsonValue]
    visibility: DocumentVisibility
    lifecycle_status: DocumentLifecycleStatus
    current_version_id: UUID | None
    search_version_id: UUID | None
    row_revision: int
    created_at: datetime
    updated_at: datetime
    processing: ProcessingSummary
    # S11-015c: the instrument's validity dates, NULL when not recorded.
    valid_from: date | None = None
    valid_to: date | None = None


@dataclass(frozen=True)
class VersionView:
    id: UUID
    document_id: UUID
    version_number: int
    sha256: str
    size_bytes: int
    mime_type: str
    original_filename: str
    index_status: VersionIndexStatus
    active_index_generation_id: UUID | None
    error_code: str | None
    error_summary: str | None
    created_at: datetime


@dataclass(frozen=True)
class JobView:
    id: UUID
    document_version_id: UUID
    kind: JobKind
    status: JobStatus
    step: str | None
    attempts: int
    max_attempts: int
    last_error_code: str | None
    last_error_detail: str | None
    next_attempt_at: datetime | None
    updated_at: datetime


def validate_external_reference(reference: ExternalReference) -> None:
    validate_opaque_id(reference.ref_type, field="ref_type", max_chars=MAX_REF_TYPE_CHARS)
    validate_opaque_id(reference.ref_id, field="ref_id", max_chars=MAX_REF_ID_CHARS)
    validate_opaque_id(
        reference.relation_kind, field="relation_kind", max_chars=MAX_RELATION_KIND_CHARS
    )


def json_nesting_depth(value: object) -> int:
    """Deepest container nesting, computed iteratively (no recursion limit involved)."""
    deepest = 0
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            deepest = max(deepest, depth + 1)
            stack.extend((child, depth + 1) for child in node.values())
        elif isinstance(node, list):
            deepest = max(deepest, depth + 1)
            stack.extend((child, depth + 1) for child in node)
    return deepest


def metadata_size_bytes(metadata: dict[str, JsonValue]) -> int:
    """Size of the canonical JSON encoding (sorted keys, compact, UTF-8)."""
    try:
        encoded = json.dumps(
            metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValidationError("metadata must be finite, bounded JSON", field="metadata") from exc
    return len(encoded.encode("utf-8"))


def validate_metadata(
    metadata: dict[str, JsonValue], *, max_bytes: int = MAX_METADATA_BYTES
) -> None:
    if len(metadata) > MAX_METADATA_KEYS:
        raise ValidationError(
            f"metadata must have at most {MAX_METADATA_KEYS} top-level keys", field="metadata"
        )
    if json_nesting_depth(metadata) > MAX_METADATA_DEPTH:
        raise ValidationError(
            f"metadata must nest at most {MAX_METADATA_DEPTH} levels", field="metadata"
        )
    if metadata_size_bytes(metadata) > max_bytes:
        raise ValidationError(f"metadata must be at most {max_bytes} bytes", field="metadata")


def validate_create_document(
    command: CreateDocumentCommand, *, metadata_max_bytes: int = MAX_METADATA_BYTES
) -> None:
    """Validate a CreateDocumentCommand; raises ``ValidationError`` on the first failure."""
    validate_text(command.title, field="title", max_chars=MAX_TITLE_CHARS)
    if command.description is not None:
        validate_text(
            command.description,
            field="description",
            max_chars=MAX_DESCRIPTION_CHARS,
            multiline=True,
        )
    if command.doc_type is not None:
        validate_text(command.doc_type, field="doc_type", max_chars=MAX_DOC_TYPE_CHARS)
    _enum_or_fail(Language, command.language, "language")
    _enum_or_fail(DocumentVisibility, command.visibility, "visibility")
    validate_validity_range(command.valid_from, command.valid_to)
    validate_metadata(command.metadata, max_bytes=metadata_max_bytes)
    seen_refs: set[tuple[str, str, str]] = set()
    for reference in command.references:
        validate_external_reference(reference)
        key = (reference.ref_type, reference.ref_id, reference.relation_kind)
        if key in seen_refs:
            raise ValidationError("duplicate reference", field="references")
        seen_refs.add(key)
    if len(command.collection_ids) > MAX_COLLECTION_IDS:
        raise ValidationError(
            f"at most {MAX_COLLECTION_IDS} collection_ids are allowed", field="collection_ids"
        )
    if len(set(command.collection_ids)) != len(command.collection_ids):
        raise ValidationError("collection_ids must not repeat", field="collection_ids")
    if command.source_client is not None:
        validate_opaque_id(command.source_client, field="source_client")


def validate_new_version(command: NewVersionCommand) -> None:
    if command.source_client is not None:
        validate_opaque_id(command.source_client, field="source_client")


def _enum_or_fail(enum_type: type[StrEnum], value: str, field: str) -> None:
    try:
        enum_type(value)
    except ValueError as exc:
        raise ValidationError(f"{field} has an unsupported value", field=field) from exc
