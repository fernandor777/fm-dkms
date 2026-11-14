"""MVP-014 wiring: read routes, cursor and filter validation, download headers (no DB/S3).

A fake ``ReadService`` is injected into the real application. These tests check HTTP behavior:
parameter validation before any service call, cursor kinds, the list envelope without totals,
the uniform 404, download headers, and the 500/503 mapping. Real SQL and S3 behavior is covered by
tests/integration/test_api_documents_read.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.requests import ClientDisconnect

from dkms.api.schemas.common import encode_created_cursor, encode_version_cursor
from dkms.api.services import ServiceContainer
from dkms.api.v1.reads import download_version_content
from dkms.application.read_service import (
    DocumentFilters,
    DocumentRecord,
    DownloadTarget,
    PageResult,
    ReadError,
    VersionRecord,
)
from dkms.config import Settings
from dkms.domain.currency import CurrencyBlock, ValidityStatus
from dkms.domain.documents import (
    DocumentLifecycleStatus,
    DocumentView,
    DocumentVisibility,
    Language,
    ProcessingSummary,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus
from dkms.main import create_app
from dkms.ports.object_store import StorageNotFound, StorageUnavailable

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
CONTENT = b"Solicitud de permiso, unit body.\n" * 4000
SHA = hashlib.sha256(CONTENT).hexdigest()
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
STAMP = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)


def _settings() -> Settings:
    return Settings(
        _env_file=None, environment="test", database_url=SecretStr("postgresql+psycopg://u:p@h/d")
    )


def _document(created_at: datetime = STAMP, doc_id: UUID | None = None) -> DocumentRecord:
    view = DocumentView(
        id=doc_id or uuid4(),
        owner_user_id="user-alice",
        title="Title",
        description=None,
        doc_type=None,
        language=Language.EN,
        metadata={},
        visibility=DocumentVisibility.PRIVATE,
        lifecycle_status=DocumentLifecycleStatus.ACTIVE,
        current_version_id=None,
        search_version_id=None,
        row_revision=1,
        created_at=created_at,
        updated_at=created_at,
        processing=ProcessingSummary(
            current_version_index_status=VersionIndexStatus.QUEUED, active_job_status=None
        ),
    )
    return DocumentRecord(
        view=view,
        references=(),
        currency=CurrencyBlock(
            is_latest_version=False,
            current_version_number=None,
            newer_version_status=None,
            valid_from=None,
            valid_to=None,
            validity_status=ValidityStatus.UNKNOWN,
        ),
    )


def _version(document_id: UUID) -> VersionRecord:
    return VersionRecord(
        id=uuid4(),
        document_id=document_id,
        version_number=2,
        sha256=SHA,
        size_bytes=len(CONTENT),
        mime_type="text/plain",
        original_filename="guide.txt",
        source_client=None,
        created_by="user-alice",
        index_status=VersionIndexStatus.QUEUED,
        active_index_generation_id=None,
        error_code=None,
        error_summary=None,
        created_at=STAMP,
        is_current=True,
        is_search=False,
    )


class ChunkedStream:
    def __init__(
        self, data: bytes, *, fail_after: int | None = None, error: Exception | None = None
    ) -> None:
        self._data = data
        self._pos = 0
        self._fail_after = fail_after
        self._error = error

    def read(self, size: int) -> bytes:
        if self._fail_after is not None and self._pos >= self._fail_after:
            assert self._error is not None
            raise self._error
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk


class FakeReads:
    """Records calls and returns canned results. Mirrors the ReadService method names."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.list_args: list[tuple[DocumentFilters, Any, int]] = []
        self.page = PageResult(items=(), has_more=False)
        self.target: DownloadTarget | None = None
        self.closed = 0
        self.verify_error: Exception | None = None
        self.started_error: Exception | None = None
        self.list_error: ReadError | None = None
        self.stream_fail_after: int | None = None
        self.stream_error: Exception = StorageUnavailable("connection reset")
        self.open_error: Exception | None = None
        self.opened = 0
        self.failures: list[str] = []
        self.started = 0

    def list_documents(
        self, identity: Any, filters: DocumentFilters, *, after: Any, limit: int
    ) -> PageResult[DocumentRecord]:
        self.calls.append("list_documents")
        self.list_args.append((filters, after, limit))
        if self.list_error is not None:
            raise self.list_error
        return self.page

    def get_document(
        self, identity: Any, document_id: UUID, *, as_of: Any = None
    ) -> DocumentRecord | None:
        self.calls.append("get_document")
        return None

    def list_versions(self, identity: Any, document_id: UUID, *, after: Any, limit: int) -> None:
        self.calls.append("list_versions")
        return None

    def resolve_download(
        self, identity: Any, document_id: UUID, version_id: UUID
    ) -> DownloadTarget | None:
        self.calls.append("resolve_download")
        return self.target

    def verify_original(self, target: DownloadTarget) -> None:
        self.calls.append("verify_original")
        if self.verify_error is not None:
            raise self.verify_error

    def open_original(self, target: DownloadTarget) -> Any:
        self.calls.append("open_original")
        fake = self

        @contextmanager
        def _open() -> Iterator[ChunkedStream]:
            if fake.open_error is not None:
                raise fake.open_error
            fake.opened += 1
            try:
                yield ChunkedStream(
                    CONTENT, fail_after=fake.stream_fail_after, error=fake.stream_error
                )
            finally:
                fake.closed += 1

        return _open()

    def record_download_started(self, identity: Any, target: DownloadTarget) -> None:
        self.calls.append("record_download_started")
        self.started += 1
        if self.started_error is not None:
            raise self.started_error

    def record_download_failed(self, identity: Any, target: DownloadTarget, reason: str) -> None:
        self.calls.append("record_download_failed")
        self.failures.append(reason)

    @staticmethod
    def classify_storage_error(exc: BaseException) -> str:
        from dkms.application.read_service import ReadService

        return ReadService.classify_storage_error(exc)


