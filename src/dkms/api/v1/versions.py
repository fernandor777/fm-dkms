"""Version append route (plan 7.1-7.3, MVP-013): ``POST /v1/documents/{document_id}/versions``.

Same handling as ``POST /v1/documents``: one multipart upload is streamed to a private temp
directory, the ``metadata`` JSON is parsed into a ``NewVersionCommand`` before the file is
validated, and ``VersionService.append_version`` runs off the event loop. The temp directory lives
inside the ``receive_upload`` block, which stays open across the service call. The path
``document_id`` must be a UUID (422 otherwise). No parser or model runs here.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

from dkms.api.dependencies import get_identity, get_services, get_settings
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.openapi import CONTENT_DIGEST_PARAMETER
from dkms.api.schemas.documents import NewVersionMetadata, UploadAccepted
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
    accepted_response,
    checked_idempotency_key,
    reject_upload,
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


APPEND_VERSION_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {
        "model": UploadAccepted,
        "description": (
            "Accepted. A new immutable version is current and its indexing job is queued. A "
            "replay with the same Idempotency-Key and request returns the same body and sets "
            "Idempotent-Replayed: true."
        ),
        "headers": {
            "Location": {
                "description": "/v1/documents/{document_id}",
                "schema": {"type": "string"},
            },
            "Idempotent-Replayed": {
                "description": "Present (true) only for replays.",
                "schema": {"type": "string"},
            },
        },
    },
    401: _problem_response("Identity headers missing or invalid."),
    404: _problem_response(
        "DOCUMENT_NOT_FOUND: the document is missing, not accessible, not writable or archived. "
        "The same body is returned in every such case."
    ),
    409: _problem_response(
        "VERSION_CONFLICT (expected_current_version_id is not the current version), "
        "IDEMPOTENCY_KEY_REUSED (different request), UPLOAD_IN_PROGRESS (Retry-After set), "
        "or UPLOAD_KEY_ABANDONED (use a new Idempotency-Key)."
    ),
    413: _problem_response("Body, file or metadata limit exceeded."),
    415: _problem_response("Not multipart, or unsupported or mismatched file type."),
    422: _problem_response("Validation failure, malformed multipart, or invalid document."),
    500: _problem_response("Internal error, or the service is not configured."),
    503: _problem_response("Original storage is temporarily unavailable; retry with the same key."),
}


@router.post(
    "/documents/{document_id}/versions",
    tags=["versions"],
    status_code=202,
    responses=APPEND_VERSION_RESPONSES,
    summary="Append an immutable version to a document",
    openapi_extra={"parameters": [CONTENT_DIGEST_PARAMETER]},
    response_model=None,
)
async def append_version(
    request: Request,
    document_id: UUID,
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
    """Append an immutable version to a document and queue its indexing. The previous searchable
    version keeps serving until the new one is indexed.

    Send `multipart/form-data` with `file` and `metadata`. `expected_current_version_id` in the
    metadata must name the current version, otherwise 409. `Idempotency-Key` is required.
    """
    try:
        key = checked_idempotency_key(idempotency_key)
        # Raw header, as in POST /v1/documents (S11-013c): the OpenAPI document is unchanged.
        claimed_sha256 = parse_content_digest_sha256(request.headers.get("content-digest"))
        try:
            # Building the engine and object store may do blocking work: keep it off the loop.
            versions = await run_in_threadpool(services.versions)
        except ServicesNotConfiguredError:
            raise ProblemError(ErrorCode.INTERNAL_ERROR) from None
        # Authorize the target before the body is read: an unwritable or missing document is the
        # uniform 404 without spooling a (possibly huge) upload to disk. A COMMITTED replay of this
        # key is let through here and re-checked by the replay itself.
        await run_in_threadpool(versions.authorize_target, identity, document_id, key)

        async with receive_upload(
            request_body_chunks(request),
            content_type=request.headers.get("content-type"),
            settings=settings,
        ) as received:
            # Cheap checks first: metadata is validated before the file is parsed or checked.
            command = parse_metadata_json(
                received.metadata, NewVersionMetadata, settings
            ).to_domain()
            # The worker threads read local_path. The shield keeps this request from being
            # cancelled while they run, so the temp directory cannot be removed under them.
            with anyio.CancelScope(shield=True):
                upload = await run_in_threadpool(validate_received_upload, received, settings)
                accepted = await run_in_threadpool(
                    versions.append_version,
                    identity,
                    document_id,
                    command,
                    upload,
                    key,
                    claimed_sha256,
                )
    except UploadClientDisconnected:
        # The client is gone; temp files were already removed by receive_upload.
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except (ProblemError, UploadError) as exc:
        # Count and audit the rejection (short transaction), then return the same error.
        await reject_upload(services, identity, exc)
        raise
    return accepted_response(accepted)
