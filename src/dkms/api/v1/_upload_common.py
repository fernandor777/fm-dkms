"""Helpers shared by the upload routes (MVP-012b, MVP-013): key check, 202 body, client close.

Both ``POST /v1/documents`` and ``POST /v1/documents/{document_id}/versions`` import from here, so
neither route imports the other.
"""

from __future__ import annotations

from typing import Final

from fastapi.responses import JSONResponse

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.schemas.documents import UploadAccepted, UploadLinks
from dkms.application.upload_protocol import AcceptedUpload, validate_idempotency_key
from dkms.domain import ValidationError as DomainValidationError

CLIENT_CLOSED_REQUEST: Final = 499
IDEMPOTENT_REPLAYED_HEADER: Final = "Idempotent-Replayed"


def checked_idempotency_key(value: str) -> str:
    try:
        validate_idempotency_key(value)
    except DomainValidationError as exc:
        raise ProblemError(ErrorCode.VALIDATION_ERROR, exc.message) from None
    return value


def accepted_response(accepted: AcceptedUpload) -> JSONResponse:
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
