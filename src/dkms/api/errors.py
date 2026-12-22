"""RFC 9457-style problem+json errors, request IDs and exception handlers (MVP-003).

Responses use ``application/problem+json`` with fields ``type, title, status,
detail, code, request_id``. Details are sanitized: no tracebacks, SQL, object
keys, model paths, or submitted input values. Unexpected exceptions are logged
server-side only.
"""

from __future__ import annotations

import logging
import re
import uuid
from enum import StrEnum
from http import HTTPStatus
from typing import Any, Final

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dkms.api.response_headers import NO_STORE

logger = logging.getLogger("dkms.api")

PROBLEM_MEDIA_TYPE: Final = "application/problem+json"
REQUEST_ID_HEADER: Final = "X-Request-ID"
REQUEST_ID_SCOPE_KEY: Final = "dkms.request_id"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_LOC_CHARS = 64


class ErrorCode(StrEnum):
    """Stable machine-readable error codes (plan sections 7.1-7.3)."""

    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    UPLOAD_IN_PROGRESS = "UPLOAD_IN_PROGRESS"
    UPLOAD_KEY_ABANDONED = "UPLOAD_KEY_ABANDONED"
    COLLECTION_NOT_FOUND = "COLLECTION_NOT_FOUND"
    DOCUMENT_NOT_FOUND = "DOCUMENT_NOT_FOUND"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    COLLECTION_ARCHIVED = "COLLECTION_ARCHIVED"
    PRECONDITION_REQUIRED = "PRECONDITION_REQUIRED"
    PRECONDITION_FAILED = "PRECONDITION_FAILED"
    UNSUPPORTED_FILE_TYPE = "UNSUPPORTED_FILE_TYPE"
    UPLOAD_LIMIT_EXCEEDED = "UPLOAD_LIMIT_EXCEEDED"
    INVALID_DOCUMENT = "INVALID_DOCUMENT"
    INDEX_NOT_READY = "INDEX_NOT_READY"
    REINDEX_ALREADY_RUNNING = "REINDEX_ALREADY_RUNNING"
    EMBEDDING_UNAVAILABLE = "EMBEDDING_UNAVAILABLE"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    NOT_FOUND = "NOT_FOUND"
    HTTP_ERROR = "HTTP_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


DEFAULT_STATUS: Final[dict[ErrorCode, int]] = {
    ErrorCode.IDEMPOTENCY_KEY_REUSED: 409,
    ErrorCode.UPLOAD_IN_PROGRESS: 409,
    ErrorCode.UPLOAD_KEY_ABANDONED: 409,
    ErrorCode.COLLECTION_NOT_FOUND: 404,
    ErrorCode.DOCUMENT_NOT_FOUND: 404,
    ErrorCode.VERSION_CONFLICT: 409,
    ErrorCode.COLLECTION_ARCHIVED: 409,
    ErrorCode.PRECONDITION_REQUIRED: 428,
    ErrorCode.PRECONDITION_FAILED: 412,
    ErrorCode.UNSUPPORTED_FILE_TYPE: 415,
    ErrorCode.UPLOAD_LIMIT_EXCEEDED: 413,
    ErrorCode.INVALID_DOCUMENT: 422,
    ErrorCode.INDEX_NOT_READY: 409,
    ErrorCode.REINDEX_ALREADY_RUNNING: 409,
    ErrorCode.EMBEDDING_UNAVAILABLE: 503,
    ErrorCode.STORAGE_UNAVAILABLE: 503,
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.HTTP_ERROR: 400,
    ErrorCode.INTERNAL_ERROR: 500,
}

_GENERIC_DETAIL: Final[dict[ErrorCode, str]] = {
    ErrorCode.VALIDATION_ERROR: "The request failed validation.",
    ErrorCode.UNAUTHENTICATED: "Authentication is required.",
    ErrorCode.NOT_FOUND: "The requested resource was not found.",
    ErrorCode.INTERNAL_ERROR: (
        "An internal error occurred. Contact the operator with the request_id."
    ),
}


class FieldError(BaseModel):
    """One validation failure: where it happened and a safe message (no input values)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    loc: list[str | int]
    """Path to the invalid field."""
    msg: str
    """What is wrong. Never contains the submitted value."""
    type: str
    """Kind of validation failure."""


class ProblemDetails(BaseModel):
    """Body of an ``application/problem+json`` response."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    type: str = "about:blank"
    """Problem type URI."""
    title: str
    """Short summary of the status."""
    status: int
    """HTTP status code."""
    detail: str
    """Safe explanation."""
    code: ErrorCode
    """Stable machine-readable error code."""
    request_id: str
    """Same value as the X-Request-ID response header."""
    errors: list[FieldError] | None = Field(default=None)
    """Field errors of a validation failure."""


