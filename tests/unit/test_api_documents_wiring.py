"""MVP-012b wiring: POST /v1/documents route, lazy container and UploadError mapping (no DB/S3).

A fake acceptor stands in for DocumentService, so these tests check HTTP behavior only:
identity and header checks, body streaming, metadata rules, problem mapping and temp cleanup.
Real PostgreSQL and S3 behavior is covered by tests/integration/test_api_documents_upload.py.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.requests import Request

import dkms.adapters.db.session as session_module
import dkms.api.services as services_module
import dkms.api.v1.documents as documents_route
import dkms.application.document_service as document_service_module
from dkms.api.errors import handle_upload_error
from dkms.api.services import ServiceContainer, ServicesNotConfiguredError
from dkms.application.document_service import AcceptedUpload, UploadError
from dkms.config import Settings
from dkms.domain.documents import CreateDocumentCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body, valid_create_metadata

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
KEY = "upload-key-unit-0001"
TEXT = b"Solicitud de permiso de construccion.\n"
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}


class FakeAcceptor:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[IdentityContext, CreateDocumentCommand, ValidatedUpload, str]] = []
        self.error = error
        self.document_id = uuid.uuid4()
        self.version_id = uuid.uuid4()
        self.job_id = uuid.uuid4()
        self.replayed = False

    def accept_initial_upload(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload:
        # The temp file must still exist while the service runs (receive_upload block is open).
        assert upload.local_path.read_bytes() == TEXT
        self.calls.append((identity, command, upload, idempotency_key))
        if self.error is not None:
            raise self.error
        return AcceptedUpload(
            document_id=self.document_id,
            version_id=self.version_id,
            version_number=1,
            job_id=self.job_id,
            index_status="QUEUED",
            replayed=self.replayed,
        )


def _app(fake: FakeAcceptor | None = None, settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings(_env_file=None, environment="test")
    services = ServiceContainer(resolved, document_service=fake) if fake is not None else None
    return create_app(resolved, services=services)


def _post(
    app: FastAPI,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    request_headers = {**HEADERS, "Idempotency-Key": KEY, "Content-Type": CONTENT_TYPE}
    if headers is not None:
        request_headers = headers
    payload = body if body is not None else upload_body(TEXT, filename="permit.txt")
    client = TestClient(app, raise_server_exceptions=False)
    return client.post("/v1/documents", content=payload, headers=request_headers)


def test_create_app_is_lazy_and_builds_no_services() -> None:
    app = create_app(Settings(_env_file=None))
    container = app.state.services
    assert isinstance(container, ServiceContainer)
    assert container._documents is None  # noqa: SLF001 - checking laziness, not behavior


def test_create_app_import_has_no_heavy_or_cloud_modules() -> None:
    probe = (
        "import sys\n"
        "from dkms.config import Settings\n"
        "from dkms.main import create_app\n"
        "create_app(Settings(_env_file=None))\n"
        "bad = [m for m in ('torch','docling','sentence_transformers','transformers',"
        "'boto3','botocore') if m in sys.modules]\n"
        "print(','.join(bad))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_unconfigured_services_return_sanitized_500_problem() -> None:
    app = _app(
        None,
        Settings(
            _env_file=None,
            environment="production",
            audit_hash_key="test-audit-hash-key-0123456789abcdef-x",
        ),
    )
    response = _post(app)
    assert response.status_code == 500
    body = response.json()
    assert set(body) == PROBLEM_KEYS
    assert body["code"] == "INTERNAL_ERROR"
    assert "DKMS" not in body["detail"]
    assert "postgres" not in response.text.lower()


def test_missing_identity_is_401_before_body_is_read() -> None:
    fake = FakeAcceptor()
    response = _post(_app(fake), headers={"Idempotency-Key": KEY, "Content-Type": CONTENT_TYPE})
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"
    assert fake.calls == []


def test_missing_idempotency_key_is_422_validation_problem() -> None:
    fake = FakeAcceptor()
    response = _post(_app(fake), headers={**HEADERS, "Content-Type": CONTENT_TYPE})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []


@pytest.mark.parametrize("bad_key", ["has space", "x" * 129, "tab\tinside"])
def test_invalid_idempotency_key_is_422(bad_key: str) -> None:
    fake = FakeAcceptor()
    response = _post(
        _app(fake), headers={**HEADERS, "Idempotency-Key": bad_key, "Content-Type": CONTENT_TYPE}
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []


def test_success_returns_202_upload_accepted_body_and_location() -> None:
    fake = FakeAcceptor()
    response = _post(_app(fake))
    assert response.status_code == 202
    body = response.json()
    assert set(body) == {
        "document_id",
        "version_id",
        "version_number",
        "job_id",
        "index_status",
        "links",
    }
    document_id = str(fake.document_id)
    assert body["document_id"] == document_id
    assert body["version_id"] == str(fake.version_id)
    assert body["job_id"] == str(fake.job_id)
    assert body["version_number"] == 1
    assert body["index_status"] == "QUEUED"
    assert body["links"] == {
        "document": f"/v1/documents/{document_id}",
        "processing": f"/v1/documents/{document_id}/processing",
    }
    assert response.headers["location"] == f"/v1/documents/{document_id}"
    assert "idempotent-replayed" not in response.headers
    identity, command, upload, key = fake.calls[0]
    assert identity.tenant_id == "tenant-a"
    assert identity.user_id == "user-alice"
    assert key == KEY
    assert command.visibility == "PRIVATE"
    assert command.collection_ids == ()
    assert upload.size_bytes == len(TEXT)


def test_replay_sets_idempotent_replayed_header() -> None:
    fake = FakeAcceptor()
    fake.replayed = True
    response = _post(_app(fake))
    assert response.status_code == 202
    assert response.headers["idempotent-replayed"] == "true"


@pytest.mark.parametrize(
    "metadata",
    [
        {"title": "t", "language": "en", "tenant_id": "other"},
        {"title": "t", "language": "en", "owner_user_id": "bob"},
        {"title": "t", "language": "en", "current_version_id": str(uuid.uuid4())},
        {"title": "t", "language": "en", "parent_id": None},
        {"title": "t", "language": "en", "object_key": "x"},
    ],
)
def test_client_supplied_server_owned_fields_are_422(metadata: dict[str, Any]) -> None:
    import json

    fake = FakeAcceptor()
    body = upload_body(TEXT, filename="permit.txt", metadata=json.dumps(metadata).encode())
    response = _post(_app(fake), body=body)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []


def test_unsupported_extension_is_415_and_never_reaches_service() -> None:
    fake = FakeAcceptor()
    response = _post(_app(fake), body=upload_body(TEXT, filename="tool.exe"))
    assert response.status_code == 415
    assert response.json()["code"] == "UNSUPPORTED_FILE_TYPE"
    assert fake.calls == []


def test_non_multipart_body_is_415() -> None:
    fake = FakeAcceptor()
    response = _post(
        _app(fake),
        headers={**HEADERS, "Idempotency-Key": KEY, "Content-Type": "application/json"},
        body=b"{}",
    )
    assert response.status_code == 415
    assert fake.calls == []


def test_metadata_defaults_and_valid_metadata_pass_through() -> None:
    fake = FakeAcceptor()
    body = upload_body(
        TEXT, filename="permit.txt", metadata=valid_create_metadata(doc_type="GUIDE")
    )
    response = _post(_app(fake), body=body)
    assert response.status_code == 202
    assert fake.calls[0][1].doc_type == "GUIDE"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (UploadError("IDEMPOTENCY_KEY_REUSED", 409, "reused"), 409, "IDEMPOTENCY_KEY_REUSED"),
        (UploadError("COLLECTION_NOT_FOUND", 404, "nf"), 404, "COLLECTION_NOT_FOUND"),
        (UploadError("STORAGE_UNAVAILABLE", 503, "down"), 503, "STORAGE_UNAVAILABLE"),
        (UploadError("NOT_A_REAL_CODE", 418, "weird"), 500, "INTERNAL_ERROR"),
    ],
)
def test_upload_error_maps_to_problem_json(error: UploadError, status: int, code: str) -> None:
    response = _post(_app(FakeAcceptor(error=error)))
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert set(body) == PROBLEM_KEYS
    assert body["code"] == code
    assert body["status"] == status
    assert body["request_id"] == response.headers["x-request-id"]


def test_upload_in_progress_keeps_retry_after_header() -> None:
    error = UploadError("UPLOAD_IN_PROGRESS", 409, "busy", headers={"Retry-After": "7"})
    response = _post(_app(FakeAcceptor(error=error)))
    assert response.status_code == 409
    assert response.headers["retry-after"] == "7"
    assert response.json()["code"] == "UPLOAD_IN_PROGRESS"


def test_temp_directory_is_removed_when_service_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    response = _post(_app(FakeAcceptor(error=RuntimeError("boom"))))
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert "boom" not in response.text
    assert list(root.iterdir()) == []


def test_temp_directory_is_removed_after_validation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    response = _post(_app(FakeAcceptor()), body=upload_body(b"\x00\x01 binary", filename="x.txt"))
    assert response.status_code == 422
    assert list(root.iterdir()) == []


def test_openapi_documents_the_create_route_with_problem_schema() -> None:
    schema = _app(FakeAcceptor()).openapi()
    operation = schema["paths"]["/v1/documents"]["post"]
    assert {"202", "401", "409", "413", "415", "422", "503"} <= set(operation["responses"])
    assert "ProblemDetails" in schema["components"]["schemas"]
    assert "Idempotency-Key" in {p["name"] for p in operation["parameters"]}


# ---------------------------------------------------------------------------
# Review fixes (driver code-review round for MVP-012b)
# ---------------------------------------------------------------------------


def test_invalid_metadata_is_rejected_before_file_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Metadata is parsed first: a bad form with a garbage file returns the metadata 422."""
    calls: list[Any] = []
    real_validate = documents_route.validate_received_upload

    def spy(received: Any, settings: Settings) -> ValidatedUpload:
        calls.append(received)
        return real_validate(received, settings)

    monkeypatch.setattr(documents_route, "validate_received_upload", spy)
    fake = FakeAcceptor()
    body = upload_body(
        b"not a zip at all",
        filename="permit.docx",
        metadata=b'{"title": "t", "language": "en", "tenant_id": "other"}',
    )
    response = _post(_app(fake), body=body)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert calls == []
    assert fake.calls == []


