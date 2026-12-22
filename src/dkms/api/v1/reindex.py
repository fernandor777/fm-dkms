"""Reindex route (plan 7.1, MVP-023b): ``POST /v1/documents/{id}/versions/{vid}/reindex``.

Body: JSON ``{}`` only (``ReindexRequest``; any field is 422). No ``Idempotency-Key``: each accepted
request is a new job, and a second request while one is active is 409 ``REINDEX_ALREADY_RUNNING``.
The service runs off the event loop and holds one short transaction (see
``dkms.application.reindex_service``). Authorization is the write predicate: a read-only caller, a
foreign tenant and a missing or archived document are the uniform 404 ``DOCUMENT_NOT_FOUND``.
"""

from __future__ import annotations

from functools import partial
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from dkms.api.dependencies import get_identity, get_services
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.schemas.processing import ReindexAccepted, ReindexLinks, ReindexRequest
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.application.reindex_service import ReindexError, ReindexResult
from dkms.domain.identity import IdentityContext
from dkms.domain.jobs import JobKind, JobStatus

__all__ = ["router"]

router = APIRouter()

_PROBLEM_CONTENT: dict[str, Any] = {
    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
}


def _problem_response(description: str) -> dict[str, Any]:
    return {"model": ProblemDetails, "description": description, "content": _PROBLEM_CONTENT}


REINDEX_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {
        "model": ReindexAccepted,
        "description": (
            "Accepted. One PENDING REINDEX_VERSION job is queued for the current pipeline. The "
            "version and its searchable generation are unchanged until the job publishes."
        ),
        "headers": {
            "Location": {
                "description": "/v1/documents/{document_id}/processing",
                "schema": {"type": "string"},
            },
        },
    },
    401: _problem_response("Identity headers missing or invalid."),
    404: _problem_response(
        "DOCUMENT_NOT_FOUND: the document or version is missing, not writable by the caller, "
        "archived, or the version does not belong to the document. The same body in every case."
    ),
    409: _problem_response(
        "REINDEX_ALREADY_RUNNING: a PENDING, LEASED or RETRY_WAIT job is already active for "
        "this version."
    ),
    422: _problem_response("Validation failure: the body is not exactly {}."),
    500: _problem_response("Internal error, or the service is not configured."),
}


def _accepted(result: ReindexResult) -> JSONResponse:
    processing = f"/v1/documents/{result.document_id}/processing"
    body = ReindexAccepted(
        job_id=result.job_id,
        document_id=result.document_id,
        version_id=result.version_id,
        kind=JobKind.REINDEX_VERSION,
        status=JobStatus.PENDING,
        links=ReindexLinks(processing=processing),
    )
    return JSONResponse(
        content=body.model_dump(mode="json"),
        status_code=202,
        headers={"Location": processing},
    )


@router.post(
    "/documents/{document_id}/versions/{version_id}/reindex",
    tags=["processing"],
    status_code=202,
    responses=REINDEX_RESPONSES,
    summary="Queue a reindex of one existing version (no new version is created)",
    response_model=None,
)
async def reindex_version(
    document_id: UUID,
    version_id: UUID,
    body: ReindexRequest,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
) -> JSONResponse:
    """Queue a reindex of one existing version with the current pipeline; no version is created. The
    body is `{}`. Only the owner or a same-tenant admin may do this. 409 while another job for the
    version is pending, running or waiting to retry. The version stays searchable meanwhile.
    """
    del body  # validated by the model: exactly {}
    try:
        reindex = await run_in_threadpool(services.reindex)
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None
    try:
        result = await run_in_threadpool(
            partial(reindex.request_reindex, identity, document_id, version_id)
        )
    except ReindexError as exc:
        raise ProblemError(ErrorCode(exc.code), exc.detail, status=exc.status) from None
    return _accepted(result)
