"""MVP-009: pure authorization policy over the tenant/owner/visibility/admin matrix.

Expected outcomes are written out as tables (not recomputed from the policy) so a wrong rule
fails the test. Matrix: tenantA/Alice, tenantA/Bob, tenantB/Alice (same user ID as tenantA
Alice, other tenant), tenantA admin and tenantB admin. Documents and collections are owned by
tenantA/Alice (and by tenantB/Alice for cross-tenant checks).
"""

from __future__ import annotations

import pytest

import factories
from dkms.domain.authorization import (
    CollectionFacts,
    DocumentFacts,
    can_manage_collection,
    can_read_document,
    can_write_document,
)
from dkms.domain.documents import DocumentVisibility
from dkms.domain.identity import IdentityContext

PRIVATE = DocumentVisibility.PRIVATE.value
TENANT = DocumentVisibility.TENANT.value

IDENTITIES = {
    "A_ALICE": factories.tenant_a_alice(),
    "A_BOB": factories.tenant_a_bob(),
    "B_ALICE": factories.tenant_b_alice(),
    "A_ADMIN": factories.tenant_a_admin(),
    "B_ADMIN": factories.make_identity(
        factories.TENANT_B, factories.USER_ADMIN, frozenset({"DKMS_ADMIN"})
    ),
}

# Document under test: owner tenantA/Alice.
DOC_A_ALICE_PRIVATE = DocumentFacts(factories.TENANT_A, factories.USER_ALICE, PRIVATE)
DOC_A_ALICE_TENANT = DocumentFacts(factories.TENANT_A, factories.USER_ALICE, TENANT)

# identity -> (read PRIVATE, read TENANT) for the document owned by tenantA/Alice
READ_EXPECTED: dict[str, tuple[bool, bool]] = {
    "A_ALICE": (True, True),
    "A_BOB": (False, True),
    "B_ALICE": (False, False),
    "A_ADMIN": (True, True),
    "B_ADMIN": (False, False),
}

# identity -> (write PRIVATE, write TENANT): Bob never writes a TENANT document.
WRITE_EXPECTED: dict[str, tuple[bool, bool]] = {
    "A_ALICE": (True, True),
    "A_BOB": (False, False),
    "B_ALICE": (False, False),
    "A_ADMIN": (True, True),
    "B_ADMIN": (False, False),
}

# identity -> manage tenantA/Alice collection (collections are PRIVATE only)
MANAGE_EXPECTED: dict[str, bool] = {
    "A_ALICE": True,
    "A_BOB": False,
    "B_ALICE": False,
    "A_ADMIN": True,
    "B_ADMIN": False,
}


@pytest.mark.parametrize("name", list(IDENTITIES))
def test_read_matrix(name: str) -> None:
    identity = IDENTITIES[name]
    private_expected, tenant_expected = READ_EXPECTED[name]
    assert can_read_document(identity, DOC_A_ALICE_PRIVATE) is private_expected
    assert can_read_document(identity, DOC_A_ALICE_TENANT) is tenant_expected


@pytest.mark.parametrize("name", list(IDENTITIES))
def test_write_matrix(name: str) -> None:
    identity = IDENTITIES[name]
    private_expected, tenant_expected = WRITE_EXPECTED[name]
    assert can_write_document(identity, DOC_A_ALICE_PRIVATE) is private_expected
    assert can_write_document(identity, DOC_A_ALICE_TENANT) is tenant_expected


@pytest.mark.parametrize("name", list(IDENTITIES))
def test_collection_manage_matrix(name: str) -> None:
    identity = IDENTITIES[name]
    collection = CollectionFacts(factories.TENANT_A, factories.USER_ALICE, PRIVATE)
    assert can_manage_collection(identity, collection) is MANAGE_EXPECTED[name]


def test_same_subject_in_other_tenant_cannot_read_or_write() -> None:
    other_tenant_alice = IDENTITIES["B_ALICE"]
    assert other_tenant_alice.user_id == factories.USER_ALICE
    assert not can_read_document(other_tenant_alice, DOC_A_ALICE_PRIVATE)
    assert not can_read_document(other_tenant_alice, DOC_A_ALICE_TENANT)
    assert not can_write_document(other_tenant_alice, DOC_A_ALICE_TENANT)


def test_bob_reads_tenant_document_but_cannot_write_or_manage() -> None:
    bob = IDENTITIES["A_BOB"]
    assert can_read_document(bob, DOC_A_ALICE_TENANT)
    assert not can_write_document(bob, DOC_A_ALICE_TENANT)
    assert not can_manage_collection(
        bob, CollectionFacts(factories.TENANT_A, factories.USER_ALICE, PRIVATE)
    )


def test_admin_does_not_bypass_tenant() -> None:
    b_admin = IDENTITIES["B_ADMIN"]
    assert b_admin.is_admin
    for doc in (DOC_A_ALICE_PRIVATE, DOC_A_ALICE_TENANT):
        assert not can_read_document(b_admin, doc)
        assert not can_write_document(b_admin, doc)
    assert not can_manage_collection(
        b_admin, CollectionFacts(factories.TENANT_A, factories.USER_ALICE, PRIVATE)
    )


def test_tenant_check_is_outer_term_even_for_public_visibility() -> None:
    """TENANT visibility never crosses tenants, whichever identity asks."""
    for identity in IDENTITIES.values():
        other = DocumentFacts("tenant-elsewhere", factories.USER_ALICE, TENANT)
        assert not can_read_document(identity, other)
        assert not can_write_document(identity, other)


def test_unknown_or_lowercase_role_grants_no_admin() -> None:
    base = factories.make_identity(factories.TENANT_A, factories.USER_BOB)
    for roles in (frozenset({"dkms_admin"}), frozenset({"foo"}), frozenset()):
        identity = IdentityContext(
            tenant_id=base.tenant_id,
            user_id=base.user_id,
            roles=roles,
            request_id=base.request_id,
        )
        assert not can_read_document(identity, DOC_A_ALICE_PRIVATE)
        assert not can_write_document(identity, DOC_A_ALICE_TENANT)
