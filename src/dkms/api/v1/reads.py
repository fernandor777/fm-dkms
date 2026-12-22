"""Authorized read routes (plan 7.1-7.2, MVP-014).

- ``GET /v1/documents``: cursor list of readable ACTIVE documents (filters: ``doc_type``, a paired
  ``reference_type``/``reference_id``, up to 20 ``collection_id`` values with OR semantics, and
  ``valid_on`` (S11-015e): keep documents IN_FORCE or UNKNOWN on that ISO date).
- ``GET /v1/documents/{id}``: one readable document, archived included. ``as_of`` (S11-015e, ISO
  date, optional) is the date of the currency block's ``validity_status``; default today in the
  tenant time zone.
- ``GET /v1/documents/{id}/versions``: cursor list of the version history, newest first.
- ``GET /v1/documents/{id}/versions/{vid}/content``: the original, streamed as an attachment.

Every service call runs in the threadpool. Lists never return counts. Cursors and filters are
validated on every call; a cursor of the wrong kind is a 422. A denied or missing resource is the
same 404 body.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager
from functools import partial
from typing import Annotated, Any, BinaryIO, Final, NoReturn, cast
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from starlette.types import Receive, Scope, Send

from dkms.api.dependencies import get_identity, get_services, require_found
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.schemas.common import (
    CURSOR_MAX_CHARS,
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    IsoDate,
    Page,
    decode_created_cursor,
    decode_version_cursor,
    encode_created_cursor,
    encode_version_cursor,
)
from dkms.api.schemas.currency import CurrencyView
from dkms.api.schemas.documents import (
    DocumentCurrencyDetailView,
    DocumentDetailView,
    DocumentListQuery,
    ExternalReferenceView,
    ProcessingSummaryView,
    VersionHistoryView,
)
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.api.upload.filenames import content_disposition_attachment
from dkms.application.read_service import (
    REASON_OBJECT_INVALID,
    REASON_STORAGE_UNAVAILABLE,
    REASON_TRUNCATED,
    DocumentFilters,
    DocumentRecord,
    DownloadTarget,
    ReadError,
    ReadService,
    VersionRecord,
)
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain.documents import (
    MAX_COLLECTION_IDS,
    MAX_DOC_TYPE_CHARS,
    MAX_REF_ID_CHARS,
    MAX_REF_TYPE_CHARS,
)
from dkms.domain.identity import IdentityContext
from dkms.ports.object_store import StorageError

__all__ = ["router"]

logger = logging.getLogger("dkms.api.reads")

router = APIRouter()

CHUNK_BYTES: Final = 64 * 1024
_DOCUMENT_NOT_FOUND_DETAIL: Final = "Document not found."
_VALIDATION_DETAIL: Final = "The request failed validation."
_FALLBACK_DISPOSITION: Final = 'attachment; filename="download"'
_STORAGE_UNAVAILABLE_DETAIL: Final = "Original storage is temporarily unavailable. Retry later."

_PROBLEM_CONTENT: dict[str, Any] = {
    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
}


def _problem_response(description: str) -> dict[str, Any]:
    return {"model": ProblemDetails, "description": description, "content": _PROBLEM_CONTENT}


_NOT_FOUND_RESPONSE = _problem_response(
    "DOCUMENT_NOT_FOUND: missing, not readable, or other tenant."
)
_UNAUTH_RESPONSE = _problem_response("Identity headers missing or invalid.")
_VALIDATION_RESPONSE = _problem_response(
    "Validation failure, including a malformed or wrong-kind cursor."
)
_INTERNAL_RESPONSE = _problem_response("Internal error. The original could not be served.")

LIST_DOCUMENTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: _UNAUTH_RESPONSE,
    404: _problem_response(
        "COLLECTION_NOT_FOUND: a requested collection is missing or not manageable."
    ),
    409: _problem_response("COLLECTION_ARCHIVED: a requested collection is archived."),
    422: _VALIDATION_RESPONSE,
}

CONTENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The original bytes. Served as an attachment with nosniff and no-store.",
        "content": {"application/octet-stream": {}},
        "headers": {
            "ETag": {"description": '"<sha256>"', "schema": {"type": "string"}},
            "Content-Length": {"schema": {"type": "integer"}},
            "Content-Disposition": {"schema": {"type": "string"}},
        },
    },
    401: _UNAUTH_RESPONSE,
    404: _NOT_FOUND_RESPONSE,
    500: _INTERNAL_RESPONSE,
    503: _problem_response("STORAGE_UNAVAILABLE: object storage is temporarily unavailable."),
}


class DownloadAbortedError(Exception):
    """Raised inside the body iterator so the response is cut instead of completed."""


# ----------------------------------------------------------------------- helpers


async def _reads(services: ServiceContainer) -> ReadService:
    try:
        return await run_in_threadpool(services.reads)
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None


async def _call[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a service call off the loop and map its ``ReadError`` to problem+json."""
    try:
        return await run_in_threadpool(partial(fn, *args, **kwargs))
    except ReadError as exc:
        raise ProblemError(ErrorCode(exc.code), exc.detail, status=exc.status) from None


