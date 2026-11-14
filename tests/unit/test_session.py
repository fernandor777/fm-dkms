from __future__ import annotations

import pytest
from pydantic import SecretStr

from dkms.adapters.db.session import DatabaseNotConfiguredError, build_engine, build_sessionmaker
from dkms.config import Settings


def test_engine_creation_is_lazy_for_unreachable_dsn() -> None:
    # Port 1 on loopback is closed; creating the engine/sessionmaker must not connect.
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql+psycopg://dkms:pw@127.0.0.1:1/dkms"),
    )
    engine = build_engine(settings)
    factory = build_sessionmaker(engine)
    assert factory is not None
    engine.dispose()


def test_engine_hides_bind_parameters_from_error_text() -> None:
    # S11-016c (F-01). The behaviour (no bind value in a driver error) is pinned by the PostgreSQL
    # integration test in tests/integration/test_leak_fixes_s11_016c.py.
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql+psycopg://dkms:pw@127.0.0.1:1/dkms"),
    )
    engine = build_engine(settings)
    assert engine.hide_parameters is True
    engine.dispose()


def test_engine_requires_configured_database_url() -> None:
    with pytest.raises(DatabaseNotConfiguredError):
        build_engine(Settings(_env_file=None))


def test_engine_requires_psycopg_driver() -> None:
    settings = Settings(
        _env_file=None,
        database_url=SecretStr("postgresql://dkms:pw@127.0.0.1:1/dkms"),
    )
    with pytest.raises(ValueError, match="postgresql\\+psycopg"):
        build_engine(settings)
