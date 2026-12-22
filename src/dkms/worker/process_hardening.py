"""Keep the worker's ``/proc`` entries away from other processes of the same user.

The parsing child runs as the worker's user and handles untrusted files. A scrubbed child
environment does not stop it from reading ``/proc/<worker pid>/environ`` (database DSN, S3 keys) or
``mem``. Marking the worker non-dumpable makes the kernel refuse both to any process without
``CAP_SYS_PTRACE``.

This is not a sandbox: the child keeps the worker's user, file access and network. The flag is
reset by ``execve``, so it protects only the process that sets it.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Final

PR_GET_DUMPABLE: Final = 3
PR_SET_DUMPABLE: Final = 4

logger = logging.getLogger("dkms.worker")


class HardeningError(Exception):
    """The process could not be made non-dumpable."""


def harden_process() -> None:
    """Make this process non-dumpable and confirm it. Linux only; elsewhere it logs a warning."""
    if not sys.platform.startswith("linux"):
        logger.warning("process hardening is not available on this platform")
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        result = libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
        dumpable = libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0)
    except (OSError, AttributeError) as exc:
        raise HardeningError("prctl is not available") from exc
    if result != 0 or dumpable != 0:
        raise HardeningError("the process is still dumpable")