def _identity() -> IdentityContext:
    return IdentityContext(
        tenant_id="tenant-a", user_id="user-alice", roles=frozenset(), request_id="req-unit-0001"
    )


def _app(reads: FakeReads) -> FastAPI:
    settings = _settings()
    return create_app(settings, services=ServiceContainer(settings, read_service=reads))  # type: ignore[arg-type]


def _client(reads: FakeReads) -> TestClient:
    return TestClient(_app(reads), raise_server_exceptions=False)


def _target(**overrides: Any) -> DownloadTarget:
    values: dict[str, Any] = {
        "document_id": uuid4(),
        "version_id": uuid4(),
        "object_key": "originals/secret/key/path",
        "sha256": SHA,
        "size_bytes": len(CONTENT),
        "mime_type": "text/plain",
        "original_filename": "guide.txt",
    }
    values.update(overrides)
    return DownloadTarget(**values)


# ------------------------------------------------------------------ registration


def test_read_routes_are_registered_under_v1() -> None:
    paths = _app(FakeReads()).openapi()["paths"]
    assert "get" in paths["/v1/documents"]
    assert "get" in paths["/v1/documents/{document_id}"]
    assert "get" in paths["/v1/documents/{document_id}/versions"]
    assert "get" in paths["/v1/documents/{document_id}/versions/{version_id}/content"]


def test_services_star_import_exposes_read_service() -> None:
    namespace: dict[str, object] = {}
    exec("from dkms.api.services import *", namespace)  # noqa: S102 - checks __all__ resolves
    assert namespace["ReadService"] is not None
    assert namespace["ServiceContainer"] is ServiceContainer


def test_container_returns_injected_read_service() -> None:
    reads = FakeReads()
    container = ServiceContainer(_settings(), read_service=reads)  # type: ignore[arg-type]
    assert container.reads() is reads


# ------------------------------------------------------------------ list documents


def test_list_returns_envelope_and_next_cursor_only_when_more_rows_exist() -> None:
    reads = FakeReads()
    first, second = _document(STAMP), _document(STAMP)
    reads.page = PageResult(items=(first, second), has_more=True)

    response = _client(reads).get("/v1/documents?limit=2", headers=HEADERS)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    assert [item["id"] for item in body["items"]] == [str(first.view.id), str(second.view.id)]
    assert body["next_cursor"] == encode_created_cursor(STAMP, second.view.id)
    assert "total" not in response.text
    assert "count" not in body


def test_list_last_page_has_null_next_cursor() -> None:
    reads = FakeReads()
    reads.page = PageResult(items=(_document(),), has_more=False)

    body = _client(reads).get("/v1/documents", headers=HEADERS).json()

    assert body["next_cursor"] is None


def test_list_passes_normalized_filters_to_the_service() -> None:
    reads = FakeReads()
    a, b = uuid4(), uuid4()

    _client(reads).get(
        f"/v1/documents?doc_type=PROCESS_GUIDE&reference_type=PROCESS_DEFINITION"
        f"&reference_id=BUILDING_PERMIT&collection_id={b}&collection_id={a}&collection_id={a}",
        headers=HEADERS,
    )

    filters, after, limit = reads.list_args[0]
    assert filters.doc_type == "PROCESS_GUIDE"
    assert filters.reference == ("PROCESS_DEFINITION", "BUILDING_PERMIT")
    assert filters.collection_ids == tuple(sorted({a, b}))
    assert after is None
    assert limit == 20


