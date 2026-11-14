"""MVP-015 wiring: collection routes with a fake service (no DB, no S3).

The real application and router run. Checks cover what must happen before a service call: identity,
If-Match presence and syntax, body whitelisting, list validation, and status and header mapping.
Real SQL, locks and races are covered by tests/integration/test_api_collections.py.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionError, MembershipRecord
from dkms.application.read_service import PageResult
from dkms.config import Settings
from dkms.domain.collections import CollectionStatus, CollectionView, CollectionVisibility
from dkms.main import create_app

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
CID = UUID("11111111-1111-4111-8111-111111111111")
DID = UUID("22222222-2222-4222-8222-222222222222")
STAMP = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)


def _settings() -> Settings:
    return Settings(
        _env_file=None, environment="test", database_url=SecretStr("postgresql+psycopg://u:p@h/d")
    )


def _view(revision: int = 1, status: CollectionStatus = CollectionStatus.ACTIVE) -> CollectionView:
    return CollectionView(
        id=CID,
        owner_user_id="user-alice",
        name="Permits",
        description=None,
        visibility=CollectionVisibility.PRIVATE,
        context_type=None,
        context_id=None,
        context_system=None,
        status=status,
        row_revision=revision,
        created_at=STAMP,
        updated_at=STAMP,
    )


class FakeCollections:
    """Records calls and returns canned values. Any method not overridden fails the test."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.revision_result = 2

    def create(self, identity: Any, command: Any) -> CollectionView:
        self.calls.append(("create", {"name": command.name}))
        return _view()

    def get(self, identity: Any, collection_id: UUID) -> CollectionView | None:
        self.calls.append(("get", {"id": collection_id}))
        return _view(revision=3)

    def update(
        self, identity: Any, collection_id: UUID, *, expected_revision: int, command: Any
    ) -> CollectionView:
        fields = sorted(command.changed_fields)
        self.calls.append(("update", {"expected": expected_revision, "fields": fields}))
        return _view(revision=expected_revision + 1)

    def archive(self, identity: Any, collection_id: UUID, *, expected_revision: int) -> int:
        self.calls.append(("archive", {"expected": expected_revision}))
        return expected_revision + 1

    def attach(self, identity: Any, collection_id: UUID, document_id: UUID) -> MembershipRecord:
        self.calls.append(("attach", {"document": document_id}))
        return MembershipRecord(CID, document_id, STAMP, created=True)

    def detach(self, identity: Any, collection_id: UUID, document_id: UUID) -> bool:
        self.calls.append(("detach", {"document": document_id}))
        return False

    def list_collections(self, identity: Any, **kwargs: Any) -> PageResult[CollectionView]:
        self.calls.append(("list", kwargs))
        return PageResult(items=(_view(),), has_more=False)

    def list_members(self, identity: Any, collection_id: UUID, **kwargs: Any) -> PageResult[Any]:
        self.calls.append(("members", kwargs))
        return PageResult(items=(), has_more=False)


@pytest.fixture
def fake() -> FakeCollections:
    return FakeCollections()


@pytest.fixture
def client(fake: FakeCollections) -> TestClient:
    app: FastAPI = create_app(
        _settings(),
        services=ServiceContainer(_settings(), collection_service=fake),  # type: ignore[arg-type]
    )
    return TestClient(app, raise_server_exceptions=False)


def test_create_returns_201_location_etag_and_view(
    client: TestClient, fake: FakeCollections
) -> None:
    response = client.post("/v1/collections", json={"name": "Permits"}, headers=HEADERS)
    assert response.status_code == 201, response.text
    assert response.headers["location"] == f"/v1/collections/{CID}"
    assert response.headers["etag"] == '"1"'
    assert response.json()["status"] == "ACTIVE"
    assert fake.calls == [("create", {"name": "Permits"})]


def test_create_rejects_client_owner_tenant_and_parent(
    client: TestClient, fake: FakeCollections
) -> None:
    # S11-011c: "visibility" is accepted (PRIVATE or TENANT); an unknown value is still 422.
    extras = (
        {"owner_user_id": "x"},
        {"tenant_id": "y"},
        {"visibility": "SHARED"},
        {"parent_id": None},
    )
    for extra in extras:
        response = client.post("/v1/collections", json={"name": "a", **extra}, headers=HEADERS)
        assert response.status_code == 422
        assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []


