"""Helpers for the S3 provider contract tests (MVP-032f). Test-only code, not product code."""

from __future__ import annotations

import hashlib
import io
from typing import Any

import boto3  # type: ignore[import-untyped]
from botocore import UNSIGNED  # type: ignore[attr-defined]
from botocore.config import Config  # type: ignore[import-untyped]
from botocore.exceptions import ClientError  # type: ignore[import-untyped]

from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import Settings

PDF_TYPE = "application/pdf"
JSON_TYPE = "application/json"
READ_CHUNK = 1024 * 1024


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def payload(size: int, seed: bytes = b"dkms-s3-provider-contract") -> bytes:
    """Deterministic bytes of exactly ``size`` bytes (distinct per seed)."""
    return hashlib.shake_256(seed).digest(size)


def put(store: S3ObjectStore, key: str, data: bytes, content_type: str = PDF_TYPE) -> Any:
    return store.put_stream(
        key,
        io.BytesIO(data),
        size_bytes=len(data),
        sha256=sha256_hex(data),
        content_type=content_type,
    )


def read_all(store: S3ObjectStore, key: str) -> bytes:
    chunks: list[bytes] = []
    with store.open_stream(key) as stream:
        while chunk := stream.read(READ_CHUNK):
            chunks.append(chunk)
    return b"".join(chunks)


def raw_client(
    settings: Settings,
    *,
    access_key: str | None = None,
    secret_key: str | None = None,
    unsigned: bool = False,
) -> Any:
    """boto3 client for the provider endpoint. Path-style, one attempt, no retries."""
    config_kwargs: dict[str, Any] = {
        "s3": {"addressing_style": "path"},
        "retries": {"max_attempts": 1},
        "connect_timeout": 5,
        "read_timeout": 30,
    }
    if unsigned:
        config_kwargs["signature_version"] = UNSIGNED
    kwargs: dict[str, Any] = {
        "endpoint_url": settings.s3_endpoint_url,
        "region_name": settings.s3_region,
        "config": Config(**config_kwargs),
    }
    if not unsigned:
        kwargs["aws_access_key_id"] = (
            access_key if access_key is not None else settings.s3_access_key_id.get_secret_value()  # type: ignore[union-attr]
        )
        kwargs["aws_secret_access_key"] = (
            secret_key
            if secret_key is not None
            else settings.s3_secret_access_key.get_secret_value()  # type: ignore[union-attr]
        )
    return boto3.session.Session().client("s3", **kwargs)


def error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def http_status(exc: ClientError) -> int:
    return int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))


def head_status(client: Any, bucket: str, key: str) -> int:
    """HTTP status of a raw HEAD: 200 when the object exists, 404 when it does not."""
    try:
        client.head_object(Bucket=bucket, Key=key)
        return 200
    except ClientError as exc:
        return http_status(exc)
