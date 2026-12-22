"""Isolated document parsing in a child process (MVP-018c; plan 8.2 and MVP-018).

:class:`SubprocessDocumentParser` implements the ``DocumentParser`` port by running
``python -m dkms.worker.parse_child`` in a new session (its own process group), with a scrubbed
environment, a private working directory and a private per-call temporary directory. The parent
never trusts child stdout or stderr for data: it reads only the result file the child wrote
(``artifact.json`` or ``error.json``), validates it, and returns a ``ParsedDocument``.

A scrubbed environment alone does not keep secrets from the child, which runs as the same user.
The worker must also be non-dumpable (:mod:`dkms.worker.process_hardening`).

Guarantees:

- Timeout: when ``timeout_seconds`` elapses, the whole process group gets SIGTERM, then after
  ``grace_seconds`` SIGKILL, and the call raises ``PARSE_TIMEOUT`` (terminal).
- ``cancel()`` (thread-safe, idempotent) SIGKILLs the running group at once; the call then raises
  :class:`ParseInterrupted`. ``should_stop()`` is polled every ``POLL_SECONDS`` and does the same.
- No orphans: the group is SIGKILLed and reaped on every path, and the call waits briefly for
  the group to disappear, so a Tesseract grandchild cannot outlive the call.
- Worker death: on Linux the child arms PR_SET_PDEATHSIG (SIGKILL) and exits at once if the parent
  is already gone, so a SIGKILLed or OOM-killed worker does not leave a parse child running until
  its RLIMIT_CPU. This is tied to the thread that spawned the child and does not cover
  grandchildren.
- Cleanup: the per-call directory (``mkdtemp``, mode 0700) is removed in a ``finally`` after the
  group is dead. A worker that dies mid-parse leaves its directory behind;
  :func:`sweep_stale_parse_dirs` removes such directories older than an hour when the worker
  starts. The input file is read only and never modified or deleted.
- Limits (see :func:`compute_limits`): RLIMIT_CPU, RLIMIT_AS (the memory cap), RLIMIT_NOFILE,
  RLIMIT_FSIZE and RLIMIT_CORE=0 are applied by the child before any parsing.

Child outcomes: exit 0 with a valid artifact returns the document. Exit 3 with a valid
``error.json`` raises that code. Killed by a signal the parent did not send raises
``PARSE_RESOURCE_LIMIT`` (terminal): SIGKILL is the OOM killer, SIGXCPU and SIGXFSZ are the
limits. A negative code while ``cancel()`` or ``should_stop()`` requested a stop raises
``ParseInterrupted`` instead, so a stop that lands as the child exits is not terminal.
Any other exit, missing or invalid output, or spawn failure raises ``PARSE_CHILD_FAILED``
with ``retryable=True``. Retries are bounded by the queue's ``max_attempts``, never by a loop in
this module.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BufferedReader
from pathlib import Path
from typing import Final, cast

from dkms.adapters.parsing.artifact import ArtifactError, load_artifact
from dkms.adapters.parsing.docling import MIME_DOCX, MIME_PDF
from dkms.adapters.parsing.text import (
    MIME_TEXT_MARKDOWN,
    MIME_TEXT_PLAIN,
    ParseError,
    ParseErrorCode,
)
from dkms.adapters.temp_dirs import sweep_stale_temp_dirs
from dkms.config import Settings
from dkms.domain.indexing import ParsedDocument
from dkms.worker.parse_child import ARTIFACT_FILE, ERROR_FILE, EXIT_TYPED_FAILURE

__all__ = [
    "SUPPORTED_MIME_TYPES",
    "ChildLimits",
    "ParseCaps",
    "ParseInterrupted",
    "SubprocessDocumentParser",
    "child_environment",
    "compute_limits",
    "sweep_stale_parse_dirs",
]

PARSE_DIR_PREFIX: Final = "dkms-parse-"
STALE_PARSE_DIR_SECONDS: Final = 3600.0
POLL_SECONDS: Final = 0.2
GRACE_POLL_SECONDS: Final = 0.02
DEFAULT_GRACE_SECONDS: Final = 2.0
GROUP_GONE_BUDGET_SECONDS: Final = 1.0
CPU_THREAD_CAP: Final = 4  # torch threads are min(cpu_count, 4) (DKMS_EMBEDDING_TORCH_THREADS).
CPU_SLACK_SECONDS: Final = 30
NOFILE_LIMIT: Final = 1024
FSIZE_LIMIT_BYTES: Final = 256 * 1024 * 1024
ARTIFACT_MAX_BYTES: Final = 64 * 1024 * 1024
ERROR_MAX_BYTES: Final = 4096
LOG_CAPTURE_BYTES: Final = 16 * 1024
_READ_CHUNK_BYTES: Final = 1024 * 1024
_HASH_CHUNK_BYTES: Final = 1024 * 1024
CHILD_PATH: Final = "/usr/local/bin:/usr/bin:/bin"
SUPPORTED_MIME_TYPES: Final = frozenset({MIME_TEXT_PLAIN, MIME_TEXT_MARKDOWN, MIME_PDF, MIME_DOCX})
_ERROR_KEYS: Final = frozenset({"code", "retryable"})

logger = logging.getLogger("dkms.worker.subprocess_parser")


class ParseInterrupted(Exception):
    """The parse was stopped by ``cancel()`` or ``should_stop()`` and the child was killed."""


@dataclass(frozen=True)
class ParseCaps:
    """Document caps passed to the child (the same values the in-process parser uses)."""

    max_chars: int
    max_pdf_pages: int
    max_docx_uncompressed_bytes: int
    max_docx_entries: int
    max_compression_ratio: int


@dataclass(frozen=True)
class ChildLimits:
    timeout_seconds: int
    cpu_seconds: int
    memory_bytes: int
    nofile: int
    fsize_bytes: int

    def as_argv(self) -> list[str]:
        return [
            "--cpu-seconds",
            str(self.cpu_seconds),
            "--memory-bytes",
            str(self.memory_bytes),
            "--nofile",
            str(self.nofile),
            "--fsize-bytes",
            str(self.fsize_bytes),
        ]


def compute_limits(
    *, timeout_seconds: int, memory_limit_mb: int, cpu_threads: int | None = None
) -> ChildLimits:
    """RLIMIT values for one child.

    CPU seconds: ``timeout * threads + 30`` where ``threads`` is ``min(cpu_count, 4)``, because the
    child can use several cores for the whole wall-clock window. Memory: ``memory_limit_mb`` MiB of
    address space. The file size cap bounds the artifact and any temporary file the child writes.
    """
    if timeout_seconds < 1 or memory_limit_mb < 1:
        raise ValueError("timeout and memory limit must be positive")
    threads = cpu_threads if cpu_threads is not None else min(os.cpu_count() or 1, CPU_THREAD_CAP)
    return ChildLimits(
        timeout_seconds=timeout_seconds,
        cpu_seconds=timeout_seconds * max(1, threads) + CPU_SLACK_SECONDS,
        memory_bytes=memory_limit_mb * 1024 * 1024,
        nofile=NOFILE_LIMIT,
        fsize_bytes=FSIZE_LIMIT_BYTES,
    )


def child_environment(
    *,
    home: Path,
    models_dir: Path | None = None,
    manifest_path: Path | None = None,
) -> dict[str, str]:
    """The complete child environment: an allowlist, never a copy of the parent's environment.

    Nothing from the parent process is inherited, so database DSNs, migration credentials, S3
    keys and every other secret stay out of the child's environment by construction. The child can
    still try to read the parent's ``/proc`` entries: see :mod:`dkms.worker.process_hardening`.
    """
    env = {
        "PATH": CHILD_PATH,
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "TMP": str(home / "tmp"),
        "TEMP": str(home / "tmp"),
        "MPLCONFIGDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    if models_dir is not None:
        env["DKMS_MODELS_DIR"] = str(models_dir)
    if manifest_path is not None:
        env["DKMS_EMBEDDING_MANIFEST_PATH"] = str(manifest_path)
    return env


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def sweep_stale_parse_dirs(
    base: Path | None = None,
    *,
    older_than_seconds: float = STALE_PARSE_DIR_SECONDS,
    now: Callable[[], float] = time.time,
) -> int:
    """Remove ``dkms-parse-*`` directories under ``base`` whose mtime is older than the threshold.

    Only real directories are removed: symlinks (never followed, never their targets), files and
    names without the prefix are left alone, and nothing outside ``base`` is touched. Errors on
    individual entries are ignored. Returns the number of directories removed. ``base`` defaults to
    the system temporary directory. The rule is shared with the other worker and API prefixes
    (:func:`dkms.adapters.temp_dirs.sweep_stale_temp_dirs`, S11-016c).
    """
    return sweep_stale_temp_dirs(
        (PARSE_DIR_PREFIX,), base, older_than_seconds=older_than_seconds, now=now
    )


class _BoundedCapture:
    """Drains a child pipe on a daemon thread, keeping at most ``limit`` bytes for the log."""

    def __init__(self, stream: BufferedReader, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._buffer = bytearray()
        self._thread = threading.Thread(target=self._pump, name="dkms-parse-log", daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        try:
            while chunk := self._stream.read1(_READ_CHUNK_BYTES):
                room = self._limit - len(self._buffer)
                if room > 0:
                    self._buffer.extend(chunk[:room])
        except (OSError, ValueError):
            return

    def finish(self) -> bytes:
        self._thread.join(timeout=1.0)
        try:
            self._stream.close()
        except OSError:
            pass
        return bytes(self._buffer)


@dataclass
class _Running:
    proc: subprocess.Popen[bytes]
    stdout: _BoundedCapture
    stderr: _BoundedCapture

    @property
    def pgid(self) -> int:
        # start_new_session=True makes the child the leader of a new group whose id is its pid.
        return self.proc.pid

    def leader_exited(self) -> bool:
        """True once the leader has exited. The zombie is left unreaped, so the pgid stays valid."""
        try:
            return (
                os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
            )
        except ChildProcessError:
            return True

    def close(self) -> int:
        returncode = self.proc.wait()
        # S11-016c (F-16): the child's stderr is never logged, not even at DEBUG. Only its size.
        captured = self.stderr.finish()
        self.stdout.finish()
        if captured:
            logger.debug("parse child stderr captured bytes=%d", len(captured))
        return returncode


class SubprocessDocumentParser:
    """``DocumentParser`` that runs parsing in an isolated, limited child process."""

    def __init__(
        self,
        *,
        caps: ParseCaps,
        memory_limit_mb: int,
        models_dir: Path | None = None,
        manifest_path: Path | None = None,
        temp_base_dir: Path | None = None,
        child_command: Sequence[str] | None = None,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        cpu_threads: int | None = None,
    ) -> None:
        if memory_limit_mb < 1 or grace_seconds <= 0:
            raise ValueError("memory limit and grace period must be positive")
        self._caps = caps
        self._memory_limit_mb = memory_limit_mb
        self._models_dir = models_dir
        self._manifest_path = manifest_path
        self._temp_base = temp_base_dir
        self._command: tuple[str, ...] = (
            tuple(child_command)
            if child_command is not None
            else (sys.executable, "-m", "dkms.worker.parse_child")
        )
        self._grace_seconds = grace_seconds
        self._cpu_threads = cpu_threads
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._active: _Running | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> SubprocessDocumentParser:
        return cls(
            caps=ParseCaps(
                max_chars=settings.max_extracted_chars,
                max_pdf_pages=settings.max_pdf_pages,
                max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
                max_docx_entries=settings.max_docx_entries,
                max_compression_ratio=settings.max_compression_ratio,
            ),
            memory_limit_mb=settings.parser_memory_limit_mb,
            models_dir=settings.models_dir,
            manifest_path=settings.embedding_manifest_path,
        )

    def cancel(self) -> None:
        """Stop the parse for good and SIGKILL the running child group. Idempotent, thread-safe.

        The flag is sticky: once cancelled, every later ``parse`` raises :class:`ParseInterrupted`.
        It is deliberately not per call: the scheduler calls it only when abandoning a job, and the
        worker process exits after that, so the flag never outlives the process. A worker that
        kept claiming jobs would fail each of them with ``PARSE_INTERRUPTED``.
        """
        with self._lock:
            self._cancelled.set()
            run = self._active
            if run is not None:
                _signal_group(run.pgid, signal.SIGKILL)

    def parse(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        timeout_seconds: int,
        should_stop: Callable[[], bool] | None = None,
    ) -> ParsedDocument:
        if mime_type not in SUPPORTED_MIME_TYPES:
            raise ParseError(ParseErrorCode.UNSUPPORTED_MIME_TYPE)
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be at least 1")
        if self._cancelled.is_set():
            raise ParseInterrupted()
        source = os.path.abspath(os.fspath(input_file))
        expected_sha = _sha256_file(source)
        limits = compute_limits(
            timeout_seconds=timeout_seconds,
            memory_limit_mb=self._memory_limit_mb,
            cpu_threads=self._cpu_threads,
        )
        call_dir = Path(tempfile.mkdtemp(prefix="dkms-parse-", dir=self._temp_base))
        try:
            return self._run_in(
                call_dir,
                source=source,
                mime_type=mime_type,
                language_hint=language_hint,
                limits=limits,
                expected_sha=expected_sha,
                should_stop=should_stop,
            )
        finally:
            shutil.rmtree(call_dir, ignore_errors=True)
            if call_dir.exists():
                logger.error("parse temporary directory could not be removed")

    def _run_in(
        self,
        call_dir: Path,
        *,
        source: str,
        mime_type: str,
        language_hint: str,
        limits: ChildLimits,
        expected_sha: str,
        should_stop: Callable[[], bool] | None,
    ) -> ParsedDocument:
        out_dir = call_dir / "out"
        home = call_dir / "home"
        for directory in (out_dir, home, home / "tmp"):
            directory.mkdir(mode=0o700)
        argv = [
            *self._command,
            "--input",
            source,
            "--mime",
            mime_type,
            "--language",
            language_hint,
            "--out-dir",
            str(out_dir),
            "--timeout-seconds",
            str(limits.timeout_seconds),
            "--max-chars",
            str(self._caps.max_chars),
            "--max-pdf-pages",
            str(self._caps.max_pdf_pages),
            "--max-docx-bytes",
            str(self._caps.max_docx_uncompressed_bytes),
            "--max-docx-entries",
            str(self._caps.max_docx_entries),
            "--max-ratio",
            str(self._caps.max_compression_ratio),
            *limits.as_argv(),
            "--parent-pid",
            str(os.getpid()),
        ]
        env = child_environment(
            home=home, models_dir=self._models_dir, manifest_path=self._manifest_path
        )
        run = self._spawn(argv, env, cwd=call_dir)
        try:
            self._supervise(run, limits.timeout_seconds, should_stop)
        finally:
            _signal_group(run.pgid, signal.SIGKILL)
            with self._lock:
                self._active = None
            returncode = run.close()
            self._wait_group_gone(run.pgid)
        if returncode < 0 and self._stop_requested(should_stop):
            # cancel() or should_stop() can land just as the leader exits. The supervise loop then
            # ends through leader_exited() without checking them, and the SIGKILL shows up here as
            # a negative code. That is an interruption, not a resource limit.
            raise ParseInterrupted()
        return _outcome(returncode, out_dir, expected_sha)

    def _stop_requested(self, should_stop: Callable[[], bool] | None) -> bool:
        return self._cancelled.is_set() or (should_stop is not None and should_stop())

    def _spawn(self, argv: list[str], env: dict[str, str], *, cwd: Path) -> _Running:
        with self._lock:
            if self._cancelled.is_set():
                raise ParseInterrupted()
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError:
                raise ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True) from None
            # Popen with the default buffering gives BufferedReader pipes.
            run = _Running(
                proc,
                _BoundedCapture(cast(BufferedReader, proc.stdout), LOG_CAPTURE_BYTES),
                _BoundedCapture(cast(BufferedReader, proc.stderr), LOG_CAPTURE_BYTES),
            )
            self._active = run
            return run

    def _supervise(
        self, run: _Running, timeout_seconds: int, should_stop: Callable[[], bool] | None
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while not run.leader_exited():
            if self._cancelled.is_set():
                raise ParseInterrupted()
            if should_stop is not None and should_stop():
                raise ParseInterrupted()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._terminate(run)
                raise ParseError(ParseErrorCode.PARSE_TIMEOUT)
            self._cancelled.wait(min(POLL_SECONDS, remaining))

    def _terminate(self, run: _Running) -> None:
        _signal_group(run.pgid, signal.SIGTERM)
        grace_end = time.monotonic() + self._grace_seconds
        while not run.leader_exited() and time.monotonic() < grace_end:
            time.sleep(GRACE_POLL_SECONDS)
        _signal_group(run.pgid, signal.SIGKILL)

    @staticmethod
    def _wait_group_gone(pgid: int) -> None:
        """Bounded wait for the group to vanish. Zombies reparented to a non-reaping PID 1 may
        keep the group visible; that is logged, not treated as a failure (the test suite checks
        for live, non-zombie processes instead)."""
        end = time.monotonic() + GROUP_GONE_BUDGET_SECONDS
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            if time.monotonic() >= end:
                logger.warning("parse process group still visible after kill (zombies?)")
                return
            time.sleep(GRACE_POLL_SECONDS)


def _outcome(returncode: int, out_dir: Path, expected_sha: str) -> ParsedDocument:
    if returncode == 0:
        data = _read_bounded(out_dir / ARTIFACT_FILE, ARTIFACT_MAX_BYTES)
        try:
            artifact = load_artifact(data)
        except ArtifactError:
            raise ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True) from None
        if artifact.source_sha256 != expected_sha:
            raise ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)
        return artifact.document
    if returncode == EXIT_TYPED_FAILURE:
        raise _typed_failure(_read_bounded(out_dir / ERROR_FILE, ERROR_MAX_BYTES))
    if returncode < 0:
        # Killed by a signal the parent did not send: OOM killer, SIGXCPU, SIGXFSZ or a crash.
        raise ParseError(ParseErrorCode.PARSE_RESOURCE_LIMIT)
    raise ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)


def _read_bounded(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        raise ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True) from None
    if len(data) > limit:
        raise ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)
    return data


def _typed_failure(data: bytes) -> ParseError:
    """Validate the child's error file. Anything unexpected is a child failure."""
    try:
        payload: object = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)
    if not isinstance(payload, dict) or set(payload) != _ERROR_KEYS:
        return ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)
    code_value = payload["code"]
    retryable = payload["retryable"]
    if not isinstance(code_value, str) or type(retryable) is not bool:
        return ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)
    try:
        code = ParseErrorCode(code_value)
    except ValueError:
        return ParseError(ParseErrorCode.PARSE_CHILD_FAILED, retryable=True)
    return ParseError(code, retryable=retryable)
