"""Pure ASGI request-body limit for upload routes (MVP-011, plan 7.2).

The middleware counts the body bytes the server actually hands to the application, so chunked
requests without ``Content-Length`` are bounded too. It never buffers the body:

- A declared ``Content-Length`` above the limit is answered with 413 before the application runs.
- Otherwise the ``receive`` callable is wrapped. The first chunk that would exceed the limit is
  not forwarded; the application instead sees ``http.disconnect``, so streaming readers stop.
  Any response the application produces after the trip is suppressed and replaced by the 413
  problem response.

The byte budget is ``max_upload_bytes + metadata_max_bytes + upload_multipart_overhead_bytes``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dkms.api.errors import (
    PROBLEM_MEDIA_TYPE,
    REQUEST_ID_HEADER,
    ErrorCode,
    ProblemDetails,
    get_request_id,
)
from dkms.config import Settings

__all__ = [
    "BodyLimitMiddleware",
    "RouteMatcher",
    "is_upload_route",
    "upload_max_body_bytes",
]

logger = logging.getLogger("dkms.api.upload")

RouteMatcher = Callable[[str, str], bool]

_UUID: Final = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
# POST /v1/documents and POST /v1/documents/{document_id}/versions (plan 7.1). A trailing
# slash is treated as the same route so it cannot bypass the cap. Look-alike paths (a
# non-UUID id, or extra segments) do not match. Matching uses the decoded ASGI path.
UPLOAD_ROUTE_PATTERNS: Final = (
    re.compile(r"/v1/documents/?"),
    re.compile(rf"/v1/documents/{_UUID}/versions/?"),
)
_LIMIT_DETAIL: Final = "The upload exceeds the configured size limit."


def is_upload_route(method: str, path: str) -> bool:
    """True for the POST routes that accept multipart uploads."""
    if method.upper() != "POST":
        return False
    return any(pattern.fullmatch(path) is not None for pattern in UPLOAD_ROUTE_PATTERNS)


def upload_max_body_bytes(settings: Settings) -> int:
    """Total multipart body budget: file cap + metadata cap + framing allowance."""
    return (
        settings.max_upload_bytes
        + settings.metadata_max_bytes
        + settings.upload_multipart_overhead_bytes
    )


@dataclass
class _LimitState:
    received: int = 0
    tripped: bool = False
    response_started: bool = False


class BodyLimitMiddleware:
    """Pure ASGI middleware enforcing a received-bytes cap on matching routes."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int,
        route_matcher: RouteMatcher = is_upload_route,
    ) -> None:
        if max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.route_matcher = route_matcher

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.route_matcher(scope["method"], scope["path"]):
            await self.app(scope, receive, send)
            return

        declared = _declared_content_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            _log_trip(scope, self.max_body_bytes, "declared")
            await _send_limit_exceeded(scope, send)
            return

        state = _LimitState()

        async def limited_receive() -> Message:
            if state.tripped:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                state.received += len(message.get("body", b""))
                if state.received > self.max_body_bytes:
                    state.tripped = True
                    _log_trip(scope, self.max_body_bytes, "received")
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if state.tripped and not state.response_started:
                # The application's reaction to the cut-off body is replaced by the 413.
                return
            if message["type"] == "http.response.start":
                state.response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if state.tripped and not state.response_started:
                await _send_limit_exceeded(scope, send)
                return
            raise
        if state.tripped and not state.response_started:
            await _send_limit_exceeded(scope, send)


def _log_trip(scope: Scope, max_body_bytes: int, reason: str) -> None:
    # Operational signal only: no path, headers, filename or body content is logged.
    logger.warning(
        "upload body limit exceeded request_id=%s limit_bytes=%d reason=%s",
        get_request_id(scope),
        max_body_bytes,
        reason,
    )


def _declared_content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                return int(value.decode("latin-1"))
            except ValueError:
                return None
    return None


async def _send_limit_exceeded(scope: Scope, send: Send) -> None:
    body = ProblemDetails(
        title="Payload Too Large",
        status=413,
        detail=_LIMIT_DETAIL,
        code=ErrorCode.UPLOAD_LIMIT_EXCEEDED,
        request_id=get_request_id(scope),
    )
    payload = json.dumps(body.model_dump(mode="json", exclude_none=True)).encode("utf-8")
    headers = [
        (b"content-type", PROBLEM_MEDIA_TYPE.encode("latin-1")),
        (b"content-length", str(len(payload)).encode("latin-1")),
        (REQUEST_ID_HEADER.lower().encode("latin-1"), body.request_id.encode("latin-1")),
    ]
    await send({"type": "http.response.start", "status": 413, "headers": headers})
    await send({"type": "http.response.body", "body": payload, "more_body": False})
