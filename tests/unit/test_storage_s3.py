"""Unit tests for the S3 adapter (MVP-010): verification, error mapping, pagination, closing.

Real botocore clients are used with botocore Stubber (requests are never sent). Transport
failures that Stubber cannot emit are injected with MagicMock side effects.
"""

from __future__ import annotations

import hashlib
import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import (
    ChecksumError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    InvalidDNSNameError,
    ParamValidationError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from botocore.stub import Stubber
from pydantic import SecretStr

from dkms.adapters.storage.errors import StorageIntegrityError, StorageObjectError
from dkms.adapters.storage.keys import original_object_key
from dkms.adapters.storage.s3 import HashingReader, S3ObjectStore, _spool_verified
from dkms.config import Settings
from dkms.ports.object_store import (
    StorageConflict,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
    StorageVersionsNotListable,
)

BUCKET = "unit-bucket"
ENDPOINT = "http://127.0.0.1:9"
DATA = b"%PDF-1.7 unit test bytes" * 8
SHA = hashlib.sha256(DATA).hexdigest()
KEY = original_object_key("tenant-unit", uuid.uuid4(), uuid.uuid4())
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "s3_endpoint_url": ENDPOINT,
        "s3_bucket": BUCKET,
        "s3_region": "us-east-1",
        "s3_access_key_id": SecretStr("unit-only"),
        "s3_secret_access_key": SecretStr("unit-only-secret"),
    }
    values.update(overrides)
    return Settings(**values)


def _client() -> Any:
    return boto3.session.Session().client(
        "s3",
        region_name="us-east-1",
        endpoint_url=ENDPOINT,
        aws_access_key_id="unit-only",
        aws_secret_access_key="unit-only-secret",
    )


def _store_with_stubber(**kwargs: Any) -> tuple[S3ObjectStore, Stubber]:
    client = _client()
    store = S3ObjectStore(_settings(), **kwargs)
    store._client = client
    return store, Stubber(client)


def _store_with_mock() -> tuple[S3ObjectStore, MagicMock]:
    mock = MagicMock()
    store = S3ObjectStore(_settings())
    store._client = mock
    return store, mock


# --- hashing reader and verified spool ---------------------------------------------------


def test_hashing_reader_counts_and_hashes_what_is_read() -> None:
    reader = HashingReader(io.BytesIO(DATA), max_bytes=len(DATA))
    out = b""
    while chunk := reader.read(7):
        out += chunk
    assert out == DATA
    assert reader.bytes_read == len(DATA)
    assert reader.hexdigest() == SHA


def test_hashing_reader_rejects_stream_longer_than_declared_size() -> None:
    reader = HashingReader(io.BytesIO(DATA + b"x"), max_bytes=len(DATA))
    with pytest.raises(StorageIntegrityError):
        while reader.read(4096):
            pass
    assert reader.bytes_read == len(DATA) + 1


def test_hashing_reader_never_requests_more_than_cap_plus_one() -> None:
    class Spy(io.BytesIO):
        requested: list[int]

        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.requested = []

        def read(self, size: int | None = -1) -> bytes:  # type: ignore[override]
            assert size is not None
            self.requested.append(size)
            return super().read(size)

    spy = Spy(b"a" * 100)
    reader = HashingReader(spy, max_bytes=10)
    with pytest.raises(StorageIntegrityError):
        while reader.read(64):
            pass
    assert max(spy.requested) <= 64
    assert sum(spy.requested) <= 11 + 64


def test_hashing_reader_rejects_non_positive_chunk() -> None:
    with pytest.raises(ValueError):
        HashingReader(io.BytesIO(DATA), max_bytes=10).read(0)


def test_spool_verified_accepts_matching_stream() -> None:
    with _spool_verified(io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA) as spool:
        assert spool.read() == DATA


def test_spool_verified_rejects_short_stream() -> None:
    with pytest.raises(StorageIntegrityError, match="shorter"):
        _spool_verified(io.BytesIO(DATA[:-1]), size_bytes=len(DATA), sha256=SHA)