def test_list_decodes_a_valid_cursor_for_the_service() -> None:
    reads = FakeReads()
    doc_id = uuid4()
    cursor = encode_created_cursor(STAMP, doc_id)

    response = _client(reads).get(f"/v1/documents?cursor={cursor}", headers=HEADERS)

    assert response.status_code == 200
    assert reads.list_args[0][1] == (STAMP, doc_id)


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=101",
        "reference_type=PROCESS_DEFINITION",
        "reference_id=BUILDING_PERMIT",
        "doc_type=",
        "doc_type=PROCESS%00",
        "cursor=not-a-cursor",
        "cursor=" + encode_version_cursor(2, uuid4()),
        "cursor=" + "A" * 600,
    ],
)
def test_list_validation_failures_are_422_before_any_service_call(query: str) -> None:
    reads = FakeReads()

    response = _client(reads).get(f"/v1/documents?{query}", headers=HEADERS)

    assert response.status_code == 422, response.text
    body = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["code"] == "VALIDATION_ERROR"
    assert reads.calls == []


def test_more_than_twenty_collection_ids_is_422() -> None:
    reads = FakeReads()
    query = "&".join(f"collection_id={uuid4()}" for _ in range(21))

    response = _client(reads).get(f"/v1/documents?{query}", headers=HEADERS)

    assert response.status_code == 422
    assert reads.calls == []


def test_collection_errors_from_the_service_keep_their_status_and_code() -> None:
    reads = FakeReads()
    reads.list_error = ReadError(
        "COLLECTION_NOT_FOUND", 404, "One or more collections were not found."
    )

    response = _client(reads).get(f"/v1/documents?collection_id={uuid4()}", headers=HEADERS)

    assert response.status_code == 404
    assert response.json()["code"] == "COLLECTION_NOT_FOUND"
    assert response.json()["detail"] == "One or more collections were not found."

    reads.list_error = ReadError("COLLECTION_ARCHIVED", 409, "A requested collection is archived.")
    archived = _client(reads).get(f"/v1/documents?collection_id={uuid4()}", headers=HEADERS)
    assert archived.status_code == 409
    assert archived.json()["code"] == "COLLECTION_ARCHIVED"


def test_list_requires_identity() -> None:
    response = _client(FakeReads()).get("/v1/documents")
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"


# ------------------------------------------------------------- detail and history


def test_get_document_unknown_is_the_uniform_404() -> None:
    reads = FakeReads()
    response = _client(reads).get(f"/v1/documents/{uuid4()}", headers=HEADERS)
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "DOCUMENT_NOT_FOUND"
    assert body["detail"] == "Document not found."


def test_versions_rejects_a_document_cursor_before_the_service_call() -> None:
    reads = FakeReads()
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions?cursor={encode_created_cursor(STAMP, uuid4())}",
        headers=HEADERS,
    )
    assert response.status_code == 422
    assert reads.calls == []


def test_versions_rejects_an_invalid_document_id_path_with_422() -> None:
    response = _client(FakeReads()).get("/v1/documents/not-a-uuid/versions", headers=HEADERS)
    assert response.status_code == 422


def test_versions_returns_history_view_fields() -> None:
    class Reads(FakeReads):
        def list_versions(self, identity: Any, document_id: UUID, *, after: Any, limit: int) -> Any:
            record = _version(document_id)
            return PageResult(items=(record,), has_more=True)

    document_id = uuid4()
    response = _client(Reads()).get(
        f"/v1/documents/{document_id}/versions?limit=1", headers=HEADERS
    )
    body = response.json()

    item = body["items"][0]
    assert item["is_current"] is True
    assert item["is_search"] is False
    assert item["created_by"] == "user-alice"
    assert "object_key" not in item
    assert body["next_cursor"] is not None


# ------------------------------------------------------------------- downloads


def test_download_unknown_or_denied_is_the_uniform_404() -> None:
    reads = FakeReads()
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )
    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"
    assert "record_download_started" not in reads.calls
    assert "open_original" not in reads.calls


def test_download_success_sets_the_required_headers_and_streams_the_bytes() -> None:
    reads = FakeReads()
    reads.target = _target()

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert response.status_code == 200, response.text
    assert response.content == CONTENT
    assert response.headers["content-type"] == "text/plain"
    assert response.headers["content-length"] == str(len(CONTENT))
    assert response.headers["etag"] == f'"{SHA}"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"] == (
        "attachment; filename=\"guide.txt\"; filename*=UTF-8''guide.txt"
    )
    assert "originals" not in json.dumps(dict(response.headers))
    assert reads.calls.index("verify_original") < reads.calls.index("open_original")
    assert reads.calls.index("open_original") < reads.calls.index("record_download_started")
    assert reads.opened == 1
    assert reads.closed == 1


