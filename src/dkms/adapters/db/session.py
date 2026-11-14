"""Lazy synchronous SQLAlchemy engine and sessionmaker factories (MVP-003).

Neither function opens a connection: ``create_engine`` only parses the URL and
loads the psycopg DBAPI module. Connections happen on first use. No schema
creation (``create_all``) is performed here; migrations are owned by Alembic.
"""

from __future__ import annotations

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from dkms.config import Settings

REQUIRED_DRIVER = "postgresql+psycopg"


class DatabaseNotConfiguredError(RuntimeError):
    """Raised when a database engine is requested without DKMS_DATABASE_URL."""


def build_engine(settings: Settings) -> Engine:
    """Create a lazy engine for the configured PostgreSQL DSN."""
    if settings.database_url is None:
        raise DatabaseNotConfiguredError("DKMS_DATABASE_URL is not configured")
    url = make_url(settings.database_url.get_secret_value())
    if url.get_backend_name() + "+" + url.get_driver_name() != REQUIRED_DRIVER:
        raise ValueError("DKMS_DATABASE_URL must use the postgresql+psycopg driver")
    # hide_parameters (S11-016c, F-01): SQLAlchemy error text must not carry bind values (titles,
    # metadata, idempotency keys). The statement text stays; the "[parameters: ...]" suffix goes.
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)


def build_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    """Create a sessionmaker bound to ``engine``; sessions are request/use-case scoped."""
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