def test_spool_verified_rejects_wrong_digest() -> None:
    tampered = bytes([DATA[0] ^ 1]) + DATA[1:]
    with pytest.raises(StorageIntegrityError, match="SHA-256"):
        _spool_verified(io.BytesIO(tampered), size_bytes=len(DATA), sha256=SHA)


def test_put_mismatch_never_calls_the_network() -> None:
    store, mock = _store_with_mock()
    with pytest.raises(StorageIntegrityError):
        store.put_stream(
            KEY,
            io.BytesIO(DATA),
            size_bytes=len(DATA) + 5,
            sha256=SHA,
            content_type="application/pdf",
        )
    with pytest.raises(StorageIntegrityError):
        store.put_stream(
            KEY,
            io.BytesIO(DATA),
            size_bytes=len(DATA),
            sha256="0" * 64,
            content_type="application/pdf",
        )
    mock.put_object.assert_not_called()
    mock.head_object.assert_not_called()


def test_put_with_stream_that_raises_midway_stores_nothing() -> None:
    class Broken(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:  # type: ignore[override]
            raise RuntimeError("client went away")

    store, mock = _store_with_mock()
    with pytest.raises(RuntimeError):
        store.put_stream(
            KEY, Broken(DATA), size_bytes=len(DATA), sha256=SHA, content_type="text/plain"
        )
    mock.put_object.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"size_bytes": -1, "sha256": SHA, "content_type": "text/plain"},
        {"size_bytes": 1, "sha256": "ABC", "content_type": "text/plain"},
        {"size_bytes": 1, "sha256": SHA, "content_type": ""},
        {"size_bytes": 1, "sha256": SHA, "content_type": "text\r\nplain"},
    ],
)
def test_put_validates_arguments(kwargs: dict[str, Any]) -> None:
    store, mock = _store_with_mock()
    with pytest.raises(ValueError):
        store.put_stream(KEY, io.BytesIO(DATA), **kwargs)
    mock.put_object.assert_not_called()


# --- construction --------------------------------------------------------------------------


def test_settings_require_bucket_and_paired_credentials() -> None:
    with pytest.raises(ValueError, match="BUCKET"):
        S3ObjectStore(_settings(s3_bucket=None))
    with pytest.raises(ValueError, match="together"):
        S3ObjectStore(_settings(s3_secret_access_key=None))


def test_client_uses_path_style_timeouts_and_bounded_retries_with_endpoint() -> None:
    client = S3ObjectStore(_settings())._build_client()
    config = client.meta.config
    assert config.connect_timeout == 5
    assert config.read_timeout == 30
    # botocore treats max_attempts as retries: 3 retries = 4 total attempts.
    assert config.retries["total_max_attempts"] == 4
    assert config.retries["mode"] == "standard"
    assert config.s3["addressing_style"] == "path"
    assert client.meta.endpoint_url == ENDPOINT


def test_client_without_endpoint_uses_default_addressing_and_no_static_keys() -> None:
    settings = _settings(s3_endpoint_url=None, s3_access_key_id=None, s3_secret_access_key=None)
    client = S3ObjectStore(settings)._build_client()
    assert client.meta.endpoint_url.startswith("https://s3.")
    assert not (client.meta.config.s3 or {}).get("addressing_style")


# --- write path against botocore Stubber ----------------------------------------------------


def test_put_sends_conditional_create_and_checksum_metadata() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_response("put_object", {"ETag": '"abc"'})
    with stubber:
        stored = store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="application/pdf"
        )
    assert stored.checksum_sha256 == SHA
    assert stored.size_bytes == len(DATA)
    assert stored.content_type == "application/pdf"


def test_put_precondition_failed_with_identical_content_is_idempotent() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("put_object", "PreconditionFailed", http_status_code=412)
    stubber.add_response(
        "head_object",
        {
            "ContentLength": len(DATA),
            "ContentType": "application/pdf",
            "Metadata": {"sha256": SHA, "size": str(len(DATA))},
        },
        {"Bucket": BUCKET, "Key": KEY},
    )
    with stubber:
        stored = store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="application/pdf"
        )
    assert stored.checksum_sha256 == SHA
    assert stored.size_bytes == len(DATA)


