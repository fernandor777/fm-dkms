"""Shared helpers of the S11-015b currency tests (moved in S11-017b, unchanged)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.document_service import DocumentService
from dkms.application.read_service import ReadService
from dkms.application.search_service import CitedChunk, SearchService
from dkms.application.upload_protocol import AcceptedUpload
from dkms.application.version_service import VersionService
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.documents import NewVersionCommand, ValidatedUpload
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.identity import IdentityContext
from dkms.domain.jobs import JobLease
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Env, Staged, db_engine  # noqa: F401

ALICE = "user-alice"


BOB = "user-bob"


MARKER = "zebrapermit"


WORKER = "worker-currency"


def _tenant(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


def _body(n: int) -> bytes:
    return f"{MARKER} requirements, revision {n}, for fence construction.".encode()


def _identity(tenant: str, user: str) -> IdentityContext:
    return IdentityContext(tenant_id=tenant, user_id=user, roles=frozenset(), request_id="req-cur")


def _seed_profile(engine: Engine, tenant: str) -> None:
    """One active embedding profile, as ``Env.new_document`` seeds it, without a document row."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                "VALUES (:p, :t, :m, :r, 1024, true, 'cosine', :fp, true)"
            ),
            {
                "p": uuid4(),
                "t": tenant,
                "m": EMBEDDING_MODEL_ID,
                "r": EMBEDDING_MODEL_REVISION,
                "fp": preprocessing_hash(),
            },
        )


class Harness:
    """Builds real document and version state, and reads it through the real services."""

    def __init__(self, env: Env, tmp_path: Path) -> None:
        self.env = env
        self.engine = env.engine
        self.store: ObjectStore = env.store
        self.settings: Settings = env.settings
        self.factory: sessionmaker[Any] = build_sessionmaker(env.engine)
        self.tmp_path = tmp_path

    # -- building blocks -----------------------------------------------------------------

    def upload(self, payload: bytes) -> ValidatedUpload:
        path = self.tmp_path / f"{uuid4().hex}.txt"
        path.write_bytes(payload)
        return ValidatedUpload(
            local_path=path,
            original_filename="guide.txt",
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def create(
        self,
        tenant: str,
        *,
        owner: str = ALICE,
        title: str = "Fence guide",
        body: bytes | None = None,
        visibility: str = "PRIVATE",
    ) -> AcceptedUpload:
        command = factories.make_create_document_command(
            title=title,
            description=None,
            doc_type=None,
            language="en",
            visibility=visibility,
            metadata={},
            references=(),
            collection_ids=(),
            source_client=None,
        )
        return DocumentService(self.factory, self.store, self.settings).accept_initial_upload(
            _identity(tenant, owner),
            command,
            self.upload(body if body is not None else _body(1)),
            f"create-{uuid4().hex}",
        )

    def append(
        self,
        created: AcceptedUpload,
        previous_version: UUID,
        body: bytes,
        *,
        tenant: str,
        owner: str = ALICE,
    ) -> AcceptedUpload:
        """The production append path: moves the current pointer and enqueues a PENDING job."""
        return VersionService(self.factory, self.store, self.settings).append_version(
            _identity(tenant, owner),
            created.document_id,
            NewVersionCommand(expected_current_version_id=previous_version, source_client=None),
            self.upload(body),
            f"append-{uuid4().hex}",
        )

    def claim(self, version_id: UUID) -> JobLease:
        lease = self.env.queue.claim(WORKER, lease_seconds=300)
        assert lease is not None and lease.version_id == version_id
        return lease

    def index_and_publish(self, version_id: UUID) -> None:
        lease = self.claim(version_id)
        receipt = self.env.service().stage(lease, lambda: False)
        self.env.publish(Staged(lease.job_id, lease, receipt))

    def drive(self, version_id: UUID, state: str) -> None:
        """Bring the newer revision to one index state through the real queue."""
        if state == "QUEUED":
            return
        lease = self.claim(version_id)
        if state == "PROCESSING":
            return
        if state == "RETRY_WAIT":
            self.env.queue.fail(lease, code="STORAGE_UNAVAILABLE", retryable=True)
        elif state == "FAILED":
            self.env.queue.fail(lease, code="PARSE_UNREADABLE", retryable=False)
        else:  # pragma: no cover - test typo guard
            raise AssertionError(state)

    def set_validity(
        self, document_id: UUID, valid_from: date | None, valid_to: date | None
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text("UPDATE documents SET valid_from = :f, valid_to = :t WHERE id = :d"),
                {"f": valid_from, "t": valid_to, "d": document_id},
            )

    def scalar(self, statement: str, params: dict[str, Any]) -> Any:
        return self.env.scalar(statement, params)

    def version_status(self, version_id: UUID) -> str:
        return str(
            self.scalar(
                "SELECT index_status FROM document_versions WHERE id = :v", {"v": version_id}
            )
        )

    # -- reads -------------------------------------------------------------------------------

    def search(
        self,
        tenant: str,
        user: str = ALICE,
        *,
        version_ids: tuple[UUID, ...] = (),
        query: str = MARKER,
    ) -> list[CitedChunk]:
        """Keyword search through the service (no embedder: keyword mode never embeds)."""
        filters = SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=version_ids,
        )
        command = SearchCommand(
            query=query,
            mode="keyword",
            filters=filters,
            version_scope="explicit" if version_ids else "published",
            limit=10,
        )
        return SearchService(self.factory, embedder=None).search_cited(
            _identity(tenant, user), command
        )

    def client(self) -> TestClient:
        services = ServiceContainer(
            self.settings,
            read_service=ReadService(self.factory, self.store, self.settings),
            search_service=SearchService(self.factory, embedder=None),
        )
        app: FastAPI = create_app(self.settings, services=services)
        return TestClient(app, raise_server_exceptions=False)

    def http_search(
        self, client: TestClient, tenant: str, user: str = ALICE, **body: Any
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"query": MARKER, "mode": "keyword", **body}
        response = client.post(
            "/v1/knowledge/search",
            json=payload,
            headers={"X-User-Id": user, "X-Tenant-Id": tenant},
        )
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result


def _hit(results: list[dict[str, Any]], version_id: UUID) -> dict[str, Any]:
    matches = [r for r in results if r["version_id"] == str(version_id)]
    assert len(matches) == 1, results
    return matches[0]


def _statements[T](engine: Engine, action: Callable[[], T]) -> tuple[T, list[str]]:
    """Run ``action`` and return its value with every SQL statement the engine executed."""
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        value = action()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return value, seen
