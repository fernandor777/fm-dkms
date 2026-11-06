"""Processing status DTOs (plan sections 7.1, 8.2).

Job and version state are both exposed; a reindex of a published version keeps its
searchable generation while the job state reports the in-flight attempt.
"""

from uuid import UUID

from pydantic import Field

from dkms.api.schemas.common import Page, StrictModel, UtcDateTime
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobKind, JobStatus

__all__ = ["JobView", "ProcessingVersionEntry", "ProcessingView", "ReindexRequest"]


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
