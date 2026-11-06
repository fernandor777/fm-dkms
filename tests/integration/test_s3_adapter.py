"""MVP-010 S3 adapter against the real HTTP S3 emulator (compose s3dev, boto3).

Every test uses a fresh tenant, so keys never collide across tests. Objects created here are
deleted by the test itself. Fixtures FAIL (never skip) when DKMS_TEST_S3_* is missing.
"""

from __future__ import annotations

import hashlib
import io
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dkms.adapters.storage.errors import StorageIntegrityError
from dkms.adapters.storage.keys import object_key_prefix_for_cleanup, original_object_key
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import Settings
from dkms.ports.object_store import (
    StorageConflict,
    StorageNotFound,
    StorageUnavailable,
    StoredObject,
)

pytestmark = pytest.mark.integration

PDF = b"%PDF-1.7\n" + bytes(range(256)) * 512 + b"\n%%EOF\n"  # ~128 KiB, binary-safe
PDF_TYPE = "application/pdf"


@pytest.fixture
def tenant() -> str:
    return f"it-tenant-{uuid.uuid4().hex}"


@pytest.fixture
def new_key(tenant: str) -> str:
    return original_object_key(tenant, uuid.uuid4(), uuid.uuid4())


@pytest.fixture
def keys_to_clean(s3_store: S3ObjectStore) -> Iterator[list[str]]:
    created: list[str] = []
    yield created
    for key in created:
        s3_store.delete(key)


def _put(store: S3ObjectStore, key: str, data: bytes, content_type: str = PDF_TYPE) -> StoredObject:
    return store.put_stream(
        key,
        io.BytesIO(data),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type=content_type,
    )


def _read_all(store: S3ObjectStore, key: str) -> bytes:
    chunks: list[bytes] = []
    with store.open_stream(key) as stream:
        while chunk := stream.read(16 * 1024):
            chunks.append(chunk)
    return b"".join(chunks)


def test_roundtrip_preserves_bytes_hash_size_and_content_type(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str]
) -> None:
    keys_to_clean.append(new_key)
    stored = _put(s3_store, new_key, PDF)
    assert stored == StoredObject(
        key=new_key,
        checksum_sha256=hashlib.sha256(PDF).hexdigest(),
        size_bytes=len(PDF),
        content_type=PDF_TYPE,
    )
    assert _read_all(s3_store, new_key) == PDF
    statted = s3_store.stat(new_key)
    assert statted == stored


def test_overwrite_with_different_bytes_is_conflict_and_original_survives(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str]
) -> None:
    keys_to_clean.append(new_key)
    _put(s3_store, new_key, PDF)
    other = b"replacement bytes that must never be stored"
    with pytest.raises(StorageConflict):
        _put(s3_store, new_key, other)
    assert _read_all(s3_store, new_key) == PDF
    assert s3_store.stat(new_key).size_bytes == len(PDF)


def test_same_bytes_again_is_idempotent_success(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str]
) -> None:
    keys_to_clean.append(new_key)
    first = _put(s3_store, new_key, PDF)
    second = _put(s3_store, new_key, PDF)
    assert second == first
    assert _read_all(s3_store, new_key) == PDF


def test_same_size_different_digest_is_conflict_not_overwrite(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str]
) -> None:
    keys_to_clean.append(new_key)
    _put(s3_store, new_key, PDF)
    flipped = bytes([PDF[0] ^ 0xFF]) + PDF[1:]
    with pytest.raises(StorageConflict):
        _put(s3_store, new_key, flipped)
    assert _read_all(s3_store, new_key) == PDF


@pytest.mark.parametrize(
    ("declared_size", "declared_sha", "label"),
    [
        (len(PDF) + 1, hashlib.sha256(PDF).hexdigest(), "size too large"),
        (len(PDF) - 1, hashlib.sha256(PDF).hexdigest(), "size too small"),
        (len(PDF), hashlib.sha256(b"x").hexdigest(), "sha mismatch"),
    ],
)
def test_size_or_sha_mismatch_is_rejected_and_nothing_is_stored(
    s3_store: S3ObjectStore, new_key: str, declared_size: int, declared_sha: str, label: str
) -> None:
    with pytest.raises(StorageIntegrityError):
        s3_store.put_stream(
            new_key,
            io.BytesIO(PDF),
            size_bytes=declared_size,
            sha256=declared_sha,
            content_type=PDF_TYPE,
        )
    with pytest.raises(StorageNotFound):
        s3_store.stat(new_key)


def test_stream_that_raises_midway_stores_nothing(s3_store: S3ObjectStore, new_key: str) -> None:
    class ClientDisconnect(io.BytesIO):
        def __init__(self) -> None:
            super().__init__(PDF)
            self._served = False

        def read(self, size: int | None = -1) -> bytes:  # type: ignore[override]
            if self._served:
                raise ConnectionResetError("client disconnected")
            self._served = True
            return super().read(4096)

    with pytest.raises(ConnectionResetError):
        s3_store.put_stream(
            new_key,
            ClientDisconnect(),
            size_bytes=len(PDF),
            sha256=hashlib.sha256(PDF).hexdigest(),
            content_type=PDF_TYPE,
        )
    with pytest.raises(StorageNotFound):
        s3_store.stat(new_key)


