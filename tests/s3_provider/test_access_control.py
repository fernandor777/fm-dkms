"""S3 provider contract: the test bucket is private (anonymous) and rejects wrong credentials.

Raw boto3 requests prove provider behaviour. Every check that could write or delete cleans up
through the signed client, so a provider that wrongly allows the request is detected by the
assertion, not hidden by teardown.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from pydantic import SecretStr

from dkms.adapters.storage.keys import original_object_key
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import Settings
from dkms.ports.object_store import StorageError

from .support import error_code, head_status, http_status, payload, put, raw_client


@pytest.fixture
def existing_key(store: S3ObjectStore, tenant: str, cleanup: list[str]) -> str:
    key = original_object_key(tenant, uuid.uuid4(), uuid.uuid4())
    cleanup.append(key)
    put(store, key, payload(10_000, b"private-object"))
    return key


def _denied(exc: ClientError) -> None:
    assert http_status(exc) == 403, f"expected 403, got {http_status(exc)}"
    assert error_code(exc) == "AccessDenied", f"unexpected code {error_code(exc)}"


def test_anonymous_get_of_existing_object_is_denied(
    anonymous_s3: Any, settings_bucket: str, existing_key: str
) -> None:
    with pytest.raises(ClientError) as info:
        anonymous_s3.get_object(Bucket=settings_bucket, Key=existing_key)
    _denied(info.value)


def test_anonymous_head_of_existing_object_is_denied(
    anonymous_s3: Any, settings_bucket: str, existing_key: str
) -> None:
    with pytest.raises(ClientError) as info:
        anonymous_s3.head_object(Bucket=settings_bucket, Key=existing_key)
    assert http_status(info.value) == 403


def test_anonymous_list_of_bucket_is_denied(anonymous_s3: Any, settings_bucket: str) -> None:
    with pytest.raises(ClientError) as info:
        anonymous_s3.list_objects_v2(Bucket=settings_bucket, MaxKeys=5)
    _denied(info.value)


def test_anonymous_put_is_denied_and_writes_nothing(
    anonymous_s3: Any, signed_s3: Any, settings_bucket: str, tenant: str
) -> None:
    key = original_object_key(tenant, uuid.uuid4(), uuid.uuid4())
    with pytest.raises(ClientError) as info:
        anonymous_s3.put_object(Bucket=settings_bucket, Key=key, Body=b"anonymous write")
    _denied(info.value)
    assert head_status(signed_s3, settings_bucket, key) == 404


def test_anonymous_delete_is_denied_and_object_survives(
    anonymous_s3: Any,
    signed_s3: Any,
    settings_bucket: str,
    existing_key: str,
    store: S3ObjectStore,
) -> None:
    with pytest.raises(ClientError) as info:
        anonymous_s3.delete_object(Bucket=settings_bucket, Key=existing_key)
    _denied(info.value)
    assert head_status(signed_s3, settings_bucket, existing_key) == 200
    assert store.stat(existing_key).size_bytes == 10_000


def test_wrong_secret_is_denied_for_list_get_and_put(
    wrong_secret_s3: Any,
    signed_s3: Any,
    settings_bucket: str,
    existing_key: str,
    tenant: str,
) -> None:
    with pytest.raises(ClientError) as listed:
        wrong_secret_s3.list_objects_v2(Bucket=settings_bucket, MaxKeys=5)
    assert http_status(listed.value) == 403
    assert error_code(listed.value) == "SignatureDoesNotMatch"

    with pytest.raises(ClientError) as got:
        wrong_secret_s3.get_object(Bucket=settings_bucket, Key=existing_key)
    assert http_status(got.value) == 403
    assert error_code(got.value) == "SignatureDoesNotMatch"

    new_key = original_object_key(tenant, uuid.uuid4(), uuid.uuid4())
    with pytest.raises(ClientError) as wrote:
        wrong_secret_s3.put_object(Bucket=settings_bucket, Key=new_key, Body=b"x")
    assert http_status(wrote.value) == 403
    assert head_status(signed_s3, settings_bucket, new_key) == 404


def test_unknown_access_key_id_is_denied(provider_settings: Settings, settings_bucket: str) -> None:
    client = raw_client(provider_settings, access_key="not-a-provisioned-key", secret_key="x")
    with pytest.raises(ClientError) as info:
        client.list_objects_v2(Bucket=settings_bucket, MaxKeys=5)
    assert http_status(info.value) == 403
    assert error_code(info.value) == "InvalidAccessKeyId"


def test_adapter_with_wrong_secret_fails_without_leaking_it(
    provider_settings: Settings, existing_key: str
) -> None:
    wrong_secret = "wrong-secret-for-provider-contract-test"
    wrong = provider_settings.model_copy(update={"s3_secret_access_key": SecretStr(wrong_secret)})
    adapter = S3ObjectStore(wrong)
    with pytest.raises(StorageError) as info:
        adapter.stat(existing_key)
    assert type(info.value) is StorageError
    text = str(info.value)
    assert wrong_secret not in text
    assert provider_settings.s3_endpoint_url not in text