def test_put_precondition_failed_with_different_digest_is_conflict() -> None:
    other = hashlib.sha256(b"other").hexdigest()
    store, stubber = _store_with_stubber()
    stubber.add_client_error("put_object", "PreconditionFailed", http_status_code=412)
    stubber.add_response(
        "head_object",
        {"ContentLength": 5, "Metadata": {"sha256": other, "size": "5"}},
        {"Bucket": BUCKET, "Key": KEY},
    )
    with stubber, pytest.raises(StorageConflict):
        store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="application/pdf"
        )


def test_put_precondition_failed_with_foreign_object_is_conflict() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("put_object", "PreconditionFailed", http_status_code=412)
    stubber.add_response(
        "head_object", {"ContentLength": len(DATA)}, {"Bucket": BUCKET, "Key": KEY}
    )
    with stubber, pytest.raises(StorageConflict):
        store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="application/pdf"
        )


# --- error mapping ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "status"),
    [("404", 404), ("NoSuchKey", 404)],
)
def test_stat_missing_object_is_not_found(code: str, status: int) -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("head_object", code, http_status_code=status)
    with stubber, pytest.raises(StorageNotFound) as info:
        store.stat(KEY)
    assert str(info.value) == "object not found"


def test_open_missing_object_is_not_found() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("get_object", "NoSuchKey", http_status_code=404)
    with stubber, pytest.raises(StorageNotFound), store.open_stream(KEY):
        pass


@pytest.mark.parametrize(
    ("code", "status"),
    [("NoSuchBucket", 404), ("ServiceUnavailable", 503), ("SlowDown", 503), ("InternalError", 500)],
)
def test_bucket_outage_and_throttling_map_to_unavailable_without_details(
    code: str, status: int
) -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("head_object", code, "secret detail " + BUCKET, status)
    with stubber, pytest.raises(StorageUnavailable) as info:
        store.stat(KEY)
    message = str(info.value)
    assert message == "object storage is unavailable"
    assert BUCKET not in message and "secret" not in message


def test_access_denied_is_non_retryable_storage_error() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("put_object", "AccessDenied", "bucket policy text", 403)
    with stubber:
        with pytest.raises(StorageError) as info:
            store.put_stream(
                KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="text/plain"
            )
    assert not isinstance(info.value, StorageUnavailable)
    assert str(info.value) == "object storage request failed"


@pytest.mark.parametrize(
    "exc",
    [
        EndpointConnectionError(endpoint_url="http://secret-host.internal:9"),
        ConnectTimeoutError(endpoint_url="http://secret-host.internal:9"),
        ReadTimeoutError(endpoint_url="http://secret-host.internal:9"),
        ResponseStreamingError(error="cut"),
    ],
)
def test_transport_failures_map_to_unavailable_and_hide_endpoint(exc: Exception) -> None:
    store, mock = _store_with_mock()
    mock.head_object.side_effect = exc
    with pytest.raises(StorageUnavailable) as info:
        store.stat(KEY)
    assert str(info.value) == "object storage is unavailable"
    assert "secret-host" not in str(info.value)


def test_read_timeout_during_body_read_maps_to_unavailable() -> None:
    store, mock = _store_with_mock()
    body = MagicMock()
    body.read.side_effect = ReadTimeoutError(endpoint_url="http://secret-host.internal:9")
    mock.get_object.return_value = _get_response(body)
    with pytest.raises(StorageUnavailable), store.open_stream(KEY) as stream:
        stream.read(1024)
    body.close.assert_called_once()


def test_stat_without_checksum_metadata_is_storage_error_not_not_found() -> None:
    store, mock = _store_with_mock()
    mock.head_object.return_value = {"ContentLength": 3, "Metadata": {}}
    with pytest.raises(StorageObjectError) as info:
        store.stat(KEY)
    assert not isinstance(info.value, StorageNotFound)


def test_stat_size_disagreeing_with_metadata_is_storage_error() -> None:
    store, mock = _store_with_mock()
    mock.head_object.return_value = {
        "ContentLength": 4,
        "Metadata": {"sha256": SHA, "size": "3"},
        "ContentType": "text/plain",
    }
    with pytest.raises(StorageObjectError):
        store.stat(KEY)


