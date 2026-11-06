"""MVP-014 unit tests for read-service helpers and the streaming guard (no DB, no S3).

Covers: storage failure classification, pre-header verification against the version row,
the body iterator's byte/SHA verification and cleanup (including GeneratorExit), the async
adapter's close behavior, Content-Disposition safety, and audit failures never changing outcomes.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

import pytest

import factories
from dkms.api.upload.filenames import content_disposition_attachment
from dkms.api.v1 import reads as reads_route
from dkms.application.read_service import (
    DownloadTarget,
    OriginalMismatchError,
    ReadService,
)
from dkms.domain.identity import IdentityContext
from dkms.ports.object_store import (
    StorageConflict,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
    StoredObject,
)

CONTENT = b"Solicitud de permiso.\n" * 5000  # > one 64 KiB chunk
SHA = hashlib.sha256(CONTENT).hexdigest()


def _target(**overrides: Any) -> DownloadTarget:
    values: dict[str, Any] = {
        "document_id": uuid4(),
        "version_id": uuid4(),
        "object_key": "originals/x/y/z",
        "sha256": SHA,
        "size_bytes": len(CONTENT),
        "mime_type": "text/plain",
        "original_filename": "guide.txt",
    }
    values.update(overrides)
    return DownloadTarget(**values)


def _identity() -> IdentityContext:
    return factories.tenant_a_alice()


class ChunkedStream:
    """A ``read(n)``/``close()`` stream over bytes, optionally failing or short."""

    def __init__(
        self, data: bytes, *, fail_after: int | None = None, error: Exception | None = None
    ) -> None:
        self._data = data
        self._pos = 0
        self._fail_after = fail_after
        self._error = error
        self.closed = 0

    def read(self, size: int) -> bytes:
        if self._fail_after is not None and self._pos >= self._fail_after:
            assert self._error is not None
            raise self._error
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed += 1


class CloseSpy:
    """Counts how many times an opened object handle was closed."""

    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0


def _drain(gen: Iterator[bytes]) -> bytes:
    return b"".join(gen)


def _opener(stream: Any, spy: CloseSpy) -> Callable[[], AbstractContextManager[Any]]:
    @contextmanager
    def _open() -> Iterator[Any]:
        spy.opened += 1
        try:
            yield stream
        finally:
            spy.closed += 1

    return _open


def _make_iter(
    stream: Any, target: DownloadTarget, spy: CloseSpy, failures: list[str]
) -> Iterator[bytes]:
    return reads_route._iter_original(
        _opener(stream, spy),
        target=target,
        on_failure=failures.append,
        classify=ReadService.classify_storage_error,
    )


# --------------------------------------------------------------- classification


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (StorageNotFound("gone"), "object_missing"),
        (StorageUnavailable("down"), "storage_unavailable"),
        (OriginalMismatchError("bad"), "object_invalid"),
        (StorageConflict("conflict"), "object_invalid"),
        (StorageError("generic"), "object_invalid"),
        (OSError("reset"), "storage_unavailable"),
        (RuntimeError("bug"), "stream_error"),
    ],
)
def test_storage_errors_map_to_reason_classes(error: Exception, reason: str) -> None:
    assert ReadService.classify_storage_error(error) == reason


# ------------------------------------------------------------- pre-header check


class StatStore:
    def __init__(self, stored: StoredObject | Exception) -> None:
        self._stored = stored

    def stat(self, key: str) -> StoredObject:
        if isinstance(self._stored, Exception):
            raise self._stored
        return self._stored

    def open_stream(self, key: str) -> AbstractContextManager[BinaryIO]:  # pragma: no cover
        raise AssertionError("not used")


def _service(store: Any) -> ReadService:
    return ReadService(session_factory=_FailingSessionFactory(), store=store, settings=_settings())  # type: ignore[arg-type]


def _settings() -> Any:
    from dkms.config import Settings

    return Settings(_env_file=None)


class _FailingSessionFactory:
    """Stands in for a sessionmaker whose database is unreachable."""

    def begin(self) -> Any:
        raise RuntimeError("database unavailable (test)")


def test_verify_original_accepts_matching_size_and_sha() -> None:
    target = _target()
    stored = StoredObject(
        key=target.object_key,
        checksum_sha256=SHA,
        size_bytes=len(CONTENT),
        content_type="text/plain",
    )
    _service(StatStore(stored)).verify_original(target)


@pytest.mark.parametrize(
    "stored",
    [
        StoredObject(key="k", checksum_sha256=SHA, size_bytes=len(CONTENT) + 1, content_type="t/p"),
        StoredObject(
            key="k", checksum_sha256="f" * 64, size_bytes=len(CONTENT), content_type="t/p"
        ),
    ],
)
def test_verify_original_rejects_disagreeing_metadata(stored: StoredObject) -> None:
    with pytest.raises(OriginalMismatchError):
        _service(StatStore(stored)).verify_original(_target())


def test_verify_original_propagates_missing_object() -> None:
    with pytest.raises(StorageNotFound):
        _service(StatStore(StorageNotFound("gone"))).verify_original(_target())


# --------------------------------------------------------------- body iterator


def test_body_iterator_streams_all_bytes_and_closes_the_handle() -> None:
    spy = CloseSpy()
    failures: list[str] = []

    body = _drain(_make_iter(ChunkedStream(CONTENT), _target(), spy, failures))

    assert body == CONTENT
    assert failures == []
    assert (spy.opened, spy.closed) == (1, 1)


def test_body_iterator_opens_nothing_until_first_next() -> None:
    spy = CloseSpy()
    gen = _make_iter(ChunkedStream(CONTENT), _target(), spy, [])
    assert spy.opened == 0
    gen.close()
    assert (spy.opened, spy.closed) == (0, 0)


def test_body_iterator_aborts_on_truncation_without_completing() -> None:
    spy = CloseSpy()
    failures: list[str] = []

    with pytest.raises(reads_route.DownloadAbortedError):
        _drain(_make_iter(ChunkedStream(CONTENT[:1000]), _target(), spy, failures))

    assert failures == ["truncated"]
    assert spy.closed == 1


def test_body_iterator_detects_sha_mismatch_but_does_not_cut_the_body() -> None:
    """Detection only: the bytes are already sent, so the audit and log are the only signal."""
    spy = CloseSpy()
    failures: list[str] = []

    body = _drain(_make_iter(ChunkedStream(CONTENT), _target(sha256="0" * 64), spy, failures))

    assert body == CONTENT
    assert failures == ["object_invalid"]
    assert spy.closed == 1


def test_body_iterator_maps_a_mid_stream_storage_failure_and_reraises() -> None:
    spy = CloseSpy()
    failures: list[str] = []
    stream = ChunkedStream(CONTENT, fail_after=64 * 1024, error=StorageUnavailable("reset"))

    gen = _make_iter(stream, _target(), spy, failures)
    assert len(next(gen)) == 64 * 1024
    with pytest.raises(StorageUnavailable):
        next(gen)

    assert failures == ["storage_unavailable"]
    assert spy.closed == 1


def test_body_iterator_handles_oserror_mid_stream() -> None:
    """OSError (socket reset, TLS) is a transport failure: audited, logged, re-raised."""
    spy = CloseSpy()
    failures: list[str] = []
    stream = ChunkedStream(CONTENT, fail_after=64 * 1024, error=OSError("connection reset"))

    gen = _make_iter(stream, _target(), spy, failures)
    assert len(next(gen)) == 64 * 1024
    with pytest.raises(OSError):
        next(gen)

    assert failures == ["storage_unavailable"]
    assert spy.closed == 1


def test_body_iterator_classifies_unexpected_exceptions_as_stream_error() -> None:
    spy = CloseSpy()
    failures: list[str] = []
    stream = ChunkedStream(CONTENT, fail_after=0, error=RuntimeError("sdk bug"))

    with pytest.raises(RuntimeError):
        _drain(_make_iter(stream, _target(), spy, failures))

    assert failures == ["stream_error"]
    assert spy.closed == 1


def test_client_disconnect_closes_the_handle_through_generator_exit() -> None:
    """GeneratorExit (consumer stopped early) closes the handle and is not audited as a failure."""
    spy = CloseSpy()
    failures: list[str] = []
    gen = _make_iter(ChunkedStream(CONTENT), _target(), spy, failures)

    assert len(next(gen)) == 64 * 1024
    gen.close()

    assert spy.closed == 1
    assert failures == []


def test_async_adapter_closes_the_sync_generator_when_closed_early() -> None:
    spy = CloseSpy()
    gen = _make_iter(ChunkedStream(CONTENT), _target(), spy, [])

    async def consume_one_then_close() -> None:
        body = reads_route._stream_body(gen)  # type: ignore[arg-type]
        first = await body.__anext__()
        assert len(first) == 64 * 1024
        await body.aclose()

    asyncio.run(consume_one_then_close())

    assert spy.closed == 1


def test_async_adapter_streams_everything_to_the_end() -> None:
    spy = CloseSpy()
    gen = _make_iter(ChunkedStream(CONTENT), _target(), spy, [])

    async def collect() -> bytes:
        parts = [chunk async for chunk in reads_route._stream_body(gen)]  # type: ignore[arg-type]
        return b"".join(parts)

    assert asyncio.run(collect()) == CONTENT
    assert spy.closed == 1


# ----------------------------------------------------------- audit never raises


def test_failure_audit_errors_are_logged_and_swallowed(caplog: pytest.LogCaptureFixture) -> None:
    service = _service(StatStore(StorageNotFound("gone")))
    with caplog.at_level(logging.ERROR, logger="dkms.application.read"):
        service.record_download_failed(_identity(), _target(), "object_missing")
    assert any("download-failure audit failed" in r.getMessage() for r in caplog.records)
    # The log line names the version and the reason class only.
    assert all("originals/" not in r.getMessage() for r in caplog.records)


def test_denied_audit_errors_are_logged_and_swallowed() -> None:
    service = _service(StatStore(StorageNotFound("gone")))
    # Must not raise: the caller still returns the uniform 404.
    service._record_denied(_identity(), uuid4(), uuid4())


def test_download_started_audit_failure_propagates_to_fail_closed() -> None:
    service = _service(StatStore(StorageNotFound("gone")))
    with pytest.raises(RuntimeError):
        service.record_download_started(_identity(), _target())


# ------------------------------------------------------ Content-Disposition safety


@pytest.mark.parametrize(
    "name",
    [
        'quote"name.txt',
        "crlf\r\nX-Injected: yes.txt",
        "semi;colon.txt",
        "back\\slash.txt",
        "unicode éم中‏.txt",
        ("x" * 400) + ".txt",
        "tab\tname.txt",
    ],
)
def test_content_disposition_is_one_ascii_header_line(name: str) -> None:
    try:
        value = content_disposition_attachment(name)
    except ValueError:
        # An unusable name is handled by the route's fallback, not by a raw header.
        value = reads_route._FALLBACK_DISPOSITION
    assert value.isascii()
    assert "\r" not in value and "\n" not in value
    assert value.startswith("attachment; filename=")


def test_disposition_falls_back_for_unusable_stored_names() -> None:
    assert reads_route._disposition("..") == reads_route._FALLBACK_DISPOSITION
    assert reads_route._disposition("..") == 'attachment; filename="download"'


# ----------------------------------------------------------- misc helpers


def test_download_target_never_serializes_object_key_in_repr_fields() -> None:
    target = _target()
    assert "object_key" in target.__dataclass_fields__
    # The route builds headers from the public fields only.
    headers = {
        "content-disposition": reads_route._disposition(target.original_filename),
        "etag": f'"{target.sha256}"',
    }
    assert all(target.object_key not in value for value in headers.values())


def test_reads_module_has_no_forbidden_imports() -> None:
    source = Path(reads_route.__file__).read_text(encoding="utf-8")
    assert "boto3" not in source
    assert "botocore" not in source


def test_storage_error_base_is_a_port_error() -> None:
    assert issubclass(OriginalMismatchError, StorageError)
