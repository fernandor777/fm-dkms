"""MVP-013: POST /v1/documents/{document_id}/versions over HTTP (PostgreSQL, HTTP S3 via moto).

``create_app`` receives a ``ServiceContainer`` holding real ``DocumentService`` and
``VersionService`` instances on a throwaway migrated database. Requests go through Starlette's
TestClient, so the real middleware (body limit, request IDs), multipart streaming, temp files and
problem handlers all run. Temp files are routed to a per-test directory and must be gone after
every test.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Callable, Iterator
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
from dkms.application.upload_protocol import AcceptedUpload, ServiceHooks
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.domain.documents import NewVersionCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore, StorageUnavailable, StoredObject
from fixtures.uploads.builders import (
    CONTENT_TYPE,
    make_docx,
    make_pdf,
    upload_body,
    valid_create_metadata,
)

pytestmark = pytest.mark.integration

PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
ACCEPTED_KEYS = {"document_id", "version_id", "version_number", "job_id", "index_status", "links"}
CREATE_KEY = "api-create-key-0001"
TEXT_V1 = b"Solicitud de permiso, version uno.\n"
TEXT_V2 = b"Solicitud de permiso, version dos.\n"
MAX_FILE = 64 * 1024


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class GuardedStore:
    """Delegates to the real S3 store; records DB connections checked out at each put."""

    def __init__(self, inner: ObjectStore, pool: Any) -> None:
        self._inner = inner
        self._pool = pool
        self.connections_at_put: list[int] = []
        self.fail_puts = 0

    def put_stream(
        self, key: str, stream: Any, *, size_bytes: int, sha256: str, content_type: str
    ) -> StoredObject:
        self.connections_at_put.append(int(self._pool.checkedout()))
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


class LostResponseVersionService:
    """Runs the real append to commit, then raises as if the response never left the server."""

    def __init__(self, inner: VersionService) -> None:
        self._inner = inner
        self.committed: list[AcceptedUpload] = []

    def authorize_target(
        self, identity: IdentityContext, document_id: UUID, idempotency_key: str
    ) -> None:
        self._inner.authorize_target(identity, document_id, idempotency_key)

    def append_version(
        self,
        identity: IdentityContext,
        document_id: UUID,
        command: NewVersionCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload:
        accepted = self._inner.append_version(
            identity, document_id, command, upload, idempotency_key, claimed_sha256
        )
        self.committed.append(accepted)
        raise RuntimeError("simulated loss of the HTTP response after commit")


@dataclass
class Env:
    engine: Engine
    owner_engine: Engine
    inner_store: ObjectStore
    store: GuardedStore
    settings: Settings
    factory: sessionmaker[Session]
    tenant: str
    temp_root: Path
    tmp_path: Path

    # -- building blocks ----------------------------------------------------

    def headers(
        self, *, user: str = factories.USER_ALICE, tenant: str | None = None
    ) -> dict[str, str]:
        return {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant}

    def app(
        self,
        *,
        wrap: Callable[[VersionService], Any] | None = None,
        hooks: ServiceHooks | None = None,
    ) -> FastAPI:
        documents = DocumentService(self.factory, self.store, self.settings)
        versions = VersionService(self.factory, self.store, self.settings, hooks=hooks)
        acceptor: Any = wrap(versions) if wrap is not None else versions
        return create_app(
            self.settings,
            services=ServiceContainer(
                self.settings, document_service=documents, version_service=acceptor
            ),
        )

    def create_document(
        self,
        app: FastAPI,
        *,
        key: str = CREATE_KEY,
        metadata: bytes | None = None,
        user: str = factories.USER_ALICE,
    ) -> dict[str, Any]:
        """POST /v1/documents (version 1) through the same app, returning the 202 body."""
        response = self.request(
            app,
            "POST",
            "/v1/documents",
            body=upload_body(TEXT_V1, filename="guide.txt", metadata=metadata),
            key=key,
            user=user,
        )
        assert response.status_code == 202, response.text
        body: dict[str, Any] = response.json()
        return body

    def post_version(
        self,
        app: FastAPI,
        document_id: str,
        *,
        expected: str | None,
        key: str | None = "api-append-key-0001",
        file_bytes: bytes = TEXT_V2,
        filename: str = "guide.txt",
        metadata: bytes | None = None,
        identity: bool = True,
        user: str = factories.USER_ALICE,
        tenant: str | None = None,
        path: str | None = None,
        body: Any = None,
        content_type: str | None = CONTENT_TYPE,
    ) -> Any:
        if metadata is None:
            fields: dict[str, Any] = {}
            if expected is not None:
                fields["expected_current_version_id"] = expected
            metadata = json.dumps(fields).encode("utf-8")
        payload = (
            body
            if body is not None
            else upload_body(file_bytes, filename=filename, metadata=metadata)
        )
        return self.request(
            app,
            "POST",
            path or f"/v1/documents/{document_id}/versions",
            body=payload,
            key=key,
            identity=identity,
            user=user,
            tenant=tenant,
            content_type=content_type,
        )

    def request(
        self,
        app: FastAPI,
        method: str,
        path: str,
        *,
        body: Any,
        key: str | None,
        identity: bool = True,
        user: str = factories.USER_ALICE,
        tenant: str | None = None,
        content_type: str | None = CONTENT_TYPE,
    ) -> Any:
        headers: dict[str, str] = {}
        if identity:
            headers.update(self.headers(user=user, tenant=tenant))
        if key is not None:
            headers["Idempotency-Key"] = key
        if content_type is not None:
            headers["Content-Type"] = content_type
        client = TestClient(app, raise_server_exceptions=False)
        return client.request(method, path, content=body, headers=headers)

    def upload_path(self, payload: bytes) -> Path:
        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        return path

    # -- inspection ----------------------------------------------------------

    def scalar(self, sql: str, **params: Any) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(sql), {"t": self.tenant, **params}).scalar_one()

    def counts(self) -> dict[str, int]:
        queries = {
            "documents": "SELECT count(*) FROM documents WHERE tenant_id = :t",
            "versions": "SELECT count(*) FROM document_versions WHERE tenant_id = :t",
            "jobs": "SELECT count(*) FROM processing_jobs WHERE tenant_id = :t",
            # Mutation audits only: UPLOAD_REJECTED rows (MVP-028b1) are written by rejections.
            "audit": (
                "SELECT count(*) FROM audit_events "
                "WHERE tenant_id = :t AND action <> 'UPLOAD_REJECTED'"
            ),
            "operations": "SELECT count(*) FROM upload_operations WHERE tenant_id = :t",
        }
        return {name: int(self.scalar(sql)) for name, sql in queries.items()}

    def object_keys(self) -> list[str]:
        return [
            obj.key
            for obj in self.inner_store.iter_objects(
                object_key_prefix_for_cleanup(self.tenant),
                older_than=datetime.now(UTC) + timedelta(days=1),
            )
        ]

    def version_object_key(self, version_id: str) -> str:
        return str(
            self.scalar(
                "SELECT object_key FROM document_versions WHERE tenant_id = :t AND id = :v",
                v=UUID(version_id),
            )
        )

    def read_object(self, key: str) -> bytes:
        chunks: list[bytes] = []
        with self.inner_store.open_stream(key) as stream:
            while chunk := stream.read(16 * 1024):
                chunks.append(chunk)
        return b"".join(chunks)

    def temp_entries(self) -> list[Path]:
        return sorted(self.temp_root.iterdir())


def assert_problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["status"] == status
    assert body["code"] == code
    assert body["request_id"] == response.headers["x-request-id"]
    return body


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def owner_engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(migrated_db.migrator_sqlalchemy_url)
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
    owner_engine: Engine,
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
        owner_engine=owner_engine,
        inner_store=s3_store,
        store=GuardedStore(s3_store, engine.pool),
        settings=settings,
        factory=build_sessionmaker(engine),
        tenant=f"tenant-{uuid4().hex[:12]}",
        temp_root=temp_root,
        tmp_path=tmp_path,
    )


def _with_version_one(env: Env) -> tuple[FastAPI, dict[str, Any]]:
    app = env.app()
    created = env.create_document(app)
    return app, created


# ---------------------------------------------------------------------------
# Accepted appends and persisted state
# ---------------------------------------------------------------------------


def test_append_is_202_with_location_body_and_one_new_version(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]

    response = env.post_version(app, doc_id, expected=created["version_id"])

    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == ACCEPTED_KEYS
    assert body["document_id"] == doc_id
    assert body["version_number"] == 2
    assert body["index_status"] == "QUEUED"
    assert response.headers["location"] == f"/v1/documents/{doc_id}"
    assert "idempotent-replayed" not in response.headers
    assert body["links"] == {
        "document": f"/v1/documents/{doc_id}",
        "processing": f"/v1/documents/{doc_id}/processing",
    }
    assert env.version_object_key(body["version_id"]) != env.version_object_key(
        created["version_id"]
    )
    assert env.read_object(env.version_object_key(body["version_id"])) == TEXT_V2
    assert env.read_object(env.version_object_key(created["version_id"])) == TEXT_V1
    assert env.store.connections_at_put == [0, 0]
    assert env.temp_entries() == []


def test_same_key_replay_returns_identical_body_with_replayed_header(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]
    first = env.post_version(app, doc_id, expected=created["version_id"])
    before = env.counts()
    puts_before = len(env.store.connections_at_put)

    replay = env.post_version(app, doc_id, expected=created["version_id"])

    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()
    assert replay.headers["idempotent-replayed"] == "true"
    assert replay.headers["location"] == f"/v1/documents/{doc_id}"
    assert len(env.store.connections_at_put) == puts_before
    assert env.counts() == before


def test_stale_precondition_on_replay_still_returns_the_original_202(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]
    first = env.post_version(app, doc_id, expected=created["version_id"])
    assert first.status_code == 202

    # The retry names version 1, which is no longer current: replay wins.
    replay = env.post_version(app, doc_id, expected=created["version_id"])

    assert replay.status_code == 202, replay.text
    assert replay.json()["version_id"] == first.json()["version_id"]
    assert replay.headers["idempotent-replayed"] == "true"


# ---------------------------------------------------------------------------
# Conflicts and authorization
# ---------------------------------------------------------------------------


def test_stale_expected_version_is_409_version_conflict_and_writes_no_version(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]
    assert env.post_version(app, doc_id, expected=created["version_id"]).status_code == 202
    before = env.counts()

    response = env.post_version(
        app, doc_id, expected=created["version_id"], key="api-append-key-0002", file_bytes=b"x\n"
    )

    assert_problem(response, 409, "VERSION_CONFLICT")
    assert env.counts()["versions"] == before["versions"]
    assert env.counts()["jobs"] == before["jobs"]


def test_missing_document_is_404_document_not_found_with_the_same_body_as_foreign(
    env: Env,
) -> None:
    app, created = _with_version_one(env)
    missing = env.post_version(app, str(uuid4()), expected=created["version_id"])
    foreign = env.post_version(
        app,
        created["document_id"],
        expected=created["version_id"],
        identity=True,
        user=factories.USER_BOB,
        tenant=f"tenant-{uuid4().hex[:12]}",
    )

    first = assert_problem(missing, 404, "DOCUMENT_NOT_FOUND")
    second = assert_problem(foreign, 404, "DOCUMENT_NOT_FOUND")
    assert first["detail"] == second["detail"]
    assert {k: v for k, v in first.items() if k != "request_id"} == {
        k: v for k, v in second.items() if k != "request_id"
    }
    assert env.counts()["versions"] == 1


def test_same_tenant_reader_without_write_access_gets_404(env: Env) -> None:
    app = env.app()
    shared = env.create_document(
        app, metadata=valid_create_metadata(visibility="TENANT"), key="tenant-doc-key-0001"
    )
    # Bob can read a TENANT document but may not write it: the append is the uniform 404.
    response = env.post_version(
        app, shared["document_id"], expected=shared["version_id"], user=factories.USER_BOB
    )
    assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
    assert env.counts()["versions"] == 1


# ---------------------------------------------------------------------------
# Request rejection before any write
# ---------------------------------------------------------------------------


def test_missing_identity_is_401_and_writes_nothing(env: Env) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    response = env.post_version(
        app, created["document_id"], expected=created["version_id"], identity=False
    )
    assert_problem(response, 401, "UNAUTHENTICATED")
    assert env.counts() == before


def test_malformed_document_id_is_422_and_writes_nothing(env: Env) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    response = env.post_version(app, "not-a-uuid", expected=created["version_id"])
    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts() == before


def test_missing_idempotency_key_is_422_and_writes_nothing(env: Env) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    response = env.post_version(
        app, created["document_id"], expected=created["version_id"], key=None
    )
    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts() == before
    assert env.object_keys() == [env.version_object_key(created["version_id"])]


@pytest.mark.parametrize(
    "metadata",
    [
        b"{}",
        b'{"source_client": "geopermit"}',
        b'{"expected_current_version_id": "not-a-uuid"}',
    ],
    ids=["missing-expected", "missing-expected-with-client", "malformed-expected"],
)
def test_missing_or_malformed_expected_version_is_422(env: Env, metadata: bytes) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    response = env.post_version(app, created["document_id"], expected=None, metadata=metadata)
    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts() == before


@pytest.mark.parametrize(
    "field",
    [
        "owner_user_id",
        "tenant_id",
        "version_number",
        "object_key",
        "current_version_id",
        "document_id",
    ],
)
def test_server_owned_fields_in_new_version_metadata_are_422(env: Env, field: str) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    value: Any = 2 if field == "version_number" else str(uuid4())
    fields = {"expected_current_version_id": created["version_id"], field: value}
    response = env.post_version(
        app, created["document_id"], expected=None, metadata=json.dumps(fields).encode()
    )
    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts() == before


def test_unsupported_file_type_is_415_and_writes_nothing(env: Env) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    response = env.post_version(
        app,
        created["document_id"],
        expected=created["version_id"],
        filename="tool.exe",
        file_bytes=b"MZ\x90\x00",
    )
    assert_problem(response, 415, "UNSUPPORTED_FILE_TYPE")
    assert env.counts() == before


def test_fake_docx_is_422_invalid_document_and_writes_nothing(env: Env) -> None:
    app, created = _with_version_one(env)
    before = env.counts()
    response = env.post_version(
        app,
        created["document_id"],
        expected=created["version_id"],
        filename="permit.docx",
        file_bytes=b"not a zip file at all",
    )
    assert_problem(response, 422, "INVALID_DOCUMENT")
    assert env.counts() == before


def test_oversized_chunked_body_on_the_versions_route_is_413_and_writes_nothing(env: Env) -> None:
    """The body limit middleware covers POST /v1/documents/{uuid}/versions (plan 7.2)."""
    app, created = _with_version_one(env)
    boundary = b"dkmsTestBoundary"
    before = env.counts()

    def chunks() -> Iterator[bytes]:
        yield (
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="file"; filename="big.txt"\r\n'
            b"Content-Type: text/plain\r\n\r\n"
        )
        for _ in range(64):
            yield b"A" * 4096

    response = env.post_version(
        app, created["document_id"], expected=created["version_id"], body=chunks()
    )
    assert_problem(response, 413, "UPLOAD_LIMIT_EXCEEDED")
    assert env.counts() == before
    assert env.temp_entries() == []


def test_supported_types_append_as_new_versions(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]
    expected = created["version_id"]
    for filename, payload in [
        ("guide.md", b"# Permit\n\nSteps.\n"),
        ("permit.pdf", make_pdf()),
        ("permit.docx", make_docx()),
    ]:
        response = env.post_version(
            app,
            doc_id,
            expected=expected,
            filename=filename,
            file_bytes=payload,
            key=f"type-key-{filename}",
        )
        assert response.status_code == 202, response.text
        expected = response.json()["version_id"]
    assert env.counts()["versions"] == 4


# ---------------------------------------------------------------------------
# Lost response and retries
# ---------------------------------------------------------------------------


def test_lost_response_after_commit_is_recovered_by_retry_with_the_same_ids(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]
    lost: list[LostResponseVersionService] = []

    def wrap(service: VersionService) -> Any:
        wrapper = LostResponseVersionService(service)
        lost.append(wrapper)
        return wrapper

    response = env.post_version(env.app(wrap=wrap), doc_id, expected=created["version_id"])
    assert_problem(response, 500, "INTERNAL_ERROR")
    assert "simulated" not in response.text
    committed = lost[0].committed[0]
    assert env.counts()["versions"] == 2

    retried = env.post_version(app, doc_id, expected=created["version_id"])

    assert retried.status_code == 202, retried.text
    assert retried.json()["version_id"] == str(committed.version_id)
    assert retried.json()["job_id"] == str(committed.job_id)
    assert retried.json()["version_number"] == 2
    assert retried.headers["idempotent-replayed"] == "true"
    assert env.counts()["versions"] == 2


def test_storage_failure_is_503_and_retry_with_the_same_key_succeeds(env: Env) -> None:
    app, created = _with_version_one(env)
    doc_id = created["document_id"]
    env.store.fail_puts = 1

    failed = env.post_version(app, doc_id, expected=created["version_id"])
    assert_problem(failed, 503, "STORAGE_UNAVAILABLE")
    assert env.counts()["versions"] == 1

    retried = env.post_version(app, doc_id, expected=created["version_id"])
    assert retried.status_code == 202, retried.text
    assert retried.json()["version_number"] == 2
    assert env.counts()["versions"] == 2


def test_transaction_never_spans_object_io_on_the_route(env: Env) -> None:
    app, created = _with_version_one(env)
    response = env.post_version(app, created["document_id"], expected=created["version_id"])
    assert response.status_code == 202
    assert env.store.connections_at_put == [0, 0]


def test_response_never_exposes_object_key_checksum_or_storage_details(env: Env) -> None:
    app, created = _with_version_one(env)
    response = env.post_version(app, created["document_id"], expected=created["version_id"])
    assert response.status_code == 202
    stored_key = env.version_object_key(response.json()["version_id"])
    digest = hashlib.sha256(TEXT_V2).hexdigest()
    for forbidden in (
        stored_key,
        digest,
        "originals",
        env.tenant,
        "sha256",
        "object_key",
        "s3",
        "bucket",
    ):
        assert forbidden not in response.text, forbidden


def test_body_limit_pattern_is_bound_to_uuid_document_paths_only() -> None:
    """A non-UUID document segment is not the upload route and gets no upload cap treatment."""
    from dkms.api.upload.limits import is_upload_route

    assert is_upload_route("POST", f"/v1/documents/{uuid4()}/versions")
    assert is_upload_route("POST", f"/v1/documents/{uuid4()}/versions/")
    assert not is_upload_route("POST", "/v1/documents/not-a-uuid/versions")
    assert not is_upload_route("GET", f"/v1/documents/{uuid4()}/versions")


def _oversized_chunks() -> Iterator[bytes]:
    boundary = b"dkmsTestBoundary"
    yield (
        b"--" + boundary + b"\r\n"
        b'Content-Disposition: form-data; name="file"; filename="big.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\n"
    )
    for _ in range(64):
        yield b"A" * 4096


def test_unwritable_or_missing_document_is_404_before_the_body_is_spooled(env: Env) -> None:
    """Authorization runs before receive_upload: a huge body to a forbidden target gets 404."""
    app, created = _with_version_one(env)
    before = env.counts()

    missing = env.post_version(
        app, str(uuid4()), expected=created["version_id"], body=_oversized_chunks()
    )
    foreign = env.post_version(
        app,
        created["document_id"],
        expected=created["version_id"],
        user=factories.USER_BOB,
        tenant=f"tenant-{uuid4().hex[:12]}",
        body=_oversized_chunks(),
    )

    assert_problem(missing, 404, "DOCUMENT_NOT_FOUND")
    assert_problem(foreign, 404, "DOCUMENT_NOT_FOUND")
    assert env.counts() == before
    assert env.temp_entries() == [], "the receiver never wrote a temp file"
