"""MVP-012b: POST /v1/documents over HTTP against PostgreSQL (dkms_runtime) and HTTP S3 (moto).

``create_app`` receives a ``ServiceContainer`` holding a real ``DocumentService`` built on a
throwaway migrated database. Requests go through Starlette's TestClient (ASGI), so the real
middleware, body limits, multipart streaming, temp files and problem handlers all run.

Interleavings use threading.Barrier and injected hooks, never sleeps. Temp files are routed to a
per-test directory through ``tempfile.tempdir`` and must be gone after every test.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import threading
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
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

import factories
from dkms.adapters.db.models import CollectionRow
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import object_key_prefix_for_cleanup
from dkms.api.schemas.documents import CreateDocumentMetadata
from dkms.api.services import ServiceContainer
from dkms.application.document_service import AcceptedUpload, DocumentService, ServiceHooks
from dkms.config import Settings
from dkms.domain.documents import CreateDocumentCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore, StorageUnavailable, StoredObject
from fixtures.uploads.builders import (
    CONTENT_TYPE,
    DOCX_MIME,
    PDF_MIME,
    make_docx,
    make_pdf,
    upload_body,
    valid_create_metadata,
)

pytestmark = pytest.mark.integration

PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
ACCEPTED_KEYS = {"document_id", "version_id", "version_number", "job_id", "index_status", "links"}
KEY = "api-upload-key-0001"
TEXT = "Solicitud de permiso de construcción.\n".encode()
MAX_FILE = 64 * 1024


def _sqla(dsn: str) -> str:
    from sqlalchemy.engine import make_url

    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class GuardedStore:
    """Delegates to the real S3 store; records DB connections checked out at each put.

    ``fail_puts`` raises ``StorageUnavailable`` for that many following puts (fault injection).
    """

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


class LostResponseService:
    """Runs the real service to commit, then raises as if the response never left the server."""

    def __init__(self, inner: DocumentService) -> None:
        self._inner = inner
        self.committed: list[AcceptedUpload] = []

    def accept_initial_upload(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload:
        accepted = self._inner.accept_initial_upload(
            identity, command, upload, idempotency_key, claimed_sha256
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

    def identity_headers(
        self, *, user: str = factories.USER_ALICE, tenant: str | None = None
    ) -> dict[str, str]:
        return {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant}

    def app(
        self,
        *,
        hooks: ServiceHooks | None = None,
        wrap: Callable[[DocumentService], Any] | None = None,
    ) -> FastAPI:
        service = DocumentService(self.factory, self.store, self.settings, hooks=hooks)
        acceptor: Any = wrap(service) if wrap is not None else service
        return create_app(
            self.settings, services=ServiceContainer(self.settings, document_service=acceptor)
        )

    def post(
        self,
        app: FastAPI,
        *,
        body: bytes | Iterator[bytes] | None = None,
        key: str | None = KEY,
        user: str = factories.USER_ALICE,
        tenant: str | None = None,
        content_type: str | None = CONTENT_TYPE,
        identity: bool = True,
        filename: str = "guide.txt",
        file_bytes: bytes = TEXT,
        metadata: bytes | None = None,
    ) -> Any:
        headers: dict[str, str] = {}
        if identity:
            headers.update(self.identity_headers(user=user, tenant=tenant))
        if key is not None:
            headers["Idempotency-Key"] = key
        if content_type is not None:
            headers["Content-Type"] = content_type
        payload: Any = (
            body
            if body is not None
            else upload_body(file_bytes, filename=filename, metadata=metadata)
        )
        client = TestClient(app, raise_server_exceptions=False)
        return client.post("/v1/documents", content=payload, headers=headers)

    def direct_upload(self, payload: bytes = TEXT, name: str = "guide.txt") -> ValidatedUpload:
        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        return ValidatedUpload(
            local_path=path,
            original_filename=name,
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def new_collection(self, owner: str = factories.USER_ALICE, *, status: str = "ACTIVE") -> UUID:
        collection_id = uuid4()
        with Session(self.engine) as session, session.begin():
            session.add(
                CollectionRow(
                    id=collection_id,
                    tenant_id=self.tenant,
                    owner_user_id=owner,
                    name="Permits",
                    description=None,
                    visibility="PRIVATE",
                    parent_id=None,
                    context_type=None,
                    context_id=None,
                    context_system=None,
                    lifecycle_status=status,
                    row_revision=1,
                    created_by=owner,
                )
            )
        return collection_id

    # -- inspection ----------------------------------------------------------

    def scalar(self, sql: str, **params: Any) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(sql), {"t": self.tenant, **params}).scalar_one()

    def counts(self) -> dict[str, int]:
        queries = {
            "documents": "SELECT count(*) FROM documents WHERE tenant_id = :t",
            "versions": "SELECT count(*) FROM document_versions WHERE tenant_id = :t",
            "references": "SELECT count(*) FROM document_references WHERE tenant_id = :t",
            "memberships": "SELECT count(*) FROM collection_documents WHERE tenant_id = :t",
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


# ---------------------------------------------------------------------------
# Accepted uploads and persisted state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "payload", "mime"),
    [
        ("guide.txt", TEXT, "text/plain"),
        ("guide.md", b"# Permit\n\nSteps.\n", "text/markdown"),
        ("permit.pdf", make_pdf(), PDF_MIME),
        ("permit.docx", make_docx(), DOCX_MIME),
    ],
)
def test_supported_types_are_accepted_and_persisted_exactly_once(
    env: Env, filename: str, payload: bytes, mime: str
) -> None:
    app = env.app()
    response = env.post(app, filename=filename, file_bytes=payload)
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == ACCEPTED_KEYS
    assert body["version_number"] == 1
    assert body["index_status"] == "QUEUED"
    assert response.headers["location"] == f"/v1/documents/{body['document_id']}"
    assert body["links"] == {
        "document": f"/v1/documents/{body['document_id']}",
        "processing": f"/v1/documents/{body['document_id']}/processing",
    }
    assert env.counts() == {
        "documents": 1,
        "versions": 1,
        "references": 0,
        "memberships": 0,
        "jobs": 1,
        "audit": 1,
        "operations": 1,
    }
    row = env.scalar(
        "SELECT mime_type FROM document_versions WHERE tenant_id = :t AND id = :v",
        v=UUID(body["version_id"]),
    )
    assert row == mime
    stored_key = env.version_object_key(body["version_id"])
    assert env.read_object(stored_key) == payload
    assert env.store.connections_at_put == [0]
    assert env.temp_entries() == []


def test_metadata_collections_create_memberships_for_own_active_collections(env: Env) -> None:
    first = env.new_collection()
    second = env.new_collection()
    metadata = valid_create_metadata(collection_ids=[str(first), str(second)])
    response = env.post(env.app(), metadata=metadata)
    assert response.status_code == 202, response.text
    assert env.counts()["memberships"] == 2
    with env.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT collection_id FROM collection_documents WHERE tenant_id = :t"),
            {"t": env.tenant},
        ).scalars()
        linked = {str(row) for row in rows}
    assert linked == {str(first), str(second)}


def test_mixed_unauthorized_collection_list_is_identical_404_and_writes_nothing(env: Env) -> None:
    own = env.new_collection()
    foreign = env.new_collection(owner="user-bob")
    app = env.app()

    mixed = env.post(
        app,
        metadata=valid_create_metadata(collection_ids=[str(own), str(foreign)]),
    )
    missing = env.post(
        app,
        key="api-upload-key-0002",
        metadata=valid_create_metadata(collection_ids=[str(own), str(uuid4())]),
    )

    first = assert_problem(mixed, 404, "COLLECTION_NOT_FOUND")
    second = assert_problem(missing, 404, "COLLECTION_NOT_FOUND")
    assert first["detail"] == second["detail"]
    assert {k: v for k, v in first.items() if k != "request_id"} == {
        k: v for k, v in second.items() if k != "request_id"
    }
    assert env.counts() == {name: 0 for name in env.counts()}
    assert env.object_keys() == []


def test_archived_collection_is_409_and_writes_nothing(env: Env) -> None:
    archived = env.new_collection(status="ARCHIVED")
    response = env.post(env.app(), metadata=valid_create_metadata(collection_ids=[str(archived)]))
    assert_problem(response, 409, "COLLECTION_ARCHIVED")
    assert env.counts()["documents"] == 0
    assert env.object_keys() == []


# ---------------------------------------------------------------------------
# Request rejection before any write
# ---------------------------------------------------------------------------


def test_missing_identity_is_401_and_writes_nothing(env: Env) -> None:
    response = env.post(env.app(), identity=False)
    assert_problem(response, 401, "UNAUTHENTICATED")
    assert env.counts()["operations"] == 0


def test_missing_idempotency_key_is_422_and_writes_nothing(env: Env) -> None:
    response = env.post(env.app(), key=None)
    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts()["operations"] == 0
    assert env.object_keys() == []


@pytest.mark.parametrize(
    "field", ["tenant_id", "owner_user_id", "current_version_id", "parent_id", "object_key"]
)
def test_client_supplied_server_owned_metadata_is_422(env: Env, field: str) -> None:
    extra = {field: str(uuid4()) if field != "tenant_id" else "other-tenant"}
    metadata = json.dumps({"title": "Permit", "language": "en", **extra}).encode()
    response = env.post(env.app(), metadata=metadata)
    assert_problem(response, 422, "VALIDATION_ERROR")
    assert env.counts()["documents"] == 0
    assert env.object_keys() == []


def test_unsupported_file_type_is_415_and_writes_nothing(env: Env) -> None:
    response = env.post(env.app(), filename="tool.exe", file_bytes=b"MZ\x90\x00")
    assert_problem(response, 415, "UNSUPPORTED_FILE_TYPE")
    assert env.counts()["operations"] == 0


def test_fake_docx_is_422_invalid_document_and_writes_nothing(env: Env) -> None:
    response = env.post(env.app(), filename="permit.docx", file_bytes=b"not a zip file at all")
    assert_problem(response, 422, "INVALID_DOCUMENT")
    assert env.counts()["operations"] == 0
    assert env.object_keys() == []


def test_oversized_chunked_body_is_413_with_no_rows_objects_or_temp_files(env: Env) -> None:
    boundary = b"dkmsTestBoundary"

    def chunks() -> Iterator[bytes]:
        yield (
            b"--" + boundary + b"\r\n"
            b'Content-Disposition: form-data; name="file"; filename="big.txt"\r\n'
            b"Content-Type: text/plain\r\n\r\n"
        )
        for _ in range(64):
            yield b"A" * 4096

    response = env.post(env.app(), body=chunks())
    assert_problem(response, 413, "UPLOAD_LIMIT_EXCEEDED")
    assert env.counts()["operations"] == 0
    assert env.object_keys() == []


# ---------------------------------------------------------------------------
# Idempotency and concurrency
# ---------------------------------------------------------------------------


def test_replay_with_same_key_and_request_returns_identical_ids_and_one_row_set(env: Env) -> None:
    app = env.app()
    first = env.post(app)
    second = env.post(app)
    assert first.status_code == 202 and second.status_code == 202
    assert second.json() == first.json()
    assert second.headers["location"] == first.headers["location"]
    assert second.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in first.headers
    assert env.counts()["documents"] == 1
    assert env.counts()["versions"] == 1
    assert env.counts()["jobs"] == 1
    assert len(env.object_keys()) == 1


def test_changed_body_with_same_key_is_409_idempotency_key_reused(env: Env) -> None:
    app = env.app()
    first = env.post(app)
    assert first.status_code == 202
    changed = env.post(app, file_bytes=b"different bytes entirely\n")
    assert_problem(changed, 409, "IDEMPOTENCY_KEY_REUSED")
    assert env.counts()["documents"] == 1
    assert env.counts()["versions"] == 1


def test_concurrent_same_key_requests_create_exactly_one_document(env: Env) -> None:
    app = env.app()
    workers = 6
    barrier = threading.Barrier(workers)
    results: list[Any] = [None] * workers

    def run(index: int) -> None:
        barrier.wait()
        results[index] = env.post(app)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    statuses = [r.status_code for r in results]
    assert set(statuses) <= {202, 409}, statuses
    accepted = [r for r in results if r.status_code == 202]
    assert accepted, statuses
    assert len({r.json()["document_id"] for r in accepted}) == 1
    assert len({r.json()["version_id"] for r in accepted}) == 1
    for response in results:
        if response.status_code == 409:
            assert_problem(response, 409, "UPLOAD_IN_PROGRESS")
            assert int(response.headers["retry-after"]) >= 1
    counts = env.counts()
    assert counts["documents"] == 1
    assert counts["versions"] == 1
    assert counts["jobs"] == 1
    assert len(env.object_keys()) == 1


def test_other_tenant_or_user_with_same_key_is_isolated(env: Env) -> None:
    app = env.app()
    alice = env.post(app)
    assert alice.status_code == 202
    other_user = env.post(app, user="user-bob")
    assert other_user.status_code == 202
    assert other_user.json()["document_id"] != alice.json()["document_id"]

    other_tenant_id = f"tenant-{uuid4().hex[:12]}"
    other_tenant = env.post(app, tenant=other_tenant_id)
    assert other_tenant.status_code == 202, other_tenant.text
    assert other_tenant.json()["document_id"] not in {
        alice.json()["document_id"],
        other_user.json()["document_id"],
    }
    # The first tenant's original row is unchanged by the other tenant's write.
    assert env.scalar("SELECT count(*) FROM documents WHERE tenant_id = :t") == 2


# ---------------------------------------------------------------------------
# Failure injection
# ---------------------------------------------------------------------------


def test_storage_failure_is_503_with_no_source_rows_then_retry_succeeds(env: Env) -> None:
    app = env.app()
    env.store.fail_puts = 1
    failed = env.post(app)
    body = assert_problem(failed, 503, "STORAGE_UNAVAILABLE")
    assert "Retry" in body["detail"]
    assert env.counts()["documents"] == 0
    assert env.counts()["versions"] == 0
    assert env.counts()["jobs"] == 0
    assert env.counts()["memberships"] == 0
    assert env.object_keys() == []

    retried = env.post(app)
    assert retried.status_code == 202, retried.text
    assert env.counts()["documents"] == 1
    assert env.counts()["versions"] == 1


def test_failure_after_put_then_http_retry_creates_one_document(env: Env) -> None:
    def explode() -> None:
        raise RuntimeError("injected failure after object write")

    failing_app = env.app(hooks=ServiceHooks(after_put=explode))
    failed = env.post(failing_app)
    assert failed.status_code == 500
    assert failed.json()["code"] == "INTERNAL_ERROR"
    assert env.counts()["documents"] == 0
    assert env.counts()["versions"] == 0

    retried = env.post(env.app())
    assert retried.status_code == 202, retried.text
    assert env.counts()["documents"] == 1
    assert env.counts()["versions"] == 1
    assert len(env.object_keys()) == 1


def test_direct_service_commit_is_replayed_over_http_with_same_ids(env: Env) -> None:
    service = DocumentService(env.factory, env.store, env.settings)
    command = CreateDocumentMetadata.model_validate(json.loads(valid_create_metadata())).to_domain()
    direct = service.accept_initial_upload(
        factories.make_identity(env.tenant, factories.USER_ALICE),
        command,
        env.direct_upload(),
        KEY,
    )
    replay = env.post(env.app())
    assert replay.status_code == 202, replay.text
    body = replay.json()
    assert body["document_id"] == str(direct.document_id)
    assert body["version_id"] == str(direct.version_id)
    assert body["job_id"] == str(direct.job_id)
    assert replay.headers["idempotent-replayed"] == "true"
    assert env.counts()["documents"] == 1


def test_lost_response_after_commit_is_recovered_by_retry_with_same_ids(env: Env) -> None:
    lost: list[LostResponseService] = []

    def wrap(service: DocumentService) -> LostResponseService:
        wrapper = LostResponseService(service)
        lost.append(wrapper)
        return wrapper

    response = env.post(env.app(wrap=wrap))
    assert_problem(response, 500, "INTERNAL_ERROR")
    assert "simulated" not in response.text
    committed = lost[0].committed[0]
    assert env.counts()["documents"] == 1

    retried = env.post(env.app())
    assert retried.status_code == 202
    assert retried.json()["document_id"] == str(committed.document_id)
    assert retried.json()["version_id"] == str(committed.version_id)
    assert retried.json()["job_id"] == str(committed.job_id)
    assert retried.headers["idempotent-replayed"] == "true"
    assert env.counts()["documents"] == 1
    assert env.counts()["versions"] == 1


def test_transaction_never_spans_object_io(env: Env) -> None:
    response = env.post(env.app())
    assert response.status_code == 202
    assert env.store.connections_at_put == [0]


# ---------------------------------------------------------------------------
# Response shape
# ---------------------------------------------------------------------------


def test_response_never_exposes_object_key_checksum_or_storage_details(env: Env) -> None:
    response = env.post(env.app())
    assert response.status_code == 202
    text_body = response.text
    stored_key = env.version_object_key(response.json()["version_id"])
    digest = hashlib.sha256(TEXT).hexdigest()
    assert set(response.json()) == ACCEPTED_KEYS
    for forbidden in (
        stored_key,
        digest,
        "originals",
        env.tenant,
        "sha256",
        "object_key",
        "s3",
        "bucket",
        "checksum",
    ):
        assert forbidden not in text_body, forbidden
    assert response.headers.get("location", "").startswith("/v1/documents/")


def test_mid_upload_client_disconnect_writes_nothing_and_removes_temp_files(env: Env) -> None:
    """ASGI-level disconnect: a partial multipart body, then http.disconnect (no Content-Length)."""
    app = env.app()
    head = (
        b"--dkmsTestBoundary\r\n"
        b'Content-Disposition: form-data; name="file"; filename="guide.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\n"
    )
    messages: list[dict[str, Any]] = [
        {"type": "http.request", "body": head + b"A" * 8192, "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    raw_headers = {
        "X-User-Id": factories.USER_ALICE,
        "X-Tenant-Id": env.tenant,
        "Idempotency-Key": KEY,
        "Content-Type": CONTENT_TYPE,
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/documents",
        "raw_path": b"/v1/documents",
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in raw_headers.items()],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))

    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 499
    assert env.counts() == {name: 0 for name in env.counts()}
    assert env.object_keys() == []