def _validated[M: BaseModel](model: type[M], **values: Any) -> M:
    try:
        return model.model_validate(values)
    except PydanticValidationError:
        raise ProblemError(ErrorCode.VALIDATION_ERROR, _VALIDATION_DETAIL) from None


def _cursor[T](decode: Callable[[str], T], token: str | None) -> T | None:
    if token is None:
        return None
    try:
        return decode(token)
    except DomainValidationError as exc:
        # The message is fixed text from the codec ("cursor is invalid"); never echoes input.
        raise ProblemError(ErrorCode.VALIDATION_ERROR, exc.message) from None


def _document_view(record: DocumentRecord) -> DocumentDetailView:
    v = record.view
    return DocumentDetailView(
        id=v.id,
        owner_user_id=v.owner_user_id,
        title=v.title,
        description=v.description,
        doc_type=v.doc_type,
        language=v.language,
        metadata=v.metadata,
        visibility=v.visibility,
        lifecycle_status=v.lifecycle_status,
        current_version_id=v.current_version_id,
        search_version_id=v.search_version_id,
        row_revision=v.row_revision,
        created_at=v.created_at,
        updated_at=v.updated_at,
        processing=ProcessingSummaryView.from_domain(v.processing),
        valid_from=v.valid_from,
        valid_to=v.valid_to,
        references=[
            ExternalReferenceView(
                ref_type=ref.ref_type, ref_id=ref.ref_id, relation_kind=ref.relation_kind
            )
            for ref in record.references
        ],
    )


def _document_currency_view(record: DocumentRecord) -> DocumentCurrencyDetailView:
    """``GET /v1/documents/{id}``: the detail view with the currency block (S11-015b)."""
    base = _document_view(record)
    values: dict[str, Any] = {name: getattr(base, name) for name in DocumentDetailView.model_fields}
    return DocumentCurrencyDetailView(**values, currency=CurrencyView.from_domain(record.currency))


def _version_view(record: VersionRecord) -> VersionHistoryView:
    return VersionHistoryView(
        id=record.id,
        document_id=record.document_id,
        version_number=record.version_number,
        sha256=record.sha256,
        size_bytes=record.size_bytes,
        mime_type=record.mime_type,
        original_filename=record.original_filename,
        index_status=record.index_status,
        active_index_generation_id=record.active_index_generation_id,
        error_code=record.error_code,
        error_summary=record.error_summary,
        created_at=record.created_at,
        source_client=record.source_client,
        created_by=record.created_by,
        is_current=record.is_current,
        is_search=record.is_search,
    )


def _disposition(filename: str) -> str:
    try:
        return content_disposition_attachment(filename)
    except ValueError:
        # Stored names are validated at upload; this fallback keeps the header safe regardless.
        return _FALLBACK_DISPOSITION


