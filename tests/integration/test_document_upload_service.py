"""MVP-012a: initial upload acceptance service on PostgreSQL (dkms_runtime) and HTTP S3 (moto).

Every test runs the real ``DocumentService`` against a throwaway migrated database through the
runtime role. Object IO goes through ``GuardedStore``, which records whether any database
connection was checked out while the object store was called (none may be).

Interleavings use threading.Event/Barrier, never sleeps. Lease expiry is simulated by an UPDATE
of ``upload_operations.lease_until`` (permitted to dkms_runtime) rather than by waiting 15 minutes.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

import factories
from dkms.adapters.db.models import (
    AuditEventRow,
    CollectionDocumentRow,
    CollectionRow,
    DocumentReferenceRow,
    DocumentRow,
    DocumentVersionRow,
    ProcessingJobRow,
    UploadOperationRow,
)
from dkms.adapters.db.repositories import (
    DocumentRepository,
    JobRepository,
    UploadOperationRepository,
)
from dkms.adapters.db.repositories.collections import lock_order
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import object_key_prefix_for_cleanup, original_object_key
from dkms.application.document_service import (
    CODE_COLLECTION_ARCHIVED,
    CODE_COLLECTION_NOT_FOUND,
    CODE_DOCUMENT_NOT_FOUND,
    CODE_IDEMPOTENCY_KEY_REUSED,
    CODE_INTERNAL_ERROR,
    CODE_STORAGE_UNAVAILABLE,
    CODE_UPLOAD_IN_PROGRESS,
    AcceptedUpload,
    DocumentService,
    ServiceHooks,
    UploadError,
)
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.config import Settings
from dkms.domain.documents import CreateDocumentCommand, ValidatedUpload
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.identity import IdentityContext, Role
from dkms.ports.object_store import (
    ObjectStore,
    StorageConflict,
    StorageUnavailable,
    StoredObject,
)

pytestmark = pytest.mark.integration

ENDPOINT_SCOPE = "POST /v1/documents"
KEY = "upload-key-0001"
PAYLOAD = b"Solicitud de permiso de construccion.\n"
RUNTIME_ROLE = "dkms_runtime"


def _driver_url(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class GuardedStore:
    """Delegates to the real S3 store. Records, per put, how many DB connections are checked out.

    ``fail_with`` makes the next puts raise (fault injection); the call is still recorded.
    """

    def __init__(self, inner: ObjectStore, pool: Any) -> None:
        self._inner = inner
        self._pool = pool
        self.put_calls: list[str] = []
        self.connections_at_put: list[int] = []
        self.fail_with: Exception | None = None

    def put_stream(
        self,
        key: str,
        stream: Any,
        *,
        size_bytes: int,
        sha256: str,
        content_type: str,
    ) -> StoredObject:
        self.put_calls.append(key)
        self.connections_at_put.append(int(self._pool.checkedout()))
        if self.fail_with is not None:
            raise self.fail_with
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
class Harness:
    engine: Engine
    owner_engine: Engine
    factory: sessionmaker[Session]
    inner_store: ObjectStore
    settings: Settings
    tmp_path: Path
    tenant: str
    guard: GuardedStore = field(init=False)
    alice: IdentityContext = field(init=False)
    bob: IdentityContext = field(init=False)

    def __post_init__(self) -> None:
        self.guard = GuardedStore(self.inner_store, self.engine.pool)
        self.alice = factories.make_identity(self.tenant, factories.USER_ALICE)
        self.bob = factories.make_identity(self.tenant, factories.USER_BOB)

    # -- building blocks -------------------------------------------------------

    def identity(
        self, *, user: str = factories.USER_ALICE, admin: bool = False, tenant: str | None = None
    ) -> IdentityContext:
        roles = frozenset({Role.DKMS_ADMIN.value}) if admin else frozenset()
        return factories.make_identity(tenant or self.tenant, user, roles)

    def upload(self, payload: bytes = PAYLOAD, name: str = "guide.txt") -> ValidatedUpload:
        import hashlib

        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        return ValidatedUpload(
            local_path=path,
            original_filename=name,
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            body_sha256=hashlib.sha256(payload).hexdigest(),
        )

    def command(self, **overrides: Any) -> CreateDocumentCommand:
        values: dict[str, Any] = {"collection_ids": ()}
        values.update(overrides)
        return factories.make_create_document_command(**values)

    def service(
        self,
        *,
        store: ObjectStore | None = None,
        hooks: ServiceHooks | None = None,
        lease_refresh_margin: timedelta | None = None,
    ) -> DocumentService:
        kwargs: dict[str, Any] = {"hooks": hooks}
        if lease_refresh_margin is not None:
            kwargs["lease_refresh_margin"] = lease_refresh_margin
        return DocumentService(self.factory, store or self.guard, self.settings, **kwargs)

    def accept(
        self,
        identity: IdentityContext | None = None,
        command: CreateDocumentCommand | None = None,
        upload: ValidatedUpload | None = None,
        key: str = KEY,
    ) -> AcceptedUpload:
        return self.service().accept_initial_upload(
            identity or self.alice,
            command or self.command(),
            upload or self.upload(),
            key,
        )

    def new_collection(
        self,
        owner: str = factories.USER_ALICE,
        *,
        status: str = "ACTIVE",
        tenant: str | None = None,
    ) -> UUID:
        collection_id = uuid4()
        with Session(self.engine) as session, session.begin():
            session.add(
                CollectionRow(
                    id=collection_id,
                    tenant_id=tenant or self.tenant,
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

    def expire_lease(self, key: str = KEY) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE upload_operations"
                    " SET lease_until = clock_timestamp() - interval '1 second'"
                    " WHERE tenant_id = :tenant AND idempotency_key = :key"
                ),
                {"tenant": self.tenant, "key": key},
            )

    def lease_expired(self, key: str = KEY) -> bool:
        return bool(
            self.scalar(
                "SELECT lease_until <= clock_timestamp() FROM upload_operations"
                " WHERE tenant_id = :t AND idempotency_key = :k",
                t=self.tenant,
                k=key,
            )
        )

    def scalar(self, sql: str, **params: Any) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(sql), params).scalar_one()

    def counts(self) -> dict[str, int]:
        tenant = self.tenant
        return {
            "documents": self.scalar(
                "SELECT count(*) FROM documents WHERE tenant_id = :t", t=tenant
            ),
            "versions": self.scalar(
                "SELECT count(*) FROM document_versions WHERE tenant_id = :t", t=tenant
            ),
            "references": self.scalar(
                "SELECT count(*) FROM document_references WHERE tenant_id = :t", t=tenant
            ),
            "memberships": self.scalar(
                "SELECT count(*) FROM collection_documents WHERE tenant_id = :t", t=tenant
            ),
            "jobs": self.scalar(
                "SELECT count(*) FROM processing_jobs WHERE tenant_id = :t", t=tenant
            ),
            "audit": self.scalar(
                "SELECT count(*) FROM audit_events WHERE tenant_id = :t", t=tenant
            ),
            "operations": self.scalar(
                "SELECT count(*) FROM upload_operations WHERE tenant_id = :t", t=tenant
            ),
        }

    def operation(self, key: str = KEY) -> UploadOperationRow:
        """The newest epoch of the key."""
        return self.epochs(key)[-1]

    def epochs(self, key: str = KEY) -> list[UploadOperationRow]:
        """Every epoch row of the key, oldest first (ADR-012 addendum)."""
        with Session(self.engine) as session:
            return list(
                session.scalars(
                    select(UploadOperationRow)
                    .where(
                        UploadOperationRow.tenant_id == self.tenant,
                        UploadOperationRow.idempotency_key == key,
                    )
                    .order_by(UploadOperationRow.key_epoch)
                ).all()
            )

    def expire_key(self, key: str = KEY) -> None:
        """Move the newest epoch's replay window into the past (schema owner, test fixture)."""
        with self.owner_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE upload_operations SET expires_at = now() - interval '1 second' "
                    "WHERE tenant_id = :t AND idempotency_key = :k "
                    "AND key_epoch = (SELECT max(key_epoch) FROM upload_operations "
                    "WHERE tenant_id = :t AND idempotency_key = :k)"
                ),
                {"t": self.tenant, "k": key},
            )

    def objects_under_tenant(self) -> list[StoredObject]:
        return list(
            self.inner_store.iter_objects(
                object_key_prefix_for_cleanup(self.tenant),
                older_than=datetime.now(UTC) + timedelta(days=1),
            )
        )


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_driver_url(migrated_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def owner_engine(migrated_db: Any) -> Iterator[Engine]:
    """Schema owner. Used only to simulate an out-of-band ownership change (a test fixture)."""
    eng = create_engine(migrated_db.migrator_sqlalchemy_url)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def h(
    engine: Engine,
    owner_engine: Engine,
    s3_store: ObjectStore,
    s3_test_settings: Settings,
    tmp_path: Path,
) -> Harness:
    return Harness(
        engine=engine,
        owner_engine=owner_engine,
        factory=build_sessionmaker(engine),
        inner_store=s3_store,
        settings=s3_test_settings,
        tmp_path=tmp_path,
        tenant=f"tenant-{uuid4().hex[:12]}",
    )


def _run_in_thread(fn: Callable[[], Any]) -> tuple[threading.Thread, dict[str, Any]]:
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # captured for the asserting thread
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


# ---------------------------------------------------------------------------
# Happy path and the persisted shape
# ---------------------------------------------------------------------------


def test_runtime_role_is_used(h: Harness) -> None:
    assert h.scalar("SELECT current_user") == RUNTIME_ROLE
    assert h.scalar("SELECT usesuper FROM pg_user WHERE usename = current_user") is False


def test_valid_upload_persists_one_document_version_job_membership_and_audit(h: Harness) -> None:
    upload = h.upload()
    collection = h.new_collection()
    command = h.command(collection_ids=(collection,))

    result = h.service().accept_initial_upload(h.alice, command, upload, KEY)

    assert result.replayed is False
    assert result.status_code == 202
    assert result.version_number == 1
    assert result.index_status == "QUEUED"
    assert h.guard.connections_at_put == [0], "no DB connection may be open during object IO"

    op = h.operation()
    assert op.status == "COMMITTED"
    assert op.request_hash is not None and len(op.request_hash) == 64
    assert op.document_id == result.document_id
    assert op.version_id == result.version_id
    key = original_object_key(h.tenant, result.document_id, result.version_id)
    assert op.object_key == key

    with Session(h.engine) as session:
        doc = session.get(DocumentRow, result.document_id)
        assert doc is not None
        assert doc.tenant_id == h.tenant
        assert doc.owner_user_id == factories.USER_ALICE
        assert doc.title == command.title
        assert doc.description == command.description
        assert doc.doc_type == command.doc_type
        assert doc.language == "es"
        assert doc.visibility == "PRIVATE"
        assert doc.lifecycle_status == "ACTIVE"
        assert doc.current_version_id == result.version_id
        assert doc.search_version_id is None
        assert doc.row_revision == 2
        assert doc.metadata_json == {"department": "Planning"}

        version = session.get(DocumentVersionRow, result.version_id)
        assert version is not None
        assert version.document_id == result.document_id
        assert version.version_number == 1
        assert version.index_status == "QUEUED"
        assert version.object_key == key
        assert version.sha256 == upload.sha256
        assert version.size_bytes == upload.size_bytes
        assert version.mime_type == "text/plain"
        assert version.original_filename == "guide.txt"
        assert version.source_client == "geopermit"
        assert version.created_by == factories.USER_ALICE
        assert version.active_index_generation_id is None

        refs = session.query(DocumentReferenceRow).filter_by(document_id=result.document_id).all()
        assert [(r.ref_type, r.ref_id, r.relation_kind) for r in refs] == [
            ("PROCESS_DEFINITION", "BUILDING_PERMIT", "RELATED")
        ]

        members = (
            session.query(CollectionDocumentRow).filter_by(document_id=result.document_id).all()
        )
        assert [(m.collection_id, m.added_by) for m in members] == [
            (collection, factories.USER_ALICE)
        ]

        job = session.get(ProcessingJobRow, result.job_id)
        assert job is not None
        assert job.kind == "INDEX_VERSION"
        assert job.status == "PENDING"
        assert job.document_id == result.document_id
        assert job.document_version_id == result.version_id
        assert job.pipeline_fingerprint == compute_pipeline_fingerprint(h.settings)
        assert job.run_key == op.id
        assert job.step is None
        assert job.attempts == 0
        assert job.max_attempts == h.settings.worker_max_attempts
        assert job.claim_generation == 0
        assert job.lease_owner is None and job.lease_until is None

        audit = session.query(AuditEventRow).filter_by(document_id=result.document_id).all()
        assert len(audit) == 1
        assert audit[0].action == "DOCUMENT_CREATED"
        assert audit[0].outcome == "SUCCESS"
        assert audit[0].actor_user_id == factories.USER_ALICE
        assert audit[0].request_id == factories.REQUEST_ID
        assert audit[0].document_version_id == result.version_id
        assert audit[0].metadata_json == {
            "version_id": str(result.version_id),
            "job_id": str(result.job_id),
            "collection_count": 1,
        }

    assert op.result_status == 202
    assert op.result_body == {
        "document_id": str(result.document_id),
        "version_id": str(result.version_id),
        "version_number": 1,
        "job_id": str(result.job_id),
        "index_status": "QUEUED",
        "links": {
            "document": f"/v1/documents/{result.document_id}",
            "processing": f"/v1/documents/{result.document_id}/processing",
        },
    }

    stored = h.inner_store.stat(key)
    assert stored.checksum_sha256 == upload.sha256
    assert stored.size_bytes == upload.size_bytes
    with h.inner_store.open_stream(key) as stream:
        assert stream.read(len(PAYLOAD)) == PAYLOAD


def test_counts_after_success_are_one_of_each(h: Harness) -> None:
    h.accept()
    assert h.counts() == {
        "documents": 1,
        "versions": 1,
        "references": 1,
        "memberships": 0,
        "jobs": 1,
        "audit": 1,
        "operations": 1,
    }


# ---------------------------------------------------------------------------
# Failure containment
# ---------------------------------------------------------------------------


def test_storage_unavailable_commits_no_metadata_and_leaves_operation_in_progress(
    h: Harness,
) -> None:
    h.guard.fail_with = StorageUnavailable("object storage is unavailable")
    with pytest.raises(UploadError) as raised:
        h.accept()

    assert raised.value.code == CODE_STORAGE_UNAVAILABLE
    assert raised.value.status == 503
    assert h.counts() == {
        "documents": 0,
        "versions": 0,
        "references": 0,
        "memberships": 0,
        "jobs": 0,
        "audit": 0,
        "operations": 1,
    }
    op = h.operation()
    assert op.status == "IN_PROGRESS"
    assert op.result_body is None
    assert h.lease_expired(), "a failed request releases its reservation"


def test_db_failure_after_put_leaves_object_and_in_progress_operation_then_retry_reuses_ids(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = h.upload()

    def boom(self: JobRepository, **kwargs: Any) -> None:
        raise RuntimeError("injected database failure")

    with monkeypatch.context() as patch:
        patch.setattr(JobRepository, "insert_pending_index_job", boom)
        with pytest.raises(RuntimeError, match="injected database failure"):
            h.service().accept_initial_upload(h.alice, h.command(), upload, KEY)

    assert h.counts()["documents"] == 0
    assert h.counts()["versions"] == 0
    assert h.counts()["jobs"] == 0
    assert h.counts()["audit"] == 0
    op = h.operation()
    assert op.status == "IN_PROGRESS"
    assert h.inner_store.stat(op.object_key).size_bytes == upload.size_bytes

    assert h.lease_expired(), "the failed final transaction released the reservation"
    result = h.accept(upload=upload)

    assert result.replayed is False
    assert result.document_id == op.document_id
    assert result.version_id == op.version_id
    assert h.operation().status == "COMMITTED"
    assert h.counts()["documents"] == 1
    assert h.counts()["versions"] == 1
    assert h.counts()["jobs"] == 1
    assert len(h.guard.put_calls) == 2
    assert set(h.guard.put_calls) == {op.object_key}
    assert len(h.objects_under_tenant()) == 1


def test_storage_failure_then_immediate_retry_takes_over_with_same_ids(h: Harness) -> None:
    h.guard.fail_with = StorageUnavailable("object storage is unavailable")
    with pytest.raises(UploadError):
        h.accept()
    first = h.operation()

    h.guard.fail_with = None
    result = h.accept()

    assert result.document_id == first.document_id
    assert result.version_id == first.version_id
    op = h.operation()
    assert op.id == first.id
    assert op.object_key == first.object_key
    assert op.status == "COMMITTED"
    assert h.counts()["documents"] == 1


def test_live_in_progress_reservation_returns_409_with_retry_after_and_no_object_write(
    h: Harness,
) -> None:
    reserved, release = threading.Event(), threading.Event()

    def pause() -> None:
        reserved.set()
        assert release.wait(timeout=60)

    winner_thread, winner_box = _run_in_thread(
        lambda: h.service(hooks=ServiceHooks(after_reserve=pause)).accept_initial_upload(
            h.alice, h.command(), h.upload(), KEY
        )
    )
    assert reserved.wait(timeout=60)
    puts_before = len(h.guard.put_calls)

    with pytest.raises(UploadError) as raised:
        h.accept()

    assert raised.value.code == CODE_UPLOAD_IN_PROGRESS
    assert raised.value.status == 409
    retry_after = int(raised.value.headers["Retry-After"])
    assert 1 <= retry_after <= 15 * 60
    assert len(h.guard.put_calls) == puts_before
    assert not h.lease_expired(), "a rejected concurrent request must not release the winner"

    release.set()
    winner_thread.join(timeout=120)
    assert "error" not in winner_box, winner_box.get("error")
    assert h.counts()["documents"] == 1


def test_lease_refresh_path_commits_under_the_refreshed_token(h: Harness) -> None:
    # A margin larger than the lease forces the refresh branch on every call.
    service = h.service(lease_refresh_margin=timedelta(hours=1))
    result = service.accept_initial_upload(h.alice, h.command(), h.upload(), KEY)

    assert result.replayed is False
    assert h.operation().status == "COMMITTED"
    assert h.counts()["documents"] == 1


def test_failure_after_lease_refresh_releases_the_refreshed_reservation(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refresh issues a new token. A failure after it must release under that token, or the
    # compare-and-set release matches nothing and the retry below is rejected as in progress.
    service = h.service(lease_refresh_margin=timedelta(hours=1))
    original_finalize = DocumentService._finalize
    calls = 0

    def fail_once(self: DocumentService, *args: Any, **kwargs: Any) -> AcceptedUpload:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected finalize failure")
        return original_finalize(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(DocumentService, "_finalize", fail_once)
        with pytest.raises(RuntimeError, match="injected finalize failure"):
            service.accept_initial_upload(h.alice, h.command(), h.upload(), KEY)

    assert calls == 1
    assert h.lease_expired(), "the failed request released its refreshed reservation"
    assert h.counts()["documents"] == 0

    retry = service.accept_initial_upload(h.alice, h.command(), h.upload(), KEY)

    assert retry.replayed is False
    assert h.operation().status == "COMMITTED"
    assert h.counts()["documents"] == 1


# ---------------------------------------------------------------------------
# Idempotent replay and conflicts
# ---------------------------------------------------------------------------


def test_same_key_same_request_after_commit_replays_without_touching_storage(h: Harness) -> None:
    upload = h.upload()
    command = h.command()
    first = h.accept(command=command, upload=upload)
    before = h.counts()
    puts_before = len(h.guard.put_calls)

    failing = GuardedStore(h.inner_store, h.engine.pool)
    failing.fail_with = StorageUnavailable("must not be called on replay")
    replay = h.service(store=failing).accept_initial_upload(h.alice, command, upload, KEY)

    assert failing.put_calls == []
    assert len(h.guard.put_calls) == puts_before
    assert replay.replayed is True
    assert replay.status_code == 202
    assert (replay.document_id, replay.version_id, replay.job_id) == (
        first.document_id,
        first.version_id,
        first.job_id,
    )
    assert h.counts() == before


def test_same_key_with_different_file_or_metadata_is_rejected_with_409(h: Harness) -> None:
    command = h.command()
    h.accept(command=command)
    before = h.counts()
    puts_before = len(h.guard.put_calls)

    changed_bytes = h.upload(payload=b"different original bytes\n")
    variants: list[tuple[CreateDocumentCommand, ValidatedUpload]] = [
        (command, changed_bytes),
        (h.command(metadata={"department": "Works"}), h.upload()),
        (h.command(description="another description"), h.upload()),
        (h.command(title="Other title"), h.upload()),
    ]
    for changed_command, changed_upload in variants:
        with pytest.raises(UploadError) as raised:
            h.accept(command=changed_command, upload=changed_upload)
        assert raised.value.code == CODE_IDEMPOTENCY_KEY_REUSED
        assert raised.value.status == 409

    assert len(h.guard.put_calls) == puts_before
    assert h.counts() == before


def test_replay_by_a_user_who_lost_document_access_gets_uniform_404(
    h: Harness, owner_engine: Engine
) -> None:
    command = h.command()
    upload = h.upload()
    first = h.accept(command=command, upload=upload)
    # Simulated out-of-band ownership transfer (the runtime role cannot change owner_user_id).
    with owner_engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET owner_user_id = 'user-someone-else' WHERE id = :id"),
            {"id": first.document_id},
        )

    with pytest.raises(UploadError) as raised:
        h.accept(command=command, upload=upload)

    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND
    assert raised.value.status == 404
    assert h.counts()["documents"] == 1


def test_same_key_in_two_tenants_does_not_collide(h: Harness) -> None:
    other_tenant = f"tenant-{uuid4().hex[:12]}"
    first = h.accept()
    other = DocumentService(h.factory, h.guard, h.settings).accept_initial_upload(
        h.identity(tenant=other_tenant), h.command(), h.upload(), KEY
    )

    assert other.replayed is False
    assert other.document_id != first.document_id
    assert other.version_id != first.version_id
    scoped = h.scalar(
        "SELECT count(*) FROM upload_operations"
        " WHERE idempotency_key = :k AND tenant_id IN (:a, :b)",
        k=KEY,
        a=h.tenant,
        b=other_tenant,
    )
    assert scoped == 2
    assert h.scalar("SELECT count(*) FROM documents WHERE tenant_id = :t", t=other_tenant) == 1
    assert h.counts()["documents"] == 1


# ---------------------------------------------------------------------------
# Concurrency (barriers and events, no sleeps)
# ---------------------------------------------------------------------------


def test_concurrent_same_key_requests_produce_exactly_one_document(h: Harness) -> None:
    upload = h.upload()
    command = h.command()
    barrier = threading.Barrier(2)

    def attempt() -> AcceptedUpload:
        barrier.wait(timeout=30)
        return h.service().accept_initial_upload(h.alice, command, upload, KEY)

    threads = [_run_in_thread(attempt) for _ in range(2)]
    outcomes: list[AcceptedUpload | UploadError] = []
    for thread, box in threads:
        thread.join(timeout=120)
        assert not thread.is_alive()
        if "error" in box:
            assert isinstance(box["error"], UploadError), box["error"]
            outcomes.append(box["error"])
        else:
            outcomes.append(box["result"])

    successes = [o for o in outcomes if isinstance(o, AcceptedUpload)]
    failures = [o for o in outcomes if isinstance(o, UploadError)]
    assert successes, "at least one request must be accepted"
    assert all(f.code == CODE_UPLOAD_IN_PROGRESS and f.status == 409 for f in failures)
    assert len({(s.document_id, s.version_id, s.job_id) for s in successes}) == 1
    assert h.counts()["documents"] == 1
    assert h.counts()["versions"] == 1
    assert h.counts()["jobs"] == 1
    assert h.counts()["audit"] == 1


def test_stale_reservation_cannot_publish_after_takeover(h: Harness) -> None:
    """A reserved, paused request A loses its lease; B takes over and pauses before its PUT.

    When A resumes, its PUT is an identical no-op but its final transaction fences on the
    takeover token and must refuse with UPLOAD_IN_PROGRESS. B then commits alone.
    """
    upload = h.upload()
    command = h.command()
    a_reserved, b_taken = threading.Event(), threading.Event()
    release_a, release_b = threading.Event(), threading.Event()

    def pause_a() -> None:
        a_reserved.set()
        assert release_a.wait(timeout=60)

    def pause_b() -> None:
        b_taken.set()
        assert release_b.wait(timeout=60)

    a_thread, a_box = _run_in_thread(
        lambda: h.service(hooks=ServiceHooks(after_reserve=pause_a)).accept_initial_upload(
            h.alice, command, upload, KEY
        )
    )
    assert a_reserved.wait(timeout=60)
    h.expire_lease()

    b_thread, b_box = _run_in_thread(
        lambda: h.service(hooks=ServiceHooks(after_reserve=pause_b)).accept_initial_upload(
            h.alice, command, upload, KEY
        )
    )
    assert b_taken.wait(timeout=60)

    release_a.set()
    a_thread.join(timeout=120)
    assert not a_thread.is_alive()
    assert isinstance(a_box.get("error"), UploadError)
    assert a_box["error"].code == CODE_UPLOAD_IN_PROGRESS
    assert h.counts()["documents"] == 0, "the fenced request must not publish anything"
    assert not h.lease_expired(), "a fence loss must leave the new owner's lease untouched"

    release_b.set()
    b_thread.join(timeout=120)
    assert not b_thread.is_alive()
    assert "error" not in b_box, b_box.get("error")
    winner: AcceptedUpload = b_box["result"]
    assert winner.replayed is False
    assert h.counts()["documents"] == 1
    assert h.counts()["versions"] == 1
    assert h.counts()["jobs"] == 1


def test_request_that_finds_commit_by_another_worker_replays_its_result(h: Harness) -> None:
    """A reserved request whose lease is taken over and COMMITTED by B returns B's IDs."""
    upload = h.upload()
    command = h.command()
    a_reserved = threading.Event()
    release_a = threading.Event()

    def pause_a() -> None:
        a_reserved.set()
        assert release_a.wait(timeout=60)

    a_thread, a_box = _run_in_thread(
        lambda: h.service(hooks=ServiceHooks(after_reserve=pause_a)).accept_initial_upload(
            h.alice, command, upload, KEY
        )
    )
    assert a_reserved.wait(timeout=60)
    h.expire_lease()
    winner = h.service().accept_initial_upload(h.alice, command, upload, KEY)

    release_a.set()
    a_thread.join(timeout=120)
    assert not a_thread.is_alive()
    assert "error" not in a_box, a_box.get("error")
    loser: AcceptedUpload = a_box["result"]
    assert loser.replayed is True
    assert (loser.document_id, loser.version_id, loser.job_id) == (
        winner.document_id,
        winner.version_id,
        winner.job_id,
    )
    assert h.counts()["documents"] == 1


# ---------------------------------------------------------------------------
# Collections: pre-authorization, uniform errors, archive and admin rules
# ---------------------------------------------------------------------------


def test_mixed_collection_list_creates_nothing_and_missing_or_foreign_bodies_are_identical(
    h: Harness,
) -> None:
    owned = h.new_collection(factories.USER_ALICE)
    foreign = h.new_collection(factories.USER_BOB)
    missing = uuid4()
    puts_before = len(h.guard.put_calls)

    raised: list[UploadError] = []
    for index, collection_ids in enumerate([(owned, foreign), (owned, missing)]):
        with pytest.raises(UploadError) as error:
            h.accept(
                command=h.command(collection_ids=collection_ids),
                key=f"mixed-key-{index}",
            )
        raised.append(error.value)

    assert [(e.code, e.status, e.detail) for e in raised] == [
        (CODE_COLLECTION_NOT_FOUND, 404, raised[0].detail),
        (CODE_COLLECTION_NOT_FOUND, 404, raised[0].detail),
    ]
    assert raised[0].headers == raised[1].headers == {}
    assert h.counts() == {
        "documents": 0,
        "versions": 0,
        "references": 0,
        "memberships": 0,
        "jobs": 0,
        "audit": 0,
        "operations": 0,
    }
    assert len(h.guard.put_calls) == puts_before
    assert h.objects_under_tenant() == []


def test_archived_owned_collection_is_409_and_creates_nothing(h: Harness) -> None:
    archived = h.new_collection(factories.USER_ALICE, status="ARCHIVED")

    with pytest.raises(UploadError) as raised:
        h.accept(command=h.command(collection_ids=(archived,)))

    assert raised.value.code == CODE_COLLECTION_ARCHIVED
    assert raised.value.status == 409
    assert h.counts()["operations"] == 0
    assert h.counts()["documents"] == 0


def test_admin_attaches_other_users_collection_in_own_tenant_but_not_other_tenant(
    h: Harness,
) -> None:
    bobs = h.new_collection(factories.USER_BOB)
    admin = h.identity(user=factories.USER_ADMIN, admin=True)

    result = h.accept(identity=admin, command=h.command(collection_ids=(bobs,)))

    members = h.scalar(
        "SELECT count(*) FROM collection_documents WHERE document_id = :d AND collection_id = :c",
        d=result.document_id,
        c=bobs,
    )
    assert members == 1

    outsider_tenant = f"tenant-{uuid4().hex[:12]}"
    outsider = h.identity(user=factories.USER_ADMIN, admin=True, tenant=outsider_tenant)
    with pytest.raises(UploadError) as raised:
        DocumentService(h.factory, h.guard, h.settings).accept_initial_upload(
            outsider, h.command(collection_ids=(bobs,)), h.upload(), "outsider-key"
        )
    assert raised.value.code == CODE_COLLECTION_NOT_FOUND
    assert (
        h.scalar("SELECT count(*) FROM upload_operations WHERE tenant_id = :t", t=outsider_tenant)
        == 0
    )


def test_two_owned_collections_are_locked_in_ascending_id_order_after_the_operation_row(
    h: Harness,
) -> None:
    first = h.new_collection(factories.USER_ALICE)
    second = h.new_collection(factories.USER_ALICE)
    statements: list[str] = []

    def record(
        conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool
    ) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(h.engine, "before_cursor_execute", record)
    try:
        h.accept(command=h.command(collection_ids=(second, first)))
    finally:
        event.remove(h.engine, "before_cursor_execute", record)

    upload_lock = [
        i for i, s in enumerate(statements) if "FROM upload_operations" in s and "FOR UPDATE" in s
    ]
    collection_lock = [
        i for i, s in enumerate(statements) if "FROM collections" in s and "FOR UPDATE" in s
    ]
    assert upload_lock and collection_lock
    assert upload_lock[0] < collection_lock[0]
    assert "ORDER BY collections.id" in statements[collection_lock[0]]


def test_collection_archived_after_precheck_is_rejected_by_the_final_transaction(
    h: Harness,
) -> None:
    """The pre-check passes, then the collection is archived before the final transaction.

    The final transaction locks and re-checks the collection, so it refuses with 409 and commits
    no metadata. The reservation stays IN_PROGRESS.
    """
    collection = h.new_collection(factories.USER_ALICE)

    def archive_after_reserve() -> None:
        with h.engine.begin() as conn:
            conn.execute(
                text("UPDATE collections SET lifecycle_status = 'ARCHIVED' WHERE id = :id"),
                {"id": collection},
            )

    service = h.service(hooks=ServiceHooks(after_reserve=archive_after_reserve))
    with pytest.raises(UploadError) as raised:
        service.accept_initial_upload(
            h.alice, h.command(collection_ids=(collection,)), h.upload(), KEY
        )

    assert raised.value.code == CODE_COLLECTION_ARCHIVED
    assert raised.value.status == 409
    assert h.counts()["documents"] == 0
    assert h.operation().status == "IN_PROGRESS"


# ---------------------------------------------------------------------------
# Review fixes: release on failure, error mapping, precedence, isolation, ordering
# ---------------------------------------------------------------------------


def test_release_failure_never_masks_the_original_error(
    h: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    h.guard.fail_with = StorageUnavailable("object storage is unavailable")

    def broken_release(self: UploadOperationRepository, **kwargs: Any) -> bool:
        raise RuntimeError("release broke")

    with caplog.at_level(logging.ERROR), monkeypatch.context() as patch:
        patch.setattr(UploadOperationRepository, "release_lease", broken_release)
        with pytest.raises(UploadError) as raised:
            h.accept()

    assert raised.value.code == CODE_STORAGE_UNAVAILABLE
    assert raised.value.status == 503
    assert "could not release reservation" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "release broke" not in caplog.text


def test_storage_conflict_is_internal_error_logged_by_operation_id_and_released(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    h.guard.fail_with = StorageConflict("an object with different content already exists")
    with caplog.at_level(logging.ERROR), pytest.raises(UploadError) as raised:
        h.accept()

    assert raised.value.code == CODE_INTERNAL_ERROR
    assert raised.value.status == 500
    op = h.operation()
    assert str(op.id) in caplog.text
    assert KEY not in caplog.text, "logs carry the operation ID, never the idempotency key"
    assert h.lease_expired()

    h.guard.fail_with = None
    retry = h.accept()
    assert retry.document_id == op.document_id
    assert retry.version_id == op.version_id


def test_unreadable_source_file_is_internal_error_and_retry_reuses_ids(h: Harness) -> None:
    upload = h.upload()
    missing = replace(upload, local_path=h.tmp_path / "does-not-exist.bin")

    with pytest.raises(UploadError) as raised:
        h.accept(upload=missing)

    assert raised.value.code == CODE_INTERNAL_ERROR
    assert raised.value.status == 500
    first = h.operation()
    assert h.lease_expired()
    assert h.counts()["documents"] == 0

    result = h.accept(upload=upload)
    assert result.document_id == first.document_id
    assert result.version_id == first.version_id


def test_key_reuse_is_reported_before_missing_collections(h: Harness) -> None:
    h.accept(command=h.command())
    before = h.counts()

    with pytest.raises(UploadError) as raised:
        h.accept(command=h.command(collection_ids=(uuid4(),), title="A different request"))

    assert raised.value.code == CODE_IDEMPOTENCY_KEY_REUSED
    assert raised.value.status == 409
    assert h.counts() == before


def test_committed_replay_with_different_collections_is_key_reuse_not_archived_check(
    h: Harness,
) -> None:
    collection = h.new_collection(factories.USER_ALICE)
    first = h.accept(command=h.command(collection_ids=(collection,)))
    with h.engine.begin() as conn:
        conn.execute(
            text("UPDATE collections SET lifecycle_status = 'ARCHIVED' WHERE id = :id"),
            {"id": collection},
        )

    # Same key, same body: a replay even though the collection is now archived.
    replay = h.accept(command=h.command(collection_ids=(collection,)))
    assert replay.replayed is True
    assert replay.document_id == first.document_id

    # Same key, different body: key reuse wins over the archived collection.
    with pytest.raises(UploadError) as raised:
        h.accept(command=h.command(collection_ids=(collection,), title="Changed"))
    assert raised.value.code == CODE_IDEMPOTENCY_KEY_REUSED


def test_set_current_version_keeps_loaded_objects_consistent(h: Harness) -> None:
    document_id, version_id = uuid4(), uuid4()
    with h.factory() as session, session.begin():
        docs = DocumentRepository(session)
        docs.insert_document(
            document_id=document_id,
            tenant_id=h.tenant,
            owner_user_id=factories.USER_ALICE,
            title="Identity map check",
            description=None,
            doc_type=None,
            language="en",
            metadata={},
            visibility="PRIVATE",
            created_by=factories.USER_ALICE,
        )
        docs.insert_version(
            version_id=version_id,
            tenant_id=h.tenant,
            document_id=document_id,
            version_number=1,
            object_key=original_object_key(h.tenant, document_id, version_id),
            sha256="a" * 64,
            size_bytes=1,
            mime_type="text/plain",
            original_filename="a.txt",
            source_client=None,
            index_status="QUEUED",
            created_by=factories.USER_ALICE,
        )
        loaded = session.get(DocumentRow, document_id)
        assert loaded is not None and loaded.current_version_id is None
        docs.set_current_version(tenant_id=h.tenant, document_id=document_id, version_id=version_id)
        # Same session, no refresh: the already-loaded object must reflect the UPDATE.
        assert loaded.current_version_id == version_id
        assert loaded.row_revision == 2


def test_service_sessions_run_at_read_committed(h: Harness) -> None:
    """Reservation correctness relies on READ COMMITTED (a fresh snapshot per statement)."""
    with h.factory() as session, session.begin():
        assert session.execute(text("SHOW transaction_isolation")).scalar_one() == "read committed"


def test_insert_that_loses_the_race_is_retried_once(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conflicting insert reports no row; the next round reads the newest epoch and proceeds."""
    real = UploadOperationRepository.insert_reservation
    calls = {"count": 0}

    def lost_once(self: UploadOperationRepository, **kwargs: Any) -> Any:
        calls["count"] += 1
        return None if calls["count"] == 1 else real(self, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(UploadOperationRepository, "insert_reservation", lost_once)
        result = h.accept()

    assert calls["count"] == 2
    assert result.replayed is False
    assert h.counts()["documents"] == 1


def test_insert_that_always_loses_is_internal_error_and_creates_nothing(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def always_lost(self: UploadOperationRepository, **kwargs: Any) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(UploadOperationRepository, "insert_reservation", always_lost)
        with pytest.raises(UploadError) as raised:
            h.accept()

    assert raised.value.code == CODE_INTERNAL_ERROR
    assert raised.value.status == 500
    assert h.counts()["operations"] == 0
    assert h.counts()["documents"] == 0
    assert h.guard.put_calls == []


def test_postgres_uuid_order_matches_python_uuid_order(h: Harness) -> None:
    """Lock order is UUID value order; PostgreSQL uuid ordering must agree with Python's."""
    ids = [
        UUID("ffffffff-0000-4000-8000-000000000000"),
        UUID("0000000F-0000-4000-8000-00000000000A"),
        UUID("00000010-0000-4000-8000-000000000000"),
        UUID("0ffffff0-0000-4000-8000-000000000000"),
    ] + [uuid4() for _ in range(20)]
    with h.engine.connect() as conn:
        pg_order = conn.execute(
            text("SELECT array_agg(u ORDER BY u) FROM unnest(CAST(:ids AS uuid[])) AS u"),
            {"ids": [str(i) for i in ids]},
        ).scalar_one()
    assert [str(u) for u in pg_order] == [str(u) for u in lock_order(ids)]


def test_preprocessing_hash_is_unchanged_by_the_move() -> None:
    assert preprocessing_hash() == (
        "905f26d4d2c43c4a915ad8a52f03eb68938e9c32944f722752084b60beb1bbd9"
    )


# ---------------------------------------------------------------------------
# S11-013c: Content-Digest check in the insert-first step, replay window, N-way race
# ---------------------------------------------------------------------------


def _sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def test_content_digest_match_replays_without_touching_storage(h: Harness) -> None:
    upload = h.upload()
    first = h.service().accept_initial_upload(
        h.alice, h.command(), upload, KEY, claimed_sha256=upload.body_sha256
    )
    puts_before = len(h.guard.put_calls)

    replay = h.service().accept_initial_upload(
        h.alice, h.command(), upload, KEY, claimed_sha256=upload.body_sha256
    )

    assert replay.replayed is True
    assert replay.document_id == first.document_id
    assert replay.version_id == first.version_id
    assert len(h.guard.put_calls) == puts_before
    assert h.counts()["documents"] == 1


def test_content_digest_mismatch_on_replay_is_key_reused_and_writes_nothing(h: Harness) -> None:
    upload = h.upload()
    h.accept(upload=upload)
    before = h.counts()

    with pytest.raises(UploadError) as raised:
        h.service().accept_initial_upload(
            h.alice, h.command(), upload, KEY, claimed_sha256=_sha256_hex(b"another file")
        )

    assert raised.value.code == CODE_IDEMPOTENCY_KEY_REUSED
    assert raised.value.status == 409
    assert h.counts() == before


def test_content_digest_mismatch_on_a_fresh_request_is_422_and_leaves_no_row(h: Harness) -> None:
    upload = h.upload()

    with pytest.raises(UploadError) as raised:
        h.service().accept_initial_upload(
            h.alice, h.command(), upload, KEY, claimed_sha256=_sha256_hex(b"another file")
        )

    assert raised.value.code == "VALIDATION_ERROR"
    assert raised.value.status == 422
    assert h.counts()["operations"] == 0
    assert h.guard.put_calls == []
    assert h.objects_under_tenant() == []
    # No row was left behind, so the same key with the right digest is a fresh success.
    accepted = h.service().accept_initial_upload(
        h.alice, h.command(), upload, KEY, claimed_sha256=upload.body_sha256
    )
    assert accepted.replayed is False


def test_new_reservation_records_the_file_digest_and_the_configured_replay_window(
    h: Harness,
) -> None:
    upload = h.upload()
    h.accept(upload=upload)
    row = h.operation()

    assert row.content_sha256 == upload.sha256
    assert row.request_body_sha256 == upload.body_sha256
    assert row.key_epoch == 1
    window = row.expires_at - row.created_at
    assert timedelta(hours=47, minutes=59) < window <= timedelta(hours=48, minutes=1)

    short = h.settings.model_copy(update={"idempotency_ttl_hours": 2})
    other_key = "ttl-two-hours-0001"
    DocumentService(h.factory, h.guard, short).accept_initial_upload(
        h.alice, h.command(), h.upload(), other_key
    )
    short_row = h.operation(other_key)
    short_window = short_row.expires_at - short_row.created_at
    assert timedelta(hours=1, minutes=59) < short_window <= timedelta(hours=2, minutes=1)


def test_eight_parallel_same_key_same_payload_produce_one_object_and_one_version(
    h: Harness,
) -> None:
    upload = h.upload()
    command = h.command()
    parties = 8
    barrier = threading.Barrier(parties)

    def attempt() -> AcceptedUpload:
        barrier.wait(timeout=30)
        return h.service().accept_initial_upload(h.alice, command, upload, KEY)

    threads = [_run_in_thread(attempt) for _ in range(parties)]
    outcomes: list[AcceptedUpload | UploadError] = []
    for thread, box in threads:
        thread.join(timeout=120)
        assert not thread.is_alive()
        if "error" in box:
            assert isinstance(box["error"], UploadError), box["error"]
            outcomes.append(box["error"])
        else:
            outcomes.append(box["result"])

    successes = [o for o in outcomes if isinstance(o, AcceptedUpload)]
    failures = [o for o in outcomes if isinstance(o, UploadError)]
    assert successes, "at least one request must be accepted"
    assert len(successes) + len(failures) == parties
    assert all(f.code == CODE_UPLOAD_IN_PROGRESS and f.status == 409 for f in failures)
    assert len({(s.document_id, s.version_id, s.job_id) for s in successes}) == 1
    assert sum(1 for s in successes if not s.replayed) == 1, "exactly one fresh acceptance"
    assert len(h.guard.put_calls) == 1, "exactly one object write"
    assert len(h.objects_under_tenant()) == 1
    assert h.counts()["documents"] == 1
    assert h.counts()["versions"] == 1
    assert h.counts()["jobs"] == 1
    assert h.counts()["audit"] == 1


# ---------------------------------------------------------------------------
# S11-013c: key epochs (ADR-012 addendum). An expired key starts a new epoch; history is kept.
# ---------------------------------------------------------------------------


def _abandoned_audit_count(h: Harness) -> int:
    return h.scalar(
        "SELECT count(*) FROM audit_events WHERE tenant_id = :t AND action = 'UPLOAD_ABANDONED'",
        t=h.tenant,
    )


def _leave_in_progress_row(h: Harness) -> None:
    """A failed object write releases the lease: the row stays IN_PROGRESS with an expired lease."""
    h.guard.fail_with = StorageUnavailable("object storage is unavailable")
    try:
        with pytest.raises(UploadError) as raised:
            h.accept()
        assert raised.value.code == CODE_STORAGE_UNAVAILABLE
    finally:
        h.guard.fail_with = None


def test_live_committed_key_replays_epoch_one_without_a_new_object(h: Harness) -> None:
    upload = h.upload()
    first = h.accept(upload=upload)
    puts_before = len(h.guard.put_calls)

    replay = h.accept(upload=upload)

    assert replay.replayed is True
    assert replay.document_id == first.document_id
    assert replay.version_id == first.version_id
    assert len(h.guard.put_calls) == puts_before
    assert [row.key_epoch for row in h.epochs()] == [1]
    assert h.counts()["documents"] == 1


def test_expired_committed_key_starts_epoch_two_and_a_new_document(h: Harness) -> None:
    first = h.accept(upload=h.upload(PAYLOAD))
    h.expire_key()

    second = h.accept(upload=h.upload(b"Una segunda solicitud, bajo la misma clave.\n"))

    assert second.replayed is False
    assert second.document_id != first.document_id
    rows = h.epochs()
    assert [row.key_epoch for row in rows] == [1, 2]
    assert [row.status for row in rows] == ["COMMITTED", "COMMITTED"]
    assert rows[0].result_body is not None, "the epoch 1 history keeps its stored result"
    assert h.counts()["documents"] == 2
    assert h.counts()["versions"] == 2
    assert h.counts()["jobs"] == 2
    assert len(h.guard.put_calls) == 2


def test_expired_in_progress_key_is_abandoned_and_epoch_two_succeeds(h: Harness) -> None:
    _leave_in_progress_row(h)
    assert [row.status for row in h.epochs()] == ["IN_PROGRESS"]
    h.expire_key()

    accepted = h.accept()

    assert accepted.replayed is False
    rows = h.epochs()
    assert [row.key_epoch for row in rows] == [1, 2]
    assert [row.status for row in rows] == ["ABANDONED", "COMMITTED"]
    assert rows[0].document_id != rows[1].document_id, "abandoned IDs are never handed out again"
    assert _abandoned_audit_count(h) == 1


def test_digest_mismatch_on_an_expired_key_rolls_back_the_rollover(h: Harness) -> None:
    _leave_in_progress_row(h)
    h.expire_key()

    with pytest.raises(UploadError) as raised:
        h.service().accept_initial_upload(
            h.alice, h.command(), h.upload(), KEY, claimed_sha256=_sha256_hex(b"another file")
        )

    assert raised.value.code == "VALIDATION_ERROR"
    assert raised.value.status == 422
    rows = h.epochs()
    assert [row.key_epoch for row in rows] == [1], "no epoch 2 row was committed"
    assert rows[0].status == "IN_PROGRESS", "the ABANDONED mark rolled back with the insert"
    assert _abandoned_audit_count(h) == 0
