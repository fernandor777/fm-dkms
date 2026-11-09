"""Trusted-header identity parsing (plan sections 2, 7, 8.4; MVP-009).

IMPORTANT: header parsing is NOT an authentication boundary. The gateway or reverse proxy in
front of the API must authenticate the caller, strip every client-supplied ``X-User-*`` and
``X-Tenant-*`` header, and then set them from the authenticated session. Direct API ingress is
blocked in pilot deployments (MVP-032). A spoofed header that reaches this code is accepted as
identity, so the code can only enforce format and uniqueness rules.

Rules enforced here (raw ASGI headers, so duplicates are visible):
- ``X-User-Id`` and ``X-Tenant-Id`` are required and each must occur exactly once. Header names
  are compared case-insensitively, so ``X-User-Id`` plus ``x-user-id`` is a duplicate.
- Values are decoded as UTF-8 and used without trimming. Surrounding whitespace, blank values,
  values longer than 128 characters and control or bidi characters are rejected by the domain
  validators.
- ``X-User-Roles`` is optional and may occur at most once. Only the allowlisted ``DKMS_ADMIN``
  role is kept; unknown roles grant nothing and do not fail the request. Matching is exact and
  case-sensitive.
- The reserved ``system:`` user namespace (the internal worker) is never accepted from headers.

Every rejection raises ``IdentityRejectedError`` with a reason for logs or tests only. The API
dependency maps it to a generic 401 and never echoes header values.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from dkms.domain import ValidationError
from dkms.domain.identity import (
    HEADER_TENANT_ID,
    HEADER_USER_ID,
    HEADER_USER_ROLES,
    IdentityContext,
    is_reserved_user_id,
    parse_roles,
)

_USER_ID_NAME: Final = HEADER_USER_ID.lower().encode("latin-1")
_TENANT_ID_NAME: Final = HEADER_TENANT_ID.lower().encode("latin-1")
_USER_ROLES_NAME: Final = HEADER_USER_ROLES.lower().encode("latin-1")


class IdentityRejectedError(Exception):
    """Trusted identity headers are missing, duplicated, malformed or reserved.

    ``reason`` is for server-side logs and tests. It must never be copied into a response.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_IDENTITY_HEADER_NAMES: Final = frozenset({_USER_ID_NAME, _TENANT_ID_NAME, _USER_ROLES_NAME})


def has_identity_headers(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """True when any of ``X-User-Id``, ``X-Tenant-Id`` or ``X-User-Roles`` is present.

    Case-insensitive on the raw ASGI pairs, so a partial or spoofed identity is still visible
    here and is never silently replaced by the DEV-ONLY fixture.
    """
    return any(raw_name.lower() in _IDENTITY_HEADER_NAMES for raw_name, _ in headers)


def _required(values: list[bytes], header: str) -> bytes:
    if len(values) > 1:
        raise IdentityRejectedError(f"duplicate {header} header")
    if not values:
        raise IdentityRejectedError(f"missing {header} header")
    return values[0]


def _optional(values: list[bytes], header: str) -> bytes | None:
    if len(values) > 1:
        raise IdentityRejectedError(f"duplicate {header} header")
    return values[0] if values else None


def _decode(raw: bytes, header: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IdentityRejectedError(f"{header} is not valid UTF-8") from exc


def parse_trusted_headers(
    headers: Iterable[tuple[bytes, bytes]],
    request_id: str,
) -> IdentityContext:
    """Build an ``IdentityContext`` from raw ASGI ``(name, value)`` header pairs.

    ``request_id`` is the ID stored by ``RequestIdMiddleware``. It is not a trusted value.
    """
    user_values: list[bytes] = []
    tenant_values: list[bytes] = []
    roles_values: list[bytes] = []
    for raw_name, raw_value in headers:
        name = raw_name.lower()
        if name == _USER_ID_NAME:
            user_values.append(raw_value)
        elif name == _TENANT_ID_NAME:
            tenant_values.append(raw_value)
        elif name == _USER_ROLES_NAME:
            roles_values.append(raw_value)

    user_id = _decode(_required(user_values, HEADER_USER_ID), HEADER_USER_ID)
    tenant_id = _decode(_required(tenant_values, HEADER_TENANT_ID), HEADER_TENANT_ID)
    raw_roles = _optional(roles_values, HEADER_USER_ROLES)
    roles_text = _decode(raw_roles, HEADER_USER_ROLES) if raw_roles is not None else None

    if is_reserved_user_id(user_id):
        raise IdentityRejectedError("user id is in the reserved system namespace")

    try:
        return IdentityContext(
            tenant_id=tenant_id,
            user_id=user_id,
            roles=parse_roles(roles_text),
            request_id=request_id,
        )
    except ValidationError as exc:
        raise IdentityRejectedError(f"invalid identity field {exc.field}") from exc