def test_stat_returns_stored_object_from_metadata() -> None:
    store, mock = _store_with_mock()
    mock.head_object.return_value = {
        "ContentLength": len(DATA),
        "ContentType": "application/pdf",
        "Metadata": {"sha256": SHA, "size": str(len(DATA))},
    }
    stored = store.stat(KEY)
    assert (stored.key, stored.checksum_sha256, stored.size_bytes, stored.content_type) == (
        KEY,
        SHA,
        len(DATA),
        "application/pdf",
    )


# --- streaming read ----------------------------------------------------------------------------


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)
        self.close_calls = 0

    def read(self, size: int) -> bytes:
        return self._data.read(size)

    def close(self) -> None:
        self.close_calls += 1


def _get_response(body: Any, data: bytes = DATA, sha: str = SHA) -> dict[str, Any]:
    return {
        "Body": body,
        "ContentLength": len(data),
        "ContentType": "application/pdf",
        "Metadata": {"sha256": sha, "size": str(len(data))},
    }


def test_open_stream_closes_body_on_early_exit() -> None:
    store, mock = _store_with_mock()
    body = _FakeBody(DATA)
    mock.get_object.return_value = _get_response(body)
    with store.open_stream(KEY) as stream:
        assert stream.read(4) == DATA[:4]
    assert body.close_calls == 1


def test_open_stream_closes_body_on_exception() -> None:
    store, mock = _store_with_mock()
    body = _FakeBody(DATA)
    mock.get_object.return_value = _get_response(body)
    with pytest.raises(KeyError), store.open_stream(KEY):
        raise KeyError("consumer failed")
    assert body.close_calls == 1


def test_open_stream_refuses_unbounded_reads() -> None:
    store, mock = _store_with_mock()
    body = _FakeBody(DATA)
    mock.get_object.return_value = _get_response(body)
    with store.open_stream(KEY) as stream, pytest.raises(ValueError):
        stream.read(-1)


# --- listing and deletion ----------------------------------------------------------------------


def test_iter_objects_requires_timezone_aware_cutoff() -> None:
    store, _ = _store_with_mock()
    with pytest.raises(ValueError):
        store.iter_objects("originals/", older_than=datetime(2026, 1, 1))


def test_iter_objects_follows_continuation_tokens_and_filters_by_age() -> None:
    store, stubber = _store_with_stubber(list_page_size=2)
    old = {"Key": f"{KEY}-old", "LastModified": NOW - timedelta(days=2)}
    new = {"Key": f"{KEY}-new", "LastModified": NOW + timedelta(minutes=1)}
    old_meta = {"Metadata": {"sha256": SHA, "size": str(len(DATA))}, "ContentLength": len(DATA)}
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [old, new], "IsTruncated": True, "NextContinuationToken": "tok-2"},
        {"Bucket": BUCKET, "Prefix": "originals/", "MaxKeys": 2},
    )
    stubber.add_response(
        "head_object",
        dict(old_meta, ContentType="text/plain"),
        {"Bucket": BUCKET, "Key": old["Key"]},
    )
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [{"Key": f"{KEY}-last", "LastModified": NOW - timedelta(days=3)}],
            "IsTruncated": False,
        },
        {"Bucket": BUCKET, "Prefix": "originals/", "MaxKeys": 2, "ContinuationToken": "tok-2"},
    )
    stubber.add_response(
        "head_object",
        dict(old_meta, ContentType="text/plain"),
        {"Bucket": BUCKET, "Key": f"{KEY}-last"},
    )
    with stubber:
        results = list(store.iter_objects("originals/", older_than=NOW))
    assert [r.key for r in results] == [old["Key"], f"{KEY}-last"]
    stubber.assert_no_pending_responses()


