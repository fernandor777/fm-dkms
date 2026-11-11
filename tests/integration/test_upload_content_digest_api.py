"""S11-013c: Content-Digest (RFC 9530, sha-256 member) on both upload routes, over HTTP.

Runs through ``create_app`` on a throwaway migrated database as the runtime role, with the real S3
store (HTTP). ``CountingStore`` only counts object writes. The digest covers the WHOLE request body
as sent (multipart framing included), as the S11-013c packet requires. Covered:
  - a matching digest on a replay returns the stored 202 with Idempotent-Replayed: true;
  - a digest that differs from the stored body on a replay is 409 IDEMPOTENCY_KEY_REUSED;
  - a fresh request whose digest differs from its own body is 422 VALIDATION_ERROR and writes
    nothing (no row, no object);
  - a malformed sha-256 member is 422 VALIDATION_ERROR before any work is done;
  - a header with only other algorithms is ignored (202);
  - a rebuilt multipart body (same metadata and file, another boundary) is documented behaviour:
    with Content-Digest it is 409 IDEMPOTENCY_KEY_REUSED; without it, the replay is 202;
  - the same rules hold on POST /v1/documents/{id}/versions.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import object_key_prefix_for_cleanup
from dkms.api.services import ServiceContainer
from dkms.application.document_service import DocumentService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore, StoredObject
from fixtures.uploads.builders import BOUNDARY, CONTENT_TYPE, upload_body

pytestmark = pytest.mark.integration

ALICE = factories.USER_ALICE
TEXT_V1 = b"Solicitud de permiso, version uno.\n"
TEXT_V2 = b"Solicitud de permiso, version dos.\n"
OTHER = b"Un archivo distinto, del mismo tipo.\n"
MAX_FILE = 64 * 1024
ALT_BOUNDARY = "dkmsRebuiltBoundary"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def sha256_member(payload: bytes) -> str:
    """Content-Digest header value with only the sha-256 member (RFC 9530 byte sequence)."""
    return "sha-256=:" + base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii") + ":"


def rebuilt_with_boundary(body: bytes, boundary: str) -> bytes:
    """The same logical multipart body with another boundary (a client that rebuilds the body)."""
    assert BOUNDARY.encode() not in body.replace(BOUNDARY.encode(), b"")
    return body.replace(BOUNDARY.encode(), boundary.encode())


class CountingStore:
    """Delegates to the real S3 store and records every object write."""

    def __init__(self, inner: ObjectStore) -> None:
        self._inner = inner
        self.put_calls: list[str] = []

    def put_stream(
        self, key: str, stream: Any, *, size_bytes: int, sha256: str, content_type: str
    ) -> StoredObject:
        self.put_calls.append(key)
        return self._inner.put_stream(
            key, stream, size_bytes=size_bytes, sha256=sha256, content_type=content_type
        )

    def open_stream(self, key: str) -> Any:
        return self._inner.open_stream(key)

    def stat(self, key: str) -> StoredObject:
        return self._inner.stat(key)

    def iter_objects(self, prefix: str, *, older_than: datetime) -> Any:
        return self._inner.iter_objects(prefix, older_than=older_than)

    def delete(self, key: str) -> None:
        self._inner.delete(key)

    def ping(self) -> None:
        self._inner.ping()


@dataclass
class Env:
    engine: Engine
    inner_store: ObjectStore
    store: CountingStore
    settings: Settings
    factory: sessionmaker[Session]
    tenant: str

    def app(self) -> FastAPI:
        documents = DocumentService(self.factory, self.store, self.settings)
        versions = VersionService(self.factory, self.store, self.settings)
        return create_app(
            self.settings,
            services=ServiceContainer(
                self.settings, document_service=documents, version_service=versions
            ),
        )

    def post(
        self,
        app: FastAPI,
        path: str,
        *,
        body: bytes,
        key: str,
        digest: str | None = None,
        content_type: str = CONTENT_TYPE,
    ) -> Any:
        headers = {
            "X-User-Id": ALICE,
            "X-Tenant-Id": self.tenant,
            "Idempotency-Key": key,
            "Content-Type": content_type,
        }
        if digest is not None:
            headers["Content-Digest"] = digest
        client = TestClient(app, raise_server_exceptions=False)
        return client.post(path, content=body, headers=headers)

    @staticmethod
    def create_body(file_bytes: bytes) -> bytes:
        return upload_body(file_bytes, filename="guide.txt", metadata=None)

    @staticmethod
    def append_body(file_bytes: bytes, expected: str) -> bytes:
        metadata = json.dumps({"expected_current_version_id": expected}).encode("utf-8")
        return upload_body(file_bytes, filename="guide.txt", metadata=metadata)

    def create(self, app: FastAPI, key: str, file_bytes: bytes, digest: str | None = None) -> Any:
        return self.post(
            app, "/v1/documents", body=self.create_body(file_bytes), key=key, digest=digest
        )

    def append(
        self,
        app: FastAPI,
        document_id: str,
        key: str,
        expected: str,
        file_bytes: bytes,
        digest: str | None = None,
    ) -> Any:
        return self.post(
            app,
            f"/v1/documents/{document_id}/versions",
            body=self.append_body(file_bytes, expected),
            key=key,
            digest=digest,
        )

    def counts(self) -> dict[str, int]:
        queries = {
            "documents": "SELECT count(*) FROM documents WHERE tenant_id = :t",
            "versions": "SELECT count(*) FROM document_versions WHERE tenant_id = :t",
            "operations": "SELECT count(*) FROM upload_operations WHERE tenant_id = :t",
            "jobs": "SELECT count(*) FROM processing_jobs WHERE tenant_id = :t",
        }
        with self.engine.connect() as conn:
            return {
                name: int(conn.execute(text(sql), {"t": self.tenant}).scalar_one())
                for name, sql in queries.items()
            }

    def objects(self) -> list[str]:
        return [
            obj.key
            for obj in self.inner_store.iter_objects(
                object_key_prefix_for_cleanup(self.tenant),
                older_than=datetime.now(UTC) + timedelta(days=1),
            )
        ]


def assert_problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert body["status"] == status
    assert body["code"] == code
    return body


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def env(migrated_db: Any, engine: Engine, s3_store: ObjectStore, s3_test_settings: Settings) -> Env:
    settings = s3_test_settings.model_copy(
        update={
            "environment": "test",
            "database_url": SecretStr(_sqla(migrated_db.runtime_dsn)),
            "max_upload_bytes": MAX_FILE,
            "metadata_max_bytes": 4096,
            "upload_multipart_overhead_bytes": 16 * 1024,
        }
    )
    return Env(
        engine=engine,
        inner_store=s3_store,
        store=CountingStore(s3_store),
        settings=settings,
        factory=build_sessionmaker(engine),
        tenant=f"tenant-{uuid4().hex[:12]}",
    )


# ---------------------------------------------------------------------------
# POST /v1/documents
# ---------------------------------------------------------------------------


def test_matching_content_digest_is_accepted_and_the_replay_is_flagged(env: Env) -> None:
    app = env.app()
    body = env.create_body(TEXT_V1)
    first = env.post(
        app, "/v1/documents", body=body, key="digest-match-0001", digest=sha256_member(body)
    )
    assert first.status_code == 202, first.text
    puts_before = len(env.store.put_calls)

    replay = env.post(
        app, "/v1/documents", body=body, key="digest-match-0001", digest=sha256_member(body)
    )

    assert replay.status_code == 202, replay.text
    assert replay.headers["idempotent-replayed"] == "true"
    assert replay.json() == first.json()
    assert len(env.store.put_calls) == puts_before, "a replay writes no object"
    assert env.counts()["documents"] == 1


def test_content_digest_that_differs_from_the_stored_body_on_replay_is_409_key_reused(
    env: Env,
) -> None:
    app = env.app()
    body = env.create_body(TEXT_V1)
    assert env.post(app, "/v1/documents", body=body, key="digest-reuse-0001").status_code == 202
    before = env.counts()
    objects_before = env.objects()

    replay = env.post(
        app,
        "/v1/documents",
        body=body,
        key="digest-reuse-0001",
        digest=sha256_member(env.create_body(OTHER)),
    )

    assert_problem(replay, 409, "IDEMPOTENCY_KEY_REUSED")
    assert env.counts() == before
    assert env.objects() == objects_before


def test_fresh_request_whose_digest_does_not_match_its_body_is_422_and_writes_nothing(
    env: Env,
) -> None:
    app = env.app()
    body = env.create_body(TEXT_V1)

    response = env.post(
        app,
        "/v1/documents",
        body=body,
        key="digest-fresh-0001",
        digest=sha256_member(env.create_body(OTHER)),
    )

    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts() == {"documents": 0, "versions": 0, "operations": 0, "jobs": 0}
    assert env.objects() == []
    # The key was never reserved, so the correct digest creates the document.
    ok = env.post(
        app, "/v1/documents", body=body, key="digest-fresh-0001", digest=sha256_member(body)
    )
    assert ok.status_code == 202, ok.text


@pytest.mark.parametrize(
    "header",
    [
        "sha-256=:AAAA:",  # not 32 bytes
        "sha-256=X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE=",  # missing colons
        "sha-256=:!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!=:",  # not base64
        ",".join([sha256_member(TEXT_V1), sha256_member(TEXT_V2)]),  # two sha-256 members
    ],
)
def test_malformed_content_digest_is_422_before_any_work(env: Env, header: str) -> None:
    app = env.app()

    response = env.create(app, "digest-malformed-0001", TEXT_V1, header)

    body = assert_problem(response, 422, "VALIDATION_ERROR")
    assert header not in body["detail"], "the submitted value is never echoed"
    assert env.counts() == {"documents": 0, "versions": 0, "operations": 0, "jobs": 0}
    assert env.objects() == []


def test_content_digest_with_only_other_algorithms_is_ignored(env: Env) -> None:
    app = env.app()
    sha512 = "sha-512=:" + base64.b64encode(hashlib.sha512(b"x").digest()).decode("ascii") + ":"

    response = env.create(app, "digest-other-algo-0001", TEXT_V1, sha512)

    assert response.status_code == 202, response.text
    assert env.counts()["documents"] == 1


def test_rebuilt_multipart_body_with_another_boundary_is_409_when_its_digest_is_sent(
    env: Env,
) -> None:
    """Same metadata and same file, different multipart boundary (RECORDED BEHAVIOUR).

    The full-body digest covers the framing, so the rebuilt body has another digest. A retry that
    claims that digest is compared with the stored digest of the first body and is refused with
    409 IDEMPOTENCY_KEY_REUSED. A retry that sends no Content-Digest has the same request_hash
    (metadata, file sha-256, size), so it replays the stored 202. Both outcomes are asserted here.
    """
    app = env.app()
    first_body = env.create_body(TEXT_V1)
    first = env.post(app, "/v1/documents", body=first_body, key="digest-boundary-0001")
    assert first.status_code == 202, first.text
    rebuilt = rebuilt_with_boundary(first_body, ALT_BOUNDARY)
    assert rebuilt != first_body
    rebuilt_type = f"multipart/form-data; boundary={ALT_BOUNDARY}"
    before = env.counts()
    objects_before = env.objects()

    with_digest = env.post(
        app,
        "/v1/documents",
        body=rebuilt,
        key="digest-boundary-0001",
        digest=sha256_member(rebuilt),
        content_type=rebuilt_type,
    )
    assert_problem(with_digest, 409, "IDEMPOTENCY_KEY_REUSED")

    without_digest = env.post(
        app,
        "/v1/documents",
        body=rebuilt,
        key="digest-boundary-0001",
        content_type=rebuilt_type,
    )
    assert without_digest.status_code == 202, without_digest.text
    assert without_digest.headers["idempotent-replayed"] == "true"
    assert without_digest.json() == first.json()

    assert env.counts() == before, "neither retry writes a row"
    assert env.objects() == objects_before, "neither retry writes an object"


# ---------------------------------------------------------------------------
# POST /v1/documents/{id}/versions
# ---------------------------------------------------------------------------


def test_version_append_replay_with_a_different_digest_is_409_key_reused(env: Env) -> None:
    app = env.app()
    created = env.create(app, "digest-append-create-0001", TEXT_V1)
    assert created.status_code == 202, created.text
    document_id = created.json()["document_id"]
    expected = created.json()["version_id"]
    key = "digest-append-0001"
    body = env.append_body(TEXT_V2, expected)
    first = env.post(
        app, f"/v1/documents/{document_id}/versions", body=body, key=key, digest=sha256_member(body)
    )
    assert first.status_code == 202, first.text
    before = env.counts()

    replay = env.post(
        app,
        f"/v1/documents/{document_id}/versions",
        body=body,
        key=key,
        digest=sha256_member(b"not the stored body"),
    )

    assert_problem(replay, 409, "IDEMPOTENCY_KEY_REUSED")
    assert env.counts() == before


def test_version_append_with_a_matching_digest_replays(env: Env) -> None:
    app = env.app()
    created = env.create(app, "digest-append-create-0002", TEXT_V1)
    document_id = created.json()["document_id"]
    expected = created.json()["version_id"]
    key = "digest-append-0002"
    first = env.append(
        app, document_id, key, expected, TEXT_V2, sha256_member(env.append_body(TEXT_V2, expected))
    )
    assert first.status_code == 202, first.text
    puts_before = len(env.store.put_calls)

    replay = env.append(
        app, document_id, key, expected, TEXT_V2, sha256_member(env.append_body(TEXT_V2, expected))
    )

    assert replay.status_code == 202, replay.text
    assert replay.headers["idempotent-replayed"] == "true"
    assert len(env.store.put_calls) == puts_before


def test_version_append_fresh_request_with_wrong_digest_is_422_and_writes_nothing(
    env: Env,
) -> None:
    app = env.app()
    created = env.create(app, "digest-append-create-0003", TEXT_V1)
    document_id = created.json()["document_id"]
    expected = created.json()["version_id"]
    before = env.counts()
    objects_before = env.objects()

    response = env.append(
        app,
        document_id,
        "digest-append-0003",
        expected,
        TEXT_V2,
        sha256_member(env.append_body(OTHER, expected)),
    )

    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts() == before
    assert env.objects() == objects_before
