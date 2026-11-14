"""API and worker as real OS processes for the process E2E suite (MVP-030a).

``ApiProcess`` runs ``python -m uvicorn --factory dkms.main:create_app`` on an ephemeral loopback
port. ``WorkerProcess`` runs ``python -m dkms.worker``. Both run inside the existing ``test``
container, so no Compose topology is added. Each child gets:

- its own session (``start_new_session``), so teardown can kill the whole process group;
- an environment built from scratch: non-``DKMS_`` variables from the test process plus the explicit
  ``DKMS_*`` set below. No parent ``DKMS_*`` value (DSNs, keys, seams) leaks in by accident;
- stdout and stderr redirected to a file under the test's ``tmp_path``, one file per start.

Synchronisation never uses fixed sleeps: :func:`wait_for` polls a predicate with a deadline and
raises with a diagnostic (log tails and the process state). Readiness is ``GET /health/ready`` for
the API and the ``worker started`` log line for the worker.

Isolation: each test has its own database (see ``db.py``). Object keys are server-generated UUIDs
and the S3 bucket is shared with the integration suite, because ``Settings`` has no key-prefix
option. Nothing here relies on bucket-level isolation.

Worker timing: the lease is 10 s and the heartbeat 2 s. The idle poll interval (1 s) and the
shutdown deadline are fixed in code; the deadline is shortened to 5 s through the existing
``DKMS_WORKER_TEST_SHUTDOWN_SECONDS`` test seam.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
# The API log config of the image CMD (S11-016c): the e2e API logs exactly as the deployed one.
UVICORN_LOG_CONFIG: Final = REPO_ROOT / "src" / "dkms" / "telemetry" / "uvicorn_log_config.json"
POLL_SECONDS: Final = 0.05
READY_TIMEOUT_SECONDS: Final = 60.0
STOP_TIMEOUT_SECONDS: Final = 30.0
LOG_TAIL_LINES: Final = 60
WORKER_READY_MARKER: Final = "worker started"
AUDIT_HASH_KEY: Final = "e2e-audit-hash-key-not-a-secret-0123456789"  # 40 bytes, test only
WORKER_LEASE_SECONDS: Final = 10
WORKER_HEARTBEAT_SECONDS: Final = 2
WORKER_SHUTDOWN_SECONDS: Final = 5


class WaitTimeout(AssertionError):
    """A polled condition did not become true before its deadline. The message has diagnostics."""


class ProcessExited(AssertionError):
    """A process that a test is waiting on exited early."""


@dataclass(frozen=True)
class ServiceConfig:
    """Service coordinates from the DKMS_TEST_* variables of the test container."""

    s3_endpoint_url: str
    s3_bucket: str
    s3_region: str
    s3_access_key_id: str
    s3_secret_access_key: str

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> ServiceConfig:
        source = os.environ if environ is None else environ
        required = {
            "DKMS_TEST_S3_ENDPOINT_URL": "s3_endpoint_url",
            "DKMS_TEST_S3_BUCKET": "s3_bucket",
            "DKMS_TEST_S3_ACCESS_KEY_ID": "s3_access_key_id",
            "DKMS_TEST_S3_SECRET_ACCESS_KEY": "s3_secret_access_key",
        }
        missing = [name for name in required if not source.get(name, "").strip()]
        if missing:
            raise RuntimeError(
                "process E2E environment incomplete: " + ", ".join(missing) + ". Run "
                "`make test-e2e` (disposable Compose stack) or export the DKMS_TEST_* variables."
            )
        return cls(
            s3_endpoint_url=source["DKMS_TEST_S3_ENDPOINT_URL"],
            s3_bucket=source["DKMS_TEST_S3_BUCKET"],
            s3_region=source.get("DKMS_TEST_S3_REGION", "us-east-1") or "us-east-1",
            s3_access_key_id=source["DKMS_TEST_S3_ACCESS_KEY_ID"],
            s3_secret_access_key=source["DKMS_TEST_S3_SECRET_ACCESS_KEY"],
        )


def service_environment(
    config: ServiceConfig,
    *,
    database_url: str,
    pause_step: str | None = None,
    pause_file: Path | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The complete environment for one API or worker process.

    ``database_url`` is the runtime DSN in SQLAlchemy form (``postgresql+psycopg://``). The pause
    seam is set only when both ``pause_step`` and ``pause_file`` are given.
    """
    if (pause_step is None) != (pause_file is None):
        raise ValueError("pause_step and pause_file must be given together")
    env = {k: v for k, v in os.environ.items() if not k.startswith("DKMS_")}
    env.update(
        {
            "DKMS_ENVIRONMENT": "test",
            "DKMS_DATABASE_URL": database_url,
            "DKMS_STORAGE_BACKEND": "s3",
            "DKMS_S3_ENDPOINT_URL": config.s3_endpoint_url,
            "DKMS_S3_BUCKET": config.s3_bucket,
            "DKMS_S3_REGION": config.s3_region,
            "DKMS_S3_ACCESS_KEY_ID": config.s3_access_key_id,
            "DKMS_S3_SECRET_ACCESS_KEY": config.s3_secret_access_key,
            "DKMS_EMBEDDING_BACKEND": "fake",
            "DKMS_PARSER_BACKEND": "text_only",
            "DKMS_AUDIT_HASH_KEY": AUDIT_HASH_KEY,
            "DKMS_WORKER_LEASE_SECONDS": str(WORKER_LEASE_SECONDS),
            # Parser timeout must stay below the lease (S11-013b, ADR-014 addendum).
            "DKMS_PARSER_TIMEOUT_SECONDS": "5",
            "DKMS_WORKER_HEARTBEAT_SECONDS": str(WORKER_HEARTBEAT_SECONDS),
            "DKMS_WORKER_TEST_SHUTDOWN_SECONDS": str(WORKER_SHUTDOWN_SECONDS),
            "PYTHONUNBUFFERED": "1",
        }
    )
    if pause_step is not None and pause_file is not None:
        env["DKMS_WORKER_TEST_PAUSE_STEP"] = pause_step
        env["DKMS_WORKER_TEST_PAUSE_FILE"] = str(pause_file)
    if extra:
        env.update(extra)
    return env


