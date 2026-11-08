"""Fixtures for the process-level E2E suite (MVP-030a).

Fixture chain for one test (teardown runs in reverse):

- ``e2e_db``: a fresh database, migrated to head, with the embedding profile seeded for every
  tenant the suite uses. Dropped last (FORCE).
- ``e2e_processes``: registry of child processes. Each one is killed and reaped at teardown, even
  when the test failed, before the database is dropped.
- ``api``: an ``ApiProcess`` started and ready (``/health/ready`` ok).
- ``make_worker``: starts ``WorkerProcess`` children, optionally paused at a seam step.
- ``worker``: a started worker without the pause seam.
- ``client_for``: ``client_for("alice")`` returns an ``ApiClient`` for that persona against ``api``.

Every test under ``tests/e2e`` gets the ``e2e`` marker automatically. Fixtures FAIL, never skip,
when the DKMS_TEST_* variables are missing.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

import factories
from e2e.client import ANONYMOUS, PERSONAS, ApiClient
from e2e.db import E2EDatabase, create_e2e_database, drop_database, migrate, seed_profiles
from e2e.runner import (
    ApiProcess,
    ManagedProcess,
    ServiceConfig,
    WorkerProcess,
    service_environment,
)
from e2e.world import World, build_world

E2E_DIR = Path(__file__).resolve().parent
SEEDED_TENANTS: tuple[str, ...] = (factories.TENANT_A, factories.TENANT_B)
_REQUIRED_DB_ENV = ("DKMS_TEST_DATABASE_URL", "DKMS_TEST_RUNTIME_DATABASE_URL")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark everything under tests/e2e as ``e2e`` (never ``integration``)."""
    for item in items:
        if E2E_DIR in item.path.parents:
            item.add_marker(pytest.mark.e2e)


@dataclass(frozen=True)
class _DbEnv:
    admin_dsn: str
    runtime_dsn: str


@pytest.fixture(scope="session")
def e2e_config() -> ServiceConfig:
    try:
        return ServiceConfig.from_environ()
    except RuntimeError as exc:
        pytest.fail(str(exc), pytrace=False)


@pytest.fixture(scope="session")
def _db_env() -> _DbEnv:
    missing = [name for name in _REQUIRED_DB_ENV if not os.environ.get(name, "").strip()]
    if missing:
        pytest.fail(
            "process E2E environment incomplete: "
            + ", ".join(missing)
            + ". Run `make test-e2e` (disposable Compose stack) or export DKMS_TEST_* variables.",
            pytrace=False,
        )
    return _DbEnv(
        admin_dsn=os.environ["DKMS_TEST_DATABASE_URL"],
        runtime_dsn=os.environ["DKMS_TEST_RUNTIME_DATABASE_URL"],
    )


@pytest.fixture
def e2e_db(_db_env: _DbEnv) -> Iterator[E2EDatabase]:
    """A fresh migrated database with the embedding profile seeded for the suite's tenants."""
    db = create_e2e_database(_db_env.admin_dsn, _db_env.runtime_dsn)
    try:
        migrate(db)
        seed_profiles(db, SEEDED_TENANTS)
        yield db
    finally:
        drop_database(_db_env.admin_dsn, db.name)


@pytest.fixture
def e2e_processes() -> Iterator[list[ManagedProcess]]:
    registry: list[ManagedProcess] = []
    try:
        yield registry
    finally:
        for process in reversed(registry):
            process.close()


@pytest.fixture
def e2e_log_dir(tmp_path: Path) -> Path:
    return tmp_path / "logs"


@pytest.fixture
def api(
    e2e_db: E2EDatabase,
    e2e_config: ServiceConfig,
    e2e_processes: list[ManagedProcess],
    e2e_log_dir: Path,
) -> Iterator[ApiProcess]:
    """The API as a child process, started and ready."""
    env = service_environment(e2e_config, database_url=e2e_db.runtime_url)
    process = ApiProcess(env=env, log_dir=e2e_log_dir)
    e2e_processes.append(process)
    process.start_and_wait_ready()
    yield process


@pytest.fixture
def make_worker(
    e2e_db: E2EDatabase,
    e2e_config: ServiceConfig,
    e2e_processes: list[ManagedProcess],
    e2e_log_dir: Path,
    tmp_path: Path,
) -> Callable[..., WorkerProcess]:
    """Start a worker process. ``pause_step`` arms the seam; ``pause_file`` is its gate path.

    Pass ``pause_step`` with ``pause_file=None`` to get ``tmp_path/<name>.gate`` by default.
    """
    counter = {"n": 0}

    def _make(
        *,
        pause_step: str | None = None,
        pause_file: Path | None = None,
    ) -> WorkerProcess:
        counter["n"] += 1
        name = f"worker{counter['n']}"
        gate = pause_file
        if pause_step is not None and gate is None:
            gate = tmp_path / f"{name}.gate"
        env = service_environment(
            e2e_config,
            database_url=e2e_db.runtime_url,
            pause_step=pause_step,
            pause_file=gate,
        )
        process = WorkerProcess(name=name, env=env, log_dir=e2e_log_dir)
        e2e_processes.append(process)
        process.start_and_wait_started()
        return process

    return _make


@pytest.fixture
def worker(make_worker: Callable[..., WorkerProcess]) -> WorkerProcess:
    """A started worker without the pause seam."""
    return make_worker()


@pytest.fixture
def client_for(api: ApiProcess) -> Iterator[Callable[[str], ApiClient]]:
    """``client_for(persona)``: a client for ``alice``, ``bob``, ``tenant_b_alice``,
    ``tenant_a_admin`` or ``anonymous``. Clients are closed at teardown."""
    opened: list[ApiClient] = []

    def _client(persona: str) -> ApiClient:
        if persona != ANONYMOUS and persona not in PERSONAS:
            raise ValueError(f"unknown persona: {persona}")
        client = ApiClient(api.base_url, persona)
        opened.append(client)
        return client

    yield _client
    for client in opened:
        client.close()


@pytest.fixture(scope="module")
def seeded_world(
    _db_env: _DbEnv,
    e2e_config: ServiceConfig,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[World]:
    """One database, one API process, one worker process and the seeded world, per module.

    Matrix and leakage cases share this world; mutating cases use scratch resources (world.py).
    """
    db = create_e2e_database(_db_env.admin_dsn, _db_env.runtime_dsn)
    processes: list[ManagedProcess] = []
    world: World | None = None
    try:
        migrate(db)
        seed_profiles(db, SEEDED_TENANTS)
        log_dir = tmp_path_factory.mktemp("seeded-world-logs")
        env = service_environment(e2e_config, database_url=db.runtime_url)
        api = ApiProcess(env=env, log_dir=log_dir)
        processes.append(api)
        api.start_and_wait_ready()
        worker = WorkerProcess(name="worker", env=env, log_dir=log_dir)
        processes.append(worker)
        worker.start_and_wait_started()
        world = build_world(db, api, worker)
        yield world
    finally:
        if world is not None:
            world.close()
        for process in reversed(processes):
            process.close()
        drop_database(_db_env.admin_dsn, db.name)
