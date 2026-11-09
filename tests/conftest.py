"""Shared pytest configuration.

Unit tests must not inherit DKMS_* settings from the developer's shell or a
local .env file, so every test starts from clean defaults. Integration tests
(marker ``integration``) and process E2E tests (marker ``e2e``) receive their DKMS_TEST_* service
DSNs, and ML tests (marker ``ml``) receive DKMS_MODELS_DIR, from the environment, so they keep it.
"""

from __future__ import annotations

import os

import pytest

import factories
from dkms.domain.identity import IdentityContext


@pytest.fixture(autouse=True)
def _clean_dkms_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    keep = ("integration", "e2e", "ml", "gateway", "s3_provider")
    if any(request.node.get_closest_marker(m) is not None for m in keep):
        return
    for name in list(os.environ):
        if name.startswith("DKMS_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def tenant_a_alice() -> IdentityContext:
    """tenantA / Alice: owner of tenantA documents and collections."""
    return factories.tenant_a_alice()


@pytest.fixture
def tenant_a_bob() -> IdentityContext:
    """tenantA / Bob: same tenant as Alice, not an owner or admin."""
    return factories.tenant_a_bob()


@pytest.fixture
def tenant_b_alice() -> IdentityContext:
    """tenantB / Alice: same user ID as tenantA Alice, different tenant."""
    return factories.tenant_b_alice()


@pytest.fixture
def tenant_a_admin() -> IdentityContext:
    """tenantA admin: trusted DKMS_ADMIN role within tenantA."""
    return factories.tenant_a_admin()