def test_valid_metadata_still_reaches_file_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control for the test above: the spy is live, so a bad file is caught by validation."""
    calls: list[Any] = []
    real_validate = documents_route.validate_received_upload

    def spy(received: Any, settings: Settings) -> ValidatedUpload:
        calls.append(received)
        return real_validate(received, settings)

    monkeypatch.setattr(documents_route, "validate_received_upload", spy)
    response = _post(_app(FakeAcceptor()), body=upload_body(b"not a zip", filename="permit.docx"))
    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_DOCUMENT"
    assert len(calls) == 1


class _Engine:
    """Stand-in engine: counts dispose calls. No connection is ever made."""

    def __init__(self) -> None:
        self.disposed = 0

    def dispose(self) -> None:
        self.disposed += 1


def _s3_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "database_url": SecretStr("postgresql+psycopg://u:p@127.0.0.1:1/dkms"),
        "s3_endpoint_url": "http://127.0.0.1:9",
        "s3_bucket": "dkms-unit",
        "s3_access_key_id": SecretStr("unit-key"),
        "s3_secret_access_key": SecretStr("unit-secret"),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_store_config_error_builds_no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The object store is built first, so a bad bucket config never creates an engine."""
    engines: list[Any] = []

    def record_engine(settings: Settings) -> _Engine:
        engines.append(settings)
        raise RuntimeError("engine must not be built")

    monkeypatch.setattr(session_module, "build_engine", record_engine)
    container = ServiceContainer(_s3_settings(s3_bucket=None))
    with pytest.raises(ServicesNotConfiguredError):
        container.documents()
    assert engines == []