def test_download_storage_not_found_is_a_sanitized_500_with_failure_reason() -> None:
    reads = FakeReads()
    target = _target()
    reads.target = target
    reads.verify_error = StorageNotFound("NoSuchKey at bucket dkms-prod")

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "INTERNAL_ERROR"
    assert "dkms-prod" not in response.text
    assert "NoSuchKey" not in response.text
    assert target.object_key not in response.text
    assert reads.failures == ["object_missing"]
    assert "record_download_started" not in reads.calls


def test_download_storage_unavailable_is_503() -> None:
    reads = FakeReads()
    reads.target = _target()
    reads.verify_error = StorageUnavailable("endpoint down")

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert response.status_code == 503
    assert response.json()["code"] == "STORAGE_UNAVAILABLE"
    assert reads.failures == ["storage_unavailable"]


def test_head_ok_but_open_fails_is_a_sanitized_error_with_one_failure_audit() -> None:
    """The object opens before any header, so a failed GET is a status code, not a cut body."""
    reads = FakeReads()
    target = _target()
    reads.target = target
    reads.open_error = StorageNotFound("NoSuchKey at bucket dkms-prod")

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert response.status_code == 500
    body = response.json()
    assert body["code"] == "INTERNAL_ERROR"
    assert "dkms-prod" not in response.text
    assert "NoSuchKey" not in response.text
    assert target.object_key not in response.text
    assert reads.calls.count("record_download_failed") == 1
    assert reads.failures == ["object_missing"]
    assert "record_download_started" not in reads.calls
    assert reads.opened == 0


def test_open_unavailable_is_503_with_one_failure_audit_and_no_success_audit() -> None:
    reads = FakeReads()
    reads.target = _target()
    reads.open_error = StorageUnavailable("endpoint down")

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert response.status_code == 503
    assert response.json()["code"] == "STORAGE_UNAVAILABLE"
    assert reads.failures == ["storage_unavailable"]
    assert "record_download_started" not in reads.calls


def test_download_is_not_streamed_when_the_success_audit_fails() -> None:
    """The handle is opened first, so the audit failure must close it and stream nothing."""
    reads = FakeReads()
    reads.target = _target()
    reads.started_error = RuntimeError("audit insert failed")

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert response.content != CONTENT
    assert "record_download_started" in reads.calls
    assert reads.failures == []
    assert reads.opened == 1
    assert reads.closed == 1


def test_mid_stream_failure_never_completes_the_body() -> None:
    reads = FakeReads()
    reads.target = _target()
    reads.stream_fail_after = 64 * 1024

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    # Headers were already sent, so the status is 200, but the body is cut short.
    assert response.content != CONTENT
    assert len(response.content) < len(CONTENT)
    assert reads.failures == ["storage_unavailable"]
    assert reads.closed == 1


def test_mid_stream_oserror_is_audited_and_cuts_the_body() -> None:
    reads = FakeReads()
    reads.target = _target()
    reads.stream_fail_after = 64 * 1024
    reads.stream_error = OSError("connection reset by peer")

    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/content", headers=HEADERS
    )

    assert len(response.content) < len(CONTENT)
    assert reads.failures == ["storage_unavailable"]
    assert reads.closed == 1


def test_response_that_is_never_iterated_releases_the_handle() -> None:
    """Building the response opens the object (after HEAD, before the success audit). A response
    that is never iterated still holds that handle until it is closed; closing it releases it."""
    reads = FakeReads()
    reads.target = _target()
    services = ServiceContainer(_settings(), read_service=reads)  # type: ignore[arg-type]

    response = asyncio.run(
        download_version_content(uuid4(), uuid4(), identity=_identity(), services=services)
    )

    assert isinstance(response, StreamingResponse)
    assert reads.calls == [
        "resolve_download",
        "verify_original",
        "open_original",
        "record_download_started",
    ]
    assert reads.opened == 1
    assert reads.closed == 0
    asyncio.run(response.body_iterator.aclose())  # type: ignore[union-attr]
    assert reads.closed == 1
    # Closing again is a no-op.
    asyncio.run(response.body_iterator.aclose())  # type: ignore[union-attr]
    assert reads.closed == 1


def test_client_disconnect_mid_send_releases_the_handle() -> None:
    """A send that fails (client gone) is not left to the GC: the response closes the handle."""
    reads = FakeReads()
    reads.target = _target()
    services = ServiceContainer(_settings(), read_service=reads)  # type: ignore[arg-type]
    response = asyncio.run(
        download_version_content(uuid4(), uuid4(), identity=_identity(), services=services)
    )
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message["type"] == "http.response.body":
            raise OSError("client gone")

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    with pytest.raises(ClientDisconnect):
        asyncio.run(response(scope, receive, send))  # type: ignore[arg-type]

    assert sent[0]["type"] == "http.response.start"
    assert reads.opened == 1
    assert reads.closed == 1


def test_download_requires_identity() -> None:
    response = _client(FakeReads()).get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/content")
    assert response.status_code == 401
