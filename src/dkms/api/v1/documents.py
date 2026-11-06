"""Document upload routes (plan 7.1-7.3, MVP-012b).

``POST /v1/documents`` streams one multipart upload to a private temp directory, validates it
off the event loop, parses the ``metadata`` JSON into a command and hands the file to
``DocumentService.accept_initial_upload`` (also off the loop). The temp directory exists only
inside the ``receive_upload`` block, which stays open across the service call so ``local_path``
is still readable. No parser or model runs here.
"""

from __future__ import annotations

from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from dkms.api.dependencies import get_identity, get_services, get_settings
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.schemas.documents import CreateDocumentMetadata, UploadAccepted, UploadLinks
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.api.upload import (
    UploadClientDisconnected,
    parse_metadata_json,
    receive_upload,
    request_body_chunks,
    validate_received_upload,
)
from dkms.application.document_service import AcceptedUpload, validate_idempotency_key
from dkms.config import Settings
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain.identity import IdentityContext

router = APIRouter()

CLIENT_CLOSED_REQUEST: int = 499
IDEMPOTENT_REPLAYED_HEADER = "Idempotent-Replayed"

_PROBLEM_CONTENT: dict[str, Any] = {
    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
}


def _problem_response(description: str) -> dict[str, Any]:
    return {"model": ProblemDetails, "description": description, "content": _PROBLEM_CONTENT}


CREATE_DOCUMENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {
        "model": UploadAccepted,
        "description": (
            "Accepted. A replay with the same Idempotency-Key and request returns the same body "
            "and sets Idempotent-Replayed: true."
        ),
        "headers": {
            "Location": {
                "description": "/v1/documents/{document_id}",
                "schema": {"type": "string"},
            },
            IDEMPOTENT_REPLAYED_HEADER: {
                "description": "Present (true) only for replays.",
                "schema": {"type": "string"},
            },
        },
    },
    401: _problem_response("Identity headers missing or invalid."),
    404: _problem_response("A requested collection was not found or is not accessible."),
    409: _problem_response(
        "IDEMPOTENCY_KEY_REUSED (different request), UPLOAD_IN_PROGRESS (Retry-After set), "
        "or COLLECTION_ARCHIVED."
    ),
    413: _problem_response("Body, file, metadata or extracted-text limit exceeded."),
    415: _problem_response("Not multipart, or unsupported or mismatched file type."),
    422: _problem_response("Validation failure, malformed multipart, or invalid document."),
    500: _problem_response("Internal error, or the service is not configured."),
    503: _problem_response("Original storage is temporarily unavailable; retry with the same key."),
}


def _checked_idempotency_key(value: str) -> str:
    try:
        validate_idempotency_key(value)
    except DomainValidationError as exc:
        raise ProblemError(ErrorCode.VALIDATION_ERROR, exc.message) from None
    return value


def _accepted_response(accepted: AcceptedUpload) -> JSONResponse:
    document_id = str(accepted.document_id)
    body = UploadAccepted(
        document_id=accepted.document_id,
        version_id=accepted.version_id,
        version_number=accepted.version_number,
        job_id=accepted.job_id,
        index_status=accepted.index_status,
        links=UploadLinks(
            document=f"/v1/documents/{document_id}",
            processing=f"/v1/documents/{document_id}/processing",
        ),
    )
    headers = {"Location": f"/v1/documents/{document_id}"}
    if accepted.replayed:
        headers[IDEMPOTENT_REPLAYED_HEADER] = "true"
    return JSONResponse(
        content=body.model_dump(mode="json"),
        status_code=accepted.status_code,
        headers=headers,
    )


@router.post(
    "/documents",
    status_code=202,
    responses=CREATE_DOCUMENT_RESPONSES,
    summary="Accept an initial document upload",
    response_model=None,
)
async def create_document(
    request: Request,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    settings: Annotated[Settings, Depends(get_settings)],
    idempotency_key: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            description="1-128 printable ASCII characters, no spaces. Required.",
        ),
    ],
) -> Response:
    key = _checked_idempotency_key(idempotency_key)
    try:
        # Building the engine and object store may do blocking work: keep it off the loop.
        documents = await run_in_threadpool(services.documents)
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None

    try:
        async with receive_upload(
            request_body_chunks(request),
            content_type=request.headers.get("content-type"),
            settings=settings,
        ) as received:
            # Cheap checks first: metadata is validated before the file is parsed or checked.
            command = parse_metadata_json(
                received.metadata, CreateDocumentMetadata, settings
            ).to_domain()
            # The worker threads read local_path. The shield keeps this request from being
            # cancelled while they run, so the temp directory cannot be removed under them.
            with anyio.CancelScope(shield=True):
                upload = await run_in_threadpool(validate_received_upload, received, settings)
                accepted = await run_in_threadpool(
                    documents.accept_initial_upload, identity, command, upload, key
                )
    except UploadClientDisconnected:
        # The client is gone; temp files were already removed by receive_upload.
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    return _accepted_response(accepted)
