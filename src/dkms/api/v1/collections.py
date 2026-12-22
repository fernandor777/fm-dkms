"""Collection lifecycle and membership routes (plan 7.1-7.3, MVP-015).

- ``POST /v1/collections``: create a flat collection, PRIVATE by default or TENANT (S11-011c).
  201, ``Location``, ``ETag: "1"``.
- ``GET /v1/collections``: cursor list of ACTIVE collections the caller can read (own, TENANT, or
  any collection for an admin). ``scope`` narrows it to ``mine``, ``shared`` (TENANT, owned by
  others) or ``all`` (default). Archived ones are not listed; they stay reachable by ID.
  Optional paired context filters. No totals.
- ``GET /v1/collections/{id}``: one readable collection in any status, with its ``ETag``.
- ``PATCH /v1/collections/{id}``: whitelisted metadata. ``If-Match`` is required.
- ``DELETE /v1/collections/{id}``: archive. ``If-Match`` is required. Idempotent when the current
  revision is presented again.
- ``POST /v1/collections/{id}/documents``: attach a document. 201 when new, 200 on replay.
- ``DELETE /v1/collections/{id}/documents/{document_id}``: detach. Idempotent 204.
- ``GET /v1/collections/{id}/documents``: cursor list of member documents the caller may READ.

ETag and precondition rules. The ETag is the strong validator ``"<row_revision>"``. ``If-Match``
must be exactly one strong, quoted decimal revision. A missing header is 428. A malformed value
(``W/``, ``*``, unquoted, a list, zero, or non-numeric) is 412, as is a value that differs from the
locked row's current revision (the service compares it under the row lock).

A collection the caller may not read (for reads) or manage (for changes) gives the same
``COLLECTION_NOT_FOUND`` body as a missing one. Services run in the threadpool; routes never hold a
transaction.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from dkms.api.dependencies import get_identity, get_services
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.openapi import IF_MATCH_PARAMETER
from dkms.api.schemas.collections import (
    AttachDocument,
    CollectionCreate,
    CollectionListQuery,
    CollectionPatch,
    CollectionView,
    MembershipView,
)
from dkms.api.schemas.common import (
    CURSOR_MAX_CHARS,
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    Page,
    decode_created_cursor,
    encode_created_cursor,
)
from dkms.api.schemas.documents import DocumentDetailView
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.api.v1.reads import _document_view
from dkms.application.collection_service import CollectionError, CollectionService, MembershipRecord
from dkms.application.read_service import DocumentRecord, PageResult
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain.collections import CollectionListScope, CollectionStatus
from dkms.domain.collections import CollectionView as DomainCollectionView
from dkms.domain.identity import IdentityContext

__all__ = [
    "format_etag",
    "parse_if_match",
    "router",
]

router = APIRouter()

_IF_MATCH_RE: Final = re.compile(r'"([1-9][0-9]{0,18})"')
# bigint row_revision: a larger If-Match value can never equal a stored revision.
_MAX_REVISION: Final = 2**63 - 1
_PRECONDITION_REQUIRED_DETAIL: Final = "An If-Match header with the current ETag is required."
_PRECONDITION_MALFORMED_DETAIL: Final = (
    'If-Match must be one strong ETag such as "3". Weak and wildcard values are not accepted.'
)
_PROBLEM_CONTENT: dict[str, Any] = {
    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
}
_VALIDATION_DETAIL: Final = "The request failed validation."


def _problem_response(description: str) -> dict[str, Any]:
    return {"model": ProblemDetails, "description": description, "content": _PROBLEM_CONTENT}


_UNAUTH: Final = _problem_response("Identity headers missing or invalid.")
_NOT_FOUND: Final = _problem_response(
    "COLLECTION_NOT_FOUND: missing, not manageable, or other tenant (one body)."
)
_NOT_READABLE: Final = _problem_response(
    "COLLECTION_NOT_FOUND: missing, not readable, or other tenant (one body)."
)
_PRECONDITION: Final = _problem_response(
    "PRECONDITION_REQUIRED (428) when If-Match is absent; PRECONDITION_FAILED (412) when it is "
    "malformed or stale."
)
_ARCHIVED: Final = _problem_response("COLLECTION_ARCHIVED: the collection is archived.")
_SHARING_FORBIDDEN: Final = _problem_response(
    "HTTP_ERROR: visibility TENANT needs a sharing role (DKMS_TENANT_VISIBILITY_REQUIRES_ROLE)."
)
_NOT_FOUND_MEMBERSHIP: Final = _problem_response(
    "COLLECTION_NOT_FOUND: the collection is missing, not manageable, or other tenant. "
    "DOCUMENT_NOT_FOUND: the document is missing or not readable by you (for detach, only "
    "when no membership row existed)."
)
_VALIDATION: Final = _problem_response("Validation failure, including a malformed cursor.")


# ----------------------------------------------------------------------- ETag helpers


def format_etag(revision: int) -> str:
    """The strong ETag for one row revision: ``"<revision>"``."""
    if revision < 1 or revision > _MAX_REVISION:
        raise ValueError("row revision out of range")
    return f'"{revision}"'


def parse_if_match(value: str | None) -> int:
    """Return the revision an ``If-Match`` header names.

    ``None`` (header absent) is 428. Anything that is not exactly one strong quoted decimal
    revision is 412 (malformed). The stale check is done later, under the row lock.
    """
    if value is None:
        raise ProblemError(ErrorCode.PRECONDITION_REQUIRED, _PRECONDITION_REQUIRED_DETAIL)
    match = _IF_MATCH_RE.fullmatch(value.strip())
    if match is None:
        raise ProblemError(ErrorCode.PRECONDITION_FAILED, _PRECONDITION_MALFORMED_DETAIL)
    revision = int(match.group(1))
    if revision > _MAX_REVISION:
        raise ProblemError(ErrorCode.PRECONDITION_FAILED, _PRECONDITION_MALFORMED_DETAIL)
    return revision


# ----------------------------------------------------------------------- helpers


async def _service(services: ServiceContainer) -> CollectionService:
    try:
        return await run_in_threadpool(services.collections)
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None


async def _call[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a service call off the loop and map its ``CollectionError`` to problem+json."""
    try:
        return await run_in_threadpool(partial(fn, *args, **kwargs))
    except CollectionError as exc:
        raise ProblemError(ErrorCode(exc.code), exc.detail, status=exc.status) from None


