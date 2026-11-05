"""MVP-004a infrastructure smoke tests: PostgreSQL/pgvector and the HTTP S3 emulator.

These tests FAIL (never skip) when the DKMS_TEST_* service variables are missing,
because the integration marker is selected explicitly. Run them through
`make test-integration` (disposable stack) or `make infra-smoke` (persistent dev stack).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import boto3
import psycopg
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError

pytestmark = pytest.mark.integration

REQUIRED_ENV = (
    "DKMS_TEST_DATABASE_URL",
    "DKMS_TEST_S3_ENDPOINT_URL",
    "DKMS_TEST_S3_BUCKET",
    "DKMS_TEST_S3_ACCESS_KEY_ID",
    "DKMS_TEST_S3_SECRET_ACCESS_KEY",
)
# Lowest PostgreSQL 16 minor accepted: 16.15 was the current 16.x release on 2026-11-05.
MIN_PG16_VERSION_NUM = 160015
MARKER_TABLE = "infra_smoke_marker"
KEY_PREFIX = "infra-smoke/"


def _settings() -> dict[str, str]:
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        pytest.fail(
            "integration environment incomplete, missing: "
            + ", ".join(missing)
            + ". Run `make test-integration` (starts a disposable Compose stack), or "
            "`make infra-up` then `make infra-smoke` (persistent dev stack), or export "
            "the DKMS_TEST_* variables listed in docs/environment.md.",
            pytrace=False,
        )
    values = {name: os.environ[name] for name in REQUIRED_ENV}
    values["DKMS_TEST_S3_REGION"] = os.environ.get("DKMS_TEST_S3_REGION", "us-east-1")
    return values


@pytest.fixture(scope="module")
def settings() -> dict[str, str]:
    return _settings()


@pytest.fixture(scope="module")
def conn(settings: dict[str, str]) -> Iterator[psycopg.Connection]:
    try:
        connection = psycopg.connect(
            settings["DKMS_TEST_DATABASE_URL"], autocommit=True, connect_timeout=10
        )
    except psycopg.Error as exc:
        pytest.fail(
            f"cannot connect to PostgreSQL from DKMS_TEST_DATABASE_URL: {exc}", pytrace=False
        )
    with connection:
        yield connection


@pytest.fixture(scope="module")
def s3(settings: dict[str, str]) -> object:
    return boto3.client(
        "s3",
        endpoint_url=settings["DKMS_TEST_S3_ENDPOINT_URL"],
        region_name=settings["DKMS_TEST_S3_REGION"],
        aws_access_key_id=settings["DKMS_TEST_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=settings["DKMS_TEST_S3_SECRET_ACCESS_KEY"],
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 2}),
    )


@pytest.fixture(scope="module")
def run_id() -> str:
    return os.environ.get("DKMS_TEST_RUN_ID") or f"local-{uuid.uuid4().hex[:12]}"


def test_postgres_server_version(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute("SHOW server_version")
        (version,) = cur.fetchone()
        cur.execute("SELECT current_setting('server_version_num')::int")
        (version_num,) = cur.fetchone()
    print(f"observed SHOW server_version = {version} (server_version_num {version_num})")
    assert version.startswith("16."), f"expected PostgreSQL major 16, got {version!r}"
    assert version_num >= MIN_PG16_VERSION_NUM, (
        f"PostgreSQL 16 minor below baseline 16.15: {version!r}; update the image digest"
    )


def test_pgvector_extension_available(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        row = cur.fetchone()
        assert row is not None, "pgvector extension not installed after CREATE EXTENSION"
        print(f"observed vector extversion = {row[0]}")
        cur.execute("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector")
        (distance,) = cur.fetchone()
        assert abs(float(distance) - 1.0) < 1e-6


def test_s3_bucket_exists(s3: object, settings: dict[str, str]) -> None:
    s3.head_bucket(Bucket=settings["DKMS_TEST_S3_BUCKET"])  # type: ignore[attr-defined]


def test_s3_put_get_round_trip(s3: object, settings: dict[str, str], run_id: str) -> None:
    bucket = settings["DKMS_TEST_S3_BUCKET"]
    key = f"{KEY_PREFIX}{run_id}/probe.bin"
    payload = bytes(range(256)) * 16 + run_id.encode()
    s3.put_object(Bucket=bucket, Key=key, Body=payload)  # type: ignore[attr-defined]
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()  # type: ignore[attr-defined]
        assert body == payload
    finally:
        s3.delete_object(Bucket=bucket, Key=key)  # type: ignore[attr-defined]


def test_disposable_stack_has_no_foreign_rows_or_objects(
    conn: psycopg.Connection, s3: object, settings: dict[str, str], run_id: str
) -> None:
    """Own marker row and own objects only. Other projects use other services and volumes."""
    with conn.cursor() as cur:
        cur.execute(
            f"CREATE TABLE IF NOT EXISTS {MARKER_TABLE} "
            "(run_id text PRIMARY KEY, created_at timestamptz NOT NULL DEFAULT now())"
        )
        cur.execute(
            f"INSERT INTO {MARKER_TABLE} (run_id) VALUES (%s) ON CONFLICT DO NOTHING", (run_id,)
        )
        cur.execute(f"SELECT run_id FROM {MARKER_TABLE}")
        run_ids = {row[0] for row in cur.fetchall()}
    assert run_ids == {run_id}, f"foreign marker rows visible: {sorted(run_ids - {run_id})}"

    listing = s3.list_objects_v2(  # type: ignore[attr-defined]
        Bucket=settings["DKMS_TEST_S3_BUCKET"], Prefix=KEY_PREFIX
    )
    foreign = [
        obj["Key"]
        for obj in listing.get("Contents", [])
        if not obj["Key"].startswith(f"{KEY_PREFIX}{run_id}/")
    ]
    assert foreign == [], f"foreign objects visible: {foreign}"


def test_missing_bucket_reports_error(s3: object, settings: dict[str, str]) -> None:
    """Sanity check that the S3 client talks to the emulator (not a silent fake)."""
    with pytest.raises(ClientError):
        s3.head_bucket(Bucket=settings["DKMS_TEST_S3_BUCKET"] + "-does-not-exist")  # type: ignore[attr-defined]
