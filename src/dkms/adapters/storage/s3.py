"""Immutable streaming S3 adapter for original documents (MVP-010, plan sections 6 and 8.1).

Write path: the incoming stream is read in bounded chunks through :class:`HashingReader`,
which counts bytes and computes SHA-256 while spooling to a private ``SpooledTemporaryFile``
(memory up to 8 MiB, then disk). Size and digest are verified BEFORE any network call, so a
short, long, corrupt or interrupted stream never produces an object. The verified spool is then
uploaded with one ``put_object`` (a single PUT is atomic on S3-compatible stores: the object
appears only when complete). The upload is conditional (``If-None-Match: *``). On 412 the
existing object is compared by checksum metadata and size: identical content is an idempotent
success, different content raises ``StorageConflict`` and is never overwritten. ETags are never
compared with SHA-256.

Limits: the 25 MiB upload cap is enforced by the API layer; this adapter does one PUT per
object and does not use multipart upload.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import tempfile
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from typing import Any, BinaryIO, cast

import boto3  # type: ignore[import-untyped]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import (  # type: ignore[import-untyped]
    BotoCoreError,
    ClientError,
)
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from dkms.adapters.storage.errors import (
    StorageIntegrityError,
    StorageObjectError,
    error_code,
    http_status,
    is_precondition_failed,
    map_error,
)
from dkms.config import MiB, Settings
from dkms.ports.object_store import (
    ListedObject,
    ListedVersion,
    ObjectStore,
    StorageConflict,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
    StorageVersionsNotListable,
    StoredObject,
)

logger = logging.getLogger(__name__)

SPOOL_MAX_MEMORY_BYTES = 8 * MiB
COPY_CHUNK_BYTES = 1 * MiB
CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 3
DEFAULT_LIST_PAGE_SIZE = 1000
MAX_KEY_BYTES = 1024
META_SHA256 = "sha256"
META_SIZE = "size"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# ListObjectVersions answers: the store does not implement it, or the credential may not list
# versions. Both are reported as "versions not enumerated" by the purge plan (S11-016d).
VERSIONS_UNSUPPORTED_CODES = frozenset({"NotImplemented", "MethodNotAllowed"})
VERSIONS_DENIED_CODES = frozenset({"AccessDenied"})


class HashingReader:
    """Read-only wrapper that counts and hashes bytes as they are read.

    Reads never exceed ``max_bytes`` (one extra byte is requested to detect overflow), so a
    stream longer than its declared size fails after at most ``max_bytes + 1`` bytes.
    """

    def __init__(self, stream: BinaryIO, *, max_bytes: int) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        self._stream = stream
        self._max_bytes = max_bytes
        self._count = 0
        self._digest = hashlib.sha256()

    @property
    def bytes_read(self) -> int:
        return self._count

    def hexdigest(self) -> str:
        return self._digest.hexdigest()

    def read(self, size: int) -> bytes:
        if size <= 0:
            raise ValueError("size must be a positive chunk size")
        allowance = self._max_bytes - self._count + 1
        data = self._stream.read(min(size, allowance))
        if not data:
            return b""
        self._count += len(data)
        if self._count > self._max_bytes:
            raise StorageIntegrityError("stream is longer than the declared size")
        self._digest.update(data)
        return data


class _GuardedBody:
    """Minimal streaming view of one object body, returned by ``S3ObjectStore.open_stream``.

    This is NOT a full ``BinaryIO``: it exposes only ``read(n)`` (n > 0; an unbounded read would
    load the whole object) and ``close()``. The S3 response body is read through it, so that:

    - SDK and transport failures (botocore, urllib3, socket, SSL, connection) become sanitized
      ``StorageUnavailable``;
    - when the body is exhausted, the bytes delivered must equal the size recorded in the
      object's metadata, otherwise ``StorageObjectError`` (truncation). Bytes are not hashed here.
    """

    def __init__(self, body: Any, key_ref: str, expected_size: int) -> None:
        self._body = body
        self._key_ref = key_ref
        self._expected_size = expected_size
        self._delivered = 0

    def read(self, size: int) -> bytes:
        if size <= 0:
            raise ValueError("read size must be positive; objects are never read whole")
        try:
            data = cast(bytes, self._body.read(size))
        except BotoCoreError as exc:
            raise map_error(exc, operation="read", key_ref=self._key_ref) from None
        except (OSError, Urllib3HTTPError):
            logger.warning("storage read unavailable: transport error (key ref %s)", self._key_ref)
            raise StorageUnavailable("object storage is unavailable") from None
        if not data:
            if self._delivered != self._expected_size:
                logger.warning("stored object truncated (key ref %s)", self._key_ref)
                raise StorageObjectError("stored object ended before its recorded size")
            return b""
        self._delivered += len(data)
        return data

    def close(self) -> None:
        self._body.close()


def _key_ref(key: str) -> str:
    """Log-safe reference to a key: a hash prefix, never the key itself."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _validate_key(key: str) -> None:
    if not key or key.startswith("/") or len(key.encode("utf-8")) > MAX_KEY_BYTES:
        raise ValueError("object key must be a non-empty relative key of at most 1024 bytes")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
        raise ValueError("object key must not contain control characters")


