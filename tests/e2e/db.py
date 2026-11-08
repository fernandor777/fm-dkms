"""Per-test PostgreSQL databases and DB helpers for the process E2E suite (MVP-030a).

Every test gets its own database, ``dkms_e2e_<random>``, created through the superuser DSN
(``DKMS_TEST_DATABASE_URL``). The real ``alembic upgrade head`` runs against it in a subprocess, the
same way the migrate service does, and the embedding profile is seeded with the CLI's own
``seed_profile`` function (the code path behind ``python -m dkms.cli seed-profile``). The
database is dropped with FORCE at teardown, after the processes that use it have been stopped.

This module repeats the small helpers of ``tests/integration/conftest.py`` on purpose: the e2e suite
must not import integration fixtures, so that a change there cannot silently change process tests.

Reads use a read-only transaction. Writes are limited to the seeding call and ``expire_lease``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import psycopg
from psycopg import sql
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from dkms.cli.models import seed_profile
from dkms.config import EMBEDDING_MODEL_REVISION

__all__ = [
    "E2EDatabase",
    "create_e2e_database",
    "drop_database",
    "migrate",
    "audit_rows",
    "object_keys",
    "seed_profiles",
]

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
DRIVER = "postgresql+psycopg"
MIGRATION_TIMEOUT_SECONDS = 300
CONNECT_TIMEOUT_SECONDS = 10

Role = Literal["admin", "runtime"]


def _libpq(dsn: str, database: str | None = None) -> str:
    url = make_url(dsn).set(drivername="postgresql")
    if database is not None:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


def _sqlalchemy(dsn: str, database: str | None = None) -> str:
    url = make_url(dsn).set(drivername=DRIVER)
    if database is not None:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


@dataclass(frozen=True)
class E2EDatabase:
    """One throwaway database. ``admin_dsn``: migrator/superuser; ``runtime_dsn``: dkms_runtime."""

    name: str
    admin_dsn: str  # plain libpq URI, superuser on the `dkms` cluster
    runtime_dsn: str  # plain libpq URI, dkms_runtime on this database

    @property
    def runtime_url(self) -> str:
        """SQLAlchemy URL for DKMS_DATABASE_URL (the API and worker processes)."""
        return _sqlalchemy(self.runtime_dsn)

    @property
    def migrator_url(self) -> str:
        return _sqlalchemy(self.admin_dsn, self.name)

    def engine(self, role: Role = "admin") -> Engine:
        url = self.migrator_url if role == "admin" else self.runtime_url
        return create_engine(url, poolclass=NullPool)

    def read(
        self, statement: str, params: Mapping[str, Any] | None = None, *, role: Role = "admin"
    ) -> list[dict[str, Any]]:
        """Run one SELECT inside a read-only transaction and return its rows as dicts."""
        engine = self.engine(role)
        try:
            with engine.connect() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = conn.execute(text(statement), dict(params or {})).mappings().all()
                conn.rollback()
                return [dict(row) for row in rows]
        finally:
            engine.dispose()

    def expire_lease(self, job_id: uuid.UUID) -> int:
        """Force the job's lease into the past (the lease-expiry path of recovery, plan 8.2).

        Returns the number of rows changed; 1 means the job was LEASED and is now reclaimable.
        """
        engine = self.engine("admin")
        try:
            with engine.begin() as conn:
                result = conn.execute(
                    text(
                        "UPDATE processing_jobs "
                        "SET lease_until = clock_timestamp() - interval '1 second' "
                        "WHERE id = :id AND status = 'LEASED'"
                    ),
                    {"id": job_id},
                )
                return int(result.rowcount)
        finally:
            engine.dispose()


def audit_rows(db: E2EDatabase, request_id: str | None = None) -> list[dict[str, Any]]:
    """Audit rows (read-only), optionally only those written for one request ID."""
    if request_id is None:
        rows = db.read(
            "SELECT tenant_id, actor_user_id, request_id, action, outcome, document_id, "
            "collection_id, document_version_id, metadata FROM audit_events ORDER BY occurred_at"
        )
    else:
        rows = db.read(
            "SELECT tenant_id, actor_user_id, request_id, action, outcome, document_id, "
            "collection_id, document_version_id, metadata FROM audit_events "
            "WHERE request_id = :r ORDER BY occurred_at",
            {"r": request_id},
        )
    return rows


def object_keys(db: E2EDatabase, document_id: str) -> list[str]:
    """Stored object keys of one document's versions (for leakage checks only)."""
    rows = db.read(
        "SELECT object_key FROM document_versions WHERE document_id = :d",
        {"d": document_id},
    )
    return [str(row["object_key"]) for row in rows]


def create_e2e_database(admin_dsn: str, runtime_base_dsn: str) -> E2EDatabase:
    """Create an empty throwaway database. The caller must drop it with :func:`drop_database`."""
    name = f"dkms_e2e_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(
        _libpq(admin_dsn), autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS
    ) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return E2EDatabase(
        name=name,
        admin_dsn=_libpq(admin_dsn),
        runtime_dsn=_libpq(runtime_base_dsn, name),
    )


def drop_database(admin_dsn: str, name: str) -> None:
    with psycopg.connect(
        _libpq(admin_dsn), autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS
    ) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def migrate(db: E2EDatabase) -> None:
    """Run the real Alembic CLI to head with the migrator DSN. Raises with stderr on failure."""
    env = {**os.environ, "DKMS_MIGRATION_DATABASE_URL": db.migrator_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), "upgrade", "head"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=MIGRATION_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"alembic upgrade head failed:\n{result.stderr}")


def seed_profiles(db: E2EDatabase, tenants: Iterable[str]) -> None:
    """Seed the active BGE-M3 profile (fake-compatible identity) for each tenant, idempotently."""
    engine = db.engine("admin")
    try:
        for tenant in tenants:
            seed_profile(engine, tenant, EMBEDDING_MODEL_REVISION)
    finally:
        engine.dispose()
