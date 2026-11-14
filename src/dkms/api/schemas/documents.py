"""Document, version and upload DTOs (plan sections 7.1-7.3).

``CreateDocumentMetadata`` is the JSON carried in the multipart ``metadata`` form field.
Owner, tenant, version pointers and object keys are never accepted here.
"""

from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, ValidationInfo, field_validator, model_validator

from dkms.api.schemas.common import (
    IsoDate,
    ListQuery,
    StrictModel,
    UtcDateTime,
    domain_validation,
    validity_end_not_before_start,
)
from dkms.api.schemas.currency import CurrencyView
from dkms.domain import (
    MAX_OPAQUE_ID_CHARS,
    JsonValue,
    ValidationError,
    validate_opaque_id,
    validate_text,
)
from dkms.domain.documents import (
    MAX_COLLECTION_IDS,
    MAX_DESCRIPTION_CHARS,
    MAX_DOC_TYPE_CHARS,
    MAX_REF_ID_CHARS,
    MAX_REF_TYPE_CHARS,
    MAX_RELATION_KIND_CHARS,
    MAX_TITLE_CHARS,
    CreateDocumentCommand,
    DocumentLifecycleStatus,
    DocumentPatchCommand,
    DocumentVisibility,
    ExternalReference,
    Language,
    NewVersionCommand,
    ProcessingSummary,
    validate_create_document,
    validate_new_version,
)
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobStatus

__all__ = [
    "CreateDocumentMetadata",
    "DocumentCurrencyDetailView",
    "DocumentDetailView",
    "DocumentListQuery",
    "DocumentView",
    "DocumentVisibilityPatch",
    "ExternalReferenceBody",
    "ExternalReferenceView",
    "NewVersionMetadata",
    "ProcessingSummaryView",
    "UploadAccepted",
    "UploadLinks",
    "VersionHistoryView",
    "VersionView",
]


class ExternalReferenceBody(StrictModel):
    ref_type: str = Field(min_length=1, max_length=MAX_REF_TYPE_CHARS)
    ref_id: str = Field(min_length=1, max_length=MAX_REF_ID_CHARS)
    relation_kind: str = Field(default="RELATED", min_length=1, max_length=MAX_RELATION_KIND_CHARS)

    def to_domain(self) -> ExternalReference:
        return ExternalReference(
            ref_type=self.ref_type, ref_id=self.ref_id, relation_kind=self.relation_kind
        )


class CreateDocumentMetadata(StrictModel):
    """Multipart ``metadata`` JSON for ``POST /v1/documents``."""

    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)
    doc_type: str | None = Field(default=None, min_length=1, max_length=MAX_DOC_TYPE_CHARS)
    language: Language
    visibility: DocumentVisibility = DocumentVisibility.PRIVATE
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    references: list[ExternalReferenceBody] = Field(default_factory=list)
    collection_ids: list[UUID] = Field(default_factory=list, max_length=MAX_COLLECTION_IDS)
    source_client: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)
    # Optional legal validity (S11-015c): ISO dates, both absent by default (Stage 1 clients).
    valid_from: IsoDate | None = None
    valid_to: IsoDate | None = None

    def to_domain(self) -> CreateDocumentCommand:
        return CreateDocumentCommand(
            title=self.title,
            description=self.description,
            doc_type=self.doc_type,
            language=_language_literal(self.language),
            visibility=_visibility_literal(self.visibility),
            metadata=self.metadata,
            references=tuple(ref.to_domain() for ref in self.references),
            collection_ids=tuple(self.collection_ids),
            source_client=self.source_client,
            valid_from=self.valid_from,
            valid_to=self.valid_to,
        )

    @field_validator("valid_to")
    @classmethod
    def _valid_to_not_before_valid_from(
        cls, value: date | None, info: ValidationInfo
    ) -> date | None:
        return validity_end_not_before_start(value, info)

    @model_validator(mode="after")
    def _check_domain_rules(self) -> Self:
        with domain_validation():
            validate_create_document(self.to_domain())
        return self


