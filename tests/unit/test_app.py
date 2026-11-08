from __future__ import annotations

import json
import sys
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from dkms.api.errors import ErrorCode, ProblemError
from dkms.config import Settings
from dkms.main import create_app

SENTINEL = "SENTINEL_INPUT_VALUE_7731"
SECRET_TEXT = "SECRET_SQL_SELECT_FROM_TABLE /srv/dkms/keys/abc123"


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    count: int = 1


def _test_app(settings: Settings | None = None) -> FastAPI:
    app = create_app(settings or Settings(_env_file=None))

    @app.get("/test/boom")
    def boom() -> None:
        raise RuntimeError(SECRET_TEXT)

    @app.post("/test/strict")
    def strict(body: StrictBody) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/test/problem")
    def problem() -> None:
        raise ProblemError(ErrorCode.DOCUMENT_NOT_FOUND, "Document not found.")

    return app


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_create_app_does_not_import_heavy_or_network_modules() -> None:
    for name in ("torch", "docling", "sentence_transformers", "transformers"):
        sys.modules.pop(name, None)
    app = create_app(Settings(_env_file=None))
    assert isinstance(app, FastAPI)
    assert "torch" not in sys.modules
    assert "docling" not in sys.modules
    assert "sentence_transformers" not in sys.modules
    assert "transformers" not in sys.modules


def test_settings_are_stored_on_app_state() -> None:
    settings = Settings(_env_file=None, environment="test")
    app = create_app(settings)
    assert app.state.settings is settings


def test_health_live_is_ok_without_dependencies() -> None:
    client = TestClient(create_app(Settings(_env_file=None)))
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["content-type"].startswith("application/json")


def test_unexpected_exception_is_sanitized_500_problem() -> None:
    client = _client(_test_app())
    response = client.get("/test/boom")
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == "INTERNAL_ERROR"
    assert body["status"] == 500
    assert body["title"] == "Internal Server Error"
    assert body["request_id"] == response.headers["x-request-id"]
    text = response.text
    assert SECRET_TEXT not in text
    assert "RuntimeError" not in text
    assert "Traceback" not in text
    assert "/srv/dkms" not in text


def test_invalid_dto_body_is_422_problem_without_echoing_input() -> None:
    client = _client(_test_app())
    payload = {"title": "ok", "count": SENTINEL, "unexpected_field": SENTINEL}
    response = client.post("/test/strict", json=payload)
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == ErrorCode.VALIDATION_ERROR
    assert body["status"] == 422
    assert body["request_id"] == response.headers["x-request-id"]
    assert isinstance(body["errors"], list) and body["errors"]
    locs = [tuple(err["loc"]) for err in body["errors"]]
    assert ("body", "count") in locs
    assert ("body", "unexpected_field") in locs
    assert SENTINEL not in response.text
    for err in body["errors"]:
        assert set(err) == {"loc", "msg", "type"}


def test_missing_required_field_is_422() -> None:
    client = _client(_test_app())
    response = client.post("/test/strict", json={"count": 2})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_unknown_route_is_404_problem() -> None:
    client = _client(create_app(Settings(_env_file=None)))
    response = client.get("/v1/does-not-exist")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["status"] == 404
    assert body["request_id"] == response.headers["x-request-id"]


def test_problem_error_maps_to_declared_status_and_code() -> None:
    client = _client(_test_app())
    response = client.get("/test/problem")
    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"
    assert response.json()["detail"] == "Document not found."


def test_request_id_is_generated_as_uuid4_when_absent() -> None:
    client = TestClient(create_app(Settings(_env_file=None)))
    rid = client.get("/health/live").headers["x-request-id"]
    assert str(uuid.UUID(rid, version=4)) == rid


def test_safe_incoming_request_id_is_echoed() -> None:
    client = TestClient(create_app(Settings(_env_file=None)))
    response = client.get("/health/live", headers={"X-Request-ID": "trace-abc.123"})
    assert response.headers["x-request-id"] == "trace-abc.123"


def test_unsafe_incoming_request_id_is_replaced() -> None:
    client = TestClient(create_app(Settings(_env_file=None)))
    value = "bad value<script>" + "x" * 200
    response = client.get("/health/live", headers={"X-Request-ID": value})
    rid = response.headers["x-request-id"]
    assert rid != value
    assert uuid.UUID(rid, version=4)


def test_request_id_echoed_on_problem_responses() -> None:
    client = _client(_test_app())
    response = client.get("/test/boom", headers={"X-Request-ID": "req-42"})
    assert response.headers["x-request-id"] == "req-42"
    assert response.json()["request_id"] == "req-42"


def test_docs_disabled_in_production_and_enabled_otherwise(monkeypatch: pytest.MonkeyPatch) -> None:
    prod = _client(
        create_app(
            Settings(
                _env_file=None,
                environment="production",
                audit_hash_key="test-audit-hash-key-0123456789abcdef-x",
            )
        )
    )
    assert prod.get("/docs").status_code == 404
    assert prod.get("/openapi.json").status_code == 404

    dev = _client(create_app(Settings(_env_file=None, environment="development")))
    assert dev.get("/openapi.json").status_code == 200


def test_production_error_responses_contain_no_traceback() -> None:
    app = create_app(
        Settings(
            _env_file=None,
            environment="production",
            audit_hash_key="test-audit-hash-key-0123456789abcdef-x",
        )
    )

    @app.get("/test/boom")
    def boom() -> None:
        raise RuntimeError(SECRET_TEXT)

    response = _client(app).get("/test/boom")
    assert response.status_code == 500
    assert "Traceback" not in response.text
    assert SECRET_TEXT not in response.text
    json.loads(response.text)