def _b64_sha256(hex_digest: str) -> str:
    return base64.b64encode(bytes.fromhex(hex_digest)).decode("ascii")


def _to_stored(key: str, head: dict[str, Any]) -> StoredObject:
    """Build a StoredObject from HEAD/GET metadata. Raises StorageObjectError (no logging here)."""
    metadata: dict[str, str] = head.get("Metadata") or {}
    checksum = metadata.get(META_SHA256, "")
    size_text = metadata.get(META_SIZE, "")
    # ASCII digits only: str.isdigit() also accepts Unicode digits such as superscripts.
    if not _SHA256_RE.fullmatch(checksum) or not size_text.isascii() or not size_text.isdigit():
        raise StorageObjectError("stored object lacks DKMS checksum metadata")
    size = int(size_text)
    if int(head.get("ContentLength", -1)) != size:
        raise StorageObjectError("stored object size disagrees with its metadata")
    content_type = str(head.get("ContentType") or "application/octet-stream")
    return StoredObject(
        key=key, checksum_sha256=checksum, size_bytes=size, content_type=content_type
    )


def _spool_verified(
    stream: BinaryIO, *, size_bytes: int, sha256: str
) -> tempfile.SpooledTemporaryFile[bytes]:
    """Copy the stream into a private spool, verifying size and SHA-256 before returning."""
    spool: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
        max_size=SPOOL_MAX_MEMORY_BYTES, mode="w+b"
    )
    try:
        reader = HashingReader(stream, max_bytes=size_bytes)
        while True:
            chunk = reader.read(COPY_CHUNK_BYTES)
            if not chunk:
                break
            spool.write(chunk)
        if reader.bytes_read != size_bytes:
            raise StorageIntegrityError("stream is shorter than the declared size")
        if reader.hexdigest() != sha256:
            raise StorageIntegrityError("stream SHA-256 does not match the declared value")
        spool.seek(0)
    except BaseException:
        spool.close()
        raise
    return spool


