"""Everything under tests/gateway gets the ``gateway`` marker (compose profile gateway)."""

from __future__ import annotations

from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parent


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if GATEWAY_DIR in item.path.parents:
            item.add_marker(pytest.mark.gateway)
