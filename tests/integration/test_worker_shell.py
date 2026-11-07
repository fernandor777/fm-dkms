"""MVP-016c worker shell on real PostgreSQL as the dkms_runtime role.

Covers `python -m dkms.worker --once`, the no-open-transaction rule during handler execution, and
two subprocess SIGTERM runs (idle; in-flight past a short deadline). Each test gets its own
database cloned from the migrated template, so claims cannot see other tests' jobs.

Subprocesses receive DKMS_DATABASE_URL built from the runtime DSN (driver postgresql+psycopg) and
DKMS_ENVIRONMENT=test. Readiness and handler progress are read from the worker's log lines, never
from sleeps. Test seams: DKMS_WORKER_TEST_HANDLER=block, DKMS_WORKER_TEST_SHUTDOWN_SECONDS.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from dkms.adapters.db.session import build_sessionmaker
from dkms.application.job_queue import JobQueue
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain.jobs import JobLease
from dkms.worker.handlers import TerminalJobError
from dkms.worker.scheduler import Scheduler

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
BOUND = 60.0  # hang guard for subprocess and event waits, never a timing assertion
FINGERPRINT = "c" * 64


def _driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@pytest.fixture
def worker_db(admin_dsn: str, runtime_base_dsn: str, migrated_db: Any) -> Iterator[str]:
    """Clone of the migrated template; yields the runtime DSN (plain libpq form)."""
    name = f"dkms_t_{uuid4().hex[:16]}"
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(migrated_db.name)
            )
        )
    runtime_dsn = (
        make_url(runtime_base_dsn).set(database=name).render_as_string(hide_password=False)
    )
    try:
        yield runtime_dsn
    finally:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def _seed_pending(engine: Engine) -> tuple[UUID, UUID]:
    """One document, one QUEUED version and one PENDING job (same shape as test_job_queue)."""
    tenant = f"tenant-{uuid4().hex[:12]}"
    doc_id, ver_id, job_id = uuid4(), uuid4(), uuid4()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
                "VALUES (:id, :t, 'alice', 'Permit', 'en', 'alice')"
            ),
            {"id": doc_id, "t": tenant},
        )
        conn.execute(
            text(
                "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                "created_by) VALUES (:id, :t, :d, 1, :key, :sha, 1024, 'text/plain', "
                "'guide.txt', 'QUEUED', 'alice')"
            ),
            {
                "id": ver_id,
                "t": tenant,
                "d": doc_id,
                "key": f"originals/{uuid4()}",
                "sha": "0" * 64,
            },
        )
        conn.execute(
            text(
                "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, "
                "kind, pipeline_fingerprint, run_key, status, attempts, max_attempts) "
                "VALUES (:id, :t, :d, :v, 'INDEX_VERSION', :fp, :rk, 'PENDING', 0, 3)"
            ),
            {"id": job_id, "t": tenant, "d": doc_id, "v": ver_id, "fp": FINGERPRINT, "rk": uuid4()},
        )
    return job_id, ver_id


def _job_row(engine: Engine, job_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT status, attempts, claim_generation, lease_owner, last_error_code "
                    "FROM processing_jobs WHERE id = :id"
                ),
                {"id": job_id},
            )
            .mappings()
            .one()
        )
    return dict(row)


def _version_row(engine: Engine, version_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        row = (
            conn.execute(
                text("SELECT index_status, error_code FROM document_versions WHERE id = :id"),
                {"id": version_id},
            )
            .mappings()
            .one()
        )
    return dict(row)


def _worker_env(runtime_dsn: str, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("DKMS_")}
    env.update(
        DKMS_DATABASE_URL=_driver(runtime_dsn),
        DKMS_ENVIRONMENT="test",
        PYTHONUNBUFFERED="1",
    )
    env.update(extra)
    return env


class _WorkerProcess:
    """A `python -m dkms.worker` child whose merged output is read by a background thread."""

    def __init__(self, runtime_dsn: str, args: list[str], **extra_env: str) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "dkms.worker", *args],
            cwd=REPO_ROOT,
            env=_worker_env(runtime_dsn, **extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._lines: list[str] = []
        self._eof = False
        self._cond = threading.Condition()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            with self._cond:
                self._lines.append(line.rstrip("\n"))
                self._cond.notify_all()
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def wait_for(self, pattern: str) -> str:
        """Block until a log line matches ``pattern`` (returns it) or the process output ends."""
        regex = re.compile(pattern)
        with self._cond:
            ok = self._cond.wait_for(
                lambda: any(regex.search(line) for line in self._lines) or self._eof, timeout=BOUND
            )
        match = next((line for line in self._lines if regex.search(line)), None)
        assert ok and match is not None, f"no log line matched {pattern!r}:\n{self.output()}"
        return match

    def output(self) -> str:
        with self._cond:
            return "\n".join(self._lines)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=BOUND)


class _TypedFailureHandler:
    """Stands in for any handler that fails a claimed job with a typed terminal code."""

    def handle(self, lease: JobLease, should_stop: Any) -> None:
        raise TerminalJobError("UNSUPPORTED_TEST_FILE")


def test_claimed_job_with_a_terminal_typed_failure_is_dead_lettered(worker_db: str) -> None:
    """Claim -> typed terminal failure -> DEAD job and FAILED version, through the real queue.

    The real pipeline's own terminal failure path is covered end to end in
    tests/integration/test_worker_pipeline_e2e.py (INVALID_UTF8 -> DEAD).
    """
    engine = create_engine(_driver(worker_db))
    try:
        job_id, version_id = _seed_pending(engine)
        queue = JobQueue(UnitOfWork(build_sessionmaker(engine)))
        scheduler = Scheduler(
            queue,
            _TypedFailureHandler(),
            worker_id="typed-failure-worker",
            lease_seconds=120,
            heartbeat_seconds=30.0,
        )
        assert scheduler.run_once() is True

        job = _job_row(engine, job_id)
        assert job == {
            "status": "DEAD",
            "attempts": 1,
            "claim_generation": 1,
            "lease_owner": None,
            "last_error_code": "UNSUPPORTED_TEST_FILE",
        }
        assert _version_row(engine, version_id) == {
            "index_status": "FAILED",
            "error_code": "UNSUPPORTED_TEST_FILE",
        }
    finally:
        engine.dispose()


class _CountingQueue(JobQueue):
    def __init__(self, unit_of_work: UnitOfWork) -> None:
        super().__init__(unit_of_work)
        self.beats = 0
        self.two_beats = threading.Event()

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool:
        alive = super().heartbeat(lease, lease_seconds=lease_seconds)
        self.beats += 1
        if self.beats >= 2:
            self.two_beats.set()
        return alive


class _ProbeHandler:
    """Inspects the worker's own backends while the handler runs (no open transaction allowed)."""

    def __init__(self, monitor: Engine, app_name: str, queue: _CountingQueue) -> None:
        self._monitor = monitor
        self._app = app_name
        self._queue = queue
        self.observed: list[tuple[int, int]] = []

    def handle(self, lease: JobLease, should_stop: Any) -> None:
        # Let the parent heartbeat run at least twice, so its connections are part of the probe.
        assert self._queue.two_beats.wait(BOUND)
        with self._monitor.connect() as conn:
            idle = conn.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = :app "
                    "AND state LIKE 'idle in transaction%'"
                ),
                {"app": self._app},
            ).scalar_one()
            total = conn.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :app"),
                {"app": self._app},
            ).scalar_one()
        self.observed.append((int(idle), int(total)))
        raise TerminalJobError("PROBE_DONE")


