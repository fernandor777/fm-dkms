"""Startup sweep of temporary directories left behind by a crashed process (S11-016c, F-07).

Each process sweeps only the prefixes it creates. The worker sweeps ``dkms-parse-*`` (parse child
directories, MVP-018c) and ``dkms-stage-*`` (the staged original, ``source.bin``). The API sweeps
``dkms-upload-*`` (the raw upload file). A normal exit removes its directory in ``finally``; only a
crash leaves one behind.

Safety, the same rule as the original ``dkms-parse-*`` sweep:

- Only real directories are removed. Symlinks are never followed and never removed, and files and
  names without a listed prefix are left alone.
- Nothing outside the base directory is touched.
- A directory is removed only when its mtime is older than the threshold (one hour).
- The sweep runs once, at process start, before the process creates a directory of its own.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Final

__all__ = ["STALE_TEMP_DIR_SECONDS", "sweep_stale_temp_dirs"]

STALE_TEMP_DIR_SECONDS: Final = 3600.0


def sweep_stale_temp_dirs(
    prefixes: Iterable[str],
    base: Path | None = None,
    *,
    older_than_seconds: float = STALE_TEMP_DIR_SECONDS,
    now: Callable[[], float] = time.time,
) -> int:
    """Remove directories under ``base`` whose name starts with a prefix and whose mtime is old.

    ``base`` defaults to the system temporary directory. Errors on individual entries are ignored.
    Returns the number of directories removed. A missing or unreadable base returns 0.
    """
    wanted = tuple(prefixes)
    if not wanted:
        return 0
    root = Path(base) if base is not None else Path(tempfile.gettempdir())
    cutoff = now() - older_than_seconds
    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        if not entry.name.startswith(wanted):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                continue
            shutil.rmtree(entry.path)
        except OSError:
            continue
        removed += 1
    return removed
