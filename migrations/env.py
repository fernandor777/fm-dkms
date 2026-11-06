"""Alembic environment: the migrator role only (plan 4.2, MVP-006).

The database URL comes ONLY from DKMS_MIGRATION_DATABASE_URL (a postgresql+psycopg:// DSN for
the schema owner/migrator). The runtime DSN (DKMS_DATABASE_URL) is never read here. Importing
this module performs no connection; `alembic upgrade head --sql` needs no database server.
Application settings are not loaded, so no DKMS_* runtime configuration is required.

Autogenerate is disabled: target_metadata is None. The ORM models in dkms.adapters.db.models
intentionally do not mirror CHECK constraints, triggers, deferred foreign keys or grants, so
comparing them with the database would be misleading. Every schema change is hand-written SQL.

Online upgrades take a session-level PostgreSQL advisory lock (MIGRATION_LOCK_ID) so two
concurrent `alembic upgrade` runs against one database serialize: the second waits, then sees
head and changes nothing.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool, text

MIGRATION_URL_ENV = "DKMS_MIGRATION_DATABASE_URL"
REQUIRED_DRIVER_PREFIX = "postgresql+psycopg://"
# Fixed session-level advisory lock key for schema migrations (not derived from anything secret).
MIGRATION_LOCK_ID = 727_266_000_001

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Autogenerate disabled on purpose: see the module docstring and docs/adr/003-migrations.md.
target_metadata = None


def _migration_url() -> str:
    url = os.environ.get(MIGRATION_URL_ENV, "").strip()
    if not url:
        raise RuntimeError(
            f"{MIGRATION_URL_ENV} is not set. Set it to the migrator DSN, for example "
            "postgresql+psycopg://dkms:<password>@<host>:5432/dkms. The runtime DSN is never used "
            "for migrations. See docs/environment.md."
        )
    if not url.startswith(REQUIRED_DRIVER_PREFIX):
        raise RuntimeError(
            f"{MIGRATION_URL_ENV} must use the {REQUIRED_DRIVER_PREFIX} driver prefix"
        )
    return url


def run_migrations_offline() -> None:
    """Emit SQL to stdout (`alembic upgrade head --sql`) without connecting."""
    context.configure(
        url=_migration_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_migration_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            # Take the session lock outside the migration transaction and commit it, so the
            # lock survives while Alembic runs its own transaction(s).
            connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_ID})
            connection.commit()
            try:
                context.configure(connection=connection, target_metadata=target_metadata)
                with context.begin_transaction():
                    context.run_migrations()
            finally:
                # End any failed transaction, then release the lock explicitly.
                connection.rollback()
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_ID}
                )
                connection.commit()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
