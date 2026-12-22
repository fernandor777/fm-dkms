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
    """Identifier."""
    document_version_id: UUID
    """Version the job works on."""
    kind: JobKind
    """Kind of job."""
    status: JobStatus
    """Current state."""
    step: str | None = Field(default=None, min_length=1, max_length=64)
    """Pipeline step last reached."""
    attempts: int = Field(ge=0)
    """Attempts that count toward the limit."""
    max_attempts: int = Field(ge=1)
    """Attempts allowed before DEAD."""
    last_error_code: str | None
    """Code of the last failure."""
    last_error_detail: str | None
    """Always null."""
    next_attempt_at: UtcDateTime | None
    """Earliest time of the next attempt."""
    updated_at: UtcDateTime
    """Last change time (UTC)."""


class ProcessingVersionEntry(StrictModel):
    version_id: UUID
    """Version ID."""
    version_number: int = Field(ge=1)
    """Version number, starting at 1."""
    index_status: VersionIndexStatus
    """Indexing state of the version."""
    active_index_generation_id: UUID | None
    """Index generation in use; null if none is ready."""


class ProcessingView(StrictModel):
    """``GET /v1/documents/{id}/processing``: both pointers, versions, jobs."""

    document_id: UUID
    """Document ID."""
    current_version_id: UUID | None
    """Version most recently uploaded."""
    search_version_id: UUID | None
    """Version that search uses; null until one is indexed."""
    versions: Page[ProcessingVersionEntry]
    """One page of versions, newest first."""
    jobs: list[JobView]
    """The 20 newest jobs."""


class ReindexRequest(StrictModel):
    """``POST .../reindex`` body: exactly ``{}``; any field is rejected."""


class ReindexLinks(StrictModel):
    processing: str
    """Processing status of the document."""


class ReindexAccepted(StrictModel):
    """``202`` body of ``POST .../versions/{vid}/reindex`` (MVP-023b).

    Carries the job ID and the processing link only: no generation ID, storage key or run key.
    """

    job_id: UUID
    """Indexing job ID."""
    document_id: UUID
    """Document ID."""
    version_id: UUID
    """Version ID."""
    kind: JobKind
    """Kind of job."""
    status: JobStatus
    """Current state."""
    links: ReindexLinks
    """Relative URLs to follow."""


class ExtractionBlockView(StrictModel):
    """One canonical block of the active READY extraction, in artifact order."""

    ordinal: int = Field(ge=0)
    """Position within the generation, from 0."""
    text: str
    """Extracted text of the block."""
    section_path: list[str]
    """Headings leading to this text, outermost first."""
    page_start: int | None
    """First page (PDF, from 1); null for other formats."""
    page_end: int | None
    """Last page (PDF, from 1); null for other formats."""
    source_locator: dict[str, Any]
    """Where the text is in the original: block ordinals and, when known, layout details."""


class ExtractionView(StrictModel):
    """``GET .../versions/{vid}/extraction``: the active generation's extraction, blocks paged.

    Storage keys, bucket names and artifact identity fields are never exposed.
    """

    version_id: UUID
    """Version ID."""
    generation_id: UUID
    """Index generation the data belongs to."""
    extraction_id: UUID
    """Extraction ID."""
    parser_id: str
    """Parser that produced the text."""
    parser_version: str
    """Version of that parser."""
    page_count: int | None
    """Number of pages, when the format has pages."""
    language_detected: Language
    """Language of the extracted text."""
    created_at: UtcDateTime
    """Creation time (UTC)."""
    blocks: Page[ExtractionBlockView]
    """One page of text blocks."""


class ChunkView(StrictModel):
    """One chunk of the active READY generation. Embeddings are never returned."""

    id: UUID
    """Identifier."""
    generation_id: UUID
    """Index generation the data belongs to."""
    ordinal: int = Field(ge=0)
    """Position within the generation, from 0."""
    content: str
    """Text of the chunk."""
    content_hash: str = Field(min_length=64, max_length=64)
    """SHA-256 of the content, in hex."""
    page_start: int | None
    """First page (PDF, from 1); null for other formats."""
    page_end: int | None
    """Last page (PDF, from 1); null for other formats."""
    section_path: list[str]
    """Headings leading to this text, outermost first."""
    char_start: int | None
    """Start character offset in the extraction, when known."""
    char_end: int | None
    """End character offset, when known."""
    token_count: int = Field(ge=1)
    """Number of tokens."""
    source_locator: dict[str, Any]
    """Where the text is in the original: block ordinals and, when known, layout details."""