def _validated[M: BaseModel](model: type[M], **values: Any) -> M:
    try:
        return model.model_validate(values)
    except PydanticValidationError:
        raise ProblemError(ErrorCode.VALIDATION_ERROR, _VALIDATION_DETAIL) from None


def _cursor(token: str | None) -> tuple[Any, UUID] | None:
    if token is None:
        return None
    try:
        return decode_created_cursor(token)
    except DomainValidationError as exc:
        raise ProblemError(ErrorCode.VALIDATION_ERROR, exc.message) from None


def _collection_body(view: DomainCollectionView) -> CollectionView:
    return CollectionView.model_validate(view, from_attributes=True)


def _json_collection(
    view: DomainCollectionView, status_code: int, headers: dict[str, str] | None = None
) -> JSONResponse:
    out = {"ETag": format_etag(view.row_revision), **(headers or {})}
    return JSONResponse(
        content=_collection_body(view).model_dump(mode="json"),
        status_code=status_code,
        headers=out,
    )


def _no_content(revision: int) -> Response:
    return Response(status_code=204, headers={"ETag": format_etag(revision)})


_IdentityDep = Annotated[IdentityContext, Depends(get_identity)]
_ServicesDep = Annotated[ServiceContainer, Depends(get_services)]
_IfMatch = Annotated[str | None, Header(alias="If-Match", include_in_schema=False)]


# ----------------------------------------------------------------------- routes


