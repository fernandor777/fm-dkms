"""Worker process entry point: ``python -m dkms.worker [--once]`` (MVP-016c).

Exit codes: 0 clean exit (including a shutdown that abandons a job at the deadline, and ``--once``
with no job), 1 runtime failure (for example the database is unreachable, or the BGE-M3 model does
not load within ``DKMS_EMBEDDING_LOAD_TIMEOUT_SECONDS``; no job is claimed then), 2 configuration
error (including missing model artifacts or an unbuildable collaborator).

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
from dataclasses import dataclass
from typing import Final

from pydantic import ValidationError

from dkms.adapters.db.session import DatabaseNotConfiguredError, build_engine, build_sessionmaker
from dkms.adapters.embeddings.bge_m3 import BgeM3EmbeddingProvider
from dkms.adapters.embeddings.http import HttpEmbeddingProvider
from dkms.adapters.temp_dirs import sweep_stale_temp_dirs
from dkms.application.indexing_service import STAGE_DIR_PREFIX
from dkms.application.job_gauges import MetricsSampler
from dkms.application.job_queue import JobQueue
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.telemetry.logging import configure_logging
from dkms.worker.handlers import BlockingTestHandler, JobHandler
from dkms.worker.process_hardening import HardeningError, harden_process
from dkms.worker.scheduler import SHUTDOWN_DEADLINE_SECONDS, Scheduler
from dkms.worker.subprocess_parser import PARSE_DIR_PREFIX
from dkms.worker.wiring import WiringError, build_pipeline

# Providers that must be ready before a job is claimed: the model in this process, or the
# embedder service.
LoadableEmbedder = BgeM3EmbeddingProvider | HttpEmbeddingProvider

EXIT_OK: Final = 0
EXIT_RUNTIME_ERROR: Final = 1
EXIT_CONFIG_ERROR: Final = 2

TEST_HANDLER_ENV: Final = "DKMS_WORKER_TEST_HANDLER"
TEST_SHUTDOWN_ENV: Final = "DKMS_WORKER_TEST_SHUTDOWN_SECONDS"

_UNSAFE_CHARS: Final = re.compile(r"[^A-Za-z0-9._-]")

logger = logging.getLogger("dkms.worker")


class _ConfigError(Exception):
    pass


@dataclass(frozen=True)
class SelectedHandler:
    """The job handler, plus the BGE-M3 provider that must be loaded before claiming (or None)."""

    handler: JobHandler
    model: LoadableEmbedder | None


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


def select_handler(
    settings: Settings, *, unit_of_work: UnitOfWork, queue: JobQueue
) -> SelectedHandler:
    """The real indexing pipeline, or the test-only blocking handler when ``DKMS_ENVIRONMENT=test``.

    Raises :class:`WiringError` when a collaborator cannot be built from the configuration.
    """
    mode = _test_seam_value(settings, TEST_HANDLER_ENV)
    if mode is None:
        components = build_pipeline(settings, unit_of_work=unit_of_work, queue=queue)
        model = components.embedder if isinstance(components.embedder, LoadableEmbedder) else None
        return SelectedHandler(handler=components.handler, model=model)
    if mode == "block":
        return SelectedHandler(handler=BlockingTestHandler(), model=None)
    raise _ConfigError(f"{TEST_HANDLER_ENV} has an unknown value")


def load_embedding_model(provider: LoadableEmbedder, timeout_seconds: float) -> bool:
    """Load the model in a helper thread, waiting at most ``timeout_seconds``. True when loaded.

    On timeout or failure the caller must not claim jobs. The helper thread is a daemon, so a
    load that hangs cannot keep the process alive. Only exception types are logged, never text.
    """
    failures: list[BaseException] = []

    def _load() -> None:
        try:
            provider.load()
        except BaseException as exc:  # reported below; the thread must never raise
            failures.append(exc)

    thread = threading.Thread(target=_load, name="embedding-load", daemon=True)
    thread.start()
    thread.join(timeout_seconds)
    if thread.is_alive():
        logger.error(
            "embedding model did not load within %s seconds; no jobs will be claimed",
            timeout_seconds,
        )
        return False
    if failures:
        logger.error(
            "embedding model failed to load error=%s; no jobs will be claimed",
            type(failures[0]).__name__,
        )
        return False
    logger.info("embedding model loaded model_id=%s", provider.model_id)
    return True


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


# The worker's own prefixes: parse child directories and the staged original (S11-016c, F-07).
WORKER_TEMP_PREFIXES: Final = (PARSE_DIR_PREFIX, STAGE_DIR_PREFIX)


def _sweep_stale_temp_dirs_at_startup() -> None:
    """Remove temp directories left by a worker that died mid-job. Never stops startup."""
    try:
        removed = sweep_stale_temp_dirs(WORKER_TEMP_PREFIXES)
    except Exception:
        logger.warning("stale temporary directory sweep failed; continuing", exc_info=True)
        return
    if removed:
        logger.info("removed %d stale worker temporary directories", removed)


def _describe_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(item) for item in error["loc"]) or "settings"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    configure_logging(level="INFO", json=True)
    try:
        harden_process()  # first: before secrets are loaded or any child is started
    except HardeningError as exc:
        logger.error("worker not started: %s", exc)
        return EXIT_RUNTIME_ERROR
    try:
        settings = Settings()
        engine = build_engine(settings)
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
        unit_of_work = UnitOfWork(build_sessionmaker(engine))
        queue = JobQueue(
            unit_of_work, refresh_lexical_max_leased=settings.refresh_lexical_max_leased
        )
        selected = select_handler(settings, unit_of_work=unit_of_work, queue=queue)
    except WiringError as exc:
        print(f"error: invalid configuration: {exc}", file=sys.stderr)
        engine.dispose()
        return EXIT_CONFIG_ERROR
    except Exception:
        logger.exception("worker could not build its pipeline")
        engine.dispose()
        return EXIT_RUNTIME_ERROR

    try:
        if selected.model is not None and not load_embedding_model(
            selected.model, settings.embedding_load_timeout_seconds
        ):
            return EXIT_RUNTIME_ERROR
        scheduler = Scheduler(
            queue,
            selected.handler,
            worker_id=worker_id,
            lease_seconds=settings.worker_lease_seconds,
            heartbeat_seconds=float(settings.worker_heartbeat_seconds),
            stop=stop,
            shutdown_deadline_seconds=deadline,
            on_tick=MetricsSampler(build_sessionmaker(engine)),
            can_claim=(
                selected.model.documents_available
                if isinstance(selected.model, HttpEmbeddingProvider)
                else None
            ),
        )
        mode = "once" if args.once else "continuous"
        logger.info("worker started worker_id=%s mode=%s", worker_id, mode)
        _sweep_stale_temp_dirs_at_startup()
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
