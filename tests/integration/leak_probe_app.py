"""Probe application for S11-016c (F-01). Test-only: never part of the product.

``uvicorn --factory tests.integration.leak_probe_app:create_probe_app`` serves the real application
with one extra route. The route runs a real PostgreSQL statement whose error text carries the marker
(PostgreSQL echoes the rejected value), so the driver error escapes the route as an unhandled 500.
The marker comes from ``DKMS_S11016C_PROBE_MARKER`` so each test run controls it.
"""

from __future__ import annotations

import os

from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url

from dkms.adapters.db.session import build_engine
from dkms.config import Settings
from dkms.main import create_app

PROBE_PATH = "/__probe/driver-error"
MARKER_ENV = "DKMS_S11016C_PROBE_MARKER"


def create_probe_app() -> FastAPI:
    runtime_dsn = make_url(os.environ["DKMS_TEST_RUNTIME_DATABASE_URL"]).set(
        drivername="postgresql+psycopg"
    )
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr(runtime_dsn.render_as_string(hide_password=False)),
    )
    app = create_app(settings)
    engine = build_engine(settings)
    marker = os.environ[MARKER_ENV]

    def driver_error() -> dict[str, bool]:
        with engine.connect() as connection:
            connection.execute(text("SELECT CAST(:title AS integer)"), {"title": marker})
        return {"unreachable": True}

    app.add_api_route(PROBE_PATH, driver_error, methods=["GET"])
    return app
