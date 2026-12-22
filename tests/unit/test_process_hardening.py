"""The worker's secrets are not readable by a same-user child process (``/proc``).

Hardening is permanent for a process, so it always runs in a helper process, never inside pytest.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from typing import Any

import pytest

from dkms.worker import process_hardening
from dkms.worker.process_hardening import HardeningError, harden_process

_SECRET = "DKMS_PROBE_SECRET=fake-value"

# The child tries to read its parent's environment and memory, and prints what it could open.
_CHILD = """
import os
parent = os.getppid()
try:
    with open(f"/proc/{parent}/environ", "rb") as handle:
        leaked = b"DKMS_PROBE_SECRET=fake-value" in handle.read()
    print("environ=leaked" if leaked else "environ=read")
except PermissionError:
    print("environ=denied")
try:
    open(f"/proc/{parent}/mem", "rb").close()
    print("mem=opened")
except PermissionError:
    print("mem=denied")
"""

_PARENT = """
import subprocess, sys
if sys.argv[1] == "harden":
    from dkms.worker.process_hardening import harden_process
    harden_process()
child = [sys.executable, "-I", "-c", sys.argv[2]]
subprocess.run(child, env={}, start_new_session=True, check=True)
"""


def _probe(mode: str) -> list[str]:
    name, value = _SECRET.split("=", 1)
    done = subprocess.run(
        [sys.executable, "-c", _PARENT, mode, _CHILD],
        env={**os.environ, name: value},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return done.stdout.split()


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.geteuid() == 0,
    reason="needs Linux and a non-root user (root may read any /proc entry)",
)
def test_child_cannot_read_a_hardened_parent() -> None:
    # Control: without hardening the leak is real, so the assertion below can detect it.
    assert "environ=leaked" in _probe("plain")
    assert _probe("harden") == ["environ=denied", "mem=denied"]


class _FakeLibc:
    def __init__(self, set_result: int, dumpable: int) -> None:
        self._results = {
            process_hardening.PR_SET_DUMPABLE: set_result,
            process_hardening.PR_GET_DUMPABLE: dumpable,
        }

    def prctl(self, option: int, *args: Any) -> int:
        return self._results[option]


@pytest.mark.parametrize(("set_result", "dumpable"), [(-1, 0), (0, 1)])
def test_failed_prctl_raises(
    monkeypatch: pytest.MonkeyPatch, set_result: int, dumpable: int
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: _FakeLibc(set_result, dumpable))
    with pytest.raises(HardeningError):
        harden_process()


def test_other_platforms_only_warn(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    harden_process()
    assert "not available" in caplog.text
