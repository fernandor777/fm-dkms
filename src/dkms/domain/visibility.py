"""TENANT sharing gate (S11-011c, design v0.3.0 section 9 and ``TENANT_VISIBILITY_REQUIRES_ROLE``).

The gate decides who may SET ``TENANT`` visibility on a document or a collection. It never grants
read or write access; ``dkms.adapters.db.scope`` remains the only authority for those.

Default (``DKMS_TENANT_VISIBILITY_REQUIRES_ROLE=false``): any owner may share, as before.
When enabled, setting ``TENANT`` requires one of the roles in ``DKMS_TENANT_SHARING_ROLES``.
Clearing back to ``PRIVATE`` is never gated.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from dkms.domain.identity import IdentityContext, Role

# A refused TENANT change is HTTP 403. ErrorCode has no FORBIDDEN value; HTTP_ERROR is the code the
# API already uses for non-401/404 HTTP statuses (api/errors.py), so no enum value is added.
SHARING_FORBIDDEN_CODE: Final = "HTTP_ERROR"
SHARING_FORBIDDEN_STATUS: Final = 403
SHARING_FORBIDDEN_DETAIL: Final = "Your roles do not allow TENANT visibility."

_TENANT: Final = "TENANT"
_KNOWN_ROLES: Final = frozenset(role.value for role in Role)


def is_tenant_value(value: str) -> bool:
    """True when a visibility value names TENANT (documents and collections share the value)."""
    return value == _TENANT


def parse_sharing_roles(raw: str) -> frozenset[str]:
    """Parse ``DKMS_TENANT_SHARING_ROLES``: a comma list; blanks around names are ignored.

    Every name must be a ``Role`` value, because only trusted roles reach an identity. An unknown
    name raises ``ValueError`` (a configuration error, not a request error).
    """
    names = frozenset(token.strip() for token in raw.split(",") if token.strip())
    unknown = sorted(names - _KNOWN_ROLES)
    if unknown:
        raise ValueError(f"unknown role in DKMS_TENANT_SHARING_ROLES: {unknown[0]}")
    return names


@dataclass(frozen=True)
class TenantSharingPolicy:
    """Whether the caller may set TENANT visibility. Default: any owner may share."""

    requires_role: bool = False
    roles: frozenset[str] = frozenset({Role.DKMS_ADMIN.value})

    def permits(self, identity: IdentityContext) -> bool:
        if not self.requires_role:
            return True
        return bool(identity.roles & self.roles)
