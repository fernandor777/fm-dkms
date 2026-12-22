"""Document relation routes (S11-015c, design v0.3.0 section 5.2 and API table 6.2).

- ``GET /v1/documents/{id}/relations``: visible relations in both directions. Needs READ on the path
  document (404 otherwise). A relation whose other end the caller cannot read is absent.
- ``POST /v1/documents/{id}/relations``: create ``{target_document_id, relation_type,
  effective_date?}``. 201 with the new relation. Needs WRITE on the path document (the source) and
  READ on the target. No ``If-Match``: relations do not change the document's own revision.
- ``DELETE /v1/documents/{id}/relations?target_document_id=&relation_type=``: remove one relation.
  The identifiers are query parameters because no existing DELETE carries a body, and the path
  is fixed by the design. 204 when removed.

Failures a caller can trigger for a document they cannot read or write are the same
``DOCUMENT_NOT_FOUND`` body as a missing one (never 403). Errors: 409 duplicate (``HTTP_ERROR``),
422 self relation or invalid body (``VALIDATION_ERROR``), 404 ``NOT_FOUND`` for a missing relation.
Services run in the threadpool; routes never hold a transaction.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from dkms.api.dependencies import get_identity, get_services
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.schemas.relations import RelationCreate, RelationListView, RelationView
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.application.document_relation_service import (
    DocumentRelationError,
    DocumentRelationService,
    RelationRecord,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.relations import RelationType

__all__ = ["router"]

router = APIRouter()

_PROBLEM_CONTENT: Final[dict[str, Any]] = {
    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
}


def _problem_response(description: str) -> dict[str, Any]:
    return {"model": ProblemDetails, "description": description, "content": _PROBLEM_CONTENT}


_UNAUTH: Final = _problem_response("Identity headers missing or invalid.")
_NOT_FOUND: Final = _problem_response(
    "DOCUMENT_NOT_FOUND: the path document (or, for create and delete, the target) is missing, "
    "archived for writes, in another tenant, or not readable or writable by you. NOT_FOUND on "
    "delete: no relation of this type from the source to the target."
)
_VALIDATION: Final = _problem_response(
    "VALIDATION_ERROR: malformed body or query, or a document related to itself."
)
_DUPLICATE: Final = _problem_response("HTTP_ERROR (409): the same relation already exists.")


_IdentityDep = Annotated[IdentityContext, Depends(get_identity)]
_ServicesDep = Annotated[ServiceContainer, Depends(get_services)]


async def _service(services: ServiceContainer) -> DocumentRelationService:
    try:
        return await run_in_threadpool(services.document_relations)
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None


async def _call[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a relation service call off the loop and map its error to problem+json."""
    try:
        return await run_in_threadpool(partial(fn, *args, **kwargs))
    except DocumentRelationError as exc:
        raise ProblemError(ErrorCode(exc.code), exc.detail, status=exc.status) from None


def _view(record: RelationRecord) -> RelationView:
    return RelationView.from_record(record)


@router.get(
    "/documents/{document_id}/relations",
    tags=["relations"],
    response_model=None,
    responses={200: {"model": RelationListView}, 401: _UNAUTH, 404: _NOT_FOUND},
    summary="List the relations of a document you can read (hidden other ends are absent)",
)
async def list_document_relations(
    document_id: UUID,
    identity: _IdentityDep,
    services: _ServicesDep,
) -> JSONResponse:
    """List the relations of a document, in both directions. A relation whose other document you
    may not read is left out. Relations never grant access.
    """
    service = await _service(services)
    records = await _call(service.list_relations, identity, document_id)
    body = RelationListView(items=[_view(record) for record in records])
    return JSONResponse(content=body.model_dump(mode="json"), status_code=200)


@router.post(
    "/documents/{document_id}/relations",
    tags=["relations"],
    response_model=None,
    responses={
        201: {"model": RelationView, "description": "Relation created."},
        401: _UNAUTH,
        404: _NOT_FOUND,
        409: _DUPLICATE,
        422: _VALIDATION,
    },
    summary="Create a relation from this document to a target (write on source, read on target)",
)
async def add_document_relation(
    document_id: UUID,
    body: RelationCreate,
    identity: _IdentityDep,
    services: _ServicesDep,
) -> JSONResponse:
    """Relate this document (the source) to a target: `SUPERSEDES`, `AMENDS`, `REPEALS` or
    `RELATED`. You need write access to the source and read access to the target.
    """
    service = await _service(services)
    record = await _call(
        service.add,
        identity,
        document_id,
        target_document_id=body.target_document_id,
        relation_type=body.relation_type,
        effective_date=body.effective_date,
    )
    return JSONResponse(content=_view(record).model_dump(mode="json"), status_code=201)


@router.delete(
    "/documents/{document_id}/relations",
    tags=["relations"],
    response_model=None,
    responses={
        204: {"description": "Relation removed."},
        401: _UNAUTH,
        404: _NOT_FOUND,
        422: _VALIDATION,
    },
    summary="Remove one relation (write on source, read on target; target_document_id and "
    "relation_type as query parameters)",
)
async def remove_document_relation(
    document_id: UUID,
    identity: _IdentityDep,
    services: _ServicesDep,
    target_document_id: Annotated[UUID, Query()],
    relation_type: Annotated[RelationType, Query()],
) -> Response:
    """Remove one relation, named by the `target_document_id` and `relation_type` query
    parameters. You need write access to the source and read access to the target.
    """
    service = await _service(services)
    await _call(
        service.remove,
        identity,
        document_id,
        target_document_id=target_document_id,
        relation_type=relation_type,
    )
    return Response(status_code=204)
