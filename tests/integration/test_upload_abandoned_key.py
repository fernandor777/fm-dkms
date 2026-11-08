"""MVP-029a: an ABANDONED upload key is a terminal 409 UPLOAD_KEY_ABANDONED (ADR 012).

Both HTTP upload routes are exercised on a throwaway migrated database through the runtime role:
``POST /v1/documents`` (create) and ``POST /v1/documents/{id}/versions`` (append). An interrupted
reservation is produced by a real storage failure (503, reservation released), then the operation
row is moved to ABANDONED with an UPDATE, which is the state the reconcile sweep (MVP-029b) writes.
The runtime role may update ``status`` and ``lease_until`` on ``upload_operations``, so no
migrator connection is needed.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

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
from dkms.application.upload_protocol import ServiceHooks
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore, StorageUnavailable, StoredObject
from fixtures.uploads.builders import CONTENT_TYPE, upload_body

pytestmark = pytest.mark.integration

ALICE = factories.USER_ALICE
TEXT_V1 = b"Solicitud de permiso, version uno.\n"
TEXT_V2 = b"Solicitud de permiso, version dos.\n"
MAX_FILE = 64 * 1024
ABANDONED_DETAIL_FRAGMENT = "Use a new Idempotency-Key"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class FailingStore:
    """Delegates to the real S3 store. ``fail_puts`` makes the next N puts raise StorageUnavailable.

    A failed put is the only way this test produces an IN_PROGRESS reservation that the route
    releases (lease expired), which the test then marks ABANDONED.
    """

    def __init__(self, inner: ObjectStore) -> None:
        self._inner = inner
        self.put_calls: list[str] = []
        self.fail_puts = 0

    def put_stream(
        self, key: str, stream: Any, *, size_bytes: int, sha256: str, content_type: str
    ) -> StoredObject:
        self.put_calls.append(key)
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise StorageUnavailable("object storage is unavailable")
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
    store: FailingStore
    settings: Settings
    factory: sessionmaker[Session]
    tenant: str
    tmp_path: Path
    temp_root: Path

    def app(self, *, document_hooks: ServiceHooks | None = None) -> FastAPI:
        documents = DocumentService(self.factory, self.store, self.settings, hooks=document_hooks)
        versions = VersionService(self.factory, self.store, self.settings)
        return create_app(
            self.settings,
            services=ServiceContainer(
                self.settings, document_service=documents, version_service=versions
            ),
        )

    def request(
        self,
        app: FastAPI,
        method: str,
        path: str,
        *,
        body: bytes,
        key: str,
        user: str = ALICE,
    ) -> Any:
        headers = {
            "X-User-Id": user,
            "X-Tenant-Id": self.tenant,
            "Idempotency-Key": key,
            "Content-Type": CONTENT_TYPE,
        }
        client = TestClient(app, raise_server_exceptions=False)
        return client.request(method, path, content=body, headers=headers)

    def create(self, app: FastAPI, key: str, file_bytes: bytes = TEXT_V1) -> Any:
        body = upload_body(file_bytes, filename="guide.txt", metadata=None)
        return self.request(app, "POST", "/v1/documents", body=body, key=key)

    def append(
        self,
        app: FastAPI,
        document_id: str,
        key: str,
        expected: str,
        file_bytes: bytes = TEXT_V2,
    ) -> Any:
        metadata = json.dumps({"expected_current_version_id": expected}).encode("utf-8")
        body = upload_body(file_bytes, filename="guide.txt", metadata=metadata)
        return self.request(
            app, "POST", f"/v1/documents/{document_id}/versions", body=body, key=key
        )

    def abandon(self, key: str) -> None:
        """Set the key's reservation to ABANDONED with its lease expired (the sweep end state)."""
        with self.engine.begin() as conn:
            updated = conn.execute(
                text(
                    "UPDATE upload_operations "
                    "SET status = 'ABANDONED', "
                    "    lease_until = clock_timestamp() - interval '1 second', "
                    "    updated_at = clock_timestamp() "
                    "WHERE tenant_id = :t AND idempotency_key = :k AND status = 'IN_PROGRESS'"
                ),
                {"t": self.tenant, "k": key},
            ).rowcount
        assert updated == 1, "expected exactly one IN_PROGRESS reservation for the key"

    def operation(self, key: str) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = (
                conn.execute(
                    text(
                        "SELECT status, endpoint_scope, document_id, version_id, object_key "
                        "FROM upload_operations WHERE tenant_id = :t AND idempotency_key = :k"
                    ),
                    {"t": self.tenant, "k": key},
                )
                .mappings()
                .one()
            )
        return dict(row)

    def counts(self) -> dict[str, int]:
        queries = {
            "documents": "SELECT count(*) FROM documents WHERE tenant_id = :t",
            "versions": "SELECT count(*) FROM document_versions WHERE tenant_id = :t",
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
    assert body["request_id"] == response.headers["x-request-id"]
    return body


def assert_abandoned(response: Any) -> None:
    body = assert_problem(response, 409, "UPLOAD_KEY_ABANDONED")
    assert ABANDONED_DETAIL_FRAGMENT in body["detail"]
    # Terminal for the key: no Retry-After, unlike UPLOAD_IN_PROGRESS.
    assert "retry-after" not in {name.lower() for name in response.headers}


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "tmp-root"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    yield root
    leftovers = list(root.iterdir())
    assert leftovers == [], f"temp entries left behind: {leftovers}"


@pytest.fixture
def env(
    migrated_db: Any,
    engine: Engine,
    s3_store: ObjectStore,
    s3_test_settings: Settings,
    tmp_path: Path,
    temp_root: Path,
) -> Env:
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
        store=FailingStore(s3_store),
        settings=settings,
        factory=build_sessionmaker(engine),
        tenant=f"tenant-{uuid4().hex[:12]}",
        tmp_path=tmp_path,
        temp_root=temp_root,
    )


