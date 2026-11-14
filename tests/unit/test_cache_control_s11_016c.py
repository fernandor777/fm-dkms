"""S11-016c (F-20): JSON responses under /v1 carry ``Cache-Control: private, no-store``.

The real application is built with a fake read service (no database, no object store). The 500
case registers a probe route that raises, so the response is written by the outermost error
middleware, the path that the middleware alone cannot cover.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from dkms.api.response_headers import NO_STORE
from dkms.api.services import ServiceContainer
from dkms.application.read_service import PageResult
from dkms.config import Settings
from dkms.main import create_app

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
PROBE_PATH = "/v1/_s11016c/boom"


class _EmptyReads:
    """Returns an empty page and no document; mirrors the ReadService method names."""

    def list_documents(self, identity: Any, filters: Any, *, after: Any, limit: int) -> Any:
        return PageResult(items=(), has_more=False)

    def get_document(self, identity: Any, document_id: Any, *, as_of: Any = None) -> None:
        return None


def _app() -> FastAPI:
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql+psycopg://u:p@h/d"),
    )
    reads: Any = _EmptyReads()
    app = create_app(settings, services=ServiceContainer(settings, read_service=reads))

    def boom() -> None:
        raise RuntimeError("probe failure with no document content")

    app.add_api_route(PROBE_PATH, boom, methods=["GET"])
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_app(), raise_server_exceptions=False)


def test_json_success_under_v1_is_no_store(client: TestClient) -> None:
    response = client.get("/v1/documents", headers=HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers.get_list("cache-control") == [NO_STORE]


def test_problem_json_under_v1_is_no_store_and_set_once(client: TestClient) -> None:
    response = client.get(f"/v1/documents/{uuid4()}", headers=HEADERS)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.headers.get_list("cache-control") == [NO_STORE]


def test_validation_error_under_v1_is_no_store(client: TestClient) -> None:
    response = client.get("/v1/documents?limit=not-a-number", headers=HEADERS)
    assert response.status_code == 422
    assert response.headers.get_list("cache-control") == [NO_STORE]


def test_unhandled_error_under_v1_is_no_store(client: TestClient) -> None:
    response = client.get(PROBE_PATH)
    assert response.status_code == 500
    assert response.headers.get_list("cache-control") == [NO_STORE]
    assert "probe failure" not in response.text


def test_identity_failure_under_v1_is_no_store(client: TestClient) -> None:
    response = client.get("/v1/documents")
    assert response.status_code == 401
    assert response.headers.get_list("cache-control") == [NO_STORE]


def test_non_v1_json_is_not_changed_by_the_v1_middleware(client: TestClient) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert "cache-control" not in response.headers
