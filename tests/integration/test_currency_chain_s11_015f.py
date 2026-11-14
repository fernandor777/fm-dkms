"""S11-015f: DKMS-015 currency acceptance over the HTTP upload routes (real PostgreSQL, HTTP S3).

S11-015b covers the v2 states through the services. This module adds the chain that a client sees:

1. ``POST /v1/documents`` uploads v1; the real queue, staging and publication make it searchable.
2. ``POST /v1/documents/{id}/versions`` uploads v2 while v2 is QUEUED, then PROCESSING.
3. v2 fails terminally: the v1 hit shows ``newer_version_status`` FAILED.
4. ``POST /v1/documents/{id}/versions/{vid}/reindex`` queues a new run for v2; it is published.
5. The v2 hit is the latest one and carries no ``newer_version_status``; the stale count is 0.

Every search runs through ``POST /v1/knowledge/search``. The worker side (claim, fail, stage and
publish) uses the Stage 1.1 queue and publication code, as in ``test_currency_s11_015b.py``.

Also here: a PATCH with an inverted validity range is refused with 422 VALIDATION_ERROR over HTTP
and changes nothing (no revision bump, no audit row, the stored dates still show in the search).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import Engine

from dkms.api.services import ServiceContainer
from dkms.application.document_service import DocumentService
from dkms.application.document_visibility_service import DocumentVisibilityService
from dkms.application.read_service import ReadService
from dkms.application.reindex_service import ReindexService
from dkms.application.search_service import SearchService
from dkms.application.version_service import VersionService
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore
from fixtures.uploads.builders import CONTENT_TYPE, upload_body
from integration.helpers_indexing import Env, db_engine  # noqa: F401
from integration.test_currency_s11_015b import ALICE, Harness, _body, _seed_profile, _tenant

pytestmark = pytest.mark.integration


@pytest.fixture
def h(db_engine: Engine, s3_store: ObjectStore, tmp_path: Path) -> Iterator[Harness]:  # noqa: F811
    yield Harness(Env(db_engine, s3_store), tmp_path)


def _client(h: Harness) -> TestClient:
    settings = h.settings
    services = ServiceContainer(
        settings,
        document_service=DocumentService(h.factory, h.store, settings),
        version_service=VersionService(h.factory, h.store, settings),
        read_service=ReadService(h.factory, h.store, settings),
        search_service=SearchService(h.factory, embedder=None),
        reindex_service=ReindexService(h.factory, settings),
        document_visibility_service=DocumentVisibilityService(
            h.factory, sharing=settings.tenant_sharing_policy()
        ),
    )
    app: FastAPI = create_app(settings, services=services)
    return TestClient(app, raise_server_exceptions=False)


def _headers(tenant: str, user: str = ALICE) -> dict[str, str]:
    return {"X-User-Id": user, "X-Tenant-Id": tenant}


def _upload(
    client: TestClient,
    tenant: str,
    path: str,
    body: bytes,
    metadata: dict[str, Any],
) -> Any:
    """POST a multipart upload (file and metadata parts) with a fresh Idempotency-Key."""
    headers = {
        **_headers(tenant),
        "Idempotency-Key": f"s11015f-{uuid4().hex[:20]}",
        "Content-Type": CONTENT_TYPE,
    }
    payload = upload_body(body, filename="guide.txt", metadata=json.dumps(metadata).encode())
    return client.post(path, content=payload, headers=headers)


def _currency_of(body: dict[str, Any], version_id: UUID) -> dict[str, Any]:
    matches = [r for r in body["results"] if r["version_id"] == str(version_id)]
    assert len(matches) == 1, body
    currency: dict[str, Any] = matches[0]["currency"]
    return currency


def test_http_chain_v2_queued_processing_failed_then_published(h: Harness) -> None:
    tenant = _tenant("cur-chain")
    _seed_profile(h.engine, tenant)
    client = _client(h)
    metadata = {"title": "Fence guide", "language": "en", "visibility": "PRIVATE"}

    created = _upload(client, tenant, "/v1/documents", _body(1), metadata)
    assert created.status_code == 202, created.text
    doc_id = UUID(created.json()["document_id"])
    v1 = UUID(created.json()["version_id"])
    h.index_and_publish(v1)

    first = h.http_search(client, tenant)
    assert [r["version_id"] for r in first["results"]] == [str(v1)]
    assert "newer_version_status" not in first["results"][0]["currency"]
    assert first["stale_result_count"] == 0

    appended = _upload(
        client,
        tenant,
        f"/v1/documents/{doc_id}/versions",
        _body(2),
        {"expected_current_version_id": str(v1)},
    )
    assert appended.status_code == 202, appended.text
    v2 = UUID(appended.json()["version_id"])
    assert h.version_status(v2) == "QUEUED"

    queued = h.http_search(client, tenant)
    assert _currency_of(queued, v1)["is_latest_version"] is False
    assert _currency_of(queued, v1)["newer_version_status"] == "QUEUED"
    assert queued["stale_result_count"] == 1

    lease = h.claim(v2)
    assert h.version_status(v2) == "PROCESSING"
    processing = h.http_search(client, tenant)
    assert _currency_of(processing, v1)["is_latest_version"] is False
    assert _currency_of(processing, v1)["newer_version_status"] == "PROCESSING"
    assert processing["stale_result_count"] == 1

    h.env.queue.fail(lease, code="PARSE_UNREADABLE", retryable=False)
    assert h.version_status(v2) == "FAILED"
    failed = h.http_search(client, tenant)
    assert _currency_of(failed, v1)["newer_version_status"] == "FAILED"
    assert failed["stale_result_count"] == 1

    reindex = client.post(
        f"/v1/documents/{doc_id}/versions/{v2}/reindex", json={}, headers=_headers(tenant)
    )
    assert reindex.status_code == 202, reindex.text
    h.index_and_publish(v2)
    assert h.version_status(v2) == "READY"

    published = h.http_search(client, tenant)
    assert [r["version_id"] for r in published["results"]] == [str(v2)]
    hit = published["results"][0]["currency"]
    assert hit["is_latest_version"] is True
    assert hit["current_version_number"] == 2
    assert "newer_version_status" not in hit
    assert published["stale_result_count"] == 0

    detail = client.get(f"/v1/documents/{doc_id}", headers=_headers(tenant))
    assert detail.status_code == 200, detail.text
    assert detail.json()["currency"]["current_version_number"] == 2
    assert "newer_version_status" not in detail.json()["currency"]


def test_inverted_validity_range_over_http_is_422_and_changes_no_state(h: Harness) -> None:
    tenant = _tenant("cur-422")
    _seed_profile(h.engine, tenant)
    client = _client(h)
    metadata = {
        "title": "Fence guide",
        "language": "en",
        "visibility": "PRIVATE",
        "valid_from": "2026-01-15",
        "valid_to": "2026-06-01",
    }
    created = _upload(client, tenant, "/v1/documents", _body(1), metadata)
    assert created.status_code == 202, created.text
    doc_id = created.json()["document_id"]
    v1 = UUID(created.json()["version_id"])
    h.index_and_publish(v1)

    before = client.get(f"/v1/documents/{doc_id}", headers=_headers(tenant)).json()
    revision = f'"{before["row_revision"]}"'
    refused_bodies = (
        {"valid_from": "2026-07-01", "valid_to": "2026-01-01"},
        {"valid_from": "2026-07-01"},  # merged with the stored valid_to 2026-06-01
    )
    for body in refused_bodies:
        response = client.patch(
            f"/v1/documents/{doc_id}",
            json=body,
            headers={**_headers(tenant), "If-Match": revision},
        )
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "VALIDATION_ERROR"

    after = client.get(f"/v1/documents/{doc_id}", headers=_headers(tenant)).json()
    assert after["row_revision"] == before["row_revision"]
    assert (after["valid_from"], after["valid_to"]) == ("2026-01-15", "2026-06-01")
    audit_rows = h.scalar(
        "SELECT count(*) FROM audit_events WHERE tenant_id = :t "
        "AND action = 'DOCUMENT_VALIDITY_CHANGED'",
        {"t": tenant},
    )
    assert int(audit_rows) == 0

    currency = _currency_of(h.http_search(client, tenant), v1)
    assert (currency["valid_from"], currency["valid_to"]) == ("2026-01-15", "2026-06-01")