def _abandoned_create_key(env: Env, key: str) -> str:
    """Interrupt POST /v1/documents at the object write, then mark its key ABANDONED."""
    app = env.app()
    env.store.fail_puts = 1
    response = env.create(app, key)
    assert_problem(response, 503, "STORAGE_UNAVAILABLE")
    assert env.operation(key)["status"] == "IN_PROGRESS"
    env.abandon(key)
    assert env.operation(key)["status"] == "ABANDONED"
    return key


def _create_version_one(env: Env, key: str) -> dict[str, Any]:
    response = env.create(env.app(), key)
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


# ---------------------------------------------------------------------------


def test_abandoned_key_on_create_is_409_upload_key_abandoned_and_writes_nothing(
    env: Env,
) -> None:
    key = _abandoned_create_key(env, "abandon-create-0001")
    app = env.app()
    before = env.counts()
    puts_before = len(env.store.put_calls)
    op_before = env.operation(key)

    retry = env.create(app, key)

    assert_abandoned(retry)
    assert env.counts() == before
    assert len(env.store.put_calls) == puts_before, "no object write for an abandoned key"
    # The row is retained and no new allocation was made for the key.
    op_after = env.operation(key)
    assert op_after["status"] == "ABANDONED"
    assert op_after["document_id"] == op_before["document_id"]
    assert op_after["version_id"] == op_before["version_id"]
    assert op_after["object_key"] == op_before["object_key"]


def test_abandoned_key_on_create_is_terminal_even_with_the_same_request(env: Env) -> None:
    key = _abandoned_create_key(env, "abandon-create-0002")
    app = env.app()

    for _ in range(2):
        assert_abandoned(env.create(app, key))
    assert env.counts()["documents"] == 0


