"""Helpers shared by the upload routes (MVP-012b, MVP-013): key check, 202 body, client close.

Both ``POST /v1/documents`` and ``POST /v1/documents/{document_id}/versions`` import from here, so
neither route imports the other.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.schemas.documents import UploadAccepted, UploadLinks
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.application.audit_recorder import classify_upload_rejection
from dkms.application.upload_protocol import AcceptedUpload, UploadError, validate_idempotency_key
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain.identity import IdentityContext
from dkms.telemetry.metrics import UPLOAD_FAILURES_TOTAL

logger = logging.getLogger("dkms.api.uploads")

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


async def reject_upload(
    services: ServiceContainer,
    identity: IdentityContext,
    exc: ProblemError | UploadError,
) -> None:
    """Count and audit one rejected upload request. The caller re-raises the original error.

    Counts ``dkms_upload_failures_total`` for failures (not denials). Writes UPLOAD_REJECTED in its
    own short transaction with the error code as the only metadata. Never raises: an audit failure
    is logged and the rejection response is unchanged.
    """
    code = str(exc.code)
    outcome, reason = classify_upload_rejection(code, int(exc.status))
    if reason is not None:
        UPLOAD_FAILURES_TOTAL.inc({"reason": reason})
    try:
        recorder = await run_in_threadpool(services.audit_recorder)
    except ServicesNotConfiguredError:
        logger.warning("upload rejection not audited: services not configured")
        return
    except Exception as audit_exc:
        logger.error("upload rejection audit unavailable error=%s", type(audit_exc).__name__)
        return
    await run_in_threadpool(
        partial(recorder.record_upload_rejected, identity, code=code, outcome=outcome)
    )