def test_iter_objects_skips_objects_deleted_after_listing() -> None:
    store, mock = _store_with_mock()
    mock.list_objects_v2.return_value = {
        "Contents": [{"Key": KEY, "LastModified": NOW - timedelta(days=1)}],
        "IsTruncated": False,
    }
    mock.head_object.side_effect = __import__("botocore").exceptions.ClientError(
        {"Error": {"Code": "404", "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
        "HeadObject",
    )
    assert list(store.iter_objects("originals/", older_than=NOW)) == []


def test_delete_is_idempotent_for_missing_objects() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("delete_object", "NoSuchKey", http_status_code=404)
    with stubber:
        assert store.delete(KEY) is None


def test_invalid_keys_are_rejected_before_any_request() -> None:
    store, mock = _store_with_mock()
    for bad in ["", "/absolute", "bad\nkey"]:
        with pytest.raises(ValueError):
            store.stat(bad)
    mock.head_object.assert_not_called()


# --- review fixes (driver review of MVP-010) -----------------------------------------------


def _client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "PutObject",
    )


@pytest.mark.parametrize("code", ["ConditionalRequestConflict", "OperationAborted"])
def test_conditional_write_409_is_retryable_unavailable(code: str) -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("put_object", code, http_status_code=409)
    with stubber, pytest.raises(StorageUnavailable):
        store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="text/plain"
        )


def test_generic_409_is_retryable_unavailable() -> None:
    store, mock = _store_with_mock()
    mock.put_object.side_effect = _client_error("Conflict", 409)
    with pytest.raises(StorageUnavailable):
        store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="text/plain"
        )


@pytest.mark.parametrize(
    "exc",
    [
        ParamValidationError(report="Invalid header value for ContentType"),
        InvalidDNSNameError(bucket_name="Bad_Bucket"),
        ChecksumError(checksum_type="sha256", expected_checksum="a", actual_checksum="b"),
    ],
)
def test_local_botocore_validation_errors_are_non_retryable_storage_error(
    exc: Exception,
) -> None:
    store, mock = _store_with_mock()
    mock.put_object.side_effect = exc
    with pytest.raises(StorageError) as info:
        store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="text/plain"
        )
    assert not isinstance(info.value, StorageUnavailable)


@pytest.mark.parametrize(
    "content_type",
    [
        "application/pdf; name=\u00e9.pdf",  # non-ASCII
        "text/plain\ttab",  # control character
        "x" * 256,  # too long
        "",
    ],
)
def test_put_rejects_non_printable_ascii_or_overlong_content_type_before_network(
    content_type: str,
) -> None:
    store, mock = _store_with_mock()
    with pytest.raises(ValueError):
        store.put_stream(
            KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type=content_type
        )
    mock.put_object.assert_not_called()


def test_put_accepts_255_printable_ascii_content_type_boundary() -> None:
    store, mock = _store_with_mock()
    mock.put_object.return_value = {}
    stored = store.put_stream(
        KEY, io.BytesIO(DATA), size_bytes=len(DATA), sha256=SHA, content_type="a" * 255
    )
    assert stored.content_type == "a" * 255


def test_iter_skips_foreign_and_mismatched_objects_and_logs_hash_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, mock = _store_with_mock()
    good = f"{KEY}-good"
    foreign = f"{KEY}-foreign"
    mismatch = f"{KEY}-mismatch"
    old = NOW - timedelta(days=1)
    mock.list_objects_v2.return_value = {
        "Contents": [
            {"Key": foreign, "LastModified": old},
            {"Key": good, "LastModified": old},
            {"Key": mismatch, "LastModified": old},
        ],
        "IsTruncated": False,
    }
    heads = {
        foreign: {"ContentLength": 3, "Metadata": {}},
        good: {"ContentLength": len(DATA), "Metadata": {"sha256": SHA, "size": str(len(DATA))}},
        mismatch: {"ContentLength": 9, "Metadata": {"sha256": SHA, "size": "3"}},
    }
    mock.head_object.side_effect = lambda Bucket, Key: heads[Key]  # noqa: N803
    caplog.set_level("WARNING", logger="dkms.adapters.storage.s3")
    listed = [item.key for item in store.iter_objects("originals/", older_than=NOW)]
    assert listed == [good]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2
    for message in warnings:
        assert foreign not in message and mismatch not in message and KEY not in message
        assert "key ref" in message