def _iter_original(
    stream: BinaryIO,
    *,
    target: DownloadTarget,
    on_failure: Callable[[str], None],
    classify: Callable[[BaseException], str],
) -> Generator[bytes, None, None]:
    """Yield an already-open original in 64 KiB chunks and check it while streaming.

    The route opens the object before any header is sent and hands the open stream here. The
    handle is NOT closed by this generator; ``_OriginalBody`` owns it and releases it on
    exhaustion, on error, and on ``aclose``.

    Integrity, honestly stated. The authoritative gates run before any header is sent: the HEAD
    check (``verify_original``) compares size and SHA-256 metadata with the version row. This
    generator then:

    - cuts the response (raises ``DownloadAbortedError``) when fewer bytes than the recorded size
      are delivered, so the client never gets a short body marked complete;
    - hashes the body and, if the SHA-256 differs at the end, writes ``DOWNLOAD_FAILED`` and logs an
      error. The full body has already been sent by then, so this is DETECTION, not prevention:
      the client cannot be told after the bytes are out;
    - for any other exception (OSError, transport or SDK errors, ``StorageError``), writes
      ``DOWNLOAD_FAILED`` with a reason class, logs, and re-raises so the response is cut.
      ``GeneratorExit`` and ``CancelledError`` are BaseExceptions and propagate after cleanup.
    """
    digest = hashlib.sha256()
    delivered = 0
    try:
        while True:
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            delivered += len(chunk)
            digest.update(chunk)
            yield chunk
    except DownloadAbortedError:
        raise
    except Exception as exc:
        reason = classify(exc)
        logger.error(
            "download stream failed version_id=%s reason=%s error=%s",
            target.version_id,
            reason,
            type(exc).__name__,
        )
        on_failure(reason)
        raise
    if delivered < target.size_bytes:
        logger.error("download ended early version_id=%s", target.version_id)
        on_failure(REASON_TRUNCATED)
        raise DownloadAbortedError
    if delivered != target.size_bytes or digest.hexdigest() != target.sha256:
        # Detection only: the bytes were already sent. See the docstring.
        logger.error("download content mismatch version_id=%s", target.version_id)
        on_failure(REASON_OBJECT_INVALID)


def _next_or_none(chunks: Iterator[bytes]) -> bytes | None:
    return next(chunks, None)


def _exit_handle(opener: AbstractContextManager[BinaryIO]) -> None:
    """Close the object handle. Runs in the threadpool; a close error is logged, never raised."""
    try:
        opener.__exit__(None, None, None)
    except Exception as exc:
        logger.warning("object handle close failed error=%s", type(exc).__name__)


def _close_original(
    chunks: Generator[bytes, None, None], opener: AbstractContextManager[BinaryIO]
) -> None:
    """Stop the chunk generator first (so no read is in flight), then close the handle."""
    try:
        chunks.close()
    finally:
        _exit_handle(opener)


async def _release_stream(opener: AbstractContextManager[BinaryIO]) -> None:
    """Close an opened handle that will never be streamed, even if the request is cancelled."""
    with anyio.CancelScope(shield=True):
        await run_in_threadpool(_exit_handle, opener)


class _OriginalBody:
    """Async body of the download response. It owns the already-open object handle.

    Each chunk is read in a thread under a shield, so a disconnect cannot interleave with a read.
    The handle is released exactly once: on exhaustion, on a failed read, or on ``aclose``.
    """

    def __init__(
        self,
        chunks: Generator[bytes, None, None],
        opener: AbstractContextManager[BinaryIO],
    ) -> None:
        self._chunks = chunks
        self._opener = opener
        self._closed = False

    def __aiter__(self) -> _OriginalBody:
        return self

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        try:
            with anyio.CancelScope(shield=True):
                chunk = await run_in_threadpool(_next_or_none, self._chunks)
        except BaseException:
            await self.aclose()
            raise
        if chunk is None:
            await self.aclose()
            raise StopAsyncIteration
        return chunk

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(_close_original, self._chunks, self._opener)