class S3ObjectStore(ObjectStore):
    """ObjectStore over S3 or an S3-compatible endpoint (Moto in local/test stacks).

    Built from :class:`dkms.config.Settings` (``s3_*`` fields). Path-style addressing is used
    when ``s3_endpoint_url`` is set. Without access key settings, boto3's default credential
    provider chain is used; secrets are never embedded or logged. The boto3 client is created
    lazily on first use under a lock and then shared (boto3 clients are thread-safe).

    ``open_stream`` yields a minimal ``read(n)``/``close()`` object, NOT a full ``BinaryIO``.
    ``iter_objects`` issues one HEAD per listed object (documented cost; MVP-029 may optimize).
    """

    def __init__(
        self,
        settings: Settings,
        *,
        list_page_size: int = DEFAULT_LIST_PAGE_SIZE,
        connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
        read_timeout: float = READ_TIMEOUT_SECONDS,
    ) -> None:
        if not settings.s3_bucket:
            raise ValueError("DKMS_S3_BUCKET is required when DKMS_STORAGE_BACKEND is s3")
        if (settings.s3_access_key_id is None) != (settings.s3_secret_access_key is None):
            raise ValueError("S3 access key ID and secret access key must be set together")
        if not 1 <= list_page_size <= DEFAULT_LIST_PAGE_SIZE:
            raise ValueError(f"list_page_size must be between 1 and {DEFAULT_LIST_PAGE_SIZE}")
        if connect_timeout <= 0 or read_timeout <= 0:
            raise ValueError("timeouts must be positive")
        self._bucket = settings.s3_bucket
        self._endpoint_url = settings.s3_endpoint_url
        self._region = settings.s3_region
        self._access_key_id = settings.s3_access_key_id
        self._secret_access_key = settings.s3_secret_access_key
        self._list_page_size = list_page_size
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout
        self._client: Any = None
        self._client_lock = threading.Lock()

    def _s3(self) -> Any:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = self._build_client()
        return self._client

    def _build_client(self) -> Any:
        config_kwargs: dict[str, Any] = {
            "connect_timeout": self._connect_timeout,
            "read_timeout": self._read_timeout,
            "retries": {"max_attempts": MAX_ATTEMPTS, "mode": "standard"},
        }
        if self._endpoint_url:
            config_kwargs["s3"] = {"addressing_style": "path"}
        kwargs: dict[str, Any] = {
            "region_name": self._region,
            "config": Config(**config_kwargs),
        }
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
        if self._access_key_id is not None and self._secret_access_key is not None:
            kwargs["aws_access_key_id"] = self._access_key_id.get_secret_value()
            kwargs["aws_secret_access_key"] = self._secret_access_key.get_secret_value()
        return boto3.session.Session().client("s3", **kwargs)

    def _call(self, operation: str, key_ref: str | None, method: str, **kwargs: Any) -> Any:
        try:
            return getattr(self._s3(), method)(**kwargs)
        except (ClientError, BotoCoreError) as exc:
            raise map_error(exc, operation=operation, key_ref=key_ref) from None

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        *,
        size_bytes: int,
        sha256: str,
        content_type: str,
    ) -> StoredObject:
        _validate_key(key)
        if size_bytes < 0:
            raise ValueError("size_bytes must be non-negative")
        if not _SHA256_RE.fullmatch(sha256):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        # Printable ASCII only (0x20-0x7E), at most 255 characters; checked before any network call.
        if (
            not content_type
            or len(content_type) > 255
            or not all(0x20 <= ord(c) <= 0x7E for c in content_type)
        ):
            raise ValueError("content_type must be 1-255 printable ASCII characters")
        ref = _key_ref(key)
        spool = _spool_verified(stream, size_bytes=size_bytes, sha256=sha256)
        with spool:
            try:
                self._s3().put_object(
                    Bucket=self._bucket,
                    Key=key,
                    Body=spool,
                    ContentLength=size_bytes,
                    ContentType=content_type,
                    Metadata={META_SHA256: sha256, META_SIZE: str(size_bytes)},
                    ChecksumSHA256=_b64_sha256(sha256),
                    IfNoneMatch="*",
                )
            except ClientError as exc:
                if is_precondition_failed(exc):
                    return self._existing_matches(key, ref, size_bytes, sha256)
                raise map_error(exc, operation="put", key_ref=ref) from None
            except BotoCoreError as exc:
                raise map_error(exc, operation="put", key_ref=ref) from None
        logger.debug("stored original (key ref %s, %d bytes)", ref, size_bytes)
        return StoredObject(
            key=key, checksum_sha256=sha256, size_bytes=size_bytes, content_type=content_type
        )

    def _existing_matches(self, key: str, ref: str, size_bytes: int, sha256: str) -> StoredObject:
        """Handle a 412 on conditional create: accept identical content, refuse anything else."""
        try:
            head = self._call("head-existing", ref, "head_object", Bucket=self._bucket, Key=key)
        except StorageNotFound:
            raise StorageUnavailable("object changed during write; retry the request") from None
        try:
            existing = _to_stored(key, head)
        except StorageObjectError:
            raise StorageConflict("an object already exists at this key") from None
        if existing.checksum_sha256 == sha256 and existing.size_bytes == size_bytes:
            logger.debug("original already stored with identical content (key ref %s)", ref)
            return existing
        logger.warning("conditional create conflict (key ref %s)", ref)
        raise StorageConflict("an object with different content already exists at this key")

    def open_stream(self, key: str) -> AbstractContextManager[BinaryIO]:
        """Stream one object.

        The yielded object is a minimal ``read(n)``/``close()`` view (see ``_GuardedBody``),
        not a full ``BinaryIO``. Closing the context closes the HTTP body.
        """
        _validate_key(key)
        return self._open(key)

    @contextmanager
    def _open(self, key: str) -> Iterator[BinaryIO]:
        ref = _key_ref(key)
        response = self._call("get", ref, "get_object", Bucket=self._bucket, Key=key)
        body = response["Body"]
        try:
            expected = self._checked_stored(key, response, ref).size_bytes
            yield cast(BinaryIO, _GuardedBody(body, ref, expected))
        finally:
            body.close()

    @staticmethod
    def _checked_stored(key: str, head: dict[str, Any], ref: str) -> StoredObject:
        try:
            return _to_stored(key, head)
        except StorageObjectError:
            logger.warning("stored object failed checksum metadata check (key ref %s)", ref)
            raise

    def stat(self, key: str) -> StoredObject:
        _validate_key(key)
        ref = _key_ref(key)
        head = self._call("head", ref, "head_object", Bucket=self._bucket, Key=key)
        return self._checked_stored(key, head, ref)

    def iter_objects(self, prefix: str, *, older_than: datetime) -> Iterator[StoredObject]:
        if older_than.tzinfo is None or older_than.utcoffset() is None:
            raise ValueError("older_than must be timezone-aware")
        return self._iter(prefix, older_than)

    def _iter(self, prefix: str, older_than: datetime) -> Iterator[StoredObject]:
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "MaxKeys": self._list_page_size,
            }
            if token is not None:
                params["ContinuationToken"] = token
            page = self._call("list", None, "list_objects_v2", **params)
            for item in page.get("Contents", []):
                if item["LastModified"] >= older_than:
                    continue
                key = str(item["Key"])
                ref = _key_ref(key)
                try:
                    head = self._call(
                        "head-listed", ref, "head_object", Bucket=self._bucket, Key=key
                    )
                except StorageNotFound:
                    continue  # deleted after the listing page was read
                try:
                    stored = _to_stored(key, head)
                except StorageObjectError:
                    # A foreign or corrupt object must not stop a cleanup/age sweep.
                    logger.warning("skipping object without valid DKMS metadata (key ref %s)", ref)
                    continue
                yield stored
            if not page.get("IsTruncated"):
                return
            token = page.get("NextContinuationToken")
            if not token:
                raise StorageError("object listing returned a truncated page without a token")

    def list_objects(self, prefix: str) -> Iterator[ListedObject]:
        """Current objects under ``prefix`` (ListObjectsV2, S11-016d). No HEAD, no age filter."""
        return self._list_objects(prefix)

    def _list_objects(self, prefix: str) -> Iterator[ListedObject]:
        token: str | None = None
        while True:
            params: dict[str, Any] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "MaxKeys": self._list_page_size,
            }
            if token is not None:
                params["ContinuationToken"] = token
            page = self._call("list-objects", None, "list_objects_v2", **params)
            for item in page.get("Contents", []):
                yield ListedObject(key=str(item["Key"]), size_bytes=int(item["Size"]))
            if not page.get("IsTruncated"):
                return
            token = page.get("NextContinuationToken")
            if not token:
                raise StorageError("object listing returned a truncated page without a token")

    def list_object_versions(self, prefix: str) -> Iterator[ListedVersion]:
        """Every version and delete marker under ``prefix`` (S11-016d, ListObjectVersions).

        A store that does not implement the call (HTTP 501, or NotImplemented or
        MethodNotAllowed) and a credential without the version-listing right raise
        ``StorageVersionsNotListable``. Other failures map as usual.
        """
        return self._list_versions(prefix)

    def _list_versions(self, prefix: str) -> Iterator[ListedVersion]:
        key_marker: str | None = None
        version_marker: str | None = None
        while True:
            params: dict[str, Any] = {
                "Bucket": self._bucket,
                "Prefix": prefix,
                "MaxKeys": self._list_page_size,
            }
            if key_marker is not None:
                params["KeyMarker"] = key_marker
            if version_marker is not None:
                params["VersionIdMarker"] = version_marker
            try:
                page = self._s3().list_object_versions(**params)
            except ClientError as exc:
                if error_code(exc) in VERSIONS_UNSUPPORTED_CODES or http_status(exc) == 501:
                    raise StorageVersionsNotListable("unsupported") from None
                if error_code(exc) in VERSIONS_DENIED_CODES or http_status(exc) == 403:
                    raise StorageVersionsNotListable("access_denied") from None
                raise map_error(exc, operation="list-versions", key_ref=None) from None
            except BotoCoreError as exc:
                raise map_error(exc, operation="list-versions", key_ref=None) from None
            for item in page.get("Versions", []):
                yield ListedVersion(
                    key=str(item["Key"]),
                    version_id=str(item["VersionId"]),
                    is_latest=bool(item.get("IsLatest", False)),
                    is_delete_marker=False,
                    size_bytes=int(item["Size"]),
                )
            for item in page.get("DeleteMarkers", []):
                yield ListedVersion(
                    key=str(item["Key"]),
                    version_id=str(item["VersionId"]),
                    is_latest=bool(item.get("IsLatest", False)),
                    is_delete_marker=True,
                    size_bytes=0,
                )
            if not page.get("IsTruncated"):
                return
            key_marker = page.get("NextKeyMarker")
            version_marker = page.get("NextVersionIdMarker")
            if not key_marker:
                raise StorageError("version listing returned a truncated page without a marker")

    def delete(self, key: str) -> None:
        _validate_key(key)
        try:
            self._call("delete", _key_ref(key), "delete_object", Bucket=self._bucket, Key=key)
        except StorageNotFound:
            return

    def ping(self) -> None:
        """HEAD the configured bucket with the adapter's connect/read timeouts and retries.

        A missing or inaccessible bucket, transport failure or 5xx maps to ``StorageUnavailable``
        through :func:`map_error`; no SDK text is returned.
        """
        try:
            self._call("ping", None, "head_bucket", Bucket=self._bucket)
        except StorageUnavailable:
            raise
        except StorageError:
            # A missing bucket (plain 404), denied access or any other refusal means the store
            # is not usable for originals: readiness reports it as unavailable.
            raise StorageUnavailable("object storage is unavailable") from None
