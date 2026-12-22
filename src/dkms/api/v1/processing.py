"""Processing status and active evidence reads (plan 7.1, MVP-023a). Read-only.

- ``GET /v1/documents/{id}/processing``: both pointers, a cursor page of version entries (newest
  first) and the document's newest jobs (no cursor; safe fields only, no ``last_error_detail``).
- ``GET /v1/documents/{id}/versions/{vid}/extraction``: the active READY generation's extraction
  summary and one page of canonical blocks (cursor by ordinal).
- ``GET /v1/documents/{id}/versions/{vid}/chunks``: one ordinal-ordered cursor page of the active
  READY generation's chunks.

Authorization is the document read predicate. A missing, other-tenant or unreadable document, or a
version of another document, is the uniform 404 ``DOCUMENT_NOT_FOUND`` and its denial is audited.
A version without a READY active generation is 409 ``INDEX_NOT_READY``. Object keys, bucket names,
generation IDs of unpublished generations and attempt identities are never returned.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from dkms.api.dependencies import get_identity, get_services, require_found
from dkms.api.errors import ErrorCode
from dkms.api.schemas.common import (
    CURSOR_MAX_CHARS,
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    Page,
    decode_block_cursor,
    decode_chunk_cursor,
    decode_version_cursor,
    encode_block_cursor,
    encode_chunk_cursor,
    encode_version_cursor,
)
from dkms.api.schemas.processing import (
    DEFAULT_BLOCK_LIMIT,
    MAX_BLOCK_LIMIT,
    ChunkView,
    ExtractionBlockView,
    ExtractionView,
    JobView,
    ProcessingVersionEntry,
    ProcessingView,
)
from dkms.api.services import ServiceContainer
from dkms.api.v1.reads import (
    _NOT_FOUND_RESPONSE,
    _UNAUTH_RESPONSE,
    _VALIDATION_RESPONSE,
    _call,
    _cursor,
    _problem_response,
    _reads,
)
from dkms.application.read_service import (
    ChunkRecord,
    ExtractionRecord,
    JobRecord,
    ProcessingRecord,
    VersionRecord,
)
from dkms.domain.documents import Language
from dkms.domain.identity import IdentityContext

__all__ = ["router"]

router = APIRouter()

_INDEX_NOT_READY_RESPONSE = _problem_response(
    "INDEX_NOT_READY: the version has no READY active generation."
)
_EVIDENCE_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: _UNAUTH_RESPONSE,
    404: _NOT_FOUND_RESPONSE,
    409: _INDEX_NOT_READY_RESPONSE,
    422: _VALIDATION_RESPONSE,
    500: _problem_response("INTERNAL_ERROR: the stored evidence could not be read."),
    503: _problem_response("STORAGE_UNAVAILABLE: object storage is temporarily unavailable."),
}


def _job_view(job: JobRecord) -> JobView:
    return JobView(
        id=job.id,
        document_version_id=job.document_version_id,
        kind=job.kind,
        status=job.status,
        step=job.step,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        last_error_code=job.last_error_code,
        # The queue never stores a detail string; it is not exposed in any case.
        last_error_detail=None,
        next_attempt_at=job.next_attempt_at,
        updated_at=job.updated_at,
    )


def _entry(version: VersionRecord) -> ProcessingVersionEntry:
    return ProcessingVersionEntry(
        version_id=version.id,
        version_number=version.version_number,
        index_status=version.index_status,
        active_index_generation_id=version.active_index_generation_id,
    )


def _chunk_view(chunk: ChunkRecord) -> ChunkView:
    return ChunkView(
        id=chunk.id,
        generation_id=chunk.generation_id,
        ordinal=chunk.ordinal,
        content=chunk.content,
        content_hash=chunk.content_hash,
        page_start=chunk.page_start,
        page_end=chunk.page_end,
        section_path=chunk.section_path,
        char_start=chunk.char_start,
        char_end=chunk.char_end,
        token_count=chunk.token_count,
        source_locator=chunk.source_locator,
    )


@router.get(
    "/documents/{document_id}/processing",
    tags=["processing"],
    response_model=ProcessingView,
    responses={401: _UNAUTH_RESPONSE, 404: _NOT_FOUND_RESPONSE, 422: _VALIDATION_RESPONSE},
    summary="Processing status: pointers, version entries (cursor) and recent jobs",
)
async def get_processing(
    document_id: UUID,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
) -> ProcessingView:
    """Indexing status of a document: the current and searchable version pointers, one page of
    versions and the 20 newest jobs. A missing document and one you may not read give the same 404.
    """
    after = _cursor(decode_version_cursor, cursor)
    reads = await _reads(services)
    record = await _call(reads.processing, identity, document_id, after=after, limit=limit)
    found: ProcessingRecord = require_found(record, ErrorCode.DOCUMENT_NOT_FOUND)
    next_cursor: str | None = None
    if found.versions.has_more:
        last = found.versions.items[-1]
        next_cursor = encode_version_cursor(last.version_number, last.id)
    return ProcessingView(
        document_id=found.document_id,
        current_version_id=found.current_version_id,
        search_version_id=found.search_version_id,
        versions=Page[ProcessingVersionEntry](
            items=[_entry(version) for version in found.versions.items],
            next_cursor=next_cursor,
        ),
        jobs=[_job_view(job) for job in found.jobs],
    )


@router.get(
    "/documents/{document_id}/versions/{version_id}/extraction",
    tags=["processing"],
    response_model=ExtractionView,
    responses=_EVIDENCE_RESPONSES,
    summary="Active extraction of a version: summary and one page of canonical blocks",
)
async def get_extraction(
    document_id: UUID,
    version_id: UUID,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    limit: Annotated[int, Query(ge=1, le=MAX_BLOCK_LIMIT)] = DEFAULT_BLOCK_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
) -> ExtractionView:
    """The extracted text of a version as ordered blocks, from its active index generation. 409 if
    the version has none. A cursor belongs to one generation and is rejected after a reindex.
    A missing document and one you may not read give the same 404.
    """
    after = _cursor(decode_block_cursor, cursor)
    reads = await _reads(services)
    record: ExtractionRecord = await _call(
        reads.extraction, identity, document_id, version_id, after=after, limit=limit
    )
    next_cursor: str | None = None
    if record.blocks.has_more:
        last = record.blocks.items[-1]
        next_cursor = encode_block_cursor(record.generation_id, last.ordinal)
    return ExtractionView(
        version_id=record.version_id,
        generation_id=record.generation_id,
        extraction_id=record.extraction_id,
        parser_id=record.parser_id,
        parser_version=record.parser_version,
        page_count=record.page_count,
        language_detected=Language(record.language_detected),
        created_at=record.created_at,
        blocks=Page[ExtractionBlockView](
            items=[
                ExtractionBlockView(
                    ordinal=block.ordinal,
                    text=block.text,
                    section_path=block.section_path,
                    page_start=block.page_start,
                    page_end=block.page_end,
                    source_locator=block.source_locator,
                )
                for block in record.blocks.items
            ],
            next_cursor=next_cursor,
        ),
    )


@router.get(
    "/documents/{document_id}/versions/{version_id}/chunks",
    tags=["processing"],
    response_model=Page[ChunkView],
    responses=_EVIDENCE_RESPONSES,
    summary="Chunks of the active READY generation (cursor by ordinal, no embeddings)",
)
async def get_chunks(
    document_id: UUID,
    version_id: UUID,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
) -> Page[ChunkView]:
    """The search chunks of a version's active index generation, in order. Embeddings are never
    returned. 409 if the version has no active generation. A missing document and one you may not
    read give the same 404.
    """
    after = _cursor(decode_chunk_cursor, cursor)
    reads = await _reads(services)
    page = await _call(reads.chunks, identity, document_id, version_id, after=after, limit=limit)
    found = require_found(page, ErrorCode.DOCUMENT_NOT_FOUND)
    next_cursor: str | None = None
    if found.has_more:
        last = found.items[-1]
        next_cursor = encode_chunk_cursor(last.generation_id, last.ordinal)
    return Page[ChunkView](
        items=[_chunk_view(chunk) for chunk in found.items],
        next_cursor=next_cursor,
    )