class _OriginalResponse(StreamingResponse):
    """StreamingResponse that always releases the object handle.

    Starlette does not close ``body_iterator`` when the client disconnects or the send side is
    cancelled, so the handle is released here, in ``finally``. A body that was never iterated is
    released by the same call.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await cast(_OriginalBody, self.body_iterator).aclose()


# ------------------------------------------------------------------------ routes


@router.get(
    "/documents",
    tags=["documents"],
    response_model=Page[DocumentDetailView],
    responses=LIST_DOCUMENTS_RESPONSES,
    summary="List readable documents (cursor pagination, no counts)",
)
async def list_documents(
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
    doc_type: Annotated[str | None, Query(min_length=1, max_length=MAX_DOC_TYPE_CHARS)] = None,
    reference_type: Annotated[
        str | None, Query(min_length=1, max_length=MAX_REF_TYPE_CHARS)
    ] = None,
    reference_id: Annotated[str | None, Query(min_length=1, max_length=MAX_REF_ID_CHARS)] = None,
    collection_id: Annotated[list[UUID] | None, Query(max_length=MAX_COLLECTION_IDS)] = None,
    valid_on: Annotated[IsoDate | None, Query()] = None,
) -> Page[DocumentDetailView]:
    """List the ACTIVE documents you may read, newest first. Filters combine; several
    `collection_id` values match a document in any of them. `valid_on` keeps documents that are in
    force or undated on that date. There are no totals: follow `next_cursor` until it is null.
    """
    query = _validated(
        DocumentListQuery,
        limit=limit,
        cursor=cursor,
        doc_type=doc_type,
        reference_type=reference_type,
        reference_id=reference_id,
        collection_ids=collection_id or [],
    )
    after = _cursor(decode_created_cursor, query.cursor)
    reference = (
        (query.reference_type, query.reference_id)
        if query.reference_type is not None and query.reference_id is not None
        else None
    )
    filters = DocumentFilters(
        doc_type=query.doc_type,
        reference=reference,
        collection_ids=tuple(sorted(set(query.collection_ids))),
        valid_on=valid_on,
    )
    reads = await _reads(services)
    page = await _call(reads.list_documents, identity, filters, after=after, limit=query.limit)
    next_cursor: str | None = None
    if page.has_more:
        last = page.items[-1].view
        next_cursor = encode_created_cursor(last.created_at, last.id)
    return Page[DocumentDetailView](
        items=[_document_view(record) for record in page.items],
        next_cursor=next_cursor,
    )


@router.get(
    "/documents/{document_id}",
    tags=["documents"],
    response_model=DocumentCurrencyDetailView,
    responses={401: _UNAUTH_RESPONSE, 404: _NOT_FOUND_RESPONSE},
    summary="Read one document (archived documents are readable by ID)",
)
async def get_document(
    document_id: UUID,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    as_of: Annotated[IsoDate | None, Query()] = None,
) -> DocumentCurrencyDetailView:
    """Read one document, archived ones included, with the currency of its current version. `as_of`
    is the date its validity status is judged on (default: today in the tenant time zone). Use
    `row_revision` from the body for `If-Match`. A missing document and one you may not read give
    the same 404.
    """
    reads = await _reads(services)
    record = await _call(reads.get_document, identity, document_id, as_of=as_of)
    found = require_found(record, ErrorCode.DOCUMENT_NOT_FOUND)
    return _document_currency_view(found)


@router.get(
    "/documents/{document_id}/versions",
    tags=["versions"],
    response_model=Page[VersionHistoryView],
    responses={401: _UNAUTH_RESPONSE, 404: _NOT_FOUND_RESPONSE, 422: _VALIDATION_RESPONSE},
    summary="Version history, newest first (cursor pagination)",
)
async def list_versions(
    document_id: UUID,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
) -> Page[VersionHistoryView]:
    """List a document's versions, newest first, showing which one is current and which one search
    uses. A missing document and one you may not read give the same 404.
    """
    after = _cursor(decode_version_cursor, cursor)
    reads = await _reads(services)
    page = await _call(reads.list_versions, identity, document_id, after=after, limit=limit)
    found = require_found(page, ErrorCode.DOCUMENT_NOT_FOUND)
    next_cursor: str | None = None
    if found.has_more:
        last = found.items[-1]
        next_cursor = encode_version_cursor(last.version_number, last.id)
    return Page[VersionHistoryView](
        items=[_version_view(record) for record in found.items],
        next_cursor=next_cursor,
    )


@router.get(
    "/documents/{document_id}/versions/{version_id}/content",
    tags=["versions"],
    responses=CONTENT_RESPONSES,
    response_model=None,
    summary="Download one original version (streamed attachment)",
)
async def download_version_content(
    document_id: UUID,
    version_id: UUID,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
) -> StreamingResponse:
    """Stream the original bytes of one version as an attachment. It does not depend on indexing.
    A client must not accept a body shorter than `Content-Length` as complete.
    A missing document and one you may not read give the same 404.
    """
    reads = await _reads(services)
    target = await _call(reads.resolve_download, identity, document_id, version_id)
    if target is None:
        # Missing, other-tenant, unreadable, or a version of another document: one body.
        raise ProblemError(ErrorCode.DOCUMENT_NOT_FOUND, _DOCUMENT_NOT_FOUND_DETAIL)

    try:
        # HEAD only: size and SHA-256 metadata must match the version row before any header.
        await run_in_threadpool(reads.verify_original, target)
    except StorageError as exc:
        await _fail_download(reads, identity, target, exc)

    # Open the object before any header is sent, so a failed GET is a sanitized error and not a
    # 200 with a cut body. Nothing is read yet. The handle is closed by _OriginalResponse on
    # every path, including a response that is never iterated.
    opener = reads.open_original(target)
    try:
        with anyio.CancelScope(shield=True):
            stream = await run_in_threadpool(opener.__enter__)
    except Exception as exc:
        await _fail_download(reads, identity, target, exc)

    try:
        # Fail closed: if the success audit cannot be written, nothing is streamed (500).
        await run_in_threadpool(reads.record_download_started, identity, target)
    except BaseException:
        await _release_stream(opener)
        raise

    headers = {
        "content-type": target.mime_type,
        "content-length": str(target.size_bytes),
        "content-disposition": _disposition(target.original_filename),
        "etag": f'"{target.sha256}"',
        "cache-control": "private, no-store",
        "x-content-type-options": "nosniff",
    }
    chunks = _iter_original(
        stream,
        target=target,
        on_failure=partial(_report_failure, reads, identity, target),
        classify=reads.classify_storage_error,
    )
    return _OriginalResponse(_OriginalBody(chunks, opener), headers=headers)


async def _fail_download(
    reads: ReadService, identity: IdentityContext, target: DownloadTarget, exc: Exception
) -> NoReturn:
    """Audit a pre-header download failure once (no success audit) and raise the sanitized error."""
    reason = reads.classify_storage_error(exc)
    await run_in_threadpool(reads.record_download_failed, identity, target, reason)
    if reason == REASON_STORAGE_UNAVAILABLE:
        raise ProblemError(ErrorCode.STORAGE_UNAVAILABLE, _STORAGE_UNAVAILABLE_DETAIL) from None
    raise ProblemError(ErrorCode.INTERNAL_ERROR) from None


def _report_failure(
    reads: ReadService, identity: IdentityContext, target: DownloadTarget, reason: str
) -> None:
    """Called from the body thread when a stream fails after headers were sent.

    ``record_download_failed`` never raises, so a failed audit write cannot change the cut.
    """
    reads.record_download_failed(identity, target, reason)
