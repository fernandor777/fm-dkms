"""Pure authorization policy (plan sections 2, 5.1, 8.4; MVP-009).

Every read, write and search path must agree with these functions. The SQL predicates in
``dkms.adapters.db.scope`` mirror them and are checked against this module by parity tests.

Rules (plan section 2):
- Tenant equality is evaluated first and independently; it is an outer AND term.
- Read: same tenant AND (owner OR visibility TENANT OR same-tenant DKMS_ADMIN).
- Write: same tenant AND (owner OR same-tenant DKMS_ADMIN). Explicit TENANT visibility grants
  no write, append or association right.
- Collections: PRIVATE only; manage = same tenant AND (owner OR same-tenant DKMS_ADMIN).
- Collection membership grants no document permission.

Inputs are frozen "resource facts" built by callers from persisted rows. This module imports
no ORM, web framework or adapter code.
"""

from dataclasses import dataclass

from dkms.domain.documents import DocumentVisibility
from dkms.domain.identity import IdentityContext


@dataclass(frozen=True)
class DocumentFacts:
    """Persisted facts about one document needed for an authorization decision."""

    tenant_id: str
    owner_user_id: str
    visibility: str


@dataclass(frozen=True)
class CollectionFacts:
    """Persisted facts about one collection needed for an authorization decision."""

    tenant_id: str
    owner_user_id: str


def can_read_document(identity: IdentityContext, facts: DocumentFacts) -> bool:
    if identity.tenant_id != facts.tenant_id:
        return False
    is_owner = identity.user_id == facts.owner_user_id
    is_tenant_visible = facts.visibility == DocumentVisibility.TENANT.value
    return is_owner or is_tenant_visible or identity.is_admin


def can_write_document(identity: IdentityContext, facts: DocumentFacts) -> bool:
    if identity.tenant_id != facts.tenant_id:
        return False
    is_owner = identity.user_id == facts.owner_user_id
    return is_owner or identity.is_admin


def can_manage_collection(identity: IdentityContext, facts: CollectionFacts) -> bool:
    if identity.tenant_id != facts.tenant_id:
        return False
    is_owner = identity.user_id == facts.owner_user_id
    return is_owner or identity.is_admin
