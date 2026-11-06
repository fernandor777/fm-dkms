"""Trusted identity context (plan sections 2 and 5.1).

Identity arrives from trusted headers set by the gateway, never from request JSON.
Only roles in the ``Role`` allowlist survive parsing.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from dkms.domain import ValidationError, validate_opaque_id

HEADER_USER_ID: Final = "X-User-Id"
HEADER_TENANT_ID: Final = "X-Tenant-Id"
HEADER_USER_ROLES: Final = "X-User-Roles"


class Role(StrEnum):
    """Trusted roles. Only ``DKMS_ADMIN`` grants cross-owner access (plan section 2)."""

    DKMS_ADMIN = "DKMS_ADMIN"


def parse_roles(raw: str | None) -> frozenset[str]:
    """Parse a comma-separated ``X-User-Roles`` value, keeping only allowlisted roles."""
    if not raw:
        return frozenset()
    allowed = {role.value for role in Role}
    return frozenset(part.strip() for part in raw.split(",") if part.strip() in allowed)


@dataclass(frozen=True)
class IdentityContext:
    tenant_id: str
    user_id: str
    roles: frozenset[str]
    request_id: str

    def __post_init__(self) -> None:
        validate_opaque_id(self.tenant_id, field="tenant_id")
        validate_opaque_id(self.user_id, field="user_id")
        validate_opaque_id(self.request_id, field="request_id")
        if not isinstance(self.roles, frozenset):
            raise ValidationError("roles must be a frozenset", field="roles")

    @property
    def is_admin(self) -> bool:
        return Role.DKMS_ADMIN in self.roles