class DocumentVisibilityPatch(StrictModel):
    """``PATCH /v1/documents/{id}`` body (S11-011c visibility, S11-015c validity).

    The class name is kept from S11-011c: it is the component name in the OpenAPI document.

    At least one field must be present (an empty body is 422). ``visibility`` is optional but never
    null. ``valid_from`` and ``valid_to`` are ISO dates, and an explicit null clears the date. The
    range against the STORED values is checked by the service under the row lock.
    """

    visibility: DocumentVisibility | None = None
    valid_from: IsoDate | None = None
    valid_to: IsoDate | None = None

    def to_domain(self) -> DocumentPatchCommand:
        visibility = _visibility_literal(self.visibility) if self.visibility is not None else None
        return DocumentPatchCommand(
            present=frozenset(self.model_fields_set),
            visibility=visibility,
            valid_from=self.valid_from,
            valid_to=self.valid_to,
        )

    @field_validator("valid_to")
    @classmethod
    def _valid_to_not_before_valid_from(
        cls, value: date | None, info: ValidationInfo
    ) -> date | None:
        return validity_end_not_before_start(value, info)

    @model_validator(mode="after")
    def _check_fields(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one of visibility, valid_from or valid_to is required")
        if "visibility" in self.model_fields_set and self.visibility is None:
            raise ValueError("visibility must be PRIVATE or TENANT, not null")
        return self


class NewVersionMetadata(StrictModel):
    """Multipart ``metadata`` JSON for ``POST /v1/documents/{id}/versions``."""

    expected_current_version_id: UUID
    source_client: str | None = Field(default=None, min_length=1, max_length=MAX_OPAQUE_ID_CHARS)

    def to_domain(self) -> NewVersionCommand:
        return NewVersionCommand(
            expected_current_version_id=self.expected_current_version_id,
            source_client=self.source_client,
        )

    @model_validator(mode="after")
    def _check_domain_rules(self) -> Self:
        with domain_validation():
            validate_new_version(self.to_domain())
        return self


class UploadLinks(StrictModel):
    document: str
    processing: str


class UploadAccepted(StrictModel):
    """202 body for accepted uploads (plan 7.3)."""

    document_id: UUID
    version_id: UUID
    version_number: int = Field(ge=1)
    job_id: UUID
    index_status: Literal["QUEUED"] = "QUEUED"
    links: UploadLinks


class ProcessingSummaryView(StrictModel):
    current_version_index_status: VersionIndexStatus | None
    active_job_status: JobStatus | None

    @classmethod
    def from_domain(cls, summary: ProcessingSummary) -> Self:
        return cls(
            current_version_index_status=summary.current_version_index_status,
            active_job_status=summary.active_job_status,
        )


class DocumentView(StrictModel):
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
    row_revision: int = Field(ge=1)
    created_at: UtcDateTime
    updated_at: UtcDateTime
    processing: ProcessingSummaryView
    # Legal validity (S11-015c): the instrument's dates, null when not recorded.
    valid_from: date | None
    valid_to: date | None


class VersionView(StrictModel):
    id: UUID
    document_id: UUID
    version_number: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0)
    mime_type: str
    original_filename: str
    index_status: VersionIndexStatus
    active_index_generation_id: UUID | None
    error_code: str | None
    error_summary: str | None
    created_at: UtcDateTime


class ExternalReferenceView(StrictModel):
    ref_type: str
    ref_id: str
    relation_kind: str


class DocumentDetailView(DocumentView):
    """Read model for ``GET /v1/documents`` items and ``GET /v1/documents/{id}`` (plan 7.1)."""

    references: list[ExternalReferenceView]


class DocumentCurrencyDetailView(DocumentDetailView):
    """``GET /v1/documents/{id}`` (S11-015b): the detail view plus the current version's currency.

    The list items stay a ``DocumentDetailView`` without ``currency``.
    """

    currency: CurrencyView


class VersionHistoryView(VersionView):
    """One history entry: the immutable version fields plus its pointer roles (plan 7.1)."""

    source_client: str | None
    created_by: str
    is_current: bool
    is_search: bool


class DocumentListQuery(ListQuery):
    """``GET /v1/documents`` filters: optional collections (OR), doc type and paired reference."""

    collection_ids: list[UUID] = Field(default_factory=list, max_length=MAX_COLLECTION_IDS)
    doc_type: str | None = Field(default=None, min_length=1, max_length=MAX_DOC_TYPE_CHARS)
    reference_type: str | None = Field(default=None, min_length=1, max_length=MAX_REF_TYPE_CHARS)
    reference_id: str | None = Field(default=None, min_length=1, max_length=MAX_REF_ID_CHARS)

    @model_validator(mode="after")
    def _check_filter_values(self) -> Self:
        """Filter values go through the same domain rules as stored values (no NUL/bidi)."""
        with domain_validation():
            if self.doc_type is not None:
                validate_text(self.doc_type, field="doc_type", max_chars=MAX_DOC_TYPE_CHARS)
            if (self.reference_type is None) != (self.reference_id is None):
                raise ValidationError(
                    "reference_type and reference_id must be supplied together",
                    field="reference_type",
                )
            if self.reference_type is not None:
                validate_opaque_id(
                    self.reference_type, field="reference_type", max_chars=MAX_REF_TYPE_CHARS
                )
            if self.reference_id is not None:
                validate_opaque_id(
                    self.reference_id, field="reference_id", max_chars=MAX_REF_ID_CHARS
                )
        return self


def _language_literal(value: Language) -> Literal["en", "es", "und"]:
    # mypy types StrEnum ``.value`` as the member's literal, so no cast is needed.
    return value.value


def _visibility_literal(value: DocumentVisibility) -> Literal["PRIVATE", "TENANT"]:
    return value.value
