"""Idempotently create the private S3 bucket for local/test stacks (MVP-004a).

Runs inside the locked `api` image (boto3 from uv.lock). Configuration comes from
DKMS_S3_* environment variables. Exit 0 when the bucket exists afterwards (created or
already present), 1 otherwise. No credentials are printed.
"""

from __future__ import annotations

import os
import sys
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ATTEMPTS = 30
DELAY_SECONDS = 1.0


def _require(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"storage-init: missing required environment variable {name}")
    return value


def _bucket_exists(client: object, bucket: str) -> bool:
    try:
        client.head_bucket(Bucket=bucket)  # type: ignore[attr-defined]
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"404", "NoSuchBucket", "NotFound"}:
            return False
        raise


def main() -> int:
    endpoint = _require("DKMS_S3_ENDPOINT_URL")
    bucket = _require("DKMS_S3_BUCKET")
    region = os.environ.get("DKMS_S3_REGION", "us-east-1")
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=_require("DKMS_S3_ACCESS_KEY_ID"),
        aws_secret_access_key=_require("DKMS_S3_SECRET_ACCESS_KEY"),
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3}),
    )

    last_error: Exception | None = None
    for _ in range(ATTEMPTS):
        try:
            if _bucket_exists(client, bucket):
                print(f"storage-init: bucket {bucket!r} already exists")
                return 0
            kwargs: dict[str, object] = {"Bucket": bucket}
            if region != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
            client.create_bucket(**kwargs)  # type: ignore[attr-defined]
            print(f"storage-init: created bucket {bucket!r}")
            return 0
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                print(f"storage-init: bucket {bucket!r} already exists")
                return 0
            last_error = exc
        except Exception as exc:  # endpoint not ready yet (connection refused and similar)
            last_error = exc
        time.sleep(DELAY_SECONDS)

    print(f"storage-init: bucket {bucket!r} not ready after {ATTEMPTS} attempts: {last_error}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