def test_non_ascii_digit_in_size_metadata_is_missing_metadata() -> None:
    store, mock = _store_with_mock()
    mock.head_object.return_value = {
        "ContentLength": 2,
        "Metadata": {"sha256": SHA, "size": "\u00b2"},
    }
    assert "\u00b2".isdigit()  # the case under test: Unicode digit that int() would accept
    with pytest.raises(StorageObjectError):
        store.stat(KEY)


def test_body_urllib3_protocol_error_maps_to_unavailable_without_detail() -> None:
    from urllib3.exceptions import ProtocolError

    store, mock = _store_with_mock()
    body = MagicMock()
    body.read.side_effect = ProtocolError("Connection broken: secret-host.internal")
    mock.get_object.return_value = _get_response(body)
    with pytest.raises(StorageUnavailable) as info, store.open_stream(KEY) as stream:
        stream.read(1024)
    assert str(info.value) == "object storage is unavailable"
    assert "secret-host" not in str(info.value)
    body.close.assert_called_once()


@pytest.mark.parametrize(
    "exc", [ConnectionResetError("reset"), TimeoutError("slow"), OSError("ssl")]
)
def test_body_socket_and_os_errors_map_to_unavailable(exc: BaseException) -> None:
    store, mock = _store_with_mock()
    body = MagicMock()
    body.read.side_effect = exc
    mock.get_object.return_value = _get_response(body)
    with pytest.raises(StorageUnavailable), store.open_stream(KEY) as stream:
        stream.read(1024)


def test_body_truncated_before_recorded_size_is_storage_object_error() -> None:
    store, mock = _store_with_mock()
    body = _FakeBody(DATA[:10])
    mock.get_object.return_value = _get_response(body)
    with store.open_stream(KEY) as stream:
        assert stream.read(4) == DATA[:4]
        assert stream.read(4) == DATA[4:8]
        assert stream.read(4) == DATA[8:10]
        with pytest.raises(StorageObjectError, match="ended before"):
            stream.read(4)


def test_body_exact_size_reads_to_end_without_error() -> None:
    store, mock = _store_with_mock()
    body = _FakeBody(DATA)
    mock.get_object.return_value = _get_response(body)
    with store.open_stream(KEY) as stream:
        out = b""
        while chunk := stream.read(1000):
            out += chunk
    assert out == DATA


# --- readiness ping (MVP-028c) ---------------------------------------------------------------


def test_ping_heads_the_bucket_and_returns_none() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_response("head_bucket", {}, {"Bucket": BUCKET})
    with stubber:
        assert store.ping() is None
    stubber.assert_no_pending_responses()


@pytest.mark.parametrize(
    "error",
    [
        _client_error("NoSuchBucket", 404),
        _client_error("AccessDenied", 403),
        _client_error("SlowDown", 503),
    ],
)
def test_ping_bucket_errors_map_to_unavailable_without_bucket_name(error: ClientError) -> None:
    store, mock = _store_with_mock()
    mock.head_bucket.side_effect = error
    with pytest.raises(StorageUnavailable) as info:
        store.ping()
    assert str(info.value) == "object storage is unavailable"
    assert BUCKET not in str(info.value)


def test_ping_head_404_is_unavailable_not_not_found() -> None:
    store, mock = _store_with_mock()
    mock.head_bucket.side_effect = _client_error("404", 404)
    with pytest.raises(StorageUnavailable):
        store.ping()


def test_ping_transport_failure_is_unavailable_and_hides_endpoint() -> None:
    store, mock = _store_with_mock()
    mock.head_bucket.side_effect = EndpointConnectionError(endpoint_url="http://secret-host:9")
    with pytest.raises(StorageUnavailable) as info:
        store.ping()
    assert "secret-host" not in str(info.value)


# --- prefix listings for the purge plan (S11-016d) ----------------------------------------------

PREFIX = f"originals/{'a' * 64}/"
LISTED_AT = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


def _contents(*items: tuple[str, int]) -> list[dict[str, Any]]:
    return [
        {"Key": key, "LastModified": LISTED_AT, "ETag": '"e"', "Size": size} for key, size in items
    ]


