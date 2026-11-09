"""Trusted identity context (plan sections 2 and 5.1).

Identity arrives from trusted headers set by the gateway, never from request JSON.
Only roles in the ``Role`` allowlist survive parsing.
"""

import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from dkms.domain import ValidationError, validate_opaque_id

HEADER_USER_ID: Final = "X-User-Id"
HEADER_TENANT_ID: Final = "X-Tenant-Id"
HEADER_USER_ROLES: Final = "X-User-Roles"

# Internal worker identity (plan 8.2). It is never obtainable from headers: any user ID in the
# reserved ``system:`` namespace is rejected by the trusted-header adapter (MVP-009).
SYSTEM_WORKER_USER_ID: Final = "system:worker"
# Internal upload reconciliation identity (MVP-029b). Same reserved namespace, never from headers.
SYSTEM_RECONCILE_USER_ID: Final = "system:reconcile"
RESERVED_USER_ID_PREFIX: Final = "system:"

# DEV ONLY. Fixture identity used when ``DKMS_DEV_IDENTITY=true`` and a request carries none of the
# identity headers. These are fixed, well-known values, never a real credential, and production
# config rejects the switch. They pass the opaque-ID validators and are outside ``system:``.
DEV_IDENTITY_USER_ID: Final = "dev-user"
DEV_IDENTITY_TENANT_ID: Final = "dev-tenant"


class Role(StrEnum):
    """Trusted roles. Only ``DKMS_ADMIN`` grants cross-owner access (plan section 2)."""

    DKMS_ADMIN = "DKMS_ADMIN"


def parse_roles(raw: str | None) -> frozenset[str]:
    """Parse a comma-separated ``X-User-Roles`` value, keeping only allowlisted roles.

    Strict: the value is split on ``,`` and each token is compared exactly (case-sensitive,
    no trimming). A token with surrounding whitespace is an unknown role and grants nothing,
    so ``"foo, DKMS_ADMIN"`` and ``"DKMS_ADMIN "`` grant no admin role.
    """
    if not raw:
        return frozenset()
    allowed = {role.value for role in Role}
    return frozenset(token for token in raw.split(",") if token in allowed)


def is_reserved_user_id(value: str) -> bool:
    """True for IDs whose NFKC-casefolded form starts with the reserved ``system:`` prefix.

    NFKC folds compatibility characters, so fullwidth colon (U+FF1A) and long s (U+017F)
    are caught as well as ASCII ``system:`` in any letter case.
    """
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return normalized.startswith(RESERVED_USER_ID_PREFIX)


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


def system_worker_identity(tenant_id: str, request_id: str) -> IdentityContext:
    """Internal worker identity for scheduler/worker code paths. Grants no admin role.

    Only trusted in-process code may construct it. The HTTP adapter never does (see
    ``is_reserved_user_id``), so a client cannot impersonate the worker.
    """
    return IdentityContext(
        tenant_id=tenant_id,
        user_id=SYSTEM_WORKER_USER_ID,
        roles=frozenset(),
        request_id=request_id,
    )


def dev_identity_context(request_id: str) -> IdentityContext:
    """DEV ONLY fixture identity (``DKMS_DEV_IDENTITY``). Grants no admin role.

    Built through the normal ``IdentityContext`` constructor, so it is validated like any identity.
    The dependency only calls it when the switch is on and no identity header is present.
    """
    return IdentityContext(
        tenant_id=DEV_IDENTITY_TENANT_ID,
        user_id=DEV_IDENTITY_USER_ID,
        roles=frozenset(),
        request_id=request_id,
    )
