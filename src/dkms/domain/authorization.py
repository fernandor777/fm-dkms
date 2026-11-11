"""Pure authorization policy (plan sections 2, 5.1, 8.4; MVP-009; S11-011b).

REFERENCE ONLY. Enforcement is in SQL: every read, write and search path uses the predicates in
``dkms.adapters.db.scope``. The functions here are a Python mirror of those predicates, and
``tests/integration/test_tenant_visibility_predicates.py`` checks the full truth table of
(tenant match, owner, visibility, lifecycle, admin, document purge state) against the SQL.
No application code calls these functions to make a decision.

Rules (plan section 2):
- Tenant equality is evaluated first and independently; it is an outer AND term.
- Document read: same tenant AND (owner OR visibility TENANT OR same-tenant DKMS_ADMIN).
- Document write: same tenant AND (owner OR same-tenant DKMS_ADMIN). Explicit TENANT visibility
  grants no write or append right.
- Association (add a document to a collection): document READ (same tenant AND (owner OR TENANT
  OR admin)) AND collection MANAGE. Document write is not required.
- Collection read (S11-011b): same tenant AND (owner OR visibility TENANT OR same-tenant admin).
- Collection manage (rename, archive, membership, visibility): same tenant AND (owner OR
  same-tenant admin). TENANT visibility grants no manage right.
- Collection membership grants no document permission.

Inputs are frozen "resource facts" built by callers from persisted rows. This module imports
no ORM, web framework or adapter code.
"""

from dataclasses import dataclass

from dkms.domain.documents import DocumentVisibility
from dkms.domain.identity import IdentityContext

# Same reason as in dkms.adapters.db.scope: the domain CollectionVisibility enum (API response
# enum) still has only PRIVATE until S11-011c.
_COLLECTION_TENANT_VISIBILITY = "TENANT"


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
    visibility: str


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


def can_read_collection(identity: IdentityContext, facts: CollectionFacts) -> bool:
    """Lifecycle is not part of this check (same as documents); the search predicate adds ACTIVE."""
    if identity.tenant_id != facts.tenant_id:
        return False
    is_owner = identity.user_id == facts.owner_user_id
    is_tenant_visible = facts.visibility == _COLLECTION_TENANT_VISIBILITY
    return is_owner or is_tenant_visible or identity.is_admin


def can_manage_collection(identity: IdentityContext, facts: CollectionFacts) -> bool:
    if identity.tenant_id != facts.tenant_id:
        return False
    is_owner = identity.user_id == facts.owner_user_id
    return is_owner or identity.is_admin
