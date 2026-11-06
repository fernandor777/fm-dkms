"""Database fixtures for migration and schema tests (MVP-006).

Every module gets its own throwaway database, `dkms_t_<random>`, created with CREATE DATABASE
through the superuser DSN (DKMS_TEST_DATABASE_URL). Migrations are applied to it by running the
real `alembic upgrade head` in a subprocess with DKMS_MIGRATION_DATABASE_URL, the same way the
migrate Compose service does. The database is dropped with FORCE at module teardown.

Fixtures FAIL (never skip) when DKMS_TEST_DATABASE_URL or DKMS_TEST_RUNTIME_DATABASE_URL is
missing. DKMS_TEST_RUNTIME_DATABASE_URL names the dkms_runtime login role; its password is
reused for the same role on each throwaway database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
REQUIRED_ENV = ("DKMS_TEST_DATABASE_URL", "DKMS_TEST_RUNTIME_DATABASE_URL")
HEAD_REVISION = "0001_documents_uploads_audit"


@dataclass(frozen=True)
class DatabaseTarget:
    """Connection strings for one throwaway database (libpq URI form, psycopg 3)."""

    name: str
    migrator_dsn: str
    runtime_dsn: str

    @property
    def migrator_sqlalchemy_url(self) -> str:
        return with_driver(self.migrator_dsn)


def with_database(dsn: str, database: str) -> str:
    return make_url(dsn).set(database=database).render_as_string(hide_password=False)


def with_driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(
            f"integration environment incomplete: {name} is not set. Run `make test-integration` "
            "(disposable Compose stack) or export the DKMS_TEST_* variables (docs/environment.md).",
            pytrace=False,
        )
    return value


@pytest.fixture(scope="session")
def admin_dsn() -> str:
    """Superuser/migrator DSN on the `dkms` database (plain libpq URI)."""
    for name in REQUIRED_ENV:
        _required(name)
    return (
        make_url(_required("DKMS_TEST_DATABASE_URL"))
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )


@pytest.fixture(scope="session")
def runtime_base_dsn() -> str:
    """dkms_runtime login DSN on the `dkms` database (plain libpq URI)."""
    return (
        make_url(_required("DKMS_TEST_RUNTIME_DATABASE_URL"))
        .set(drivername="postgresql")
        .render_as_string(hide_password=False)
    )


def _new_target(admin_dsn: str, runtime_base_dsn: str) -> DatabaseTarget:
    name = f"dkms_t_{uuid.uuid4().hex[:16]}"
    return DatabaseTarget(
        name=name,
        migrator_dsn=with_database(admin_dsn, name),
        runtime_dsn=with_database(runtime_base_dsn, name),
    )


def create_database(admin_dsn: str, name: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def drop_database(admin_dsn: str, name: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def _run_alembic(
    migrator_sqlalchemy_url: str, *args: str, timeout: int = 300
) -> subprocess.CompletedProcess[str]:
    """Run the real Alembic CLI (python -m alembic) against the given migrator DSN."""
    env = {**os.environ, "DKMS_MIGRATION_DATABASE_URL": migrator_sqlalchemy_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@pytest.fixture
def run_alembic() -> Callable[..., subprocess.CompletedProcess[str]]:
    """Expose the real Alembic CLI runner to test modules."""
    return _run_alembic


@pytest.fixture(scope="module")
def migrated_db(admin_dsn: str, runtime_base_dsn: str) -> Iterator[DatabaseTarget]:
    """Empty database upgraded to head by `alembic upgrade head`."""
    target = _new_target(admin_dsn, runtime_base_dsn)
    create_database(admin_dsn, target.name)
    try:
        result = _run_alembic(target.migrator_sqlalchemy_url, "upgrade", "head")
        assert result.returncode == 0, f"alembic upgrade head failed:\n{result.stderr}"
        yield target
    finally:
        drop_database(admin_dsn, target.name)


@pytest.fixture
def empty_db(admin_dsn: str, runtime_base_dsn: str) -> Iterator[DatabaseTarget]:
    """Fresh database with no migrations applied (function scope)."""
    target = _new_target(admin_dsn, runtime_base_dsn)
    create_database(admin_dsn, target.name)
    try:
        yield target
    finally:
        drop_database(admin_dsn, target.name)