def test_patch_without_if_match_is_428_before_any_service_call(
    client: TestClient, fake: FakeCollections
) -> None:
    response = client.patch(f"/v1/collections/{CID}", json={"name": "x"}, headers=HEADERS)
    assert response.status_code == 428
    assert response.json()["code"] == "PRECONDITION_REQUIRED"
    assert fake.calls == []


@pytest.mark.parametrize("value", ['W/"1"', "*", "1"])
def test_patch_malformed_if_match_is_412_before_any_service_call(
    client: TestClient, fake: FakeCollections, value: str
) -> None:
    response = client.patch(
        f"/v1/collections/{CID}", json={"name": "x"}, headers={**HEADERS, "If-Match": value}
    )
    assert response.status_code == 412
    assert response.json()["code"] == "PRECONDITION_FAILED"
    assert fake.calls == []


def test_patch_passes_expected_revision_and_returns_new_etag(
    client: TestClient, fake: FakeCollections
) -> None:
    response = client.patch(
        f"/v1/collections/{CID}",
        json={"description": None},
        headers={**HEADERS, "If-Match": '"5"'},
    )
    assert response.status_code == 200
    assert response.headers["etag"] == '"6"'
    assert fake.calls == [("update", {"expected": 5, "fields": ["description"]})]


def test_patch_rejects_unknown_fields_and_null_name(
    client: TestClient, fake: FakeCollections
) -> None:
    headers = {**HEADERS, "If-Match": '"1"'}
    url = f"/v1/collections/{CID}"
    assert client.patch(url, json={"owner_user_id": "x"}, headers=headers).status_code == 422
    assert client.patch(url, json={"visibility": None}, headers=headers).status_code == 422
    assert client.patch(url, json={"name": None}, headers=headers).status_code == 422
    assert fake.calls == []


def test_delete_requires_if_match_and_returns_204_with_etag(
    client: TestClient, fake: FakeCollections
) -> None:
    assert client.delete(f"/v1/collections/{CID}", headers=HEADERS).status_code == 428
    response = client.delete(f"/v1/collections/{CID}", headers={**HEADERS, "If-Match": '"2"'})
    assert response.status_code == 204
    assert response.headers["etag"] == '"3"'
    assert fake.calls == [("archive", {"expected": 2})]


def test_attach_status_follows_created_flag(client: TestClient, fake: FakeCollections) -> None:
    response = client.post(
        f"/v1/collections/{CID}/documents", json={"document_id": str(DID)}, headers=HEADERS
    )
    assert response.status_code == 201
    assert response.json()["created"] is True
    assert response.json()["added_at"].startswith("2026-04-01T12:00:00")


def test_attach_rejects_extra_body_fields(client: TestClient, fake: FakeCollections) -> None:
    response = client.post(
        f"/v1/collections/{CID}/documents",
        json={"document_id": str(DID), "tenant_id": "x"},
        headers=HEADERS,
    )
    assert response.status_code == 422
    assert fake.calls == []


def test_detach_is_204(client: TestClient, fake: FakeCollections) -> None:
    response = client.delete(f"/v1/collections/{CID}/documents/{DID}", headers=HEADERS)
    assert response.status_code == 204


def test_list_validates_limit_cursor_and_context_pair_before_service(
    client: TestClient, fake: FakeCollections
) -> None:
    assert client.get("/v1/collections?limit=0", headers=HEADERS).status_code == 422
    assert client.get("/v1/collections?limit=101", headers=HEADERS).status_code == 422
    assert client.get("/v1/collections?cursor=bad", headers=HEADERS).status_code == 422
    assert client.get("/v1/collections?context_type=A", headers=HEADERS).status_code == 422
    assert fake.calls == []
    ok = client.get("/v1/collections?context_type=A&context_id=B", headers=HEADERS)
    assert ok.status_code == 200
    assert set(ok.json()) == {"items", "next_cursor"}
    assert fake.calls[-1][1]["context"] == ("A", "B", None)


def test_identity_is_required_on_collection_routes(
    client: TestClient, fake: FakeCollections
) -> None:
    response = client.get("/v1/collections")
    assert response.status_code == 401
    assert fake.calls == []


def test_service_error_maps_to_uniform_problem(client: TestClient, fake: FakeCollections) -> None:
    def missing(identity: Any, collection_id: UUID) -> None:
        raise CollectionError("COLLECTION_NOT_FOUND", 404, "Collection not found.")

    fake.get = missing  # type: ignore[method-assign]
    response = client.get(f"/v1/collections/{CID}", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["code"] == "COLLECTION_NOT_FOUND"
    assert response.json()["detail"] == "Collection not found."