def test_stream_shorter_than_declared_size_stores_nothing(
    s3_store: S3ObjectStore, new_key: str
) -> None:
    with pytest.raises(StorageIntegrityError, match="shorter"):
        s3_store.put_stream(
            new_key,
            io.BytesIO(PDF[: len(PDF) // 2]),
            size_bytes=len(PDF),
            sha256=hashlib.sha256(PDF).hexdigest(),
            content_type=PDF_TYPE,
        )
    with pytest.raises(StorageNotFound):
        s3_store.stat(new_key)


def test_missing_object_is_not_found_for_stat_and_open(
    s3_store: S3ObjectStore, new_key: str
) -> None:
    with pytest.raises(StorageNotFound):
        s3_store.stat(new_key)
    with pytest.raises(StorageNotFound), s3_store.open_stream(new_key):
        pass


def test_unavailable_store_fails_fast_with_storage_unavailable(
    s3_test_settings: Settings, new_key: str
) -> None:
    closed = s3_test_settings.model_copy(update={"s3_endpoint_url": "http://127.0.0.1:1"})
    store = S3ObjectStore(closed, connect_timeout=0.5, read_timeout=0.5)
    started = time.monotonic()
    with pytest.raises(StorageUnavailable) as info:
        _put(store, new_key, PDF)
    elapsed = time.monotonic() - started
    assert elapsed < 20, f"unavailable store took {elapsed:.1f}s to fail"
    assert "127.0.0.1" not in str(info.value)
    with pytest.raises(StorageUnavailable):
        store.stat(new_key)


def test_iter_objects_spans_multiple_pages_and_filters_by_age(
    s3_test_settings: Settings, tenant: str, keys_to_clean: list[str]
) -> None:
    paged = S3ObjectStore(s3_test_settings, list_page_size=2)
    prefix = object_key_prefix_for_cleanup(tenant)
    created = {original_object_key(tenant, uuid.uuid4(), uuid.uuid4()) for _ in range(5)}
    for key in created:
        keys_to_clean.append(key)
        _put(paged, key, b"tiny " + key.encode())

    future = datetime.now(UTC) + timedelta(days=1)
    listed = list(paged.iter_objects(prefix, older_than=future))
    assert {item.key for item in listed} == created
    assert all(item.checksum_sha256 for item in listed)

    past = datetime.now(UTC) - timedelta(days=1)
    assert list(paged.iter_objects(prefix, older_than=past)) == []

    with pytest.raises(ValueError):
        list(paged.iter_objects(prefix, older_than=datetime(2030, 1, 1)))


def test_open_stream_closes_underlying_body_on_early_exit(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    keys_to_clean.append(new_key)
    _put(s3_store, new_key, PDF)
    client: Any = s3_store._s3()
    bodies: list[Any] = []
    real_get = client.get_object

    def recording_get(**kwargs: Any) -> Any:
        response = real_get(**kwargs)
        body = response["Body"]
        real_close = body.close

        def close_and_record() -> None:
            bodies.append("closed")
            real_close()

        body.close = close_and_record
        return response

    monkeypatch.setattr(client, "get_object", recording_get)
    with s3_store.open_stream(new_key) as stream:
        assert len(stream.read(1024)) == 1024
    assert bodies == ["closed"]


def test_open_stream_closes_underlying_body_on_exception(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    keys_to_clean.append(new_key)
    _put(s3_store, new_key, PDF)
    client: Any = s3_store._s3()
    bodies: list[Any] = []
    real_get = client.get_object

    def recording_get(**kwargs: Any) -> Any:
        response = real_get(**kwargs)
        body = response["Body"]
        real_close = body.close

        def close_and_record() -> None:
            bodies.append("closed")
            real_close()

        body.close = close_and_record
        return response

    monkeypatch.setattr(client, "get_object", recording_get)
    with pytest.raises(OSError), s3_store.open_stream(new_key):
        raise OSError("consumer disconnected")
    assert bodies == ["closed"]


def test_delete_is_idempotent(
    s3_store: S3ObjectStore, new_key: str, keys_to_clean: list[str]
) -> None:
    _put(s3_store, new_key, PDF)
    s3_store.delete(new_key)
    s3_store.delete(new_key)
    s3_store.delete(original_object_key("never-written", uuid.uuid4(), uuid.uuid4()))
    with pytest.raises(StorageNotFound):
        s3_store.stat(new_key)


def test_keys_never_contain_raw_tenant_id(
    s3_store: S3ObjectStore, keys_to_clean: list[str]
) -> None:
    raw_tenant = f"Raw Tenant Name {uuid.uuid4().hex} / with-slash"
    key = original_object_key(raw_tenant, uuid.uuid4(), uuid.uuid4())
    keys_to_clean.append(key)
    _put(s3_store, key, PDF)
    future = datetime.now(UTC) + timedelta(days=1)
    prefix = object_key_prefix_for_cleanup(raw_tenant)
    listed = list(s3_store.iter_objects(prefix, older_than=future))
    assert [item.key for item in listed] == [key]
    assert raw_tenant not in key and "Raw Tenant" not in key
    assert key.count("/") == 3
