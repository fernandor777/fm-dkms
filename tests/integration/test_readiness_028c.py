"""MVP-028c: readiness and keyword-only mode over HTTP against real PostgreSQL and S3.

Outage and recovery use one application object whose ``app.state.services`` is swapped from a
container pointed at closed ports (connection refused) to one built from the real test
configuration. No sleeps: each probe is one request. Keyword-only mode must answer keyword search
with 200, semantic/hybrid with 503 EMBEDDING_UNAVAILABLE, and readiness with models=disabled,
without ever calling the BGE-M3 provider factory.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

import dkms.adapters.embeddings.bge_m3 as bge_module
from dkms.api.services import ServiceContainer
from dkms.config import Settings
from dkms.main import create_app

pytestmark = pytest.mark.integration

CLOSED_PORT_URL = "http://127.0.0.1:9"
CLOSED_DSN = "postgresql+psycopg://dkms_runtime:closed@127.0.0.1:9/dkms_closed"


@pytest.fixture(scope="module")
def db_engine(migrated_db: Any) -> Iterator[Engine]:
    url = (
        make_url(migrated_db.runtime_dsn)
        .set(drivername="postgresql+psycopg")
        .render_as_string(hide_password=False)
    )
    engine = create_engine(url, pool_size=2)
    try:
        yield engine
    finally:
        engine.dispose()


def _healthy(s3_test: Settings, db_engine: Engine, **overrides: Any) -> Settings:
    dsn = db_engine.url.render_as_string(hide_password=False)
    values: dict[str, Any] = {
        "environment": "test",
        "database_url": SecretStr(dsn),
        "search_semantic_enabled": False,
        "readiness_timeout_seconds": 10.0,
    }
    values.update(overrides)
    return s3_test.model_copy(update=values)


def _broken(s3_test: Settings) -> Settings:
    return s3_test.model_copy(
        update={
            "environment": "test",
            "database_url": SecretStr(CLOSED_DSN),
            "s3_endpoint_url": CLOSED_PORT_URL,
            "search_semantic_enabled": False,
            "readiness_timeout_seconds": 10.0,
        }
    )


def _ready(app: FastAPI) -> Any:
    return TestClient(app).get("/health/ready")


def test_readiness_is_200_with_real_db_and_s3(
    s3_test_settings: Settings, db_engine: Engine
) -> None:
    app = create_app(_healthy(s3_test_settings, db_engine))
    response = _ready(app)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "ok",
        "checks": {"db": "ok", "storage": "ok", "models": "disabled"},
    }


def test_outage_then_recovery_probe(s3_test_settings: Settings, db_engine: Engine) -> None:
    app = create_app(_healthy(s3_test_settings, db_engine))
    app.state.services = ServiceContainer(_broken(s3_test_settings))

    outage = _ready(app)
    assert outage.status_code == 503, outage.text
    body = outage.json()
    assert body["status"] == "unavailable"
    assert body["checks"]["db"] == "unavailable"
    assert body["checks"]["storage"] == "unavailable"
    assert body["checks"]["models"] == "disabled"
    for forbidden in ("closed", "127.0.0.1", "dkms_closed", CLOSED_PORT_URL):
        assert forbidden not in outage.text

    # Liveness does not depend on the database or storage.
    assert TestClient(app).get("/health/live").json() == {"status": "ok"}

    app.state.services = ServiceContainer(_healthy(s3_test_settings, db_engine))
    recovered = _ready(app)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["checks"] == {"db": "ok", "storage": "ok", "models": "disabled"}


def test_db_outage_alone_is_reported_against_db_only(
    s3_test_settings: Settings, db_engine: Engine
) -> None:
    app = create_app(
        _healthy(s3_test_settings, db_engine).model_copy(
            update={"database_url": SecretStr(CLOSED_DSN)}
        )
    )
    app.state.services = ServiceContainer(
        _healthy(s3_test_settings, db_engine).model_copy(
            update={"database_url": SecretStr(CLOSED_DSN)}
        )
    )
    response = _ready(app)
    assert response.status_code == 503
    assert response.json()["checks"] == {
        "db": "unavailable",
        "storage": "ok",
        "models": "disabled",
    }
    assert TestClient(app).get("/health/live").status_code == 200


def _headers() -> dict[str, str]:
    return {"X-User-Id": "user-keyword-only", "X-Tenant-Id": f"kw-{uuid4().hex[:12]}"}


def test_keyword_only_mode_serves_keyword_and_refuses_semantic(
    s3_test_settings: Settings, db_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("keyword-only mode must not load the BGE-M3 provider")

    monkeypatch.setattr(bge_module, "provider_from_settings", forbidden)
    app = create_app(_healthy(s3_test_settings, db_engine, search_semantic_enabled=False))
    client = TestClient(app, raise_server_exceptions=False)

    keyword = client.post(
        "/v1/knowledge/search", json={"query": "permiso", "mode": "keyword"}, headers=_headers()
    )
    assert keyword.status_code == 200, keyword.text
    assert keyword.json()["mode"] == "keyword"

    for mode in ("semantic", "hybrid"):
        response = client.post(
            "/v1/knowledge/search", json={"query": "permiso", "mode": mode}, headers=_headers()
        )
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "EMBEDDING_UNAVAILABLE"
        assert "Traceback" not in response.text

    ready = _ready(app)
    assert ready.status_code == 200
    assert ready.json()["checks"]["models"] == "disabled"
