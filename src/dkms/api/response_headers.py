"""Cache header for JSON responses under /v1 (S11-016c, F-20).

Document titles, metadata, search results and processing state travel in JSON bodies. Every JSON
response under ``/v1`` (success or problem) carries ``Cache-Control: private, no-store``, so that
browsers and shared proxies keep none of it. The original download already sets this value and
keeps its own header. The check is one ASGI middleware, not a copy per route. Exception responses
built by :func:`dkms.api.errors._problem_response` set the same value directly, because a 500 is
written by Starlette's outermost error middleware and never passes through this one.
"""

from __future__ import annotations

from typing import Final

from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["NO_STORE", "CacheControlMiddleware", "install_cache_control_middleware"]

NO_STORE: Final = "private, no-store"
_CACHE_CONTROL: Final = b"cache-control"
_CONTENT_TYPE: Final = b"content-type"
_JSON_TYPES: Final = frozenset({b"application/json", b"application/problem+json"})


class CacheControlMiddleware:
    """Pure ASGI middleware: adds ``Cache-Control: private, no-store`` to JSON responses under /v1.

    A response that already sets ``Cache-Control`` is left unchanged. Other paths and non-JSON
    bodies are not touched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_v1(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        async def send_with_cache_control(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if _is_json_without_cache_control(headers):
                    headers.append((_CACHE_CONTROL, NO_STORE.encode("latin-1")))
                    message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_cache_control)


def _is_v1(path: str) -> bool:
    return path == "/v1" or path.startswith("/v1/")


def _is_json_without_cache_control(headers: list[tuple[bytes, bytes]]) -> bool:
    content_type: bytes | None = None
    for name, value in headers:
        lowered = name.lower()
        if lowered == _CACHE_CONTROL:
            return False
        if lowered == _CONTENT_TYPE:
            content_type = value.split(b";", 1)[0].strip().lower()
    return content_type in _JSON_TYPES


def install_cache_control_middleware(app: FastAPI) -> None:
    """Register :class:`CacheControlMiddleware` on a FastAPI application."""
    app.add_middleware(CacheControlMiddleware)
