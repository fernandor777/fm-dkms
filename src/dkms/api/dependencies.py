"""FastAPI dependencies shared by routers.

``get_identity`` builds the caller identity from trusted headers (MVP-009). Header parsing is
NOT an authentication boundary: the gateway must strip and set ``X-User-*``/``X-Tenant-*``
(plan 7, MVP-032). ``require_found`` gives one uniform 404 for missing and inaccessible rows.
"""

from __future__ import annotations

import logging
from typing import Final

from fastapi import Request

from dkms.adapters.identity.trusted_headers import (
    IdentityRejectedError,
    has_identity_headers,
    parse_trusted_headers,
)
from dkms.api.errors import ErrorCode, ProblemError, get_request_id
from dkms.api.services import ServiceContainer
from dkms.config import Settings
from dkms.domain.identity import IdentityContext, dev_identity_context

logger = logging.getLogger("dkms.api.identity")

_NOT_FOUND_DETAIL: Final[dict[ErrorCode, str]] = {
    ErrorCode.DOCUMENT_NOT_FOUND: "Document not found.",
    ErrorCode.COLLECTION_NOT_FOUND: "Collection not found.",
}


def get_settings(request: Request) -> Settings:
    settings = request.app.state.settings
    if not isinstance(settings, Settings):
        raise RuntimeError("application settings are not configured")
    return settings


def get_services(request: Request) -> ServiceContainer:
    """Return the lazy service container stored by ``create_app`` (MVP-012b)."""
    services = getattr(request.app.state, "services", None)
    if not isinstance(services, ServiceContainer):
        raise ProblemError(ErrorCode.INTERNAL_ERROR)
    return services


def get_identity(request: Request) -> IdentityContext:
    """Resolve the caller from trusted headers (only mode: ``trusted_headers``).

    Rejections return a generic 401 and log the internal reason at WARNING together with the
    request ID. Header values are never logged. Missing application settings are a 500
    ``INTERNAL_ERROR`` problem, not a bare exception.
    """
    if not isinstance(getattr(request.app.state, "settings", None), Settings):
        raise ProblemError(ErrorCode.INTERNAL_ERROR)
    request_id = get_request_id(request.scope)
    headers = request.scope.get("headers", [])
    # DEV-ONLY fixture (DKMS_DEV_IDENTITY): applies only when no identity header is present at all.
    # Any header present (full, partial or duplicate) goes through the normal parser unchanged.
    if request.app.state.settings.dev_identity and not has_identity_headers(headers):
        logger.warning("dev identity used request_id=%s", request_id)
        return dev_identity_context(request_id)
    try:
        return parse_trusted_headers(headers, request_id)
    except IdentityRejectedError as exc:
        logger.warning("identity rejected request_id=%s reason=%s", request_id, exc.reason)
        raise ProblemError(ErrorCode.UNAUTHENTICATED) from None


def require_found[T](row: T | None, code: ErrorCode) -> T:
    """Return ``row`` or raise the uniform 404 for ``code``.

    Missing and inaccessible resources both arrive here as ``None`` (the scope query filters
    by policy), so they produce the same status, code and detail, which contain no resource data.
    """
    if code not in _NOT_FOUND_DETAIL:
        raise ValueError(f"require_found does not support {code.value}")
    if row is None:
        raise ProblemError(code, _NOT_FOUND_DETAIL[code])
    return row
