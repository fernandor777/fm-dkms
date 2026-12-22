"""Document upload routes (plan 7.1-7.3, MVP-012b).

``POST /v1/documents`` streams one multipart upload to a private temp directory, validates it
off the event loop, parses the ``metadata`` JSON into a command and hands the file to
``DocumentService.accept_initial_upload`` (also off the loop). The temp directory exists only
inside the ``receive_upload`` block, which stays open across the service call so ``local_path``
is still readable. No parser or model runs here.

``PATCH /v1/documents/{id}`` (S11-011c) changes ``visibility`` (PRIVATE or TENANT) and, since
S11-015c, ``valid_from`` and ``valid_to`` (ISO dates; null clears). ``If-Match`` is the document's
``row_revision`` as a strong ETag, required, with the same 428/412 rules as the collection routes.
The response is the document view with the new ETag.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Annotated, Any
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from dkms.api.dependencies import get_identity, get_services, get_settings
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.openapi import CONTENT_DIGEST_PARAMETER, IF_MATCH_PARAMETER
from dkms.api.schemas.documents import (
    CreateDocumentMetadata,
    DocumentDetailView,
    DocumentVisibilityPatch,
    UploadAccepted,
)
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.api.upload import (
    UploadClientDisconnected,
    parse_content_digest_sha256,
    parse_metadata_json,
    receive_upload,
    request_body_chunks,
    validate_received_upload,
)
from dkms.api.v1._upload_common import (
    CLIENT_CLOSED_REQUEST,
    IDEMPOTENT_REPLAYED_HEADER,
    accepted_response,
    checked_idempotency_key,
    reject_upload,
)
from dkms.api.v1.collections import format_etag, parse_if_match
from dkms.api.v1.reads import _document_view
from dkms.application.document_visibility_service import (
    DocumentVisibilityError,
    DocumentVisibilityService,
)
from dkms.application.upload_protocol import UploadError
from dkms.config import Settings
from dkms.domain.identity import IdentityContext

router = APIRouter()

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
    403: _problem_response(
        "HTTP_ERROR: visibility TENANT needs a sharing role (DKMS_TENANT_VISIBILITY_REQUIRES_ROLE)."
    ),
    404: _problem_response("A requested collection was not found or is not accessible."),
    409: _problem_response(
        "IDEMPOTENCY_KEY_REUSED (different request), UPLOAD_IN_PROGRESS (Retry-After set), "
        "UPLOAD_KEY_ABANDONED (use a new Idempotency-Key), or COLLECTION_ARCHIVED."
    ),
    413: _problem_response("Body, file, metadata or extracted-text limit exceeded."),
    415: _problem_response("Not multipart, or unsupported or mismatched file type."),
    422: _problem_response("Validation failure, malformed multipart, or invalid document."),
    500: _problem_response("Internal error, or the service is not configured."),
    503: _problem_response("Original storage is temporarily unavailable; retry with the same key."),
}


@router.post(
    "/documents",
    tags=["documents"],
    status_code=202,
    responses=CREATE_DOCUMENT_RESPONSES,
    summary="Accept an initial document upload",
    openapi_extra={"parameters": [CONTENT_DIGEST_PARAMETER]},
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
    """Upload a new document. The original is stored and an indexing job is queued; parsing and
    embedding happen later in the worker.

    Send `multipart/form-data` with two parts, `file` (`.txt`, `.md`, `.pdf` or `.docx`) and
    `metadata` (JSON). `Idempotency-Key` is required: a retry with the same key and request returns
    the original result.
    """
    try:
        key = checked_idempotency_key(idempotency_key)
        # Read from the raw header, not declared as a parameter, so the OpenAPI document does not
        # change (S11-013c). A malformed sha-256 member is a 422 before any work is done.
        claimed_sha256 = parse_content_digest_sha256(request.headers.get("content-digest"))
        try:
            # Building the engine and object store may do blocking work: keep it off the loop.
            documents = await run_in_threadpool(services.documents)
        except ServicesNotConfiguredError:
            raise ProblemError(ErrorCode.INTERNAL_ERROR) from None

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
                    documents.accept_initial_upload, identity, command, upload, key, claimed_sha256
                )
    except UploadClientDisconnected:
        # The client is gone; temp files were already removed by receive_upload.
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except (ProblemError, UploadError) as exc:
        # Count and audit the rejection (short transaction), then return the same error.
        await reject_upload(services, identity, exc)
        raise
    return accepted_response(accepted)


# ----------------------------------------------------------------------- visibility (S11-011c)

# Hidden from the generated parameters (include_in_schema=False): the header is documented as
# required in openapi_extra below. A required Header would make FastAPI answer a missing header
# with its own 422; the handler must keep answering 428 PRECONDITION_REQUIRED.
_IfMatch = Annotated[str | None, Header(alias="If-Match", include_in_schema=False)]


async def _visibility_service(services: ServiceContainer) -> DocumentVisibilityService:
    try:
        return await run_in_threadpool(services.document_visibility)
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None


async def _call_visibility[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run the visibility service off the loop and map its error to problem+json."""
    try:
        return await run_in_threadpool(partial(fn, *args, **kwargs))
    except DocumentVisibilityError as exc:
        raise ProblemError(ErrorCode(exc.code), exc.detail, status=exc.status) from None


@router.patch(
    "/documents/{document_id}",
    tags=["documents"],
    response_model=None,
    responses={
        200: {
            "model": DocumentDetailView,
            "description": "Visibility set, or already equal. ETag is the new row revision.",
        },
        401: _problem_response("Identity headers missing or invalid."),
        403: _problem_response(
            "HTTP_ERROR: visibility TENANT needs a sharing role "
            "(DKMS_TENANT_VISIBILITY_REQUIRES_ROLE)."
        ),
        404: _problem_response(
            "DOCUMENT_NOT_FOUND: missing, archived, other tenant, or not writable by you "
            "(only the owner or a same-tenant admin may change visibility)."
        ),
        412: _problem_response(
            "PRECONDITION_FAILED: If-Match is malformed or not the current ETag."
        ),
        422: _problem_response(
            "VALIDATION_ERROR: the body is empty, visibility is null or not PRIVATE/TENANT, a date "
            "is not YYYY-MM-DD, or valid_to is before valid_from (after applying the patch)."
        ),
        428: _problem_response("PRECONDITION_REQUIRED: If-Match is absent."),
    },
    openapi_extra={"parameters": [IF_MATCH_PARAMETER]},
    summary="Patch document visibility and validity dates (If-Match required; owner or admin)",
)
async def patch_document_visibility(
    document_id: UUID,
    body: DocumentVisibilityPatch,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
    if_match: _IfMatch = None,
) -> JSONResponse:
    """Change a document's visibility or legal validity dates. Send at least one field; an explicit
    `null` clears a date.

    `If-Match` must carry the current ETag, which is `"<row_revision>"`. Only the owner or a
    same-tenant admin may do this; anyone else gets 404. Setting `TENANT` may need a sharing role.
    """
    expected = parse_if_match(if_match)
    service = await _visibility_service(services)
    record = await _call_visibility(
        service.update,
        identity,
        document_id,
        expected_revision=expected,
        command=body.to_domain(),
    )
    view = _document_view(record)
    return JSONResponse(
        content=view.model_dump(mode="json"),
        status_code=200,
        headers={"ETag": format_etag(view.row_revision)},
    )