@router.post(
    "/collections",
    tags=["collections"],
    status_code=201,
    response_model=None,
    responses={
        201: {"model": CollectionView},
        401: _UNAUTH,
        403: _SHARING_FORBIDDEN,
        422: _VALIDATION,
    },
    summary="Create a flat collection",
)
async def create_collection(
    body: CollectionCreate, identity: _IdentityDep, services: _ServicesDep
) -> JSONResponse:
    """Create a flat collection. It is `PRIVATE` unless `visibility` is `TENANT`, which may need a
    sharing role. The response carries the collection's `ETag`.
    """
    service = await _service(services)
    view = await _call(service.create, identity, body.to_domain())
    return _json_collection(view, 201, headers={"Location": f"/v1/collections/{view.id}"})


@router.get(
    "/collections",
    tags=["collections"],
    response_model=Page[CollectionView],
    responses={401: _UNAUTH, 422: _VALIDATION},
    summary="List ACTIVE collections you can read (cursor pagination, no counts)",
)
async def list_collections(
    identity: _IdentityDep,
    services: _ServicesDep,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
    context_type: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    context_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    context_system: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    scope: Annotated[CollectionListScope, Query()] = CollectionListScope.ALL,
) -> Page[CollectionView]:
    """List ACTIVE collections you can read, newest first. `scope` is `mine`, `shared` (TENANT
    collections owned by others) or `all`. `context_type` and `context_id` go together, and
    `context_system` needs both.
    """
    query = _validated(
        CollectionListQuery,
        limit=limit,
        cursor=cursor,
        context_type=context_type,
        context_id=context_id,
        context_system=context_system,
        scope=scope,
    )
    after = _cursor(query.cursor)
    context = (
        (query.context_type, query.context_id, query.context_system)
        if query.context_type is not None and query.context_id is not None
        else None
    )
    service = await _service(services)
    page: PageResult[DomainCollectionView] = await _call(
        service.list_collections,
        identity,
        status=CollectionStatus.ACTIVE,
        context=context,
        after=after,
        limit=query.limit,
        scope=query.scope,
    )
    next_cursor: str | None = None
    if page.has_more:
        last = page.items[-1]
        next_cursor = encode_created_cursor(last.created_at, last.id)
    return Page[CollectionView](
        items=[_collection_body(view) for view in page.items],
        next_cursor=next_cursor,
    )


@router.get(
    "/collections/{collection_id}",
    tags=["collections"],
    response_model=None,
    responses={200: {"model": CollectionView}, 401: _UNAUTH, 404: _NOT_READABLE},
    summary="Read one collection (any status) with its ETag",
)
async def get_collection(
    collection_id: UUID, identity: _IdentityDep, services: _ServicesDep
) -> JSONResponse:
    """Read one collection you can read, archived or not, with its `ETag`."""
    service = await _service(services)
    view = await _call(service.get, identity, collection_id)
    if view is None:
        raise ProblemError(ErrorCode.COLLECTION_NOT_FOUND, "Collection not found.")
    return _json_collection(view, 200)


@router.patch(
    "/collections/{collection_id}",
    tags=["collections"],
    response_model=None,
    responses={
        200: {"model": CollectionView},
        401: _UNAUTH,
        403: _SHARING_FORBIDDEN,
        404: _NOT_FOUND,
        409: _ARCHIVED,
        412: _PRECONDITION,
        422: _VALIDATION,
        428: _PRECONDITION,
    },
    openapi_extra={"parameters": [IF_MATCH_PARAMETER]},
    summary="Patch collection metadata (If-Match required)",
)
async def patch_collection(
    collection_id: UUID,
    body: CollectionPatch,
    identity: _IdentityDep,
    services: _ServicesDep,
    if_match: _IfMatch = None,
) -> JSONResponse:
    """Change collection metadata. Omitted fields stay, `null` clears a nullable one. Needs
    `If-Match` with the current ETag, and only the owner or a same-tenant admin may do it. A change
    with no effect keeps the same ETag.
    """
    expected = parse_if_match(if_match)
    service = await _service(services)
    view = await _call(
        service.update,
        identity,
        collection_id,
        expected_revision=expected,
        command=body.to_domain(),
    )
    return _json_collection(view, 200)