def test_engine_is_disposed_when_service_construction_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _Engine()
    monkeypatch.setattr(session_module, "build_engine", lambda settings: engine)

    def fail(settings: Settings) -> str:
        raise RuntimeError("fingerprint failed")

    monkeypatch.setattr(document_service_module, "compute_pipeline_fingerprint", fail)
    container = ServiceContainer(_s3_settings())
    with pytest.raises(RuntimeError, match="fingerprint failed"):
        container.documents()
    assert engine.disposed == 1


def test_engine_is_kept_when_service_construction_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _Engine()
    monkeypatch.setattr(session_module, "build_engine", lambda settings: engine)
    container = ServiceContainer(_s3_settings())
    first = container.documents()
    assert container.documents() is first
    assert engine.disposed == 0


def test_container_is_built_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def build(settings: Settings, _get_backend: object = None) -> FakeAcceptor:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            seen.append("off-loop")
        else:
            seen.append("on-loop")
        return FakeAcceptor()

    monkeypatch.setattr(services_module, "_build_document_service", build)
    app = create_app(Settings(_env_file=None, environment="test"))
    response = _post(app)
    assert response.status_code == 202
    assert seen == ["off-loop"]


class _BlockingAcceptor:
    """Blocks inside the worker thread until released, then records whether local_path existed."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.file_present_after_release: bool | None = None

    def accept_initial_upload(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload:
        self.entered.set()
        self.release.wait(timeout=10)
        self.file_present_after_release = upload.local_path.exists()
        return AcceptedUpload(
            document_id=uuid.uuid4(),
            version_id=uuid.uuid4(),
            version_number=1,
            job_id=uuid.uuid4(),
            index_status="QUEUED",
            replayed=False,
        )


def test_cancelled_request_keeps_temp_file_until_the_worker_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    acceptor = _BlockingAcceptor()
    app = _app(acceptor)
    body = upload_body(b"Permit guide text.\n", filename="permit.txt")
    raw_headers = {
        "x-user-id": "user-alice",
        "x-tenant-id": "tenant-a",
        "idempotency-key": KEY,
        "content-type": CONTENT_TYPE,
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/documents",
        "raw_path": b"/v1/documents",
        "root_path": "",
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in raw_headers.items()],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    finished: list[bool] = []

    async def main() -> None:
        request_scope = anyio.CancelScope()
        messages: list[dict[str, Any]] = [
            {"type": "http.request", "body": body, "more_body": False}
        ]

        async def receive() -> dict[str, Any]:
            return messages.pop(0) if messages else {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            return None

        async def run() -> None:
            with request_scope:
                await app(scope, receive, send)
            finished.append(True)

        async with anyio.create_task_group() as group:
            group.start_soon(run)
            await anyio.to_thread.run_sync(acceptor.entered.wait)
            request_scope.cancel()
            for _ in range(50):
                await anyio.sleep(0)
            # The worker is still blocked; the shield keeps the request, and its temp dir, alive.
            assert finished == []
            assert any(root.iterdir())
            acceptor.release.set()

    anyio.run(main)
    assert acceptor.file_present_after_release is True
    assert list(root.iterdir()) == []


def test_202_body_uses_the_accepted_values(monkeypatch: pytest.MonkeyPatch) -> None:
    class VersionThree:
        def accept_initial_upload(
            self,
            identity: IdentityContext,
            command: CreateDocumentCommand,
            upload: ValidatedUpload,
            idempotency_key: str,
            claimed_sha256: str | None = None,
        ) -> AcceptedUpload:
            return AcceptedUpload(
                document_id=uuid.UUID("d0000000-0000-4000-8000-0000000000aa"),
                version_id=uuid.UUID("e0000000-0000-4000-8000-0000000000aa"),
                version_number=3,
                job_id=uuid.UUID("f0000000-0000-4000-8000-0000000000aa"),
                index_status="QUEUED",
                replayed=False,
            )

    app = _app(None)
    app.state.services = ServiceContainer(app.state.settings, document_service=VersionThree())
    response = _post(app)
    assert response.status_code == 202
    body = response.json()
    assert body["version_number"] == 3
    assert body["index_status"] == "QUEUED"
    assert body["links"]["document"] == "/v1/documents/d0000000-0000-4000-8000-0000000000aa"


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/v1/documents", "headers": []})


def test_non_upload_error_on_upload_handler_is_a_sanitized_500() -> None:
    response = asyncio.run(handle_upload_error(_request(), RuntimeError("secret internal text")))
    body = json.loads(response.body)
    assert response.status_code == 500
    assert body["code"] == "INTERNAL_ERROR"
    assert "secret internal text" not in response.body.decode()


@pytest.mark.parametrize(
    ("status", "expected"),
    [(200, 409), (999, 409), (-1, 409), (418, 418)],
)
def test_upload_error_status_is_checked_against_error_range(status: int, expected: int) -> None:
    error = UploadError("IDEMPOTENCY_KEY_REUSED", status, "reused")
    response = _post(_app(FakeAcceptor(error=error)))
    assert response.status_code == expected
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_upload_error_with_unknown_code_is_internal_error_even_with_good_status() -> None:
    error = UploadError("MADE_UP_CODE", 409, "x")
    response = _post(_app(FakeAcceptor(error=error)))
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
