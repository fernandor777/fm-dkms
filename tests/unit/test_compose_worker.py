"""Review02 finding 4: what compose.yaml must give the worker's exit and shutdown rules.

PyYAML is not a base dependency, so the worker block is read as text.
"""

from __future__ import annotations

import re
from pathlib import Path

from dkms.worker.scheduler import SHUTDOWN_DEADLINE_SECONDS

COMPOSE = Path(__file__).resolve().parents[2] / "compose.yaml"


def _worker_setting(key: str) -> str:
    """The value of a top-level ``key`` of the ``worker`` service."""
    text = COMPOSE.read_text(encoding="utf-8")
    # The block runs until the next line indented by two spaces or less that is not blank.
    block = re.search(r"^  worker:\n((?:    .*\n|\s*\n)+)", text, re.MULTILINE)
    assert block is not None
    value = re.search(rf"^    {key}: (.+)$", block.group(1), re.MULTILINE)
    assert value is not None, f"the worker service sets no {key}"
    return value.group(1).strip().strip('"')


def test_worker_is_restarted_after_any_exit() -> None:
    """An abandoned job ends the process with code 0, so ``on-failure`` would not do."""
    assert _worker_setting("restart") == "unless-stopped"


def test_stop_grace_period_outlasts_the_shutdown_deadline() -> None:
    grace = _worker_setting("stop_grace_period")
    assert grace.endswith("s")
    assert float(grace[:-1]) > SHUTDOWN_DEADLINE_SECONDS


def test_worker_has_no_init_parent_holding_its_secrets() -> None:
    """The hardening protects the worker process only, so compose must keep it as PID 1."""
    text = COMPOSE.read_text(encoding="utf-8")
    block = re.search(r"^  worker:\n((?:    .*\n|\s*\n)+)", text, re.MULTILINE)
    assert block is not None
    assert not re.search(r"^    init:", block.group(1), re.MULTILINE)
    assert _worker_setting("command") == '["python", "-m", "dkms.worker"]'