def test_a_new_key_after_an_abandoned_create_still_succeeds(env: Env) -> None:
    _abandoned_create_key(env, "abandon-create-0003")
    app = env.app()

    fresh = env.create(app, "abandon-create-0004")

    assert fresh.status_code == 202, fresh.text
    body = fresh.json()
    assert body["version_number"] == 1
    counts = env.counts()
    assert counts["documents"] == 1
    assert counts["versions"] == 1
    assert counts["jobs"] == 1


def test_abandoned_key_with_a_different_request_is_still_idempotency_key_reused(
    env: Env,
) -> None:
    key = _abandoned_create_key(env, "abandon-create-0005")
    app = env.app()

    # The hash check runs first (ADR 012): a different request is IDEMPOTENCY_KEY_REUSED.
    different = env.create(app, key, file_bytes=TEXT_V2)

    assert_problem(different, 409, "IDEMPOTENCY_KEY_REUSED")
    assert env.counts()["documents"] == 0


def test_abandoned_key_on_version_append_is_409_upload_key_abandoned_and_writes_nothing(
    env: Env,
) -> None:
    created = _create_version_one(env, "abandon-append-create-0001")
    document_id = created["document_id"]
    expected = created["version_id"]
    app = env.app()

    key = "abandon-append-key-0001"
    env.store.fail_puts = 1
    assert_problem(env.append(app, document_id, key, expected), 503, "STORAGE_UNAVAILABLE")
    env.abandon(key)
    before = env.counts()
    puts_before = len(env.store.put_calls)

    retry = env.append(app, document_id, key, expected)

    assert_abandoned(retry)
    assert env.counts() == before
    assert len(env.store.put_calls) == puts_before
    assert env.operation(key)["status"] == "ABANDONED"


def test_a_new_key_after_an_abandoned_append_still_appends_the_next_version(env: Env) -> None:
    created = _create_version_one(env, "abandon-append-create-0002")
    document_id = created["document_id"]
    expected = created["version_id"]
    app = env.app()

    key = "abandon-append-key-0002"
    env.store.fail_puts = 1
    assert_problem(env.append(app, document_id, key, expected), 503, "STORAGE_UNAVAILABLE")
    env.abandon(key)
    assert_abandoned(env.append(app, document_id, key, expected))

    fresh = env.append(app, document_id, "abandon-append-key-0003", expected)

    assert fresh.status_code == 202, fresh.text
    assert fresh.json()["version_number"] == 2
    assert env.counts()["versions"] == 2


def test_abandoned_append_object_key_is_not_reused_for_the_new_key(env: Env) -> None:
    created = _create_version_one(env, "abandon-append-create-0003")
    document_id = created["document_id"]
    expected = created["version_id"]
    app = env.app()

    key = "abandon-append-key-0004"
    env.store.fail_puts = 1
    assert_problem(env.append(app, document_id, key, expected), 503, "STORAGE_UNAVAILABLE")
    abandoned_key = env.operation(key)["object_key"]
    env.abandon(key)

    fresh = env.append(app, document_id, "abandon-append-key-0005", expected)

    assert fresh.status_code == 202, fresh.text
    new_version_id = UUID(fresh.json()["version_id"])
    assert str(new_version_id) != str(env.operation(key)["version_id"])
    # The new key allocates its own object key; the abandoned one is never written again.
    assert abandoned_key not in env.objects()


def test_key_abandoned_while_the_request_is_writing_is_fenced_and_commits_nothing(
    env: Env,
) -> None:
    """A late uploader that lost its reservation to reconciliation cannot publish (ADR 012)."""
    key = "abandon-race-create-0001"

    def abandon_under_the_request() -> None:
        # Stands in for the sweep's abandon transaction, which runs between the object write
        # and the final commit of the late request.
        env.abandon(key)

    app = env.app(document_hooks=ServiceHooks(after_put=abandon_under_the_request))
    before = env.counts()

    response = env.create(app, key)

    assert_abandoned(response)
    assert env.counts() == before, "a fenced request must not write a document or version"
    # The fenced request never releases the reservation it lost: the row stays ABANDONED.
    assert env.operation(key)["status"] == "ABANDONED"