def free_loopback_port() -> int:
    """An ephemeral loopback port, free when chosen; the API process binds it moments later."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def wait_for[T](
    predicate: Callable[[], T | None | bool],
    *,
    description: str,
    timeout: float = READY_TIMEOUT_SECONDS,
    interval: float = POLL_SECONDS,
    diagnostic: Callable[[], str] | None = None,
    abort: Callable[[], str | None] | None = None,
) -> T:
    """Poll ``predicate`` until it returns a truthy value and return that value.

    Transient errors (connection refused while a process starts, a briefly unavailable database)
    count as "not yet"; the last one is reported on timeout. ``abort`` returns a message when
    waiting can no longer succeed (for example a process exited); the wait then fails at once.
    """
    deadline = time.monotonic() + timeout
    last_error: BaseException | None = None
    while True:
        if abort is not None:
            reason = abort()
            if reason is not None:
                raise ProcessExited(f"{description}: {reason}\n{_detail(diagnostic)}")
        try:
            value = predicate()
        except Exception as exc:  # transient: retried until the deadline
            value = None
            last_error = exc
        if value:
            return value  # type: ignore[return-value]
        if time.monotonic() >= deadline:
            error = type(last_error).__name__ if last_error is not None else "none"
            raise WaitTimeout(
                f"timed out after {timeout:.0f}s waiting for {description} "
                f"(last error: {error})\n{_detail(diagnostic)}"
            )
        time.sleep(interval)


def _detail(diagnostic: Callable[[], str] | None) -> str:
    if diagnostic is None:
        return ""
    try:
        return diagnostic()
    except Exception as exc:  # the diagnostic must never hide the real failure
        return f"(diagnostic failed: {type(exc).__name__})"


def tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    if not path.exists():
        return f"[{path.name}: no output yet]"
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return f"--- {path.name} (last {min(lines, len(text))} lines) ---\n" + "\n".join(text[-lines:])


@dataclass
class _Start:
    number: int
    log_path: Path


class ManagedProcess:
    """One child process in its own session, with output in a file and group-wide teardown."""

    name: str

    def __init__(
        self, *, name: str, argv: list[str], env: Mapping[str, str], log_dir: Path
    ) -> None:
        self.name = name
        self._argv = argv
        self._env = dict(env)
        self._log_dir = log_dir
        self._proc: subprocess.Popen[bytes] | None = None
        self._starts: list[_Start] = []
        self._log_dir.mkdir(parents=True, exist_ok=True)

    # -- lifecycle --------------------------------------------------------------------

    def start(self) -> None:
        if self.is_running:
            raise RuntimeError(f"{self.name} is already running")
        number = len(self._starts) + 1
        log_path = self._log_dir / f"{self.name}-{number}.log"
        self._starts.append(_Start(number=number, log_path=log_path))
        with log_path.open("wb") as log:
            self._proc = subprocess.Popen(
                self._argv,
                cwd=REPO_ROOT,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    @property
    def pid(self) -> int | None:
        return None if self._proc is None else self._proc.pid

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def returncode(self) -> int | None:
        return None if self._proc is None else self._proc.poll()

    @property
    def log_path(self) -> Path:
        if not self._starts:
            raise RuntimeError(f"{self.name} has not been started")
        return self._starts[-1].log_path

    def send_signal(self, signum: int) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.send_signal(signum)

    def kill(self) -> int:
        """SIGKILL the process itself (a crash), then reap it. Returns the exit code (-9)."""
        self.send_signal(signal.SIGKILL)
        return self.wait_exit(STOP_TIMEOUT_SECONDS)

    def terminate(self, timeout: float = STOP_TIMEOUT_SECONDS) -> int:
        """SIGTERM for a graceful stop. Escalates to SIGKILL of the group after ``timeout``."""
        if not self.is_running:
            return self.wait_exit(timeout)
        self.send_signal(signal.SIGTERM)
        try:
            return self.wait_exit(timeout)
        except WaitTimeout:
            self._kill_group()
            return self.wait_exit(STOP_TIMEOUT_SECONDS)

    def wait_exit(self, timeout: float) -> int:
        if self._proc is None:
            raise RuntimeError(f"{self.name} has not been started")
        try:
            return self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise WaitTimeout(
                f"{self.name} did not exit within {timeout:.0f}s\n{tail(self.log_path)}"
            ) from None

    def close(self) -> None:
        """Teardown for tests: kill any leftover process group, then reap the child."""
        if self._proc is None:
            return
        self._kill_group()
        try:
            self._proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL cannot be ignored
            pass

    def _kill_group(self) -> None:
        if self._proc is None:
            return
        try:
            os.killpg(self._proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def diagnostic(self) -> str:
        state = "running" if self.is_running else f"exited with code {self.returncode}"
        log = tail(self._starts[-1].log_path) if self._starts else "[not started]"
        return f"{self.name}: {state}\n{log}"


class ApiProcess(ManagedProcess):
    """``uvicorn --factory dkms.main:create_app`` on 127.0.0.1 with an ephemeral port."""

    def __init__(self, *, env: Mapping[str, str], log_dir: Path) -> None:
        self.port = free_loopback_port()
        super().__init__(
            name="api",
            argv=[
                sys.executable,
                "-m",
                "uvicorn",
                "--factory",
                "dkms.main:create_app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-config",
                str(UVICORN_LOG_CONFIG),
            ],
            env=env,
            log_dir=log_dir,
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start_and_wait_ready(self, timeout: float = READY_TIMEOUT_SECONDS) -> None:
        self.start()
        self.wait_ready(timeout)

    def wait_ready(self, timeout: float = READY_TIMEOUT_SECONDS) -> dict[str, object]:
        """Poll ``GET /health/ready`` until 200 with status ``ok``. Returns the body."""

        def ready() -> dict[str, object] | None:
            response = httpx.get(f"{self.base_url}/health/ready", timeout=2.0)
            if response.status_code != 200:
                return None
            body: dict[str, object] = response.json()
            return body if body.get("status") == "ok" else None

        return wait_for(
            ready,
            description="API /health/ready to report ok",
            timeout=timeout,
            diagnostic=self.diagnostic,
            abort=lambda: None if self.is_running else "the API process exited",
        )

    def terminate_gracefully(self) -> None:
        """SIGTERM, then require a clean shutdown.

        Uvicorn logs ``Application shutdown complete`` and re-raises the captured SIGTERM, so a
        clean stop exits with -SIGTERM (or 0). Any other exit, or a missing log line, fails.
        """
        code = self.terminate()
        log = self.log_path.read_text(encoding="utf-8", errors="replace")
        clean = code in (0, -signal.SIGTERM) and "Application shutdown complete" in log
        if not clean:
            raise AssertionError(
                f"api did not shut down cleanly (exit {code})\n{self.diagnostic()}"
            )

    def restart(self) -> None:
        """Stop gracefully, then start again on the same port and wait for readiness."""
        self.terminate()
        self.port = free_loopback_port()
        self._argv[self._argv.index("--port") + 1] = str(self.port)
        self.start_and_wait_ready()


class WorkerProcess(ManagedProcess):
    """``python -m dkms.worker``; readiness is its ``worker started`` log line."""

    def __init__(self, *, name: str, env: Mapping[str, str], log_dir: Path) -> None:
        super().__init__(
            name=name,
            argv=[sys.executable, "-m", "dkms.worker"],
            env=env,
            log_dir=log_dir,
        )

    def start_and_wait_started(self, timeout: float = READY_TIMEOUT_SECONDS) -> None:
        self.start()
        self.wait_started(timeout)

    def wait_started(self, timeout: float = READY_TIMEOUT_SECONDS) -> None:
        def started() -> bool:
            return WORKER_READY_MARKER in self.log_path.read_text(
                encoding="utf-8", errors="replace"
            )

        wait_for(
            started,
            description=f"{self.name} to log '{WORKER_READY_MARKER}'",
            timeout=timeout,
            diagnostic=self.diagnostic,
            abort=lambda: None if self.is_running else f"the {self.name} process exited",
        )
