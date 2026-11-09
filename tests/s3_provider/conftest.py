"""S3 provider contract tests (MVP-032f): marker, DKMS_TEST_S3_* settings and store fixtures.

Everything under tests/s3_provider gets the ``s3_provider`` marker (run by
``make test-s3-provider`` against SeaweedFS). The fixtures FAIL, never skip, when the
DKMS_TEST_S3_* variables are missing, and they use the same variables as tests/integration.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import Settings

from .support import raw_client

PROVIDER_DIR = Path(__file__).resolve().parent
S3_REQUIRED_ENV = (
    "DKMS_TEST_S3_ENDPOINT_URL",
    "DKMS_TEST_S3_BUCKET",
    "DKMS_TEST_S3_ACCESS_KEY_ID",
    "DKMS_TEST_S3_SECRET_ACCESS_KEY",
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if PROVIDER_DIR in item.path.parents:
            item.add_marker(pytest.mark.s3_provider)


@pytest.fixture(scope="session")
def provider_settings() -> Settings:
    """Settings for the real S3 adapter, pointed at the provider under test."""
    missing = [name for name in S3_REQUIRED_ENV if not os.environ.get(name, "").strip()]
    if missing:
        pytest.fail(
            "S3 provider environment incomplete: "
            f"{', '.join(missing)} not set. Run `make test-s3-provider` "
            "(docs/s3-provider-smoke.md).",
            pytrace=False,
        )
    return Settings(
        _env_file=None,
        environment="test",
        s3_endpoint_url=os.environ["DKMS_TEST_S3_ENDPOINT_URL"],
        s3_bucket=os.environ["DKMS_TEST_S3_BUCKET"],
        s3_region=os.environ.get("DKMS_TEST_S3_REGION", "us-east-1"),
        s3_access_key_id=SecretStr(os.environ["DKMS_TEST_S3_ACCESS_KEY_ID"]),
        s3_secret_access_key=SecretStr(os.environ["DKMS_TEST_S3_SECRET_ACCESS_KEY"]),
    )


@pytest.fixture
def settings_bucket(provider_settings: Settings) -> str:
    return provider_settings.s3_bucket or ""


@pytest.fixture
def store(provider_settings: Settings) -> S3ObjectStore:
    return S3ObjectStore(provider_settings)


@pytest.fixture
def signed_s3(provider_settings: Settings) -> Any:
    """Raw boto3 client with the test identity (signed). Used only to prove provider behaviour."""
    return raw_client(provider_settings)


@pytest.fixture
def anonymous_s3(provider_settings: Settings) -> Any:
    """Raw boto3 client with UNSIGNED requests (no credentials at all)."""
    return raw_client(provider_settings, unsigned=True)


@pytest.fixture
def wrong_secret_s3(provider_settings: Settings) -> Any:
    """Raw boto3 client with the right access key ID and a wrong secret."""
    return raw_client(
        provider_settings,
        access_key=provider_settings.s3_access_key_id.get_secret_value()
        if provider_settings.s3_access_key_id
        else "",
        secret_key="wrong-secret-for-provider-contract-test",
    )


@pytest.fixture
def tenant() -> str:
    return f"s3p-tenant-{uuid.uuid4().hex}"


@pytest.fixture
def cleanup(store: S3ObjectStore) -> Iterator[list[str]]:
    """Keys a test created; removed through the adapter at teardown."""
    created: list[str] = []
    yield created
    for key in created:
        store.delete(key)