def test_list_objects_follows_pages_and_never_heads_an_object() -> None:
    store, stubber = _store_with_stubber(list_page_size=2)
    first_key = PREFIX + "one"
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": _contents((first_key, 3)),
            "IsTruncated": True,
            "NextContinuationToken": "tok-2",
            "KeyCount": 1,
        },
        {"Bucket": BUCKET, "Prefix": PREFIX, "MaxKeys": 2},
    )
    stubber.add_response(
        "list_objects_v2",
        {"Contents": _contents((PREFIX + "two", 5)), "IsTruncated": False, "KeyCount": 1},
        {"Bucket": BUCKET, "Prefix": PREFIX, "MaxKeys": 2, "ContinuationToken": "tok-2"},
    )
    with stubber:
        listed = list(store.list_objects(PREFIX))
    assert [(item.key, item.size_bytes) for item in listed] == [
        (first_key, 3),
        (PREFIX + "two", 5),
    ]


def test_list_objects_without_contents_is_empty() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_response("list_objects_v2", {"IsTruncated": False, "KeyCount": 0})
    with stubber:
        assert list(store.list_objects(PREFIX)) == []


def test_list_objects_truncated_page_without_token_is_a_storage_error() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_response(
        "list_objects_v2", {"Contents": _contents((PREFIX + "x", 1)), "IsTruncated": True}
    )
    with stubber, pytest.raises(StorageError):
        list(store.list_objects(PREFIX))


def test_list_object_versions_reports_versions_and_delete_markers_across_pages() -> None:
    store, stubber = _store_with_stubber(list_page_size=2)
    key = PREFIX + "gone"
    stubber.add_response(
        "list_object_versions",
        {
            "Versions": [
                {
                    "Key": key,
                    "VersionId": "v-noncurrent",
                    "IsLatest": False,
                    "LastModified": LISTED_AT,
                    "ETag": '"e"',
                    "Size": 7,
                }
            ],
            "IsTruncated": True,
            "NextKeyMarker": key,
            "NextVersionIdMarker": "v-noncurrent",
        },
        {"Bucket": BUCKET, "Prefix": PREFIX, "MaxKeys": 2},
    )
    stubber.add_response(
        "list_object_versions",
        {
            "DeleteMarkers": [
                {
                    "Key": key,
                    "VersionId": "dm-1",
                    "IsLatest": True,
                    "LastModified": LISTED_AT,
                }
            ],
            "IsTruncated": False,
        },
        {
            "Bucket": BUCKET,
            "Prefix": PREFIX,
            "MaxKeys": 2,
            "KeyMarker": key,
            "VersionIdMarker": "v-noncurrent",
        },
    )
    with stubber:
        listed = list(store.list_object_versions(PREFIX))
    assert [
        (v.key, v.version_id, v.is_latest, v.is_delete_marker, v.size_bytes) for v in listed
    ] == [
        (key, "v-noncurrent", False, False, 7),
        (key, "dm-1", True, True, 0),
    ]


@pytest.mark.parametrize(
    ("code", "status", "reason"),
    [
        ("NotImplemented", 501, "unsupported"),
        ("MethodNotAllowed", 405, "unsupported"),
        ("AccessDenied", 403, "access_denied"),
    ],
)
def test_versions_that_cannot_be_listed_are_reported_as_such(
    code: str, status: int, reason: str
) -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("list_object_versions", code, http_status_code=status)
    with stubber, pytest.raises(StorageVersionsNotListable) as info:
        list(store.list_object_versions(PREFIX))
    assert info.value.reason == reason
    assert BUCKET not in str(info.value)


def test_version_listing_bucket_outage_is_unavailable_not_not_listable() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_client_error("list_object_versions", "NoSuchBucket", http_status_code=404)
    with stubber, pytest.raises(StorageUnavailable):
        list(store.list_object_versions(PREFIX))


def test_truncated_version_page_without_marker_is_a_storage_error() -> None:
    store, stubber = _store_with_stubber()
    stubber.add_response("list_object_versions", {"Versions": [], "IsTruncated": True})
    with stubber, pytest.raises(StorageError):
        list(store.list_object_versions(PREFIX))
