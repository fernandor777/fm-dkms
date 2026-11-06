"""Bounded multipart receiver, body-limit middleware and temp-file cleanup (MVP-011)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.schemas.documents import CreateDocumentMetadata, NewVersionMetadata
from dkms.api.upload import (
    BodyLimitMiddleware,
    UploadClientDisconnected,
    is_upload_route,
    parse_metadata_json,
    receive_upload,
    request_body_chunks,
    upload_max_body_bytes,
    validate_received_upload,
)
from dkms.api.upload.receiver import ReceivedUpload
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import (
    BOUNDARY,
    CONTENT_TYPE,
    CRLF,
    make_docx,
    make_pdf,
    multipart_body,
    part,
    settings_for_tests,
    upload_body,
    valid_create_metadata,
)

SMALL_MAX_BODY = 4096 + 1024 + 2048  # max_upload + metadata + overhead, from settings_for_tests

_PROBLEM = "application/problem+json"


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def _leftovers(root: Path) -> list[str]:
    return sorted(entry.name for entry in root.iterdir())


def _upload_app(settings: Settings, calls: list[dict[str, Any]]) -> FastAPI:
    """Test-only app: POST /v1/documents streams through the receiver and reports what it saw."""
    app = create_app(settings)

    @app.post("/v1/documents")
    async def upload(request: Request) -> JSONResponse:
        try:
            async with receive_upload(
                request_body_chunks(request),
                content_type=request.headers.get("content-type"),
                settings=settings,
            ) as received:
                validated = await run_in_threadpool(validate_received_upload, received, settings)
                metadata = parse_metadata_json(received.metadata, CreateDocumentMetadata, settings)
                calls.append({"path": str(received.file_path), "temp_dir": str(received.temp_dir)})
                return JSONResponse(
                    {
                        "sha256": validated.sha256,
                        "size": validated.size_bytes,
                        "mime": validated.mime_type,
                        "filename": validated.original_filename,
                        "title": metadata.title,
                    }
                )
        except UploadClientDisconnected:
            return JSONResponse({"error": "disconnected"}, status_code=400)

    # The real POST /v1/documents route (MVP-012b) is registered earlier by create_app and shares
    # this path. Move the test route to the front so these tests exercise the receiver.
    app.router.routes.insert(0, app.router.routes.pop())

    @app.post("/v1/documents/{document_id}/versions")
    async def new_version(document_id: str, request: Request) -> JSONResponse:
        async with receive_upload(
            request_body_chunks(request),
            content_type=request.headers.get("content-type"),
            settings=settings,
        ) as received:
            parse_metadata_json(received.metadata, NewVersionMetadata, settings)
            return JSONResponse({"document_id": document_id, "size": received.size_bytes})

    # The real POST /v1/documents/{document_id}/versions route (MVP-013) is registered by
    # create_app and shares this path. Move the test route to the front, as for the route above.
    app.router.routes.insert(0, app.router.routes.pop())

    return app


def _post(
    app: FastAPI,
    content: Any,
    *,
    path: str = "/v1/documents",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    async def run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            merged = {"content-type": CONTENT_TYPE, **(headers or {})}
            return await client.post(path, content=content, headers=merged)

    return asyncio.run(run())


def _endless_upload(field: str = "file") -> AsyncIterator[bytes]:
    """A valid multipart prefix followed by an unbounded stream of file bytes."""

    async def gen() -> AsyncIterator[bytes]:
        yield part(field, b"", filename="endless.txt")[: -len(CRLF)]
        for _ in range(1000):
            yield b"A" * 1024

    return gen()


def _error_code(response: httpx.Response) -> str:
    body = response.json()
    assert response.headers["content-type"].startswith(_PROBLEM)
    assert response.headers["x-request-id"]
    return str(body["code"])


# -- body limit middleware ----------------------------------------------------------------


def test_chunked_oversize_body_without_content_length_is_cut_off_with_413(
    temp_root: Path,
) -> None:
    settings = settings_for_tests()
    calls: list[dict[str, Any]] = []
    app = _upload_app(settings, calls)
    total_chunks = 1000
    source = _endless_upload()
    pulled = 0

    async def counted() -> AsyncIterator[bytes]:
        nonlocal pulled
        async for chunk in source:
            pulled += 1
            yield chunk

    response = _post(app, counted())

    assert response.status_code == 413
    assert _error_code(response) == ErrorCode.UPLOAD_LIMIT_EXCEEDED.value
    # The body stream was abandoned after about one budget's worth of chunks, not drained.
    assert pulled <= SMALL_MAX_BODY // 1024 + 3
    assert pulled < total_chunks
    assert calls == []
    assert _leftovers(temp_root) == []


def test_declared_oversize_content_length_is_rejected_before_the_app_runs(
    temp_root: Path,
) -> None:
    settings = settings_for_tests()
    calls: list[dict[str, Any]] = []
    app = _upload_app(settings, calls)
    body = b"x" * (SMALL_MAX_BODY + 1)

    response = _post(app, body)

    assert response.status_code == 413
    assert _error_code(response) == ErrorCode.UPLOAD_LIMIT_EXCEEDED.value
    assert calls == []
    assert _leftovers(temp_root) == []


def test_body_limit_applies_to_new_version_route_too(temp_root: Path) -> None:
    settings = settings_for_tests()
    app = _upload_app(settings, [])

    path = "/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d/versions"
    response = _post(app, _endless_upload(), path=path)
    assert response.status_code == 413


def test_non_upload_routes_are_not_limited(temp_root: Path) -> None:
    settings = settings_for_tests()
    app = _upload_app(settings, [])
    response = _post(app, b"z" * (SMALL_MAX_BODY * 2), path="/v1/documents/abc")
    assert response.status_code != 413


def test_route_matcher_is_configurable(temp_root: Path) -> None:
    async def echo(scope: Scope, receive: Receive, send: Send) -> None:
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            total += len(message.get("body", b""))
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": str(total).encode()})

    app = BodyLimitMiddleware(
        echo,
        max_body_bytes=10,
        route_matcher=lambda method, path: path == "/limited",
    )
    with_limit = _post(app, b"x" * 50, path="/limited")  # type: ignore[arg-type]
    without_limit = _post(app, b"x" * 50, path="/free")  # type: ignore[arg-type]
    assert with_limit.status_code == 413
    assert without_limit.status_code == 200
    assert without_limit.text == "50"


def test_create_app_installs_body_limit_middleware() -> None:
    app = create_app(settings_for_tests())
    assert any(entry.cls is BodyLimitMiddleware for entry in app.user_middleware)
    limit = next(e for e in app.user_middleware if e.cls is BodyLimitMiddleware)
    assert limit.kwargs["max_body_bytes"] == upload_max_body_bytes(settings_for_tests())


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/v1/documents", True),
        ("POST", "/v1/documents/", True),
        ("POST", "/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d/versions", True),
        ("POST", "/v1/documents/0B1F9D43-8A3E-4C5B-9C6E-1D2F3A4B5C6D/versions", True),
        ("POST", "/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d/versions/", True),
        ("GET", "/v1/documents", False),
        ("POST", "/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d", False),
        ("POST", "/v1/collections", False),
        ("POST", "/v1/documents/x/versions", False),
        ("POST", "/v1/documents/x/versions/extra", False),
        ("POST", "/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d/versions/extra", False),
        ("POST", "/v1/documents/a/b/versions", False),
        ("POST", "/v1/documentsX", False),
    ],
)
def test_default_upload_route_matcher(method: str, path: str, expected: bool) -> None:
    assert is_upload_route(method, path) is expected


def test_limit_is_max_upload_plus_metadata_plus_overhead() -> None:
    settings = Settings(_env_file=None)
    assert upload_max_body_bytes(settings) == (
        settings.max_upload_bytes + settings.metadata_max_bytes + 64 * 1024
    )


# -- file size and multipart rules ---------------------------------------------------------


def test_file_exactly_at_the_limit_is_accepted(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    data = b"abcdefgh\n" * 455 + b"z"
    assert len(data) == 4096
    response = _post(app, upload_body(data, filename="edge.txt"))
    assert response.status_code == 200, response.text
    assert response.json()["sha256"] == hashlib.sha256(data).hexdigest()
    assert response.json()["size"] == 4096
    assert _leftovers(temp_root) == []


def test_file_one_byte_over_the_limit_is_413(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    data = b"a" * 4097
    response = _post(app, upload_body(data, filename="over.txt"))
    assert response.status_code == 413
    assert _error_code(response) == ErrorCode.UPLOAD_LIMIT_EXCEEDED.value
    assert _leftovers(temp_root) == []


def test_metadata_over_its_size_limit_is_413(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    big = json.dumps({"title": "T", "language": "en", "metadata": {"blob": "x" * 1100}}).encode()
    response = _post(app, upload_body(b"hello", filename="m.txt", metadata=big))
    assert response.status_code == 413
    assert _error_code(response) == ErrorCode.UPLOAD_LIMIT_EXCEEDED.value


def test_success_returns_hash_sanitized_name_and_leaves_no_temp_files(temp_root: Path) -> None:
    calls: list[dict[str, Any]] = []
    app = _upload_app(settings_for_tests(), calls)
    data = b"Requisitos del permiso.\n"
    response = _post(app, upload_body(data, filename="../../secret/permiso.txt"))
    assert response.status_code == 200, response.text
    assert response.json()["filename"] == "permiso.txt"
    assert response.json()["mime"] == "text/plain"
    assert response.json()["title"] == "Building permit procedure"
    assert len(calls) == 1
    assert not Path(calls[0]["temp_dir"]).exists()
    assert _leftovers(temp_root) == []


def test_error_inside_the_block_still_removes_temp_directory(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    response = _post(app, upload_body(b"bad\x00bytes", filename="bin.txt"))
    assert response.status_code == 422
    assert _error_code(response) == ErrorCode.INVALID_DOCUMENT.value
    assert _leftovers(temp_root) == []


def test_unknown_metadata_identity_field_is_422_without_echoing_value(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    sentinel = "SENTINEL_TENANT_9f3c"
    metadata = json.dumps({"title": "T", "language": "en", "tenant_id": sentinel}).encode()
    response = _post(app, upload_body(b"hello", filename="t.txt", metadata=metadata))
    assert response.status_code == 422
    assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value
    assert "tenant_id" in response.json()["detail"]
    assert sentinel not in response.text
    assert _leftovers(temp_root) == []


@pytest.mark.parametrize(
    "field",
    ["owner_user_id", "current_version_id", "parent_id", "object_key", "version_number"],
)
def test_identity_and_pointer_fields_are_rejected(temp_root: Path, field: str) -> None:
    app = _upload_app(settings_for_tests(), [])
    metadata = json.dumps({"title": "T", "language": "en", field: "value"}).encode()
    response = _post(app, upload_body(b"hello", filename="t.txt", metadata=metadata))
    assert response.status_code == 422
    assert field in response.json()["detail"]


def test_new_version_metadata_rejects_extra_identity_fields(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    metadata = json.dumps(
        {
            "expected_current_version_id": "0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d",
            "owner_user_id": "mallory",
        }
    ).encode()
    response = _post(
        app,
        upload_body(b"hello", filename="v.txt", metadata=metadata),
        path="/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d/versions",
    )
    assert response.status_code == 422
    assert "owner_user_id" in response.json()["detail"]


def test_new_version_metadata_accepts_expected_current_version(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    metadata = json.dumps(
        {"expected_current_version_id": "0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d"}
    ).encode()
    response = _post(
        app,
        upload_body(b"hello", filename="v.txt", metadata=metadata),
        path="/v1/documents/0b1f9d43-8a3e-4c5b-9c6e-1d2f3a4b5c6d/versions",
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "metadata",
    [
        b"{not json",
        b"[]",
        b'{"title": "a", "title": "b", "language": "en"}',
        b'{"title": "a", "language": "en", "x": NaN}',
        b"\xff\xfe{}",
        b"",
    ],
)
def test_malformed_metadata_is_422(temp_root: Path, metadata: bytes) -> None:
    app = _upload_app(settings_for_tests(), [])
    response = _post(app, upload_body(b"hello", filename="m.txt", metadata=metadata))
    assert response.status_code == 422
    assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value


def test_metadata_bom_is_tolerated(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    metadata = "﻿".encode() + valid_create_metadata()
    response = _post(app, upload_body(b"hello", filename="b.txt", metadata=metadata))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("label", "body"),
    [
        (
            "missing metadata",
            multipart_body([part("file", b"hello", filename="a.txt")]),
        ),
        (
            "missing file",
            multipart_body([part("metadata", valid_create_metadata())]),
        ),
        (
            "duplicate file",
            multipart_body(
                [
                    part("file", b"one", filename="a.txt"),
                    part("file", b"two", filename="b.txt"),
                    part("metadata", valid_create_metadata()),
                ]
            ),
        ),
        (
            "duplicate metadata",
            multipart_body(
                [
                    part("file", b"one", filename="a.txt"),
                    part("metadata", valid_create_metadata()),
                    part("metadata", valid_create_metadata()),
                ]
            ),
        ),
        (
            "unknown part",
            multipart_body(
                [
                    part("file", b"one", filename="a.txt"),
                    part("metadata", valid_create_metadata()),
                    part("extra", b"x"),
                ]
            ),
        ),
        (
            "nested multipart",
            multipart_body(
                [
                    part(
                        "file",
                        b"one",
                        filename="a.txt",
                        content_type=f"multipart/mixed; boundary={BOUNDARY}",
                    ),
                    part("metadata", valid_create_metadata()),
                ]
            ),
        ),
        (
            "file without filename",
            multipart_body([part("file", b"one"), part("metadata", valid_create_metadata())]),
        ),
        (
            "metadata given as a file",
            multipart_body(
                [
                    part("file", b"one", filename="a.txt"),
                    part("metadata", valid_create_metadata(), filename="meta.json"),
                ]
            ),
        ),
        (
            "metadata with unsupported content type",
            multipart_body(
                [
                    part("file", b"one", filename="a.txt"),
                    part(
                        "metadata",
                        valid_create_metadata(),
                        content_type="text/html",
                    ),
                ]
            ),
        ),
        (
            "unexpected part header",
            multipart_body(
                [
                    part(
                        "file",
                        b"one",
                        filename="a.txt",
                        extra_headers=[b"X-Evil: yes"],
                    ),
                    part("metadata", valid_create_metadata()),
                ]
            ),
        ),
        (
            "control character in header value (header injection)",
            multipart_body(
                [
                    part(
                        "file",
                        b"one",
                        filename="a.txt",
                        content_type="text/plain\x01injected",
                    ),
                    part("metadata", valid_create_metadata()),
                ]
            ),
        ),
        (
            "duplicate Content-Type header",
            multipart_body(
                [
                    part(
                        "file",
                        b"one",
                        filename="a.txt",
                        content_type="text/plain",
                        extra_headers=[b"Content-Type: text/plain"],
                    ),
                    part("metadata", valid_create_metadata()),
                ]
            ),
        ),
        (
            "non UTF-8 filename bytes",
            (
                b"--"
                + BOUNDARY.encode()
                + CRLF
                + b'Content-Disposition: form-data; name="file"; filename="\xff.txt"'
                + CRLF
                + CRLF
                + b"one"
                + CRLF
                + b"--"
                + BOUNDARY.encode()
                + CRLF
                + b'Content-Disposition: form-data; name="metadata"'
                + CRLF
                + CRLF
                + valid_create_metadata()
                + CRLF
                + b"--"
                + BOUNDARY.encode()
                + b"--"
                + CRLF
            ),
        ),
        (
            "truncated body",
            multipart_body([part("file", b"one", filename="a.txt")])[:-30],
        ),
    ],
)
def test_structural_multipart_violations_are_422(temp_root: Path, label: str, body: bytes) -> None:
    app = _upload_app(settings_for_tests(), [])
    response = _post(app, body)
    assert response.status_code == 422, label
    assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value, label
    assert _leftovers(temp_root) == [], label


def test_non_multipart_content_type_is_415(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    response = _post(
        app,
        b"{}",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 415
    assert _error_code(response) == ErrorCode.UNSUPPORTED_FILE_TYPE.value


def test_missing_boundary_is_422(temp_root: Path) -> None:
    app = _upload_app(settings_for_tests(), [])
    response = _post(app, b"x", headers={"content-type": "multipart/form-data"})
    assert response.status_code == 422


# -- receiver internals: hashing, names, cleanup -------------------------------------------


async def _chunks_of(data: bytes, size: int = 1000) -> AsyncIterator[bytes]:
    for offset in range(0, len(data), size):
        yield data[offset : offset + size]


def test_received_file_is_hashed_and_stored_under_server_names(temp_root: Path) -> None:
    settings = settings_for_tests()
    data = b"hash me please\n" * 50
    body = upload_body(data, filename="Mi permiso final.txt")

    async def run() -> tuple[str, str, int, int, str]:
        async with receive_upload(
            _chunks_of(body, 333), content_type=CONTENT_TYPE, settings=settings
        ) as received:
            assert isinstance(received, ReceivedUpload)
            assert received.file_path.parent == received.temp_dir
            assert "permiso" not in received.file_path.name.lower()
            mode = stat.S_IMODE(os.stat(received.temp_dir).st_mode)
            assert mode == 0o700
            assert received.file_path.read_bytes() == data
            return (
                received.sha256,
                received.display_filename,
                received.size_bytes,
                len(received.metadata),
                str(received.temp_dir),
            )

    sha, name, size, meta_len, temp_dir = asyncio.run(run())
    assert sha == hashlib.sha256(data).hexdigest()
    assert name == "Mi permiso final.txt"
    assert size == len(data)
    assert meta_len > 0
    assert not Path(temp_dir).exists()
    assert _leftovers(temp_root) == []


def test_client_disconnect_mid_upload_cleans_up_and_propagates(temp_root: Path) -> None:
    settings = settings_for_tests()
    partial = multipart_body([part("file", b"x" * 500, filename="a.txt")])[:-40]

    async def disconnecting() -> AsyncIterator[bytes]:
        yield partial
        raise UploadClientDisconnected()

    async def run() -> None:
        async with receive_upload(
            disconnecting(), content_type=CONTENT_TYPE, settings=settings
        ):  # pragma: no cover - never reached
            pass

    with pytest.raises(UploadClientDisconnected):
        asyncio.run(run())
    assert _leftovers(temp_root) == []


def test_cancellation_while_streaming_removes_temp_file(temp_root: Path) -> None:
    settings = settings_for_tests()
    partial = multipart_body([part("file", b"y" * 300, filename="c.txt")])[:-60]

    async def stalled() -> AsyncIterator[bytes]:
        yield partial
        await asyncio.Event().wait()  # never delivers more bytes

    async def run() -> None:
        async def consume() -> None:
            async with receive_upload(
                stalled(), content_type=CONTENT_TYPE, settings=settings
            ):  # pragma: no cover - cancelled before yield
                pass

        task = asyncio.create_task(consume())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if _leftovers(temp_root):
                break
        assert _leftovers(temp_root), "temp directory should exist while streaming"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert _leftovers(temp_root) == []


def test_chunks_in_pieces_still_parse(temp_root: Path) -> None:
    settings = settings_for_tests()
    data = b"piecewise"
    body = upload_body(data, filename="p.txt")

    async def run() -> str:
        async with receive_upload(
            _chunks_of(body, 1), content_type=CONTENT_TYPE, settings=settings
        ) as received:
            return received.sha256

    assert asyncio.run(run()) == hashlib.sha256(data).hexdigest()
    assert _leftovers(temp_root) == []


def test_parse_metadata_json_returns_domain_command_for_valid_input() -> None:
    settings = settings_for_tests()
    model = parse_metadata_json(valid_create_metadata(), CreateDocumentMetadata, settings)
    assert model.title == "Building permit procedure"
    assert model.to_domain().language == "en"


def test_parse_metadata_json_rejects_oversize_before_parsing() -> None:
    settings = settings_for_tests(metadata_max_bytes=32)
    with pytest.raises(ProblemError) as info:
        parse_metadata_json(valid_create_metadata(), CreateDocumentMetadata, settings)
    assert info.value.code is ErrorCode.UPLOAD_LIMIT_EXCEEDED


def test_pdf_and_docx_builders_round_trip_through_receiver(temp_root: Path) -> None:
    settings = settings_for_tests(max_upload_bytes=1024 * 1024, metadata_max_bytes=1024)
    for data, name in ((make_pdf(), "a.pdf"), (make_docx(), "b.docx")):
        body = upload_body(data, filename=name)

        async def run(body: bytes = body) -> int:
            async with receive_upload(
                _chunks_of(body), content_type=CONTENT_TYPE, settings=settings
            ) as received:
                return received.size_bytes

        assert asyncio.run(run()) == len(data)
    assert _leftovers(temp_root) == []


# -- review fixes: truncation, header encodings, route patterns, trip logging -----------

_CLOSING = b"--" + BOUNDARY.encode() + b"--" + CRLF


def _assert_incomplete(response: httpx.Response, temp_root: Path) -> None:
    assert response.status_code == 422, response.text
    assert _error_code(response) == ErrorCode.VALIDATION_ERROR.value
    assert _leftovers(temp_root) == []


def test_body_cut_mid_file_is_rejected_as_incomplete(temp_root: Path) -> None:
    full = upload_body(b"q" * 2000, filename="cut.txt")
    cut = full[: full.index(b"q" * 2000) + 700]
    response = _post(_upload_app(settings_for_tests(), []), cut)
    _assert_incomplete(response, temp_root)


def test_body_cut_before_closing_boundary_is_rejected_as_incomplete(temp_root: Path) -> None:
    full = upload_body(b"complete file", filename="cut.txt")
    assert full.endswith(_CLOSING)
    response = _post(_upload_app(settings_for_tests(), []), full[: -len(_CLOSING)])
    _assert_incomplete(response, temp_root)


def test_metadata_first_then_truncated_file_is_rejected(temp_root: Path) -> None:
    full = multipart_body(
        [
            part("metadata", valid_create_metadata()),
            part("file", b"r" * 2000, filename="late.txt"),
        ]
    )
    cut = full[: full.index(b"r" * 2000) + 300]
    response = _post(_upload_app(settings_for_tests(), []), cut)
    _assert_incomplete(response, temp_root)


def test_truncated_receiver_error_has_incomplete_detail(temp_root: Path) -> None:
    body = upload_body(b"abc" * 100, filename="d.txt")[: -len(_CLOSING)]

    async def chunks() -> AsyncIterator[bytes]:
        yield body

    async def run() -> None:
        async with receive_upload(
            chunks(), content_type=CONTENT_TYPE, settings=settings_for_tests()
        ):
            pass  # pragma: no cover

    with pytest.raises(ProblemError) as info:
        asyncio.run(run())
    assert info.value.code is ErrorCode.VALIDATION_ERROR
    assert "incomplete" in info.value.detail
    assert _leftovers(temp_root) == []


def test_non_ascii_media_type_is_422_not_500(temp_root: Path) -> None:
    body = multipart_body(
        [
            part("file", b"hi", filename="a.txt", content_type="text/pl\u00e4in"),
            part("metadata", valid_create_metadata()),
        ]
    )
    response = _post(_upload_app(settings_for_tests(), []), body)
    _assert_incomplete(response, temp_root)


def test_non_utf8_part_name_is_422_not_500(temp_root: Path) -> None:
    body = (
        b"--"
        + BOUNDARY.encode()
        + CRLF
        + b'Content-Disposition: form-data; name="\xe9"'
        + CRLF
        + CRLF
        + b"x"
        + CRLF
        + b"--"
        + BOUNDARY.encode()
        + CRLF
        + b'Content-Disposition: form-data; name="metadata"'
        + CRLF
        + CRLF
        + valid_create_metadata()
        + CRLF
        + _CLOSING
    )
    _assert_incomplete(_post(_upload_app(settings_for_tests(), []), body), temp_root)


def test_non_ascii_disposition_type_is_422(temp_root: Path) -> None:
    body = (
        b"--"
        + BOUNDARY.encode()
        + CRLF
        + b'Content-Disposition: f\xc3\xb3rm-data; name="file"; filename="a.txt"'
        + CRLF
        + CRLF
        + b"x"
        + CRLF
        + b"--"
        + BOUNDARY.encode()
        + CRLF
        + b'Content-Disposition: form-data; name="metadata"'
        + CRLF
        + CRLF
        + valid_create_metadata()
        + CRLF
        + _CLOSING
    )
    _assert_incomplete(_post(_upload_app(settings_for_tests(), []), body), temp_root)


def test_valid_utf8_filename_is_accepted_and_returned(temp_root: Path) -> None:
    body = upload_body(b"ok", filename="ñandú permiso.txt")
    response = _post(_upload_app(settings_for_tests(), []), body)
    assert response.status_code == 200, response.text
    assert response.json()["filename"] == "ñandú permiso.txt"


def test_non_ascii_boundary_parameter_is_rejected_without_error(temp_root: Path) -> None:
    response = _post(
        _upload_app(settings_for_tests(), []),
        b"x",
        headers={"content-type": b"multipart/form-data; boundary=\xf1"},
    )
    assert response.status_code == 422
    assert _leftovers(temp_root) == []


def test_epilogue_flood_is_cut_off_by_body_middleware_and_logged(
    temp_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    full = upload_body(b"small", filename="e.txt")
    total_chunks = 1000
    pulled = 0

    async def flood() -> AsyncIterator[bytes]:
        nonlocal pulled
        pulled += 1
        yield full  # valid multipart, closing boundary included
        for _ in range(total_chunks):
            pulled += 1
            yield b"E" * 1024  # epilogue bytes: parser discards them, the budget counts them

    caplog.set_level(logging.WARNING, logger="dkms.api.upload")
    response = _post(_upload_app(settings_for_tests(), []), flood())

    assert response.status_code == 413
    assert _error_code(response) == ErrorCode.UPLOAD_LIMIT_EXCEEDED.value
    assert pulled < total_chunks // 2
    assert _leftovers(temp_root) == []
    records = [r for r in caplog.records if r.name == "dkms.api.upload"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert "request_id=" in message and "limit_bytes=" in message
    assert "/v1/documents" not in message
    assert "small" not in message


def test_declared_oversize_is_logged_without_request_data(
    temp_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="dkms.api.upload")
    response = _post(_upload_app(settings_for_tests(), []), b"x" * (SMALL_MAX_BODY + 1))
    assert response.status_code == 413
    records = [r for r in caplog.records if r.name == "dkms.api.upload"]
    assert len(records) == 1 and "reason=declared" in records[0].getMessage()


# -- import isolation ----------------------------------------------------------------------


def test_upload_package_does_not_import_database_or_storage_modules() -> None:
    probe = (
        "import sys\n"
        "import dkms.api.upload\n"
        "import dkms.api.upload.receiver\n"
        "import dkms.api.upload.validation\n"
        "import dkms.api.upload.docx\n"
        "import dkms.api.upload.limits\n"
        "import dkms.api.upload.filenames\n"
        "forbidden = [m for m in ('boto3', 'botocore', 'sqlalchemy', 'psycopg', 'alembic',"
        " 'dkms.adapters', 'dkms.worker') if m in sys.modules]\n"
        "print(','.join(forbidden))\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    assert result.stdout.strip() == ""
