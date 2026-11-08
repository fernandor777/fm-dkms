"""MVP-013: immutable version append on PostgreSQL (dkms_runtime) and HTTP S3 (moto).

Each test runs the real ``VersionService`` (and ``DocumentService`` to create the document) against
a throwaway migrated database. Object IO goes through ``GuardedStore``, which records how many DB
connections were checked out at each put (none may be). Interleavings use threading.Barrier and
Event, never sleeps. Lease expiry is simulated with an UPDATE of ``upload_operations.lease_until``.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

import factories
from dkms.adapters.db.models import (
    AuditEventRow,
    CollectionRow,
    DocumentRow,
    ProcessingJobRow,
    UploadOperationRow,
)
from dkms.adapters.db.repositories import JobRepository
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import object_key_prefix_for_cleanup, original_object_key
from dkms.application.document_service import DocumentService
from dkms.application.pipeline import compute_pipeline_fingerprint
from dkms.application.upload_protocol import (
    CODE_DOCUMENT_NOT_FOUND,
    CODE_IDEMPOTENCY_KEY_REUSED,
    CODE_UPLOAD_IN_PROGRESS,
    CODE_VERSION_CONFLICT,
    AcceptedUpload,
    ServiceHooks,
    UploadError,
)
from dkms.application.version_service import VersionService, version_endpoint_scope
from dkms.config import Settings
from dkms.domain.documents import CreateDocumentCommand, NewVersionCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext, Role
from dkms.ports.object_store import ObjectStore, StorageUnavailable, StoredObject

pytestmark = pytest.mark.integration

RUNTIME_ROLE = "dkms_runtime"
CREATE_KEY = "create-key-0001"
PAYLOAD_V1 = b"Solicitud de permiso, version uno.\n"
PAYLOAD_V2 = b"Solicitud de permiso, version dos.\n"
MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
ONE_VECTOR = "[" + ",".join(["0.03125"] * 1024) + "]"  # unit norm, as in the 0003 tests


def _driver_url(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class GuardedStore:
    """Delegates to the real S3 store. Records, per put, how many DB connections are checked out."""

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

    def upload(self, payload: bytes = PAYLOAD_V2, name: str = "guide.txt") -> ValidatedUpload:
        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        return ValidatedUpload(
            local_path=path,
            original_filename=name,
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def create_command(self, **overrides: Any) -> CreateDocumentCommand:
        values: dict[str, Any] = {"collection_ids": ()}
        values.update(overrides)
        return factories.make_create_document_command(**values)

    def create(
        self,
        *,
        identity: IdentityContext | None = None,
        command: CreateDocumentCommand | None = None,
        key: str = CREATE_KEY,
    ) -> AcceptedUpload:
        service = DocumentService(self.factory, self.guard, self.settings)
        return service.accept_initial_upload(
            identity or self.alice,
            command or self.create_command(),
            self.upload(PAYLOAD_V1),
            key,
        )

    def version_service(
        self, *, store: ObjectStore | None = None, hooks: ServiceHooks | None = None
    ) -> VersionService:
        return VersionService(self.factory, store or self.guard, self.settings, hooks=hooks)

    def append(
        self,
        document_id: UUID,
        expected: UUID,
        *,
        key: str,
        upload: ValidatedUpload | None = None,
        identity: IdentityContext | None = None,
        source_client: str | None = None,
        service: VersionService | None = None,
    ) -> AcceptedUpload:
        command = NewVersionCommand(
            expected_current_version_id=expected, source_client=source_client
        )
        return (service or self.version_service()).append_version(
            identity or self.alice,
            document_id,
            command,
            upload or self.upload(),
            key,
        )

    def expire_lease(self, key: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE upload_operations"
                    " SET lease_until = clock_timestamp() - interval '1 second'"
                    " WHERE tenant_id = :tenant AND idempotency_key = :key"
                ),
                {"tenant": self.tenant, "key": key},
            )

    def scalar(self, sql: str, **params: Any) -> Any:
        with self.engine.connect() as conn:
            return conn.execute(text(sql), {"t": self.tenant, **params}).scalar_one()

    def counts(self) -> dict[str, int]:
        return {
            "documents": self.scalar("SELECT count(*) FROM documents WHERE tenant_id = :t"),
            "versions": self.scalar("SELECT count(*) FROM document_versions WHERE tenant_id = :t"),
            "memberships": self.scalar(
                "SELECT count(*) FROM collection_documents WHERE tenant_id = :t"
            ),
            "jobs": self.scalar("SELECT count(*) FROM processing_jobs WHERE tenant_id = :t"),
            "audit": self.scalar("SELECT count(*) FROM audit_events WHERE tenant_id = :t"),
            "operations": self.scalar(
                "SELECT count(*) FROM upload_operations WHERE tenant_id = :t"
            ),
        }

    def operation(self, key: str) -> UploadOperationRow:
        with Session(self.engine) as session:
            return session.scalars(
                select(UploadOperationRow).where(
                    UploadOperationRow.tenant_id == self.tenant,
                    UploadOperationRow.idempotency_key == key,
                )
            ).one()

    def lease_expired(self, key: str) -> bool:
        return bool(
            self.scalar(
                "SELECT lease_until <= clock_timestamp() FROM upload_operations"
                " WHERE tenant_id = :t AND idempotency_key = :k",
                k=key,
            )
        )

    def document(self, document_id: UUID) -> DocumentRow:
        with Session(self.engine) as session:
            row = session.get(DocumentRow, document_id)
            assert row is not None
            session.expunge(row)
            return row

    def version_row(self, version_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM document_versions WHERE tenant_id = :t AND id = :v"),
                {"t": self.tenant, "v": version_id},
            ).one()
        return dict(row._mapping)

    def versions_of(self, document_id: UUID) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT * FROM document_versions WHERE tenant_id = :t AND document_id = :d"
                    " ORDER BY version_number"
                ),
                {"t": self.tenant, "d": document_id},
            ).all()
        return [dict(row._mapping) for row in rows]

    def memberships(self, document_id: UUID) -> list[tuple[Any, ...]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT collection_id, added_by, added_at FROM collection_documents"
                    " WHERE tenant_id = :t AND document_id = :d ORDER BY collection_id"
                ),
                {"t": self.tenant, "d": document_id},
            ).all()
        return [tuple(row) for row in rows]

    def object_bytes(self, key: str) -> bytes:
        chunks: list[bytes] = []
        with self.inner_store.open_stream(key) as stream:
            while chunk := stream.read(16 * 1024):
                chunks.append(chunk)
        return b"".join(chunks)

    def objects_under_tenant(self) -> list[StoredObject]:
        return list(
            self.inner_store.iter_objects(
                object_key_prefix_for_cleanup(self.tenant),
                older_than=datetime.now(UTC) + timedelta(days=1),
            )
        )

    def new_collection(self, owner: str = factories.USER_ALICE) -> UUID:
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
                    lifecycle_status="ACTIVE",
                    row_revision=1,
                    created_by=owner,
                )
            )
        return collection_id

    def publish_search(self, document_id: UUID, version_id: UUID) -> None:
        """Make ``version_id`` the searchable version, as a completed index run would (owner).

        Inserts a SUCCEEDED job, a READY generation with one chunk and embedding, then moves the
        active pointer and ``search_version_id`` in one transaction (the 0003 publication rule).
        """
        tenant = self.tenant
        fingerprint = "c" * 64
        profile, job, gen, extraction, chunk = (uuid4() for _ in range(5))
        with self.owner_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision,"
                    " dimensions, normalized, distance_metric, preprocessing_hash, active)"
                    " VALUES (:id, :t, 'BAAI/bge-m3', :rev, 1024, true, 'cosine', :ph, true)"
                ),
                {"id": profile, "t": tenant, "rev": MODEL_REVISION, "ph": "b" * 64},
            )
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id,"
                    " kind, pipeline_fingerprint, run_key, status, attempts, claim_generation)"
                    " VALUES (:id, :t, :d, :v, 'INDEX_VERSION', :fp, :run, 'SUCCEEDED', 1, 1)"
                ),
                {
                    "id": job,
                    "t": tenant,
                    "d": document_id,
                    "v": version_id,
                    "fp": fingerprint,
                    "run": uuid4(),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO index_generations (id, tenant_id, document_id,"
                    " document_version_id, job_id, claim_generation, pipeline_fingerprint,"
                    " embedding_profile_id, status)"
                    " VALUES (:id, :t, :d, :v, :j, 1, :fp, :p, 'BUILDING')"
                ),
                {
                    "id": gen,
                    "t": tenant,
                    "d": document_id,
                    "v": version_id,
                    "j": job,
                    "fp": fingerprint,
                    "p": profile,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO extractions (id, tenant_id, index_generation_id, document_id,"
                    " document_version_id, parser_id, parser_version, options_hash,"
                    " structured_json_object_key, language_detected, status)"
                    " VALUES (:id, :t, :g, :d, :v, 'text_only', '1', :oh, :sk, 'en', 'BUILDING')"
                ),
                {
                    "id": extraction,
                    "t": tenant,
                    "g": gen,
                    "d": document_id,
                    "v": version_id,
                    "oh": "e" * 64,
                    "sk": f"structured/{uuid4()}.json",
                },
            )
            content = "Permit text for the published search version."
            conn.execute(
                text(
                    "INSERT INTO chunks (id, tenant_id, document_id, document_version_id,"
                    " index_generation_id, extraction_id, ordinal, content, content_hash,"
                    " section_path, char_start, char_end, token_count, source_locator,"
                    " language_config, search_vector, identifier_vector)"
                    " VALUES (:id, :t, :d, :v, :g, :x, 0, :c, :h, '[]'::jsonb, 0, :len, 8,"
                    " '{\"kind\": \"text\"}'::jsonb, 'english',"
                    " to_tsvector('english', :c), to_tsvector('simple', :c))"
                ),
                {
                    "id": chunk,
                    "t": tenant,
                    "d": document_id,
                    "v": version_id,
                    "g": gen,
                    "x": extraction,
                    "c": content,
                    "h": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "len": len(content),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id,"
                    " embedding, content_hash) VALUES (:t, :c, :p, CAST(:vec AS vector), :h)"
                ),
                {"t": tenant, "c": chunk, "p": profile, "vec": ONE_VECTOR, "h": "d" * 64},
            )
            conn.execute(
                text(
                    "UPDATE extractions SET status = 'READY', page_count = 1,"
                    " language_detected = 'en' WHERE tenant_id = :t AND id = :x"
                ),
                {"t": tenant, "x": extraction},
            )
            conn.execute(
                text(
                    "UPDATE index_generations SET status = 'READY', chunk_count = 1,"
                    " ready_at = now() WHERE tenant_id = :t AND id = :g"
                ),
                {"t": tenant, "g": gen},
            )
            conn.execute(
                text(
                    "UPDATE document_versions SET active_index_generation_id = :g,"
                    " index_status = 'READY' WHERE tenant_id = :t AND id = :v"
                ),
                {"t": tenant, "g": gen, "v": version_id},
            )
            conn.execute(
                text(
                    "UPDATE documents SET search_version_id = :v,"
                    " row_revision = row_revision + 1, updated_at = now()"
                    " WHERE tenant_id = :t AND id = :d"
                ),
                {"t": tenant, "v": version_id, "d": document_id},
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


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_driver_url(migrated_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def owner_engine(migrated_db: Any) -> Iterator[Engine]:
    """Schema owner. Used to publish a search version and to simulate out-of-band changes."""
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


@pytest.fixture
def doc(h: Harness) -> AcceptedUpload:
    """Version 1 of a fresh document, published as the search version (the 'before' state)."""
    created = h.create()
    h.publish_search(created.document_id, created.version_id)
    return created


# ---------------------------------------------------------------------------
# Sequential append: retained history, pointers, immutability
# ---------------------------------------------------------------------------


def test_runtime_role_is_used(h: Harness) -> None:
    assert h.scalar("SELECT current_user") == RUNTIME_ROLE


def test_sequential_append_retains_v1_and_makes_v2_current(h: Harness, doc: AcceptedUpload) -> None:
    collection = h.new_collection()
    with h.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by)"
                " VALUES (:t, :c, :d, :u)"
            ),
            {"t": h.tenant, "c": collection, "d": doc.document_id, "u": factories.USER_ALICE},
        )
    v1_before = h.version_row(doc.version_id)
    v1_bytes_before = h.object_bytes(v1_before["object_key"])
    memberships_before = h.memberships(doc.document_id)
    revision_before = h.document(doc.document_id).row_revision
    puts_before = len(h.guard.put_calls)

    v2 = h.append(doc.document_id, doc.version_id, key="append-key-0002", source_client="geopermit")

    assert v2.replayed is False
    assert v2.status_code == 202
    assert v2.version_number == 2
    assert v2.index_status == "QUEUED"
    assert h.guard.connections_at_put[-1] == 0, "no DB connection may be open during object IO"
    assert len(h.guard.put_calls) == puts_before + 1

    current = h.document(doc.document_id)
    assert current.current_version_id == v2.version_id, "the new version is current immediately"
    assert current.search_version_id == doc.version_id, "search pointer is not moved by append"
    assert current.row_revision == revision_before + 1

    versions = h.versions_of(doc.document_id)
    assert [(v["version_number"], v["id"]) for v in versions] == [
        (1, doc.version_id),
        (2, v2.version_id),
    ]
    assert versions[0]["sha256"] != versions[1]["sha256"]
    assert versions[0]["object_key"] != versions[1]["object_key"]
    assert versions[1]["object_key"] == original_object_key(
        h.tenant, doc.document_id, v2.version_id
    )
    assert versions[1]["index_status"] == "QUEUED"
    assert versions[1]["source_client"] == "geopermit"
    assert versions[1]["created_by"] == factories.USER_ALICE

    # v1 is byte-for-byte unchanged: its row and its object.
    assert h.version_row(doc.version_id) == v1_before
    assert h.object_bytes(v1_before["object_key"]) == v1_bytes_before == PAYLOAD_V1
    assert h.object_bytes(versions[1]["object_key"]) == PAYLOAD_V2

    # Membership is untouched.
    assert h.memberships(doc.document_id) == memberships_before

    job = h.operation("append-key-0002")
    assert job.status == "COMMITTED"
    assert job.document_id == doc.document_id
    assert job.version_id == v2.version_id
    assert job.result_body is not None
    assert job.result_body["version_number"] == 2
    assert job.result_body["job_id"] == str(v2.job_id)

    with Session(h.engine) as session:
        row = session.get(ProcessingJobRow, v2.job_id)
        assert row is not None
        assert row.kind == "INDEX_VERSION"
        assert row.status == "PENDING"
        assert row.document_version_id == v2.version_id
        assert row.run_key == job.id
        assert row.pipeline_fingerprint == compute_pipeline_fingerprint(h.settings)
        assert row.attempts == 0
        audit = session.scalars(
            select(AuditEventRow).where(AuditEventRow.document_version_id == v2.version_id)
        ).all()
        assert [a.action for a in audit] == ["VERSION_APPENDED"]
        assert audit[0].metadata_json == {
            "version_id": str(v2.version_id),
            "version_number": 2,
            "job_id": str(v2.job_id),
        }


def test_third_append_is_numbered_contiguously(h: Harness, doc: AcceptedUpload) -> None:
    v2 = h.append(
        doc.document_id, doc.version_id, key="append-key-0002", upload=h.upload(PAYLOAD_V2)
    )
    v3 = h.append(
        doc.document_id, v2.version_id, key="append-key-0003", upload=h.upload(b"three\n")
    )
    assert (v2.version_number, v3.version_number) == (2, 3)
    numbers = [v["version_number"] for v in h.versions_of(doc.document_id)]
    assert numbers == [1, 2, 3]


def test_duplicate_content_with_a_new_key_creates_a_new_version(
    h: Harness, doc: AcceptedUpload
) -> None:
    v2 = h.append(
        doc.document_id, doc.version_id, key="append-key-0002", upload=h.upload(PAYLOAD_V2)
    )
    v3 = h.append(
        doc.document_id, v2.version_id, key="append-key-0003", upload=h.upload(PAYLOAD_V1)
    )

    assert v3.version_id not in (doc.version_id, v2.version_id)
    assert v3.version_number == 3
    v1, v3_row = h.version_row(doc.version_id), h.version_row(v3.version_id)
    assert v1["sha256"] == v3_row["sha256"]
    assert v1["object_key"] != v3_row["object_key"]
    assert h.object_bytes(v3_row["object_key"]) == PAYLOAD_V1


# ---------------------------------------------------------------------------
# Idempotency: same key replays, stale precondition loses to replay
# ---------------------------------------------------------------------------


def test_same_key_retry_creates_nothing_and_returns_identical_ids(
    h: Harness, doc: AcceptedUpload
) -> None:
    upload = h.upload(PAYLOAD_V2)
    first = h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)
    before = h.counts()
    puts_before = len(h.guard.put_calls)

    failing = GuardedStore(h.inner_store, h.engine.pool)
    failing.fail_with = StorageUnavailable("must not be called on replay")
    replay = h.append(
        doc.document_id,
        doc.version_id,
        key="append-key-0002",
        upload=upload,
        service=h.version_service(store=failing),
    )

    assert failing.put_calls == []
    assert len(h.guard.put_calls) == puts_before
    assert replay.replayed is True
    assert replay.status_code == 202
    assert (replay.document_id, replay.version_id, replay.version_number, replay.job_id) == (
        first.document_id,
        first.version_id,
        first.version_number,
        first.job_id,
    )
    assert h.counts() == before


def test_replay_wins_over_a_stale_expected_pointer(h: Harness, doc: AcceptedUpload) -> None:
    upload = h.upload(PAYLOAD_V2)
    v2 = h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)
    assert h.document(doc.document_id).current_version_id == v2.version_id
    before = h.counts()
    puts_before = len(h.guard.put_calls)

    # The same request again names doc.version_id, which is no longer current.
    replay = h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)

    assert replay.replayed is True
    assert (replay.version_id, replay.job_id, replay.version_number) == (
        v2.version_id,
        v2.job_id,
        2,
    )
    assert len(h.guard.put_calls) == puts_before
    assert h.counts() == before


def test_key_reused_with_a_different_request_is_409_before_any_precondition(
    h: Harness, doc: AcceptedUpload
) -> None:
    v2 = h.append(
        doc.document_id, doc.version_id, key="append-key-0002", upload=h.upload(PAYLOAD_V2)
    )
    before = h.counts()

    with pytest.raises(UploadError) as changed_pointer:
        h.append(doc.document_id, v2.version_id, key="append-key-0002", upload=h.upload(PAYLOAD_V2))
    with pytest.raises(UploadError) as changed_bytes:
        h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=h.upload(b"x\n"))

    for raised in (changed_pointer.value, changed_bytes.value):
        assert raised.code == CODE_IDEMPOTENCY_KEY_REUSED
        assert raised.status == 409
    assert h.counts() == before


def test_same_key_on_another_document_is_a_different_operation(
    h: Harness, doc: AcceptedUpload
) -> None:
    other = h.create(key="create-key-0002")
    h.append(doc.document_id, doc.version_id, key="shared-key-0001", upload=h.upload(PAYLOAD_V2))

    # The scope includes the target document, so this is a fresh operation, not key reuse.
    second = h.append(other.document_id, other.version_id, key="shared-key-0001")

    assert second.replayed is False
    assert second.version_number == 2
    assert (
        h.scalar("SELECT count(*) FROM upload_operations WHERE idempotency_key = 'shared-key-0001'")
        == 2
    )
    assert version_endpoint_scope(doc.document_id) != version_endpoint_scope(other.document_id)


def test_committed_replay_rechecks_write_access(
    h: Harness, doc: AcceptedUpload, owner_engine: Engine
) -> None:
    upload = h.upload(PAYLOAD_V2)
    h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)
    # Simulated out-of-band ownership transfer (the runtime role cannot change owner_user_id).
    with owner_engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET owner_user_id = 'user-someone-else' WHERE id = :id"),
            {"id": doc.document_id},
        )

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)

    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND
    assert raised.value.status == 404
    assert len(h.versions_of(doc.document_id)) == 2


def test_committed_replay_on_an_archived_document_is_404(h: Harness, doc: AcceptedUpload) -> None:
    upload = h.upload(PAYLOAD_V2)
    h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)
    with h.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE id = :id"),
            {"id": doc.document_id},
        )

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=upload)
    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND


# ---------------------------------------------------------------------------
# Preconditions and concurrency
# ---------------------------------------------------------------------------


def test_stale_expected_pointer_alone_is_409_and_leaves_no_rows(
    h: Harness, doc: AcceptedUpload
) -> None:
    h.append(doc.document_id, doc.version_id, key="append-key-0002", upload=h.upload(PAYLOAD_V2))
    before = h.counts()
    puts_before = len(h.guard.put_calls)

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="stale-key-0003", upload=h.upload(b"stale\n"))

    assert raised.value.code == CODE_VERSION_CONFLICT
    assert raised.value.status == 409
    assert h.counts()["versions"] == before["versions"]
    assert h.counts()["jobs"] == before["jobs"]
    assert h.counts()["audit"] == before["audit"]
    assert h.counts()["memberships"] == before["memberships"]
    # The pre-check refuses a stale pointer before any reservation or object write.
    assert len(h.guard.put_calls) == puts_before, "no object is written for a stale pointer"
    assert (
        h.scalar("SELECT count(*) FROM upload_operations WHERE idempotency_key = 'stale-key-0003'")
        == 0
    ), "no reservation row is created for a stale pointer"


def test_forged_expected_version_of_another_document_is_409_without_leaking(
    h: Harness, doc: AcceptedUpload
) -> None:
    other = h.create(key="create-key-0002")
    before = h.counts()

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, other.version_id, key="forged-key-0001")

    assert raised.value.code == CODE_VERSION_CONFLICT
    assert raised.value.status == 409
    assert str(other.version_id) not in raised.value.detail
    assert h.counts()["versions"] == before["versions"]


def test_parallel_appends_with_the_same_expected_pointer_produce_one_winner(
    h: Harness, doc: AcceptedUpload
) -> None:
    barrier = threading.Barrier(2)
    hooks = ServiceHooks(after_reserve=lambda: barrier.wait(timeout=60))
    keys = ["race-key-0001", "race-key-0002"]

    def attempt(key: str) -> AcceptedUpload:
        return h.append(
            doc.document_id,
            doc.version_id,
            key=key,
            upload=h.upload(PAYLOAD_V2 if key.endswith("1") else b"second writer\n"),
            service=h.version_service(hooks=hooks),
        )

    threads = [_run_in_thread(lambda k=key: attempt(k)) for key in keys]
    outcomes: list[AcceptedUpload | UploadError] = []
    for thread, box in threads:
        thread.join(timeout=120)
        assert not thread.is_alive()
        assert "error" not in box or isinstance(box["error"], UploadError), box.get("error")
        outcomes.append(box.get("error") or box["result"])

    winners = [o for o in outcomes if isinstance(o, AcceptedUpload)]
    losers = [o for o in outcomes if isinstance(o, UploadError)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert losers[0].code == CODE_VERSION_CONFLICT
    assert losers[0].status == 409

    numbers = [v["version_number"] for v in h.versions_of(doc.document_id)]
    assert numbers == [1, 2], "contiguous, no duplicate numbers"
    assert h.document(doc.document_id).current_version_id == winners[0].version_id
    assert h.document(doc.document_id).search_version_id == doc.version_id
    # One PENDING job for the winning version; none for the loser. (The publish helper inserted
    # its own SUCCEEDED job for version 1, so the document has three jobs in total.)
    new_version_jobs = h.scalar(
        "SELECT count(*) FROM processing_jobs WHERE tenant_id = :t AND document_id = :d"
        " AND document_version_id <> :v1",
        d=doc.document_id,
        v1=doc.version_id,
    )
    assert new_version_jobs == 1, "exactly one job for versions after v1: the winner's"

    # The loser's object was written before its conflict. Its reservation is released.
    loser_key = [k for k in keys if h.operation(k).status == "IN_PROGRESS"]
    assert len(loser_key) == 1
    assert h.lease_expired(loser_key[0])
    assert h.guard.connections_at_put[-2:] == [0, 0]


def test_failure_after_put_then_retry_with_the_same_key_reuses_ids(
    h: Harness, doc: AcceptedUpload, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload = h.upload(PAYLOAD_V2)

    def boom(self: JobRepository, **kwargs: Any) -> None:
        raise RuntimeError("injected database failure")

    with monkeypatch.context() as patch:
        patch.setattr(JobRepository, "insert_pending_index_job", boom)
        with pytest.raises(RuntimeError, match="injected database failure"):
            h.append(doc.document_id, doc.version_id, key="retry-key-0002", upload=upload)

    assert len(h.versions_of(doc.document_id)) == 1
    assert h.document(doc.document_id).current_version_id == doc.version_id
    op = h.operation("retry-key-0002")
    assert op.status == "IN_PROGRESS"
    assert h.lease_expired("retry-key-0002")
    assert h.inner_store.stat(op.object_key).size_bytes == len(PAYLOAD_V2)

    result = h.append(doc.document_id, doc.version_id, key="retry-key-0002", upload=upload)

    assert result.replayed is False
    assert result.version_id == op.version_id
    assert result.version_number == 2
    assert h.operation("retry-key-0002").status == "COMMITTED"
    assert set(h.guard.put_calls) >= {op.object_key}
    assert len(h.versions_of(doc.document_id)) == 2


# ---------------------------------------------------------------------------
# Authorization: uniform 404, sharing, tenants, archive
# ---------------------------------------------------------------------------


def test_missing_document_is_the_uniform_404_and_writes_nothing(
    h: Harness, doc: AcceptedUpload
) -> None:
    before = h.counts()
    with pytest.raises(UploadError) as missing:
        h.append(uuid4(), doc.version_id, key="missing-key-0001")
    with pytest.raises(UploadError) as foreign:
        other_tenant = f"tenant-{uuid4().hex[:12]}"
        h.append(
            doc.document_id,
            doc.version_id,
            key="missing-key-0002",
            identity=h.identity(tenant=other_tenant, admin=True),
        )

    assert missing.value.code == foreign.value.code == CODE_DOCUMENT_NOT_FOUND
    assert missing.value.status == foreign.value.status == 404
    assert missing.value.detail == foreign.value.detail
    assert h.counts() == before
    assert h.counts()["operations"] == before["operations"]


def test_same_tenant_reader_without_write_access_cannot_append_to_tenant_document(
    h: Harness,
) -> None:
    shared = h.create(command=h.create_command(visibility="TENANT"))
    before = h.counts()

    with pytest.raises(UploadError) as raised:
        h.append(shared.document_id, shared.version_id, key="bob-key-0001", identity=h.bob)

    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND
    assert raised.value.status == 404
    assert h.counts() == before
    assert (
        h.scalar("SELECT count(*) FROM upload_operations WHERE idempotency_key = 'bob-key-0001'")
        == 0
    )


def test_same_tenant_admin_can_append_and_owner_stays_the_same(
    h: Harness, doc: AcceptedUpload
) -> None:
    admin = h.identity(user=factories.USER_ADMIN, admin=True)

    result = h.append(doc.document_id, doc.version_id, key="admin-key-0001", identity=admin)

    assert result.version_number == 2
    assert h.document(doc.document_id).owner_user_id == factories.USER_ALICE
    assert h.versions_of(doc.document_id)[1]["created_by"] == factories.USER_ADMIN


def test_other_tenant_cannot_append_even_as_its_own_admin(h: Harness, doc: AcceptedUpload) -> None:
    outsider_tenant = f"tenant-{uuid4().hex[:12]}"
    outsider = h.identity(user=factories.USER_ADMIN, admin=True, tenant=outsider_tenant)
    before = h.counts()

    with pytest.raises(UploadError) as raised:
        VersionService(h.factory, h.guard, h.settings).append_version(
            outsider,
            doc.document_id,
            NewVersionCommand(expected_current_version_id=doc.version_id, source_client=None),
            h.upload(),
            "outsider-key-0001",
        )

    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND
    assert raised.value.status == 404
    assert h.counts() == before
    assert (
        h.scalar("SELECT count(*) FROM upload_operations WHERE tenant_id = :t", t=outsider_tenant)
        == 0
    )


def test_archived_document_cannot_be_appended(h: Harness, doc: AcceptedUpload) -> None:
    with h.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE id = :id"),
            {"id": doc.document_id},
        )
    before = h.counts()

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="archived-key-0001")

    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND
    assert raised.value.status == 404
    assert h.counts() == before


def test_document_archived_after_precheck_is_refused_by_the_final_lock(
    h: Harness, doc: AcceptedUpload
) -> None:
    def archive_after_reserve() -> None:
        with h.engine.begin() as conn:
            conn.execute(
                text("UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE id = :id"),
                {"id": doc.document_id},
            )

    service = h.version_service(hooks=ServiceHooks(after_reserve=archive_after_reserve))
    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="late-archive-0001", service=service)

    assert raised.value.code == CODE_DOCUMENT_NOT_FOUND
    assert len(h.versions_of(doc.document_id)) == 1
    assert h.operation("late-archive-0001").status == "IN_PROGRESS"


def test_live_in_progress_reservation_returns_409_with_retry_after(
    h: Harness, doc: AcceptedUpload
) -> None:
    reserved, release = threading.Event(), threading.Event()

    def pause() -> None:
        reserved.set()
        assert release.wait(timeout=60)

    winner_thread, winner_box = _run_in_thread(
        lambda: h.append(
            doc.document_id,
            doc.version_id,
            key="busy-key-0001",
            service=h.version_service(hooks=ServiceHooks(after_reserve=pause)),
        )
    )
    assert reserved.wait(timeout=60)
    puts_before = len(h.guard.put_calls)

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="busy-key-0001")

    assert raised.value.code == CODE_UPLOAD_IN_PROGRESS
    assert raised.value.status == 409
    assert 1 <= int(raised.value.headers["Retry-After"]) <= 15 * 60
    assert len(h.guard.put_calls) == puts_before
    assert not h.lease_expired("busy-key-0001"), "a rejected request must not release the winner"

    release.set()
    winner_thread.join(timeout=120)
    assert "error" not in winner_box, winner_box.get("error")
    assert len(h.versions_of(doc.document_id)) == 2


# ---------------------------------------------------------------------------
# Immutability, lock order, and database privileges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("object_key", "originals/forged.bin"),
        ("sha256", "0" * 64),
        ("size_bytes", 1),
        ("mime_type", "application/pdf"),
        ("original_filename", "forged.pdf"),
        ("version_number", 9),
    ],
)
def test_original_fields_of_a_version_cannot_be_updated(
    h: Harness, doc: AcceptedUpload, owner_engine: Engine, column: str, value: Any
) -> None:
    h.append(doc.document_id, doc.version_id, key="immut-key-0001", upload=h.upload(PAYLOAD_V2))
    before = h.version_row(doc.version_id)

    # The runtime role has no UPDATE privilege on original columns at all.
    with pytest.raises(DBAPIError, match="permission denied"):
        with h.engine.begin() as conn:
            conn.execute(
                text(f"UPDATE document_versions SET {column} = :v WHERE id = :id"),
                {"v": value, "id": doc.version_id},
            )
    # The owner is blocked by the guard trigger.
    with pytest.raises(DBAPIError, match="immutable"):
        with owner_engine.begin() as conn:
            conn.execute(
                text(f"UPDATE document_versions SET {column} = :v WHERE id = :id"),
                {"v": value, "id": doc.version_id},
            )
    assert h.version_row(doc.version_id) == before


def test_operation_row_is_locked_before_the_document_row_and_the_version_insert(
    h: Harness, doc: AcceptedUpload
) -> None:
    statements: list[str] = []

    def record(
        conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool
    ) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(h.engine, "before_cursor_execute", record)
    try:
        h.append(doc.document_id, doc.version_id, key="order-key-0001", upload=h.upload(PAYLOAD_V2))
    finally:
        event.remove(h.engine, "before_cursor_execute", record)

    op_lock = [
        i for i, s in enumerate(statements) if "FROM upload_operations" in s and "FOR UPDATE" in s
    ]
    doc_lock = [i for i, s in enumerate(statements) if "FROM documents" in s and "FOR UPDATE" in s]
    version_insert = [i for i, s in enumerate(statements) if "INSERT INTO document_versions" in s]
    assert op_lock and doc_lock and version_insert
    assert op_lock[0] < doc_lock[0] < version_insert[0]
    assert not any("FROM processing_jobs" in s and "FOR UPDATE" in s for s in statements)


def test_runtime_privileges_do_not_allow_deleting_versions(h: Harness, doc: AcceptedUpload) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        with h.engine.begin() as conn:
            conn.execute(
                text("DELETE FROM document_versions WHERE id = :id"), {"id": doc.version_id}
            )


def test_transaction_never_spans_object_io(h: Harness, doc: AcceptedUpload) -> None:
    h.append(doc.document_id, doc.version_id, key="io-key-0001", upload=h.upload(PAYLOAD_V2))
    assert h.guard.connections_at_put == [0, 0]


def test_stale_pointer_fails_fast_before_any_object_write_or_reservation(
    h: Harness, doc: AcceptedUpload
) -> None:
    h.append(doc.document_id, doc.version_id, key="fast-key-0001", upload=h.upload(PAYLOAD_V2))
    before = h.counts()
    puts_before = len(h.guard.put_calls)

    with pytest.raises(UploadError) as raised:
        h.append(doc.document_id, doc.version_id, key="fast-key-0002", upload=h.upload(b"late\n"))

    assert raised.value.code == CODE_VERSION_CONFLICT
    assert raised.value.status == 409
    assert len(h.guard.put_calls) == puts_before, "the store must not be called"
    assert (
        h.scalar("SELECT count(*) FROM upload_operations WHERE idempotency_key = 'fast-key-0002'")
        == 0
    ), "no reservation row is created"
    assert h.counts() == before
