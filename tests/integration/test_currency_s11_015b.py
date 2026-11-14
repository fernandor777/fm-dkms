"""S11-015b: the currency block on search hits and on GET /v1/documents/{id} (real PostgreSQL).

What is real: documents and versions come from the production paths (``DocumentService``,
``VersionService.append_version``), which set the current pointer and the PENDING job. Indexing goes
through the real queue (claim, fail), staging (``IndexingService``) and publication
(``PublicationService``). Search and reads run through the real scope SQL and the HTTP routes. The
parser is the real TXT parser. The 1024-dim embedder is the deterministic fake. Every query here is
keyword mode, so no query embedding runs.

Acceptance (backlog S11-015b): while v2 is QUEUED, PROCESSING, RETRY_WAIT or FAILED, the v1 hit
shows ``is_latest_version`` false, ``current_version_number`` 2 and the matching
``newer_version_status``.
After v2 is published, the hit of v2 is latest and carries no ``newer_version_status``.
``stale_result_count`` counts the non-latest results only, and hidden documents never count.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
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

pytestmark = pytest.mark.integration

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


@pytest.fixture
def h(db_engine: Engine, s3_store: ObjectStore, tmp_path: Path) -> Iterator[Harness]:  # noqa: F811
    yield Harness(Env(db_engine, s3_store), tmp_path)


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


# ---------------------------------------------------------------------------------------------
# Acceptance: the older revision names the state of the newer one (wire format)
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("QUEUED", "QUEUED"),
        ("PROCESSING", "PROCESSING"),
        ("RETRY_WAIT", "RETRY_WAIT"),
        ("FAILED", "FAILED"),
    ],
)
def test_older_hit_names_the_state_of_the_newer_revision(
    h: Harness, state: str, expected: str
) -> None:
    tenant = _tenant("cur-state")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    v2 = h.append(doc, doc.version_id, _body(2), tenant=tenant)
    h.drive(v2.version_id, state)
    assert h.version_status(v2.version_id) == state

    body = h.http_search(h.client(), tenant)

    hit = _hit(body["results"], doc.version_id)
    assert hit["currency"] == {
        "is_latest_version": False,
        "current_version_number": 2,
        "newer_version_status": expected,
        "valid_from": None,
        "valid_to": None,
        "validity_status": "UNKNOWN",
    }
    assert body["stale_result_count"] == 1


def test_after_the_newer_revision_is_published_the_hit_is_latest_without_a_newer_status(
    h: Harness,
) -> None:
    tenant = _tenant("cur-pub")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    v2 = h.append(doc, doc.version_id, _body(2), tenant=tenant)
    h.index_and_publish(v2.version_id)

    body = h.http_search(h.client(), tenant)

    assert [r["version_id"] for r in body["results"]] == [str(v2.version_id)]
    hit = body["results"][0]
    assert hit["currency"] == {
        "is_latest_version": True,
        "current_version_number": 2,
        "valid_from": None,
        "valid_to": None,
        "validity_status": "UNKNOWN",
    }
    assert "newer_version_status" not in hit["currency"]
    assert body["stale_result_count"] == 0


def test_historical_hit_after_publish_is_not_latest_and_omits_newer_status(
    h: Harness,
) -> None:
    """Explicit scope after v2 is published: a READY current revision omits the newer status.

    A historical hit is stale (is_latest false) but the newer revision is already published, so no
    pending status is named. See the contract doc.
    """
    tenant = _tenant("cur-hist")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    v2 = h.append(doc, doc.version_id, _body(2), tenant=tenant)
    h.index_and_publish(v2.version_id)

    body = h.http_search(
        h.client(),
        tenant,
        version_scope="explicit",
        filters={"version_ids": [str(doc.version_id)]},
    )

    hit = _hit(body["results"], doc.version_id)
    assert hit["currency"]["is_latest_version"] is False
    assert hit["currency"]["current_version_number"] == 2
    assert "newer_version_status" not in hit["currency"]
    assert body["stale_result_count"] == 1


# ---------------------------------------------------------------------------------------------
# stale_result_count, hidden documents and tenant isolation
# ---------------------------------------------------------------------------------------------


def test_stale_count_counts_only_non_latest_results_and_never_hidden_ones(h: Harness) -> None:
    tenant, other = _tenant("cur-iso"), _tenant("cur-oth")
    _seed_profile(h.engine, tenant)
    _seed_profile(h.engine, other)

    # Every v1 is published before any v2 is appended: the queue claims the oldest due job, so a
    # pending v2 would otherwise be claimed in place of the next document's v1.
    # Alice: A is stale (v2 queued), B is latest.
    doc_a = h.create(tenant, title="A", body=_body(1))
    h.index_and_publish(doc_a.version_id)
    doc_b = h.create(tenant, title="B", body=_body(3))
    h.index_and_publish(doc_b.version_id)
    # Bob's PRIVATE document: stale, invisible to Alice, visible to Bob.
    doc_h = h.create(tenant, owner=BOB, title="H", body=_body(4))
    h.index_and_publish(doc_h.version_id)
    # Another tenant: stale, never visible here.
    doc_o = h.create(other, title="O", body=_body(6))
    h.index_and_publish(doc_o.version_id)
    h.append(doc_a, doc_a.version_id, _body(2), tenant=tenant)
    h.append(doc_h, doc_h.version_id, _body(5), tenant=tenant, owner=BOB)
    h.append(doc_o, doc_o.version_id, _body(7), tenant=other)

    client = h.client()
    alice = h.http_search(client, tenant, ALICE)
    assert {r["version_id"] for r in alice["results"]} == {
        str(doc_a.version_id),
        str(doc_b.version_id),
    }
    assert _hit(alice["results"], doc_a.version_id)["currency"]["newer_version_status"] == "QUEUED"
    assert "newer_version_status" not in _hit(alice["results"], doc_b.version_id)["currency"]
    assert alice["stale_result_count"] == 1

    bob = h.http_search(client, tenant, BOB)
    assert [r["version_id"] for r in bob["results"]] == [str(doc_h.version_id)]
    assert bob["stale_result_count"] == 1

    owner_other = h.http_search(client, other, ALICE)
    assert [r["version_id"] for r in owner_other["results"]] == [str(doc_o.version_id)]
    assert owner_other["stale_result_count"] == 1


def test_explicit_history_scope_counts_each_non_latest_hit(h: Harness) -> None:
    tenant = _tenant("cur-hist-count")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant, body=_body(1))
    h.index_and_publish(doc.version_id)
    v2 = h.append(doc, doc.version_id, _body(2), tenant=tenant)
    h.index_and_publish(v2.version_id)
    other = h.create(tenant, title="Other", body=_body(3))
    h.index_and_publish(other.version_id)

    body = h.http_search(
        h.client(),
        tenant,
        version_scope="explicit",
        filters={"version_ids": [str(doc.version_id), str(v2.version_id), str(other.version_id)]},
    )

    assert len(body["results"]) == 3
    assert body["stale_result_count"] == 1
    assert _hit(body["results"], v2.version_id)["currency"]["is_latest_version"] is True
    assert _hit(body["results"], other.version_id)["currency"]["is_latest_version"] is True


# ---------------------------------------------------------------------------------------------
# GET /v1/documents/{id}: the same block for the current version
# ---------------------------------------------------------------------------------------------


def test_document_get_carries_the_current_version_block_and_list_items_do_not(h: Harness) -> None:
    tenant = _tenant("cur-get")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    v2 = h.append(doc, doc.version_id, _body(2), tenant=tenant)
    h.drive(v2.version_id, "PROCESSING")
    h.set_validity(doc.document_id, date(2024, 3, 1), None)
    client = h.client()
    headers = {"X-User-Id": ALICE, "X-Tenant-Id": tenant}

    got = client.get(f"/v1/documents/{doc.document_id}", headers=headers)

    assert got.status_code == 200, got.text
    assert got.json()["currency"] == {
        "is_latest_version": True,
        "current_version_number": 2,
        "valid_from": "2024-03-01",
        "valid_to": None,
        "validity_status": "IN_FORCE",
    }
    listed = client.get("/v1/documents", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"]
    assert all("currency" not in item for item in listed.json()["items"])


def test_document_get_of_a_hidden_document_is_the_uniform_404(h: Harness) -> None:
    tenant = _tenant("cur-404")
    _seed_profile(h.engine, tenant)
    hidden = h.create(tenant, owner=BOB, body=_body(1))
    h.index_and_publish(hidden.version_id)
    response = h.client().get(
        f"/v1/documents/{hidden.document_id}",
        headers={"X-User-Id": ALICE, "X-Tenant-Id": tenant},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"


def test_validity_dates_are_iso_on_search_hits(h: Harness) -> None:
    tenant = _tenant("cur-valid")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    h.set_validity(doc.document_id, date(2024, 3, 1), date(2030, 12, 31))

    body = h.http_search(h.client(), tenant)

    currency = _hit(body["results"], doc.version_id)["currency"]
    assert currency["valid_from"] == "2024-03-01"
    assert currency["valid_to"] == "2030-12-31"
    assert "newer_version_status" not in currency


# ---------------------------------------------------------------------------------------------
# Joins: one statement per request, and an absent current pointer never drops a hit
# ---------------------------------------------------------------------------------------------


def test_currency_adds_no_statement_per_result(h: Harness) -> None:
    tenant = _tenant("cur-n1")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant, body=_body(1))
    h.index_and_publish(doc.version_id)
    one, statements_one = _statements(h.engine, lambda: h.search(tenant))
    assert len(one) == 1

    for n in (2, 3):
        extra = h.create(tenant, title=f"Extra {n}", body=_body(10 + n))
        h.index_and_publish(extra.version_id)
    three, statements_three = _statements(h.engine, lambda: h.search(tenant))

    assert len(three) == 3
    assert len(statements_three) == len(statements_one)


def test_a_hit_is_kept_when_the_current_pointer_is_absent(h: Harness) -> None:
    tenant = _tenant("cur-null")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    with h.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET current_version_id = NULL WHERE id = :d"),
            {"d": doc.document_id},
        )

    body = h.http_search(h.client(), tenant)

    currency = _hit(body["results"], doc.version_id)["currency"]
    assert currency == {
        "is_latest_version": False,
        "current_version_number": None,
        "valid_from": None,
        "valid_to": None,
        "validity_status": "UNKNOWN",
    }
    assert body["stale_result_count"] == 1


def test_search_currency_matches_the_direct_service_result(h: Harness) -> None:
    """The service-level block and the wire block agree (no field is lost between layers)."""
    tenant = _tenant("cur-svc")
    _seed_profile(h.engine, tenant)
    doc = h.create(tenant)
    h.index_and_publish(doc.version_id)
    v2 = h.append(doc, doc.version_id, _body(2), tenant=tenant)
    h.drive(v2.version_id, "RETRY_WAIT")

    (hit,) = h.search(tenant)

    assert hit.version_id == doc.version_id
    assert hit.currency.is_latest_version is False
    assert hit.currency.current_version_number == 2
    assert hit.currency.newer_version_status is not None
    assert hit.currency.newer_version_status.value == "RETRY_WAIT"
    assert hit.currency.valid_from is None and hit.currency.valid_to is None