class ProblemError(Exception):
    """Domain/API error rendered as problem+json. ``detail`` must be sanitized."""

    def __init__(
        self,
        code: ErrorCode,
        detail: str | None = None,
        *,
        status: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.status = status if status is not None else DEFAULT_STATUS[code]
        self.detail = detail if detail is not None else _GENERIC_DETAIL.get(code, code.value)
        self.headers = headers


class ProblemJSONResponse(JSONResponse):
    media_type = PROBLEM_MEDIA_TYPE


def get_request_id(scope: Scope) -> str:
    value = scope.get(REQUEST_ID_SCOPE_KEY)
    return value if isinstance(value, str) else str(uuid.uuid4())


def _problem_response(
    request: Request,
    *,
    code: ErrorCode,
    status: int,
    detail: str,
    errors: list[FieldError] | None = None,
    headers: dict[str, str] | None = None,
) -> ProblemJSONResponse:
    request_id = get_request_id(request.scope)
    try:
        title = HTTPStatus(status).phrase
    except ValueError:
        title = "Error"
    body = ProblemDetails(
        title=title,
        status=status,
        detail=detail,
        code=code,
        request_id=request_id,
        errors=errors,
    )
    out_headers = dict(headers or {})
    out_headers[REQUEST_ID_HEADER] = request_id
    # S11-016c (F-20): every problem body is JSON. A 500 is written by the outermost error
    # middleware, so the header is set here, not only by the /v1 middleware.
    out_headers.setdefault("Cache-Control", NO_STORE)
    return ProblemJSONResponse(
        content=body.model_dump(mode="json", exclude_none=True),
        status_code=status,
        headers=out_headers,
    )


async def handle_problem_error(request: Request, exc: Exception) -> ProblemJSONResponse:
    assert isinstance(exc, ProblemError)
    return _problem_response(
        request,
        code=exc.code,
        status=exc.status,
        detail=exc.detail,
        headers=exc.headers,
    )


def _safe_loc(loc: tuple[Any, ...]) -> list[str | int]:
    out: list[str | int] = []
    for part in loc:
        if isinstance(part, int):
            out.append(part)
        else:
            out.append(str(part)[:_MAX_LOC_CHARS])
    return out


async def handle_request_validation_error(request: Request, exc: Exception) -> ProblemJSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = [
        FieldError(
            loc=_safe_loc(tuple(err.get("loc", ()))),
            msg=str(err.get("msg", "invalid")),
            type=str(err.get("type", "value_error")),
        )
        for err in exc.errors()
    ]
    return _problem_response(
        request,
        code=ErrorCode.VALIDATION_ERROR,
        status=422,
        detail=_GENERIC_DETAIL[ErrorCode.VALIDATION_ERROR],
        errors=errors,
    )


async def handle_http_exception(request: Request, exc: Exception) -> ProblemJSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    status = exc.status_code
    if status == 401:
        code = ErrorCode.UNAUTHENTICATED
    elif status == 404:
        code = ErrorCode.NOT_FOUND
    else:
        code = ErrorCode.HTTP_ERROR
    if status >= 500:
        detail = _GENERIC_DETAIL[ErrorCode.INTERNAL_ERROR]
    elif isinstance(exc.detail, str) and exc.detail:
        detail = exc.detail
    else:
        detail = _GENERIC_DETAIL.get(code, "The request failed.")
    return _problem_response(
        request,
        code=code,
        status=status,
        detail=detail,
        headers=dict(exc.headers or {}),
    )


async def handle_unexpected_exception(request: Request, exc: Exception) -> ProblemJSONResponse:
    request_id = get_request_id(request.scope)
    # Server-side log only; the response never carries the traceback.
    logger.error(
        "unhandled exception request_id=%s type=%s",
        request_id,
        type(exc).__name__,
        exc_info=exc,
    )
    return _problem_response(
        request,
        code=ErrorCode.INTERNAL_ERROR,
        status=500,
        detail=_GENERIC_DETAIL[ErrorCode.INTERNAL_ERROR],
    )


async def handle_upload_error(request: Request, exc: Exception) -> ProblemJSONResponse:
    """Map the application-level ``UploadError`` to the same problem+json shape.

    ``UploadError.code`` must equal an ``ErrorCode`` value; anything else is an internal error
    so that an unknown code can never leak to clients. A status outside 400..599 is replaced by
    the code's default status.
    """
    # Imported at call time: the upload package imports this module, and it must not load the
    # application/DB layer on import (tests/unit/test_upload_receiver.py checks this).
    from dkms.application.document_service import UploadError

    internal = _problem_response(
        request,
        code=ErrorCode.INTERNAL_ERROR,
        status=500,
        detail=_GENERIC_DETAIL[ErrorCode.INTERNAL_ERROR],
    )
    if not isinstance(exc, UploadError):
        logger.error("unexpected exception routed to upload handler type=%s", type(exc).__name__)
        return internal
    try:
        code = ErrorCode(exc.code)
    except ValueError:
        return internal
    status = exc.status if 400 <= exc.status <= 599 else DEFAULT_STATUS[code]
    return _problem_response(
        request,
        code=code,
        status=status,
        detail=exc.detail,
        headers=exc.headers,
    )


def install_problem_handlers(app: FastAPI) -> None:
    from dkms.application.document_service import UploadError

    app.add_exception_handler(ProblemError, handle_problem_error)
    app.add_exception_handler(UploadError, handle_upload_error)
    app.add_exception_handler(RequestValidationError, handle_request_validation_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_exception)
    app.add_exception_handler(Exception, handle_unexpected_exception)


class RequestIdMiddleware:
    """Pure ASGI middleware: accept a sane incoming X-Request-ID or generate a UUID4.

    The ID is stored in ``scope`` (so exception handlers can read it) and echoed
    on every HTTP response.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope) or str(uuid.uuid4())
        scope[REQUEST_ID_SCOPE_KEY] = request_id

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                name = REQUEST_ID_HEADER.lower().encode("latin-1")
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != name]
                headers.append((name, request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_request_id)


def _incoming_request_id(scope: Scope) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == b"x-request-id":
            candidate = value.decode("latin-1")
            return candidate if _SAFE_REQUEST_ID.fullmatch(candidate) else None
    return None


def install_request_id_middleware(app: FastAPI) -> None:
    app.add_middleware(RequestIdMiddleware)