@router.delete(
    "/collections/{collection_id}",
    tags=["collections"],
    response_model=None,
    responses={
        204: {"description": "Archived now, or already archived at the current revision."},
        401: _UNAUTH,
        404: _NOT_FOUND,
        412: _PRECONDITION,
        428: _PRECONDITION,
    },
    openapi_extra={"parameters": [IF_MATCH_PARAMETER]},
    summary="Archive a collection (If-Match required; memberships are kept)",
)
async def archive_collection(
    collection_id: UUID,
    identity: _IdentityDep,
    services: _ServicesDep,
    if_match: _IfMatch = None,
) -> Response:
    """Archive a collection. Documents and memberships are kept. Needs `If-Match` with the current
    ETag.
    """
    expected = parse_if_match(if_match)
    service = await _service(services)
    revision = await _call(service.archive, identity, collection_id, expected_revision=expected)
    return _no_content(revision)


@router.post(
    "/collections/{collection_id}/documents",
    tags=["collections"],
    response_model=None,
    responses={
        200: {"model": MembershipView, "description": "Membership already existed (replay)."},
        201: {"model": MembershipView, "description": "Membership created."},
        401: _UNAUTH,
        404: _NOT_FOUND_MEMBERSHIP,
        409: _ARCHIVED,
        422: _VALIDATION,
    },
    summary="Attach a document to a collection (both resources authorized)",
)
async def attach_document(
    collection_id: UUID,
    body: AttachDocument,
    identity: _IdentityDep,
    services: _ServicesDep,
) -> JSONResponse:
    """Add a document to an ACTIVE collection. You must be able to manage the collection and read
    the document, so a TENANT document of another user can be added. Repeating the call returns 200.
    """
    service = await _service(services)
    record: MembershipRecord = await _call(
        service.attach, identity, collection_id, body.document_id
    )
    membership = MembershipView(
        collection_id=record.collection_id,
        document_id=record.document_id,
        added_at=record.added_at,
        created=record.created,
    )
    return JSONResponse(
        content=membership.model_dump(mode="json"),
        status_code=201 if record.created else 200,
    )


@router.delete(
    "/collections/{collection_id}/documents/{document_id}",
    tags=["collections"],
    response_model=None,
    responses={
        204: {"description": "Detached, or nothing to detach."},
        401: _UNAUTH,
        404: _NOT_FOUND_MEMBERSHIP,
    },
    summary="Detach a document (idempotent; document must be readable by you)",
)
async def detach_document(
    collection_id: UUID,
    document_id: UUID,
    identity: _IdentityDep,
    services: _ServicesDep,
) -> Response:
    """Remove a document from a collection you manage, even an archived one. Returns 204 also when
    there was nothing to remove, provided you can read the document.
    """
    service = await _service(services)
    await _call(service.detach, identity, collection_id, document_id)
    return Response(status_code=204)


@router.get(
    "/collections/{collection_id}/documents",
    tags=["collections"],
    response_model=Page[DocumentDetailView],
    responses={401: _UNAUTH, 404: _NOT_READABLE, 422: _VALIDATION},
    summary="Member documents you may read (cursor pagination, no counts)",
)
async def list_collection_documents(
    collection_id: UUID,
    identity: _IdentityDep,
    services: _ServicesDep,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Query(min_length=1, max_length=CURSOR_MAX_CHARS)] = None,
) -> Page[DocumentDetailView]:
    """List the member documents you may read, newest first. Members you may not read are left out
    without a count.
    """
    after = _cursor(cursor)
    service = await _service(services)
    page: PageResult[DocumentRecord] = await _call(
        service.list_members, identity, collection_id, after=after, limit=limit
    )
    next_cursor: str | None = None
    if page.has_more:
        last = page.items[-1].view
        next_cursor = encode_created_cursor(last.created_at, last.id)
    return Page[DocumentDetailView](
        items=[_document_view(record) for record in page.items],
        next_cursor=next_cursor,
    )
