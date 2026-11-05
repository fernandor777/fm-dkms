"""Shared pytest configuration.

Unit tests must not inherit DKMS_* settings from the developer's shell or a
local .env file, so every test starts from clean defaults.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_dkms_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("DKMS_"):
            monkeypatch.delenv(name, raising=False)
