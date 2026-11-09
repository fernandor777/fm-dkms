"""S3 provider contract: paged listing with prefix and age filter, and ping() reachability."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dkms.adapters.storage.keys import object_key_prefix_for_cleanup, original_object_key
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import Settings
from dkms.ports.object_store import StorageUnavailable

from .support import payload, put

BATCH = 150
LIST_PAGE = 37  # 300 keys at 37 per page: 9 pages, so paging is exercised on every listing.


def _keys(tenant: str, count: int) -> set[str]:
    return {original_object_key(tenant, uuid.uuid4(), uuid.uuid4()) for _ in range(count)}


def test_listing_pages_and_filters_by_prefix_and_age(
    provider_settings: Settings,
    tenant: str,
    cleanup: list[str],
    signed_s3: Any,
    settings_bucket: str,
) -> None:
    store = S3ObjectStore(provider_settings, list_page_size=LIST_PAGE)
    other_tenant = f"s3p-other-{uuid.uuid4().hex}"
    other_key = original_object_key(other_tenant, uuid.uuid4(), uuid.uuid4())
    cleanup.append(other_key)
    put(store, other_key, b"other tenant object")

    older = _keys(tenant, BATCH)
    cleanup.extend(older)
    for key in older:
        put(store, key, payload(64, key.encode()))

    # LastModified has one-second resolution: wait for a clear boundary before the cutoff.
    time.sleep(1.2)
    cutoff = datetime.now(UTC)
    time.sleep(2.1)

    newer = _keys(tenant, BATCH)
    cleanup.extend(newer)
    for key in newer:
        put(store, key, payload(64, key.encode()))

    prefix = object_key_prefix_for_cleanup(tenant)
    everything = list(store.iter_objects(prefix, older_than=datetime.now(UTC) + timedelta(days=1)))
    assert len(everything) == 2 * BATCH
    assert {item.key for item in everything} == older | newer
    assert other_key not in {item.key for item in everything}

    only_older = {item.key for item in store.iter_objects(prefix, older_than=cutoff)}
    assert only_older == older

    past = datetime.now(UTC) - timedelta(days=1)
    assert list(store.iter_objects(prefix, older_than=past)) == []

    # The provider really paged: raw listing at the same page size needs more than one page.
    pages = 0
    seen: list[str] = []
    token: str | None = None
    while True:
        params: dict[str, Any] = {"Bucket": settings_bucket, "Prefix": prefix, "MaxKeys": LIST_PAGE}
        if token:
            params["ContinuationToken"] = token
        page = signed_s3.list_objects_v2(**params)
        pages += 1
        seen.extend(item["Key"] for item in page.get("Contents", []))
        if not page.get("IsTruncated"):
            break
        token = page["NextContinuationToken"]
    assert pages >= 9
    assert len(seen) == len(set(seen)) == 2 * BATCH


def test_ping_succeeds_against_the_live_provider(store: S3ObjectStore) -> None:
    started = time.monotonic()
    store.ping()
    assert time.monotonic() - started < 10


def test_ping_of_a_bucket_without_access_is_unavailable(provider_settings: Settings) -> None:
    missing = provider_settings.model_copy(update={"s3_bucket": f"dkms-missing-{uuid.uuid4().hex}"})
    with pytest.raises(StorageUnavailable):
        S3ObjectStore(missing).ping()


def test_ping_of_a_dead_endpoint_fails_fast_without_leaking_the_endpoint(
    provider_settings: Settings,
) -> None:
    dead = provider_settings.model_copy(update={"s3_endpoint_url": "http://127.0.0.1:1"})
    store = S3ObjectStore(dead, connect_timeout=0.5, read_timeout=0.5)
    started = time.monotonic()
    with pytest.raises(StorageUnavailable) as info:
        store.ping()
    elapsed = time.monotonic() - started
    assert elapsed < 10, f"dead endpoint took {elapsed:.1f}s to fail"
    assert "127.0.0.1" not in str(info.value)
