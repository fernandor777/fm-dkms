"""Processing status DTOs (plan sections 7.1, 8.2).

Job and version state are both exposed; a reindex of a published version keeps its
searchable generation while the job state reports the in-flight attempt.
"""

from typing import Any, Final
from uuid import UUID

from pydantic import Field

from dkms.api.schemas.common import Page, StrictModel, UtcDateTime
from dkms.domain.documents import Language
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobKind, JobStatus

__all__ = [
    "ChunkView",
    "ExtractionBlockView",
    "ExtractionView",
    "JobView",
    "MAX_BLOCK_LIMIT",
    "DEFAULT_BLOCK_LIMIT",
    "ProcessingVersionEntry",
    "ProcessingView",
    "ReindexAccepted",
    "ReindexLinks",
    "ReindexRequest",
]

# Extraction blocks use their own page size (MVP-023a): default 50, max 200.
DEFAULT_BLOCK_LIMIT: Final = 50
MAX_BLOCK_LIMIT: Final = 200


class JobView(StrictModel):
    id: UUID
    document_version_id: UUID
    kind: JobKind
    status: JobStatus
    step: str | None = Field(default=None, min_length=1, max_length=64)
    attempts: int = Field(ge=0)
    max_attempts: int = Field(ge=1)
    last_error_code: str | None
    last_error_detail: str | None
    next_attempt_at: UtcDateTime | None
    updated_at: UtcDateTime


class ProcessingVersionEntry(StrictModel):
    version_id: UUID
    version_number: int = Field(ge=1)
    index_status: VersionIndexStatus
    active_index_generation_id: UUID | None


class ProcessingView(StrictModel):
    """``GET /v1/documents/{id}/processing``: both pointers, versions, jobs."""

    document_id: UUID
    current_version_id: UUID | None
    search_version_id: UUID | None
    versions: Page[ProcessingVersionEntry]
    jobs: list[JobView]


class ReindexRequest(StrictModel):
    """``POST .../reindex`` body: exactly ``{}``; any field is rejected."""


class ReindexLinks(StrictModel):
    processing: str


class ReindexAccepted(StrictModel):
    """``202`` body of ``POST .../versions/{vid}/reindex`` (MVP-023b).

    Carries the job ID and the processing link only: no generation ID, storage key or run key.
    """

    job_id: UUID
    document_id: UUID
    version_id: UUID
    kind: JobKind
    status: JobStatus
    links: ReindexLinks


class ExtractionBlockView(StrictModel):
    """One canonical block of the active READY extraction, in artifact order."""

    ordinal: int = Field(ge=0)
    text: str
    section_path: list[str]
    page_start: int | None
    page_end: int | None
    source_locator: dict[str, Any]


class ExtractionView(StrictModel):
    """``GET .../versions/{vid}/extraction``: the active generation's extraction, blocks paged.

    Storage keys, bucket names and artifact identity fields are never exposed.
    """

    version_id: UUID
    generation_id: UUID
    extraction_id: UUID
    parser_id: str
    parser_version: str
    page_count: int | None
    language_detected: Language
    created_at: UtcDateTime
    blocks: Page[ExtractionBlockView]


class ChunkView(StrictModel):
    """One chunk of the active READY generation. Embeddings are never returned."""

    id: UUID
    generation_id: UUID
    ordinal: int = Field(ge=0)
    content: str
    content_hash: str = Field(min_length=64, max_length=64)
    page_start: int | None
    page_end: int | None
    section_path: list[str]
    char_start: int | None
    char_end: int | None
    token_count: int = Field(ge=1)
    source_locator: dict[str, Any]
