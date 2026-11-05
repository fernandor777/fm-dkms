"""Shared pytest configuration.

Unit tests must not inherit DKMS_* settings from the developer's shell or a
local .env file, so every test starts from clean defaults. Integration tests
(marker ``integration``) receive their DKMS_TEST_* service DSNs from the
environment, so they keep it.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_dkms_env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("integration") is not None:
        return
    for name in list(os.environ):
        if name.startswith("DKMS_"):
            monkeypatch.delenv(name, raising=False)
