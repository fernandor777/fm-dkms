"""Test-only worker pause seam (ADR 013, MVP-030a).

The pipeline calls ``reached(point, should_stop)`` at three named points. A :class:`NoPause` hook
does nothing, which is the only behaviour outside ``DKMS_ENVIRONMENT=test``. When the seam is
armed (``DKMS_WORKER_TEST_PAUSE_STEP`` and ``DKMS_WORKER_TEST_PAUSE_FILE``, test environment only),
:class:`FilePause` blocks at the matching point:

1. writes ``<gate>.reached`` atomically (temporary file, then ``os.replace``), so a test can wait
   for the file instead of sleeping;
2. polls for ``<gate>`` every 50 ms and returns once it exists;
3. raises ``RetryableJobError("JOB_INTERRUPTED")`` if ``should_stop()`` turns True, like a real
   step does on shutdown or lease loss.

Heartbeats are not paused: the scheduler's heartbeat runs in its own thread, so a paused job keeps
its lease alive exactly as a slow real step would. A test that wants the lease to lapse expires it
in the database. The hook takes no DB transaction and records no job state.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final, Protocol

from dkms.config import Settings
from dkms.worker.handlers import RetryableJobError

__all__ = [
    "PAUSE_POINTS",
    "POLL_SECONDS",
    "FilePause",
    "NoPause",
    "PauseHook",
    "pause_hook_from_settings",
]

PAUSE_POINTS: Final = ("before_parse", "after_extraction", "before_publish")
POLL_SECONDS: Final = 0.05
REACHED_SUFFIX: Final = ".reached"

logger = logging.getLogger("dkms.worker")


class PauseHook(Protocol):
    def reached(self, point: str, should_stop: Callable[[], bool]) -> None: ...


class NoPause:
    """Production hook: every call returns immediately."""

    def reached(self, point: str, should_stop: Callable[[], bool]) -> None:
        return None


class FilePause:
    """Blocks at ``step`` until ``gate`` exists. Test environment only (see the factory)."""

    def __init__(self, step: str, gate: Path, *, poll_seconds: float = POLL_SECONDS) -> None:
        if step not in PAUSE_POINTS:
            raise ValueError("unknown pause point")
        if not gate.is_absolute():
            raise ValueError("the pause gate path must be absolute")
        self._step = step
        self._gate = gate
        self._reached = gate.with_name(gate.name + REACHED_SUFFIX)
        self._poll_seconds = poll_seconds

    def reached(self, point: str, should_stop: Callable[[], bool]) -> None:
        if point != self._step:
            return
        _write_atomic(self._reached, point)
        while not self._gate.exists():
            if should_stop():
                raise RetryableJobError("JOB_INTERRUPTED")
            time.sleep(self._poll_seconds)


def pause_hook_from_settings(settings: Settings) -> PauseHook:
    """The hook for this process. Armed only when ``settings.environment == "test"``."""
    seam = settings.test_pause_seam()
    if seam is None:
        if settings.worker_test_pause_step is not None:
            logger.warning(
                "worker test pause seam is ignored when DKMS_ENVIRONMENT=%s", settings.environment
            )
        return NoPause()
    if settings.environment != "test":  # unreachable: test_pause_seam() is None otherwise
        raise RuntimeError("the worker pause seam requires DKMS_ENVIRONMENT=test")
    step, gate = seam
    logger.warning("worker test pause seam armed at step=%s", step)
    return FilePause(step, gate)


def _write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