def test_no_worker_connection_is_in_a_transaction_while_the_handler_runs(worker_db: str) -> None:
    app_name = f"dkms-worker-probe-{uuid4().hex[:8]}"
    worker_engine = create_engine(_driver(worker_db), connect_args={"application_name": app_name})
    monitor = create_engine(_driver(worker_db))
    try:
        job_id, _ = _seed_pending(worker_engine)
        queue = _CountingQueue(UnitOfWork(build_sessionmaker(worker_engine)))
        probe = _ProbeHandler(monitor, app_name, queue)
        scheduler = Scheduler(
            queue,
            probe,
            worker_id="probe-worker",
            lease_seconds=120,
            heartbeat_seconds=0.01,
            supervise_tick_seconds=0.01,
        )
        assert scheduler.run_once() is True

        assert len(probe.observed) == 1
        idle, total = probe.observed[0]
        assert idle == 0, "a worker connection held a transaction during handler execution"
        assert total >= 1, "the probe did not observe the worker's connections"
        assert _job_row(monitor, job_id)["status"] == "DEAD"
    finally:
        worker_engine.dispose()
        monitor.dispose()


def test_sigterm_on_an_idle_worker_exits_zero_promptly(worker_db: str) -> None:
    # The block seam keeps startup free of model and S3 configuration; this worker never claims.
    worker = _WorkerProcess(worker_db, [], DKMS_WORKER_TEST_HANDLER="block")
    try:
        worker.wait_for(r"worker started worker_id=\S+ mode=continuous")
        started = time.monotonic()
        worker.proc.send_signal(signal.SIGTERM)
        code = worker.proc.wait(timeout=BOUND)
        elapsed = time.monotonic() - started
    finally:
        worker.close()
    assert code == 0, worker.output()
    assert elapsed < 5.0, f"idle shutdown took {elapsed:.2f}s"


def test_sigterm_past_the_deadline_abandons_the_job_and_leaves_its_lease(worker_db: str) -> None:
    engine = create_engine(_driver(worker_db))
    worker = _WorkerProcess(
        worker_db,
        [],
        DKMS_WORKER_TEST_HANDLER="block",
        DKMS_WORKER_TEST_SHUTDOWN_SECONDS="1",
    )
    try:
        job_id, version_id = _seed_pending(engine)
        worker.wait_for(rf"test handler blocking on job {job_id}")
        match = re.search(r"worker started worker_id=(\S+)", worker.output())
        assert match is not None, worker.output()
        worker_id = match.group(1)
        worker.proc.send_signal(signal.SIGTERM)
        code = worker.proc.wait(timeout=BOUND)
        output = worker.output()

        assert code == 0, output
        assert "abandoned" in output
        job = _job_row(engine, job_id)
        assert job["status"] == "LEASED"
        assert job["lease_owner"] == worker_id
        assert job["attempts"] == 1
        assert job["claim_generation"] == 1
        assert job["last_error_code"] is None
        assert _version_row(engine, version_id) == {
            "index_status": "PROCESSING",
            "error_code": None,
        }
    finally:
        worker.close()
        engine.dispose()
