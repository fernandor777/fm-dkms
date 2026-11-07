"""Worker process entry point: ``python -m dkms.worker [--once]`` (MVP-016c).

Exit codes: 0 clean exit (including a shutdown that abandons a job at the deadline, and ``--once``
with no job), 1 runtime failure (for example the database is unreachable), 2 configuration error.

Test seams (honored only when ``DKMS_ENVIRONMENT=test``; ignored with a warning in ``development``
and ``production``, so a deployment that forgets ``production`` never gets them):
- ``DKMS_WORKER_TEST_HANDLER=block``: :class:`BlockingTestHandler`, ignores ``should_stop``.
- ``DKMS_WORKER_TEST_SHUTDOWN_SECONDS=<float>``: replaces the 30 s shutdown deadline.
Settings values and DSNs are never logged.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import secrets
import signal
import socket
import sys
import threading
from collections.abc import Sequence
from typing import Final

from pydantic import ValidationError

from dkms.adapters.db.session import DatabaseNotConfiguredError, build_engine, build_sessionmaker
from dkms.application.job_queue import JobQueue
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.worker.handlers import BlockingTestHandler, JobHandler, UnimplementedHandler
from dkms.worker.scheduler import SHUTDOWN_DEADLINE_SECONDS, Scheduler
from dkms.worker.subprocess_parser import sweep_stale_parse_dirs

EXIT_OK: Final = 0
EXIT_RUNTIME_ERROR: Final = 1
EXIT_CONFIG_ERROR: Final = 2

TEST_HANDLER_ENV: Final = "DKMS_WORKER_TEST_HANDLER"
TEST_SHUTDOWN_ENV: Final = "DKMS_WORKER_TEST_SHUTDOWN_SECONDS"

_UNSAFE_CHARS: Final = re.compile(r"[^A-Za-z0-9._-]")

logger = logging.getLogger("dkms.worker")


class _ConfigError(Exception):
    pass


def make_worker_id() -> str:
    """Opaque ``<host>-<pid>-<random>`` identifier (at most 128 characters, no secrets)."""
    host = _UNSAFE_CHARS.sub("-", socket.gethostname())[:48] or "host"
    return f"{host}-{os.getpid()}-{secrets.token_hex(4)}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dkms.worker")
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one claim cycle (reap, claim at most one job, run it) and exit",
    )
    return parser


def _test_seam_value(settings: Settings, env_name: str) -> str | None:
    """The seam's raw value, honored only when ``DKMS_ENVIRONMENT=test``; ``None`` otherwise.

    An unset or blank variable is ``None`` silently. A set variable outside ``test`` is ignored
    with a warning that names the variable and the environment, never its value.
    """
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return None
    if settings.environment != "test":
        logger.warning("%s is ignored when DKMS_ENVIRONMENT=%s", env_name, settings.environment)
        return None
    return raw


def select_handler(settings: Settings) -> JobHandler:
    """The placeholder handler, or the test-only blocking handler when ``DKMS_ENVIRONMENT=test``."""
    mode = _test_seam_value(settings, TEST_HANDLER_ENV)
    if mode is None:
        return UnimplementedHandler()
    if mode == "block":
        return BlockingTestHandler()
    raise _ConfigError(f"{TEST_HANDLER_ENV} has an unknown value")


def shutdown_deadline(settings: Settings) -> float:
    """The 30 s shutdown deadline, or the test override when ``DKMS_ENVIRONMENT=test``."""
    raw = _test_seam_value(settings, TEST_SHUTDOWN_ENV)
    if raw is None:
        return SHUTDOWN_DEADLINE_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise _ConfigError(f"{TEST_SHUTDOWN_ENV} must be a number") from exc
    if value <= 0:
        raise _ConfigError(f"{TEST_SHUTDOWN_ENV} must be positive")
    return value


def _install_signal_handlers(stop: threading.Event) -> None:
    if threading.current_thread() is not threading.main_thread():
        return

    def _request_stop(signum: int, frame: object) -> None:
        # No logging here: the scheduler logs the shutdown when it observes the stop event.
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)


def _sweep_stale_parse_dirs_at_startup() -> None:
    """Remove temp directories left by a worker that died mid-parse. Never stops startup."""
    try:
        removed = sweep_stale_parse_dirs()
    except Exception:
        logger.warning("stale parse directory sweep failed; continuing", exc_info=True)
        return
    if removed:
        logger.info("removed %d stale parse temporary directories", removed)


def _describe_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(item) for item in error["loc"]) or "settings"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    try:
        settings = Settings()
        engine = build_engine(settings)
        handler = select_handler(settings)
        deadline = shutdown_deadline(settings)
    except ValidationError as exc:
        print(f"error: invalid configuration: {_describe_validation_error(exc)}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    except (DatabaseNotConfiguredError, ValueError, _ConfigError) as exc:
        print(f"error: invalid configuration: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    stop = threading.Event()
    _install_signal_handlers(stop)
    worker_id = make_worker_id()
    try:
        queue = JobQueue(UnitOfWork(build_sessionmaker(engine)))
        scheduler = Scheduler(
            queue,
            handler,
            worker_id=worker_id,
            lease_seconds=settings.worker_lease_seconds,
            heartbeat_seconds=float(settings.worker_heartbeat_seconds),
            stop=stop,
            shutdown_deadline_seconds=deadline,
        )
        mode = "once" if args.once else "continuous"
        logger.info("worker started worker_id=%s mode=%s", worker_id, mode)
        _sweep_stale_parse_dirs_at_startup()
        if args.once:
            scheduler.run_once()
        else:
            scheduler.run_forever()
    except Exception:
        logger.exception("worker stopped by a runtime error")
        return EXIT_RUNTIME_ERROR
    finally:
        engine.dispose()
    logger.info("worker exited cleanly worker_id=%s", worker_id)
    return EXIT_OK
