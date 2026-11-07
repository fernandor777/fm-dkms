"""MVP-023b wiring: the reindex route with a fake ReindexService (no DB, no S3).

Checks HTTP behavior only: body validation before any service call (exactly ``{}``), the 202 body
and Location header, the uniform 404 and the 409 mapping, the 500 for unconfigured services, and
that the response carries no generation ID, storage key or run key. Real SQL, authorization and
the concurrency rule are covered by tests/integration/test_api_reindex.py.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from dkms.api.services import ServiceContainer
from dkms.application.reindex_service import ReindexError, ReindexResult
from dkms.config import Settings
from dkms.main import create_app

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
FORBIDDEN_KEYS = ("object_key", "generation", "run_key", "bucket", "derived/", "originals/")


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql+psycopg://u:p@h/d"),
    )


class FakeReindex:
    def __init__(self) -> None:
        self.calls: list[tuple[UUID, UUID]] = []
        self.error: ReindexError | None = None
        self.result: ReindexResult | None = None

    def request_reindex(self, identity: Any, document_id: UUID, version_id: UUID) -> ReindexResult:
        self.calls.append((document_id, version_id))
        if self.error is not None:
            raise self.error
        return ReindexResult(job_id=uuid4(), document_id=document_id, version_id=version_id)


def _client(reindex: FakeReindex | None) -> TestClient:
    settings = _settings()
    services = ServiceContainer(settings, reindex_service=reindex)  # type: ignore[arg-type]
    app: FastAPI = create_app(settings, services=services)
    return TestClient(app, raise_server_exceptions=False)


def _path() -> str:
    return f"/v1/documents/{uuid4()}/versions/{uuid4()}/reindex"


def test_accepted_body_location_and_no_forbidden_fields() -> None:
    fake = FakeReindex()
    client = _client(fake)
    path = _path()
    response = client.post(path, json={}, headers=HEADERS)
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"job_id", "document_id", "version_id", "kind", "status", "links"}
    assert body["kind"] == "REINDEX_VERSION"
    assert body["status"] == "PENDING"
    document_id = body["document_id"]
    assert body["links"] == {"processing": f"/v1/documents/{document_id}/processing"}
    assert response.headers["location"] == body["links"]["processing"]
    assert fake.calls == [(UUID(document_id), UUID(body["version_id"]))]
    for fragment in FORBIDDEN_KEYS:
        assert fragment not in response.text


@pytest.mark.parametrize("payload", [{"priority": 1}, {"run_key": "x"}, {"a": None}])
def test_non_empty_body_is_422_before_any_service_call(payload: dict[str, Any]) -> None:
    fake = FakeReindex()
    response = _client(fake).post(_path(), json=payload, headers=HEADERS)
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert fake.calls == []


def test_missing_body_is_422_before_any_service_call() -> None:
    fake = FakeReindex()
    response = _client(fake).post(_path(), headers=HEADERS)
    assert response.status_code == 422
    assert fake.calls == []


def test_malformed_uuid_path_is_422() -> None:
    fake = FakeReindex()
    response = _client(fake).post(
        f"/v1/documents/not-a-uuid/versions/{uuid4()}/reindex", json={}, headers=HEADERS
    )
    assert response.status_code == 422
    assert fake.calls == []


def test_not_found_is_the_uniform_problem_body() -> None:
    fake = FakeReindex()
    fake.error = ReindexError("DOCUMENT_NOT_FOUND", 404, "The requested document was not found.")
    response = _client(fake).post(_path(), json={}, headers=HEADERS)
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "DOCUMENT_NOT_FOUND"
    assert body["detail"] == "The requested document was not found."
    assert body["request_id"] == response.headers["x-request-id"]


def test_already_running_is_409_with_fixed_code() -> None:
    fake = FakeReindex()
    fake.error = ReindexError(
        "REINDEX_ALREADY_RUNNING", 409, "A processing job is already active for this version."
    )
    response = _client(fake).post(_path(), json={}, headers=HEADERS)
    assert response.status_code == 409
    assert response.json()["code"] == "REINDEX_ALREADY_RUNNING"


def test_unconfigured_services_are_a_sanitized_500(monkeypatch: pytest.MonkeyPatch) -> None:
    from dkms.api import services as services_module

    def _raise(settings: Settings) -> Any:
        raise services_module.ServicesNotConfiguredError("required services are not configured")

    settings = _settings()
    container = ServiceContainer(settings)
    monkeypatch.setattr(container, "_get_backend", lambda: _raise(settings))
    app: FastAPI = create_app(settings, services=container)
    response = TestClient(app, raise_server_exceptions=False).post(
        _path(), json={}, headers=HEADERS
    )
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert "required services" not in response.text


def test_unknown_identity_is_401() -> None:
    fake = FakeReindex()
    response = _client(fake).post(_path(), json={})
    assert response.status_code == 401
    assert fake.calls == []
