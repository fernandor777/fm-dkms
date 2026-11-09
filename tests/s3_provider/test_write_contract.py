"""S3 provider contract: writes, conditional create, integrity, large objects, delete, keys.

Adapter calls go through the real S3ObjectStore. Raw boto3 is used only to prove what the
provider itself enforces (If-None-Match, ChecksumSHA256, absence after a rejected write).
"""

from __future__ import annotations

import base64
import hashlib
import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError  # type: ignore[import-untyped]

from dkms.adapters.storage.errors import StorageIntegrityError
from dkms.adapters.storage.keys import (
    derived_artifact_key,
    derived_generation_prefix,
    original_key_matches,
    original_object_key,
    parse_original_key,
)
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import MiB, Settings
from dkms.ports.object_store import StorageConflict, StorageNotFound

from .support import (
    JSON_TYPE,
    PDF_TYPE,
    error_code,
    head_status,
    http_status,
    payload,
    put,
    read_all,
    sha256_hex,
)

FUTURE = datetime.now(UTC) + timedelta(days=1)


@pytest.fixture
def new_key(tenant: str) -> str:
    return original_object_key(tenant, uuid.uuid4(), uuid.uuid4())


def test_conditional_create_different_bytes_conflicts_and_original_is_intact(
    store: S3ObjectStore, signed_s3: Any, settings_bucket: str, new_key: str, cleanup: list[str]
) -> None:
    cleanup.append(new_key)
    original = payload(200_000, b"original")
    put(store, new_key, original)
    with pytest.raises(StorageConflict):
        put(store, new_key, payload(200_000, b"replacement that must not be stored"))
    assert sha256_hex(read_all(store, new_key)) == sha256_hex(original)
    head = signed_s3.head_object(Bucket=settings_bucket, Key=new_key)
    assert head["ContentLength"] == len(original)
    assert head["Metadata"]["sha256"] == sha256_hex(original)


def test_provider_enforces_if_none_match_on_raw_put(
    store: S3ObjectStore, signed_s3: Any, settings_bucket: str, new_key: str, cleanup: list[str]
) -> None:
    cleanup.append(new_key)
    original = payload(50_000, b"raw-412")
    put(store, new_key, original)
    with pytest.raises(ClientError) as info:
        signed_s3.put_object(Bucket=settings_bucket, Key=new_key, Body=b"second", IfNoneMatch="*")
    assert http_status(info.value) == 412
    assert error_code(info.value) == "PreconditionFailed"
    assert sha256_hex(read_all(store, new_key)) == sha256_hex(original)


def test_same_bytes_again_is_idempotent_and_leaves_one_object(
    store: S3ObjectStore, new_key: str, cleanup: list[str]
) -> None:
    cleanup.append(new_key)
    data = payload(300_000, b"idempotent")
    first = put(store, new_key, data)
    second = put(store, new_key, data)
    assert second == first
    assert sha256_hex(read_all(store, new_key)) == sha256_hex(data)


def test_raw_put_with_wrong_checksum_sha256_is_rejected_and_nothing_is_stored(
    signed_s3: Any, settings_bucket: str, tenant: str
) -> None:
    key = original_object_key(tenant, uuid.uuid4(), uuid.uuid4())
    body = b"checksum mismatch body"
    wrong = base64.b64encode(hashlib.sha256(b"something else").digest()).decode("ascii")
    with pytest.raises(ClientError) as info:
        signed_s3.put_object(Bucket=settings_bucket, Key=key, Body=body, ChecksumSHA256=wrong)
    assert http_status(info.value) == 400
    assert error_code(info.value) == "BadDigest"
    assert head_status(signed_s3, settings_bucket, key) == 404


@pytest.mark.parametrize(
    ("label", "size_delta", "digest_of"),
    [
        ("declared size too large", 1, None),
        ("declared size too small", -1, None),
        ("declared sha256 does not match", 0, b"not the payload"),
    ],
)
def test_adapter_rejects_size_or_digest_mismatch_before_any_upload(
    store: S3ObjectStore,
    signed_s3: Any,
    settings_bucket: str,
    new_key: str,
    label: str,
    size_delta: int,
    digest_of: bytes | None,
) -> None:
    data = payload(100_000, b"mismatch")
    declared_sha = sha256_hex(digest_of if digest_of is not None else data)
    with pytest.raises(StorageIntegrityError):
        store.put_stream(
            new_key,
            io.BytesIO(data),
            size_bytes=len(data) + size_delta,
            sha256=declared_sha,
            content_type=PDF_TYPE,
        )
    assert head_status(signed_s3, settings_bucket, new_key) == 404, label


@pytest.mark.parametrize("size", [20 * MiB, Settings.model_fields["max_upload_bytes"].default])
def test_large_object_round_trips_with_matching_sha256(
    store: S3ObjectStore,
    signed_s3: Any,
    settings_bucket: str,
    new_key: str,
    cleanup: list[str],
    size: int,
) -> None:
    cleanup.append(new_key)
    data = payload(size, f"large-{size}".encode())
    stored = put(store, new_key, data)
    assert stored.size_bytes == size
    assert stored.checksum_sha256 == sha256_hex(data)

    digest = hashlib.sha256()
    total = 0
    with store.open_stream(new_key) as stream:
        while chunk := stream.read(MiB):
            digest.update(chunk)
            total += len(chunk)
    assert total == size
    assert digest.hexdigest() == sha256_hex(data)
    head = signed_s3.head_object(Bucket=settings_bucket, Key=new_key)
    assert head["ContentLength"] == size
    assert store.stat(new_key) == stored


def test_delete_is_idempotent_and_leaves_no_object(
    store: S3ObjectStore, signed_s3: Any, settings_bucket: str, new_key: str
) -> None:
    put(store, new_key, payload(4096, b"delete"))
    store.delete(new_key)
    store.delete(new_key)
    store.delete(original_object_key("never-written", uuid.uuid4(), uuid.uuid4()))
    assert head_status(signed_s3, settings_bucket, new_key) == 404
    with pytest.raises(StorageNotFound):
        store.stat(new_key)


def test_original_and_derived_keys_round_trip(
    store: S3ObjectStore, tenant: str, cleanup: list[str]
) -> None:
    document, version = uuid.uuid4(), uuid.uuid4()
    generation_a, generation_b = uuid.uuid4(), uuid.uuid4()
    original_key = original_object_key(tenant, document, version)
    derived_a = derived_artifact_key(tenant, document, version, generation_a)
    derived_b = derived_artifact_key(tenant, document, version, generation_b)
    cleanup.extend([original_key, derived_a, derived_b])

    original = payload(20_000, b"original-doc")
    extraction = b'{"pages": [], "generation": "a"}'
    put(store, original_key, original)
    put(store, derived_a, extraction, content_type=JSON_TYPE)
    put(store, derived_b, b'{"generation": "b"}', content_type=JSON_TYPE)

    assert sha256_hex(read_all(store, original_key)) == sha256_hex(original)
    assert read_all(store, derived_a) == extraction
    parsed = parse_original_key(original_key)
    assert parsed is not None and parsed.document_id == document
    assert original_key_matches(original_key, tenant, document, version)

    listed = {
        item.key
        for item in store.iter_objects(
            derived_generation_prefix(tenant, document, version, generation_a), older_than=FUTURE
        )
    }
    assert listed == {derived_a}
