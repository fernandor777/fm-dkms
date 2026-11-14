"""S11-016c leak fixes checked against real PostgreSQL and real uvicorn processes.

- F-01: a driver error with a marker in its text is not written by the API server log, and the
  engine does not print bind values.
- F-05: the uvicorn access log line has no query string.
- F-11: the PostgreSQL server is configured with log_error_verbosity = terse, and the client still
  receives DETAIL.

Each log test first runs a control: the same server with uvicorn's default logging must show the
marker. Without that control a passing test would prove nothing. Nothing here is skipped: a missing
DKMS_TEST_* variable fails through the integration fixtures.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from tests.integration.conftest import with_driver
from tests.integration.leak_probe_app import MARKER_ENV, PROBE_PATH

from dkms.adapters.db.session import build_engine
from dkms.config import Settings

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_LOG_CONFIG = REPO_ROOT / "src" / "dkms" / "telemetry" / "uvicorn_log_config.json"
PROBE_FACTORY = "tests.integration.leak_probe_app:create_probe_app"
APP_FACTORY = "dkms.main:create_app"
READY_SECONDS = 30.0
EXIT_SECONDS = 20.0


def _marker(kind: str) -> str:
    return f"MARKER-S11016C-{kind}-{uuid.uuid4().hex[:12].upper()}"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _run_uvicorn(
    factory: str,
    *,
    log_config: Path | None,
    paths: list[str],
    extra_env: dict[str, str],
) -> str:
    """Start uvicorn, send one request per path, stop it with SIGTERM, return stdout and stderr."""
    port = _free_port()
    argv = [
        sys.executable,
        "-m",
        "uvicorn",
        "--factory",
        factory,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    if log_config is not None:
        argv += ["--log-config", str(log_config)]
    env = {**os.environ, "DKMS_ENVIRONMENT": "test", **extra_env}
    process = subprocess.Popen(
        argv,
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        # Readiness is a TCP connect, so the readiness check adds no access-log line of its own.
        deadline = time.monotonic() + READY_SECONDS
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                pass
            if process.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"uvicorn did not become ready: exit={process.poll()}")
            time.sleep(0.1)
        with httpx.Client(timeout=10) as client:
            for path in paths:
                client.get(f"http://127.0.0.1:{port}{path}")
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
    output, _ = process.communicate(timeout=EXIT_SECONDS)
    return output


def _json_records(output: str) -> list[dict[str, Any]]:
    """The DKMS JSON lines of a server output (other lines are not DKMS records)."""
    records: list[dict[str, Any]] = []
    for line in output.splitlines():
        if line.startswith("{"):
            records.append(json.loads(line))
    return records


def _access_events(output: str) -> list[str]:
    return [r["event"] for r in _json_records(output) if r.get("logger") == "uvicorn.access"]


# ----------------------------------------------------------------- F-01: engine


def test_engine_error_text_has_no_bind_values(admin_dsn: str) -> None:
    runtime_dsn = with_driver(admin_dsn)
    marker = _marker("ENGINE")
    statement = text("SELECT CAST(:title AS text), 1 / 0")
    settings = Settings(_env_file=None, database_url=SecretStr(runtime_dsn))

    hidden = build_engine(settings)
    try:
        with pytest.raises(DBAPIError) as hidden_error, hidden.connect() as connection:
            connection.execute(statement, {"title": marker})
    finally:
        hidden.dispose()
    assert marker not in str(hidden_error.value)
    assert "hide_parameters=True" in str(hidden_error.value)

    # Control: the same statement on an engine without hide_parameters prints the bind value.
    plain = create_engine(runtime_dsn)
    try:
        with pytest.raises(DBAPIError) as plain_error, plain.connect() as connection:
            connection.execute(statement, {"title": marker})
    finally:
        plain.dispose()
    assert marker in str(plain_error.value)


# ----------------------------------------------------------------- F-01: uvicorn.error


def test_uvicorn_error_log_does_not_carry_driver_error_text(admin_dsn: str) -> None:
    marker = _marker("DRIVER")
    extra = {MARKER_ENV: marker, "DKMS_TEST_RUNTIME_DATABASE_URL": with_driver(admin_dsn)}

    control = _run_uvicorn(PROBE_FACTORY, log_config=None, paths=[PROBE_PATH], extra_env=extra)
    assert marker in control, "control: uvicorn's default traceback must carry the marker"

    output = _run_uvicorn(
        PROBE_FACTORY, log_config=PRODUCTION_LOG_CONFIG, paths=[PROBE_PATH], extra_env=extra
    )
    assert marker not in output
    records = _json_records(output)
    unhandled = [r for r in records if r.get("event", "").startswith("Exception in ASGI")]
    assert unhandled, "the error must still be logged, through the DKMS handler"
    assert unhandled[0]["logger"] == "uvicorn.error"
    assert unhandled[0]["exc_type"] == "DataError"


# ----------------------------------------------------------------- F-05: access log


def test_access_log_line_has_no_query_string() -> None:
    marker = _marker("REF")
    path = f"/health/live?reference_id={marker}&cursor=abc"

    control = _run_uvicorn(APP_FACTORY, log_config=None, paths=[path], extra_env={})
    assert marker in control, "control: uvicorn's default access log must carry the query"

    output = _run_uvicorn(APP_FACTORY, log_config=PRODUCTION_LOG_CONFIG, paths=[path], extra_env={})
    assert marker not in output
    assert "reference_id" not in output
    assert "cursor" not in output
    events = _access_events(output)
    assert events, "the access log must still have one line per request"
    assert all('"GET /health/live HTTP/1.1" 200' in event for event in events)
    assert all("?" not in event for event in events)


def test_access_log_keeps_one_line_per_request() -> None:
    output = _run_uvicorn(
        APP_FACTORY,
        log_config=PRODUCTION_LOG_CONFIG,
        paths=["/health/live", "/health/live?x=1"],
        extra_env={},
    )
    events = _access_events(output)
    assert len(events) == 2
    assert all('"GET /health/live HTTP/1.1" 200' in event for event in events)


# ----------------------------------------------------------------- F-11: PostgreSQL


def test_postgres_server_logs_terse_error_verbosity(admin_dsn: str) -> None:
    with psycopg.connect(admin_dsn) as connection:
        value = connection.execute("SHOW log_error_verbosity").fetchone()
    assert value == ("terse",)


def test_client_still_receives_detail_for_unique_violations(admin_dsn: str) -> None:
    # terse changes the server log only. The client error keeps its DETAIL line, so the existing
    # tests that read key values from the client keep their assertions.
    table = f"probe_s11016c_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        connection.execute(f"CREATE TABLE {table} (k text PRIMARY KEY)")
        try:
            connection.execute(f"INSERT INTO {table} VALUES ('MARKER-KEY-S11016C')")
            with pytest.raises(psycopg.errors.UniqueViolation) as caught:
                connection.execute(f"INSERT INTO {table} VALUES ('MARKER-KEY-S11016C')")
            detail = caught.value.diag.message_detail
            assert detail == "Key (k)=(MARKER-KEY-S11016C) already exists."
        finally:
            connection.execute(f"DROP TABLE {table}")
