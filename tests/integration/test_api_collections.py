"""MVP-015: collection lifecycle and membership APIs over HTTP (real PostgreSQL and S3).

Requests go through Starlette's TestClient, so identity parsing, problem handlers, ETag/If-Match
handling and the threadpool run for real. The runtime role serves requests; the migrator role
(owner DSN) only reads counts and writes controlled fixtures (timestamps, lifecycle of documents).
Races use a per-operation gate inside the service transaction (CollectionHooks) and barriers.
No sleeps are used for ordering.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import boto3  # type: ignore[import-untyped]
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionHooks, CollectionService
from dkms.application.document_service import DocumentService
from dkms.application.read_service import ReadService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body

pytestmark = pytest.mark.integration

ALICE = factories.USER_ALICE
BOB = factories.USER_BOB
ADMIN = factories.USER_ADMIN
TEXT = b"Solicitud de permiso para colecciones.\n"
MAX_FILE = 64 * 1024
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
COLLECTION_NOT_FOUND = "COLLECTION_NOT_FOUND"
DOCUMENT_NOT_FOUND = "DOCUMENT_NOT_FOUND"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


# ----------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=8, max_overflow=16)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def owner(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(migrated_db.migrator_sqlalchemy_url)
    try:
        yield eng
    finally:
        eng.dispose()


class Env:
    """One tenant per test. Requests are made with real identity headers."""

    def __init__(
        self, *, engine: Engine, owner: Engine, settings: Settings, store: Any, tenant: str
    ) -> None:
        self.engine = engine
        self.owner = owner
        self.settings = settings
        self.store = store
        self.tenant = tenant
        self.factory = build_sessionmaker(engine)

    def app(self, hooks: CollectionHooks | None = None) -> FastAPI:
        return create_app(
            self.settings,
            services=ServiceContainer(
                self.settings,
                document_service=DocumentService(self.factory, self.store, self.settings),
                version_service=VersionService(self.factory, self.store, self.settings),
                read_service=ReadService(self.factory, self.store, self.settings),
                collection_service=CollectionService(self.factory, hooks=hooks),
            ),
        )

    # -- requests ----------------------------------------------------------------

    def call(
        self,
        app: FastAPI,
        method: str,
        path: str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
        roles: str | None = None,
        json_body: Any = None,
        if_match: str | None = None,
    ) -> Any:
        headers = {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant}
        if roles is not None:
            headers["X-User-Roles"] = roles
        if if_match is not None:
            headers["If-Match"] = if_match
        client = TestClient(app, raise_server_exceptions=False)
        return client.request(method, path, json=json_body, headers=headers)

    def create(self, app: FastAPI, name: str = "Permits", **extra: Any) -> dict[str, Any]:
        response = self.call(app, "POST", "/v1/collections", json_body={"name": name, **extra})
        assert response.status_code == 201, response.text
        result: dict[str, Any] = response.json()
        return result

    def upload(
        self,
        app: FastAPI,
        *,
        user: str = ALICE,
        visibility: str = "PRIVATE",
        collection_ids: list[str] | None = None,
        title: str = "Permit guide",
        tenant: str | None = None,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {"title": title, "language": "en", "visibility": visibility}
        if collection_ids is not None:
            metadata["collection_ids"] = collection_ids
        body = upload_body(
            TEXT, filename="guide.txt", metadata=json.dumps(metadata).encode("utf-8")
        )
        response = TestClient(app, raise_server_exceptions=False).post(
            "/v1/documents",
            content=body,
            headers={
                "X-User-Id": user,
                "X-Tenant-Id": tenant or self.tenant,
                "Idempotency-Key": f"coll-{uuid4().hex[:20]}",
                "Content-Type": CONTENT_TYPE,
            },
        )
        return response  # type: ignore[no-any-return]

    def upload_ok(self, app: FastAPI, **kwargs: Any) -> str:
        response = self.upload(app, **kwargs)
        assert response.status_code == 202, response.text
        document_id: str = response.json()["document_id"]
        return document_id

    # -- owner-role fixtures and inspection ------------------------------------------

    def sql(self, statement: str, **params: Any) -> None:
        with self.owner.begin() as conn:
            conn.execute(text(statement), {"t": self.tenant, **params})

    def set_document_lifecycle(self, document_id: str, lifecycle: str) -> None:
        self.sql(
            "UPDATE documents SET lifecycle_status = :life WHERE tenant_id = :t AND id = :d",
            life=lifecycle,
            d=UUID(document_id),
        )

    def insert_collection_at(self, name: str, when: datetime) -> str:
        """Owner-role insert with a chosen created_at (the identity trigger forbids updates)."""
        collection_id = uuid4()
        self.sql(
            """
            INSERT INTO collections (id, tenant_id, owner_user_id, name, visibility,
                lifecycle_status, row_revision, created_by, created_at, updated_at)
            VALUES (:id, :t, :u, :name, 'PRIVATE', 'ACTIVE', 1, :u, :ts, :ts)
            """,
            id=collection_id,
            u=ALICE,
            name=name,
            ts=when,
        )
        return str(collection_id)

    def insert_membership(self, collection_id: str, document_id: str, added_by: str) -> None:
        self.sql(
            """
            INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by)
            VALUES (:t, :c, :d, :u)
            """,
            c=UUID(collection_id),
            d=UUID(document_id),
            u=added_by,
        )

    def membership_rows(self, collection_id: str) -> list[tuple[str, str]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT document_id::text, added_by FROM collection_documents
                    WHERE tenant_id = :t AND collection_id = :c ORDER BY document_id
                    """
                ),
                {"t": self.tenant, "c": UUID(collection_id)},
            ).all()
        return [(str(r[0]), str(r[1])) for r in rows]

    def audit(self, *actions: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT action, outcome, collection_id::text AS collection_id,
                           document_id::text AS document_id
                    FROM audit_events
                    WHERE tenant_id = :t AND action = ANY(:actions)
                    ORDER BY occurred_at, id
                    """
                ),
                {"t": self.tenant, "actions": list(actions)},
            ).mappings()
            return [dict(row) for row in rows]

    def footprint(self) -> dict[str, Any]:
        """Counts that membership and lifecycle operations must never change."""
        with self.owner.connect() as conn:
            counts = {
                table: conn.execute(
                    text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),
                    {"t": self.tenant},
                ).scalar_one()
                for table in (
                    "processing_jobs",
                    "chunks",
                    "document_versions",
                    "index_generations",
                    "documents",
                )
            }
            versions = conn.execute(
                text(
                    "SELECT id::text, object_key, sha256 FROM document_versions "
                    "WHERE tenant_id = :t ORDER BY id"
                ),
                {"t": self.tenant},
            ).all()
        counts["versions"] = [tuple(row) for row in versions]
        counts["s3_objects"] = self.s3_object_count()
        return counts

    def s3_object_count(self) -> int:
        client = boto3.session.Session().client(
            "s3",
            endpoint_url=self.settings.s3_endpoint_url,
            region_name=self.settings.s3_region,
            aws_access_key_id=self.settings.s3_access_key_id.get_secret_value(),  # type: ignore[union-attr]
            aws_secret_access_key=self.settings.s3_secret_access_key.get_secret_value(),  # type: ignore[union-attr]
        )
        total = 0
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.settings.s3_bucket):
            total += len(page.get("Contents", []))
        return total


@pytest.fixture
def env(
    migrated_db: Any, engine: Engine, owner: Engine, s3_store: Any, s3_test_settings: Settings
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
        owner=owner,
        settings=settings,
        store=s3_store,
        tenant=f"tenant-coll-{uuid4().hex[:12]}",
    )


def problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["code"] == code
    assert body["status"] == status
    assert body["request_id"] == response.headers["x-request-id"]
    return body


def without_request_id(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "request_id"}


def run_together(calls: list[Callable[[], Any]]) -> list[Any]:
    """Start every call at once behind a barrier, so their requests overlap."""
    barrier = threading.Barrier(len(calls))

    def run(fn: Callable[[], Any]) -> Any:
        barrier.wait(timeout=30)
        return fn()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(run, fn) for fn in calls]
        return [future.result(timeout=120) for future in futures]


# ----------------------------------------------------------------------- lifecycle and ETag


def test_full_lifecycle_with_etag_per_revision(env: Env) -> None:
    app = env.app()
    created = env.call(
        app, "POST", "/v1/collections", json_body={"name": "Permits", "description": "d"}
    )
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    assert created.headers["etag"] == '"1"'
    assert created.headers["location"] == f"/v1/collections/{cid}"
    body = created.json()
    assert body["owner_user_id"] == ALICE
    assert body["visibility"] == "PRIVATE"
    assert body["status"] == "ACTIVE"
    assert body["row_revision"] == 1

    got = env.call(app, "GET", f"/v1/collections/{cid}")
    assert got.status_code == 200
    assert got.headers["etag"] == '"1"'

    listing = env.call(app, "GET", "/v1/collections")
    assert [item["id"] for item in listing.json()["items"]] == [cid]
    assert listing.json()["next_cursor"] is None

    patched = env.call(
        app, "PATCH", f"/v1/collections/{cid}", json_body={"name": "Renamed"}, if_match='"1"'
    )
    assert patched.status_code == 200, patched.text
    assert patched.headers["etag"] == '"2"'
    assert patched.json()["name"] == "Renamed"
    assert patched.json()["row_revision"] == 2

    archived = env.call(app, "DELETE", f"/v1/collections/{cid}", if_match='"2"')
    assert archived.status_code == 204, archived.text
    assert archived.headers["etag"] == '"3"'

    after = env.call(app, "GET", f"/v1/collections/{cid}")
    assert after.status_code == 200
    assert after.json()["status"] == "ARCHIVED"
    assert after.headers["etag"] == '"3"'
    assert env.call(app, "GET", "/v1/collections").json()["items"] == []

    actions = [
        row["action"]
        for row in env.audit("COLLECTION_CREATED", "COLLECTION_UPDATED", "COLLECTION_ARCHIVED")
    ]
    assert actions == ["COLLECTION_CREATED", "COLLECTION_UPDATED", "COLLECTION_ARCHIVED"]
    assert all(row["collection_id"] == cid for row in env.audit("COLLECTION_CREATED"))


def test_client_cannot_send_owner_tenant_or_parent(env: Env) -> None:
    # S11-011c: visibility is a real field now (PRIVATE/TENANT); an unknown value is still 422.
    app = env.app()
    for extra in (
        {"owner_user_id": BOB},
        {"tenant_id": "tenant-other"},
        {"visibility": "SHARED"},
        {"parent_id": None},
    ):
        response = env.call(app, "POST", "/v1/collections", json_body={"name": "x", **extra})
        problem(response, 422, "VALIDATION_ERROR")
    listing = env.call(app, "GET", "/v1/collections")
    assert listing.json()["items"] == []


def test_etag_precondition_rules_on_patch_and_archive(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}"

    # 428 when If-Match is absent (PATCH and DELETE).
    problem(env.call(app, "PATCH", path, json_body={"name": "x"}), 428, "PRECONDITION_REQUIRED")
    problem(env.call(app, "DELETE", path), 428, "PRECONDITION_REQUIRED")

    # Weak, wildcard, unquoted, list and empty values are malformed: 412.
    for bad in ('W/"1"', "*", "1", '"1", "1"', '""', '"0"', '"abc"'):
        problem(
            env.call(app, "PATCH", path, json_body={"name": "x"}, if_match=bad),
            412,
            "PRECONDITION_FAILED",
        )
        problem(env.call(app, "DELETE", path, if_match=bad), 412, "PRECONDITION_FAILED")

    # Stale revision: 412 for both operations, and nothing changed.
    assert env.call(app, "PATCH", path, json_body={"name": "v2"}, if_match='"1"').status_code == 200
    problem(
        env.call(app, "PATCH", path, json_body={"name": "stale"}, if_match='"1"'),
        412,
        "PRECONDITION_FAILED",
    )
    problem(env.call(app, "DELETE", path, if_match='"1"'), 412, "PRECONDITION_FAILED")
    current = env.call(app, "GET", path).json()
    assert current["name"] == "v2"
    assert current["row_revision"] == 2


def test_empty_patch_requires_if_match_and_does_not_bump_revision(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}"
    problem(env.call(app, "PATCH", path, json_body={}), 428, "PRECONDITION_REQUIRED")

    response = env.call(app, "PATCH", path, json_body={}, if_match='"1"')
    assert response.status_code == 200
    assert response.headers["etag"] == '"1"'
    assert response.json()["row_revision"] == 1
    assert env.audit("COLLECTION_UPDATED") == []


def test_patch_omitted_versus_null_semantics(env: Env) -> None:
    app = env.app()
    cid = env.create(
        app,
        description="old",
        context_type="PROCESS",
        context_id="BUILDING_PERMIT",
        context_system="GEO",
    )["id"]
    path = f"/v1/collections/{cid}"

    # Omitted fields keep their values.
    response = env.call(app, "PATCH", path, json_body={"name": "Only name"}, if_match='"1"')
    assert response.status_code == 200
    assert response.json()["description"] == "old"
    assert response.json()["context_system"] == "GEO"

    # Explicit null clears nullable fields, including the whole context triple.
    cleared = env.call(
        app,
        "PATCH",
        path,
        json_body={
            "description": None,
            "context_type": None,
            "context_id": None,
            "context_system": None,
        },
        if_match='"2"',
    )
    assert cleared.status_code == 200, cleared.text
    body = cleared.json()
    assert body["description"] is None
    assert (body["context_type"], body["context_id"], body["context_system"]) == (None, None, None)

    # name cannot be cleared.
    problem(
        env.call(app, "PATCH", path, json_body={"name": None}, if_match='"3"'),
        422,
        "VALIDATION_ERROR",
    )


def test_merged_context_pair_is_validated_against_the_locked_row(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}"
    # Only context_id is set; the stored type is null, so the merged pair is incomplete.
    problem(
        env.call(app, "PATCH", path, json_body={"context_id": "X"}, if_match='"1"'),
        422,
        "VALIDATION_ERROR",
    )
    # A system without a pair is refused as well.
    problem(
        env.call(app, "PATCH", path, json_body={"context_system": "GEO"}, if_match='"1"'),
        422,
        "VALIDATION_ERROR",
    )
    # A failed validation does not bump the revision.
    assert env.call(app, "GET", path).json()["row_revision"] == 1
    # Setting the pair together is valid.
    ok = env.call(
        app,
        "PATCH",
        path,
        json_body={"context_type": "PROCESS", "context_id": "X"},
        if_match='"1"',
    )
    assert ok.status_code == 200, ok.text
    # Clearing only the type while the ID stays set is refused.
    problem(
        env.call(app, "PATCH", path, json_body={"context_type": None}, if_match='"2"'),
        422,
        "VALIDATION_ERROR",
    )


def test_create_and_list_context_pair_filters(env: Env) -> None:
    app = env.app()
    match = env.create(app, "Matched", context_type="PROCESS", context_id="P1")
    env.create(app, "Other", context_type="PROCESS", context_id="P2")
    env.create(app, "Plain")
    listing = env.call(app, "GET", "/v1/collections").json()
    assert len(listing["items"]) == 3
    filtered = env.call(app, "GET", "/v1/collections?context_type=PROCESS&context_id=P1").json()
    assert [item["id"] for item in filtered["items"]] == [match["id"]]
    unpaired = env.call(app, "GET", "/v1/collections?context_type=PROCESS")
    problem(unpaired, 422, "VALIDATION_ERROR")
    system_only = env.call(app, "GET", "/v1/collections?context_system=GEO")
    problem(system_only, 422, "VALIDATION_ERROR")


def test_collection_list_pagination_with_equal_timestamps(env: Env) -> None:
    app = env.app()
    same = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    ids = [env.insert_collection_at(f"c{i}", same) for i in range(5)]
    seen: list[str] = []
    cursor: str | None = None
    while True:
        query = "/v1/collections?limit=2" + (f"&cursor={cursor}" if cursor else "")
        page = env.call(app, "GET", query).json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(ids)
    assert len(seen) == len(set(seen)) == 5


def test_list_limit_bounds_and_no_totals(env: Env) -> None:
    app = env.app()
    env.create(app)
    problem(env.call(app, "GET", "/v1/collections?limit=0"), 422, "VALIDATION_ERROR")
    problem(env.call(app, "GET", "/v1/collections?limit=101"), 422, "VALIDATION_ERROR")
    problem(env.call(app, "GET", "/v1/collections?cursor=garbage"), 422, "VALIDATION_ERROR")
    body = env.call(app, "GET", "/v1/collections").json()
    assert set(body) == {"items", "next_cursor"}


def test_archive_is_idempotent_only_at_the_current_revision(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}"
    assert env.call(app, "DELETE", path, if_match='"1"').status_code == 204
    again = env.call(app, "DELETE", path, if_match='"2"')
    assert again.status_code == 204
    assert again.headers["etag"] == '"2"'
    problem(env.call(app, "DELETE", path, if_match='"1"'), 412, "PRECONDITION_FAILED")
    assert len(env.audit("COLLECTION_ARCHIVED")) == 1


# ----------------------------------------------------------------------- archived state


def test_archived_collection_refuses_writes_but_allows_detach_and_reads(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    document_id = env.upload_ok(app, collection_ids=[cid])
    assert env.call(app, "DELETE", f"/v1/collections/{cid}", if_match='"1"').status_code == 204
    path = f"/v1/collections/{cid}"

    problem(
        env.call(app, "PATCH", path, json_body={"name": "x"}, if_match='"2"'),
        409,
        "COLLECTION_ARCHIVED",
    )
    other = env.upload_ok(app)
    problem(
        env.call(app, "POST", f"{path}/documents", json_body={"document_id": other}),
        409,
        "COLLECTION_ARCHIVED",
    )
    assert env.call(app, "GET", path).status_code == 200
    members = env.call(app, "GET", f"{path}/documents").json()
    assert [item["id"] for item in members["items"]] == [document_id]
    assert env.call(app, "DELETE", f"{path}/documents/{document_id}").status_code == 204
    assert env.call(app, "DELETE", f"{path}/documents/{document_id}").status_code == 204


def test_upload_and_document_filter_refuse_archived_collections(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    env.upload_ok(app, collection_ids=[cid], title="Before archive")
    assert env.call(app, "DELETE", f"/v1/collections/{cid}", if_match='"1"').status_code == 204

    problem(
        env.call(app, "GET", f"/v1/documents?collection_id={cid}"),
        409,
        "COLLECTION_ARCHIVED",
    )
    rejected = env.upload(app, collection_ids=[cid], title="After archive")
    problem(rejected, 409, "COLLECTION_ARCHIVED")


# ----------------------------------------------------------------------- membership


def test_one_document_in_two_collections_lists_in_both(env: Env) -> None:
    app = env.app()
    first = env.create(app, "First")["id"]
    second = env.create(app, "Second")["id"]
    document_id = env.upload_ok(app)
    for cid in (first, second):
        response = env.call(
            app, "POST", f"/v1/collections/{cid}/documents", json_body={"document_id": document_id}
        )
        assert response.status_code == 201, response.text
    for cid in (first, second):
        members = env.call(app, "GET", f"/v1/collections/{cid}/documents").json()
        assert [item["id"] for item in members["items"]] == [document_id]
        item = members["items"][0]
        assert item["current_version_id"] is not None
        assert "search_version_id" in item
        assert "processing" in item


def test_attach_replay_returns_200_with_the_original_added_at(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    document_id = env.upload_ok(app)
    path = f"/v1/collections/{cid}/documents"
    first = env.call(app, "POST", path, json_body={"document_id": document_id})
    assert first.status_code == 201
    assert first.json()["created"] is True
    second = env.call(app, "POST", path, json_body={"document_id": document_id})
    assert second.status_code == 200
    assert second.json()["created"] is False
    assert second.json()["added_at"] == first.json()["added_at"]
    assert len(env.membership_rows(cid)) == 1
    assert [row["action"] for row in env.audit("COLLECTION_DOCUMENT_ATTACHED")] == [
        "COLLECTION_DOCUMENT_ATTACHED"
    ]


def test_detach_is_idempotent_and_audited_only_when_a_row_is_removed(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    document_id = env.upload_ok(app, collection_ids=[cid])
    path = f"/v1/collections/{cid}/documents/{document_id}"
    assert env.call(app, "DELETE", path).status_code == 204
    assert env.call(app, "DELETE", path).status_code == 204
    assert env.membership_rows(cid) == []
    detached = env.audit("COLLECTION_DOCUMENT_DETACHED")
    assert len(detached) == 1
    assert detached[0]["collection_id"] == cid


def test_attach_refuses_unknown_document_and_archived_document(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}/documents"
    missing = env.call(app, "POST", path, json_body={"document_id": str(uuid4())})
    problem(missing, 404, DOCUMENT_NOT_FOUND)
    document_id = env.upload_ok(app)
    env.set_document_lifecycle(document_id, "ARCHIVED")
    archived = env.call(app, "POST", path, json_body={"document_id": document_id})
    problem(archived, 404, DOCUMENT_NOT_FOUND)
    assert env.membership_rows(cid) == []


def test_detach_requires_document_readability_even_without_membership(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    bob_private = env.upload_ok(app, user=BOB, visibility="PRIVATE")
    unreadable = env.call(app, "DELETE", f"/v1/collections/{cid}/documents/{bob_private}")
    problem(unreadable, 404, DOCUMENT_NOT_FOUND)
    missing = env.call(app, "DELETE", f"/v1/collections/{cid}/documents/{uuid4()}")
    problem(missing, 404, DOCUMENT_NOT_FOUND)
    # A readable document with no membership detaches as a 204 no-op.
    tenant_doc = env.upload_ok(app, user=BOB, visibility="TENANT")
    detach = env.call(app, "DELETE", f"/v1/collections/{cid}/documents/{tenant_doc}")
    assert detach.status_code == 204
    assert env.audit("COLLECTION_DOCUMENT_DETACHED") == []


def test_members_list_applies_document_read_policy_independently(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    alice_doc = env.upload_ok(app, title="Alice own")
    env.insert_membership(cid, alice_doc, ALICE)
    bob_private = env.upload_ok(app, user=BOB, visibility="PRIVATE", title="Bob private")
    bob_tenant = env.upload_ok(app, user=BOB, visibility="TENANT", title="Bob shared")
    # Membership rows that exist without an attach by Alice (for example, an earlier upload).
    env.insert_membership(cid, bob_private, BOB)
    env.insert_membership(cid, bob_tenant, BOB)

    members = env.call(app, "GET", f"/v1/collections/{cid}/documents").json()
    listed = {item["id"] for item in members["items"]}
    assert listed == {alice_doc, bob_tenant}
    assert bob_private not in listed
    # No count of hidden members leaks.
    assert set(members) == {"items", "next_cursor"}


def test_members_list_pagination_with_equal_timestamps(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    docs = [env.upload_ok(app, title=f"doc {i}") for i in range(4)]
    for doc in docs:
        env.insert_membership(cid, doc, ALICE)
    same = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    env.sql(
        "UPDATE documents SET created_at = :ts WHERE tenant_id = :t",
        ts=same,
    )
    seen: list[str] = []
    cursor: str | None = None
    while True:
        query = f"/v1/collections/{cid}/documents?limit=3" + (f"&cursor={cursor}" if cursor else "")
        page = env.call(app, "GET", query).json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(docs)
    assert len(seen) == len(set(seen)) == 4


def test_collection_filter_on_documents_list_uses_membership(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    in_collection = env.upload_ok(app, collection_ids=[cid], title="In")
    env.upload_ok(app, title="Out")
    listed = env.call(app, "GET", f"/v1/documents?collection_id={cid}").json()
    assert [item["id"] for item in listed["items"]] == [in_collection]


# ----------------------------------------------------------------------- authorization


def test_bob_in_same_tenant_gets_the_uniform_404_for_alice_collection(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    doc = env.upload_ok(app)
    path = f"/v1/collections/{cid}"
    expected = None
    responses = [
        env.call(app, "GET", path, user=BOB),
        env.call(app, "PATCH", path, user=BOB, json_body={"name": "x"}, if_match='"1"'),
        env.call(app, "DELETE", path, user=BOB, if_match='"1"'),
        env.call(app, "POST", f"{path}/documents", user=BOB, json_body={"document_id": doc}),
        env.call(app, "DELETE", f"{path}/documents/{doc}", user=BOB),
        env.call(app, "GET", f"{path}/documents", user=BOB),
    ]
    for response in responses:
        body = without_request_id(problem(response, 404, COLLECTION_NOT_FOUND))
        if expected is None:
            expected = body
        assert body == expected
    # Missing and foreign collections give the same body too.
    missing = env.call(app, "GET", f"/v1/collections/{uuid4()}")
    assert without_request_id(problem(missing, 404, COLLECTION_NOT_FOUND)) == expected
    # Alice's state is unchanged.
    assert env.call(app, "GET", path).json()["name"] == "Permits"
    assert env.membership_rows(cid) == []


def test_bob_lists_only_his_own_collections(env: Env) -> None:
    app = env.app()
    env.create(app, "Alice only")
    bob_created = env.call(app, "POST", "/v1/collections", user=BOB, json_body={"name": "Bob"})
    assert bob_created.status_code == 201
    listing = env.call(app, "GET", "/v1/collections", user=BOB).json()
    assert [item["name"] for item in listing["items"]] == ["Bob"]


def test_bob_attaches_alice_tenant_document_but_not_her_private_one(env: Env) -> None:
    app = env.app()
    bob_cid = env.call(
        app, "POST", "/v1/collections", user=BOB, json_body={"name": "Bob folder"}
    ).json()["id"]
    path = f"/v1/collections/{bob_cid}/documents"
    alice_tenant_doc = env.upload_ok(app, visibility="TENANT", title="Alice tenant")
    alice_private_doc = env.upload_ok(app, visibility="PRIVATE", title="Alice private")
    # Association needs READ of the document (TENANT) and MANAGE of Bob's own collection.
    shared = env.call(app, "POST", path, user=BOB, json_body={"document_id": alice_tenant_doc})
    assert shared.status_code == 201, shared.text
    assert shared.json()["created"] is True
    # Alice's PRIVATE document is not readable by Bob: refused with the existing denial code.
    hidden = env.call(app, "POST", path, user=BOB, json_body={"document_id": alice_private_doc})
    problem(hidden, 404, DOCUMENT_NOT_FOUND)
    assert env.membership_rows(bob_cid) == [(alice_tenant_doc, BOB)]

    bob_doc = env.upload_ok(app, user=BOB, visibility="PRIVATE", title="Bob doc")
    own = env.call(app, "POST", path, user=BOB, json_body={"document_id": bob_doc})
    assert own.status_code == 201, own.text


def test_tenant_document_associates_into_a_managed_collection(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    bob_tenant_doc = env.upload_ok(app, user=BOB, visibility="TENANT")
    # Alice owns the collection and may READ Bob's TENANT document: association succeeds.
    # Document write stays owner/admin only, but association does not require it.
    response = env.call(
        app,
        "POST",
        f"/v1/collections/{cid}/documents",
        json_body={"document_id": bob_tenant_doc},
    )
    assert response.status_code == 201, response.text
    assert env.membership_rows(cid) == [(bob_tenant_doc, ALICE)]


def test_bob_cannot_attach_into_alice_collection_even_a_readable_document(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    alice_tenant_doc = env.upload_ok(app, visibility="TENANT")
    bob_tenant_doc = env.upload_ok(app, user=BOB, visibility="TENANT")
    # Bob may READ both documents, but he may not MANAGE Alice's collection (TENANT grants none).
    for document_id in (alice_tenant_doc, bob_tenant_doc):
        response = env.call(
            app,
            "POST",
            f"/v1/collections/{cid}/documents",
            user=BOB,
            json_body={"document_id": document_id},
        )
        problem(response, 404, COLLECTION_NOT_FOUND)
    assert env.membership_rows(cid) == []


def test_cross_tenant_association_is_refused_in_both_directions(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    local_doc = env.upload_ok(app, visibility="TENANT")
    other = f"tenant-other-{uuid4().hex[:8]}"
    foreign_doc = env.upload(app, tenant=other, visibility="TENANT")
    assert foreign_doc.status_code == 202, foreign_doc.text
    # A document of another tenant is not found, even when it is TENANT-visible there.
    foreign_attach = env.call(
        app,
        "POST",
        f"/v1/collections/{cid}/documents",
        json_body={"document_id": foreign_doc.json()["document_id"]},
    )
    problem(foreign_attach, 404, DOCUMENT_NOT_FOUND)
    # A collection of this tenant is not found from another tenant, whatever the document.
    foreign_collection = env.call(
        app,
        "POST",
        f"/v1/collections/{cid}/documents",
        tenant=other,
        json_body={"document_id": local_doc},
    )
    problem(foreign_collection, 404, COLLECTION_NOT_FOUND)
    assert env.membership_rows(cid) == []


def test_tenant_admin_manages_other_collections_in_the_tenant_only(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    admin = env.call(app, "GET", f"/v1/collections/{cid}", user=ADMIN, roles="DKMS_ADMIN")
    assert admin.status_code == 200
    patched = env.call(
        app,
        "PATCH",
        f"/v1/collections/{cid}",
        user=ADMIN,
        roles="DKMS_ADMIN",
        json_body={"name": "Admin renamed"},
        if_match='"1"',
    )
    assert patched.status_code == 200, patched.text
    other_tenant = env.call(
        app,
        "GET",
        f"/v1/collections/{cid}",
        user=ADMIN,
        roles="DKMS_ADMIN",
        tenant=f"tenant-other-{uuid4().hex[:8]}",
    )
    problem(other_tenant, 404, COLLECTION_NOT_FOUND)


def test_same_user_id_in_another_tenant_sees_nothing(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    other = f"tenant-other-{uuid4().hex[:8]}"
    listing = env.call(app, "GET", "/v1/collections", tenant=other)
    assert listing.json() == {"items": [], "next_cursor": None}
    body = without_request_id(
        problem(
            env.call(app, "GET", f"/v1/collections/{cid}", tenant=other), 404, COLLECTION_NOT_FOUND
        )
    )
    assert body == without_request_id(
        problem(
            env.call(app, "GET", f"/v1/collections/{uuid4()}", tenant=other),
            404,
            COLLECTION_NOT_FOUND,
        )
    )


# ----------------------------------------------------------------------- concurrency


def test_parallel_patch_with_the_same_if_match_applies_once(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}"

    def patch(name: str) -> Callable[[], Any]:
        return lambda: env.call(app, "PATCH", path, json_body={"name": name}, if_match='"1"')

    responses = run_together([patch("first"), patch("second")])
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 412], [r.text for r in responses]
    loser = next(r for r in responses if r.status_code == 412)
    problem(loser, 412, "PRECONDITION_FAILED")
    current = env.call(app, "GET", path).json()
    assert current["row_revision"] == 2
    assert current["name"] in {"first", "second"}


def test_parallel_attach_of_the_same_pair_creates_one_membership(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    document_id = env.upload_ok(app)
    path = f"/v1/collections/{cid}/documents"

    responses = run_together(
        [
            lambda: env.call(app, "POST", path, json_body={"document_id": document_id}),
            lambda: env.call(app, "POST", path, json_body={"document_id": document_id}),
        ]
    )
    assert sorted(r.status_code for r in responses) == [200, 201]
    rows = env.membership_rows(cid)
    assert rows == [(document_id, ALICE)]
    assert len(env.audit("COLLECTION_DOCUMENT_ATTACHED")) == 1


def _gate(operation: str) -> tuple[CollectionHooks, threading.Event, threading.Event]:
    """Hold the transaction of one operation right after its collection row lock is taken."""
    reached = threading.Event()
    release = threading.Event()
    fired = threading.Event()

    def on_locked(name: str) -> None:
        if name == operation and not fired.is_set():
            fired.set()
            reached.set()
            assert release.wait(timeout=60), "gate was never released"

    return CollectionHooks(on_collection_locked=on_locked), reached, release


def test_attach_then_archive_race_keeps_the_membership(env: Env) -> None:
    """Attach holds the collection lock and archive waits. Attach commits first, so it survives."""
    hooks, reached, release = _gate("attach")
    app = env.app(hooks=hooks)
    cid = env.create(app)["id"]
    document_id = env.upload_ok(app)
    path = f"/v1/collections/{cid}"
    results: dict[str, Any] = {}

    attach_thread = threading.Thread(
        target=lambda: results.__setitem__(
            "attach",
            env.call(app, "POST", f"{path}/documents", json_body={"document_id": document_id}),
        )
    )
    attach_thread.start()
    assert reached.wait(timeout=60)
    archive_thread = threading.Thread(
        target=lambda: results.__setitem__("archive", env.call(app, "DELETE", path, if_match='"1"'))
    )
    archive_thread.start()
    release.set()
    attach_thread.join(timeout=120)
    archive_thread.join(timeout=120)

    assert results["attach"].status_code == 201, results["attach"].text
    assert results["archive"].status_code == 204, results["archive"].text
    assert env.membership_rows(cid) == [(document_id, ALICE)]
    assert env.call(app, "GET", path).json()["status"] == "ARCHIVED"


def test_archive_then_attach_race_never_adds_after_archive(env: Env) -> None:
    """Archive holds the collection lock; attach waits and then sees ARCHIVED: 409, no row."""
    hooks, reached, release = _gate("archive")
    app = env.app(hooks=hooks)
    cid = env.create(app)["id"]
    document_id = env.upload_ok(app)
    path = f"/v1/collections/{cid}"
    results: dict[str, Any] = {}

    archive_thread = threading.Thread(
        target=lambda: results.__setitem__("archive", env.call(app, "DELETE", path, if_match='"1"'))
    )
    archive_thread.start()
    assert reached.wait(timeout=60)
    attach_thread = threading.Thread(
        target=lambda: results.__setitem__(
            "attach",
            env.call(app, "POST", f"{path}/documents", json_body={"document_id": document_id}),
        )
    )
    attach_thread.start()
    release.set()
    archive_thread.join(timeout=120)
    attach_thread.join(timeout=120)

    assert results["archive"].status_code == 204, results["archive"].text
    problem(results["attach"], 409, "COLLECTION_ARCHIVED")
    assert env.membership_rows(cid) == []
    assert env.audit("COLLECTION_DOCUMENT_ATTACHED") == []


# ----------------------------------------------------------------------- invariants


def test_membership_and_lifecycle_never_touch_jobs_objects_or_versions(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    doc_a = env.upload_ok(app, title="A")
    doc_b = env.upload_ok(app, title="B")
    before = env.footprint()

    path = f"/v1/collections/{cid}"
    attach_a = env.call(app, "POST", f"{path}/documents", json_body={"document_id": doc_a})
    attach_b = env.call(app, "POST", f"{path}/documents", json_body={"document_id": doc_b})
    assert attach_a.status_code == 201
    assert attach_b.status_code == 201
    assert env.call(app, "DELETE", f"{path}/documents/{doc_a}").status_code == 204
    renamed = env.call(app, "PATCH", path, json_body={"name": "renamed"}, if_match='"1"')
    assert renamed.status_code == 200
    assert env.call(app, "DELETE", path, if_match='"2"').status_code == 204

    assert env.footprint() == before


def test_audit_rows_exist_per_mutation_and_none_for_no_ops(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    path = f"/v1/collections/{cid}"
    doc = env.upload_ok(app)
    env.call(app, "PATCH", path, json_body={}, if_match='"1"')  # no-op
    env.call(app, "POST", f"{path}/documents", json_body={"document_id": doc})
    env.call(app, "POST", f"{path}/documents", json_body={"document_id": doc})  # replay
    env.call(app, "DELETE", f"{path}/documents/{doc}")
    env.call(app, "DELETE", f"{path}/documents/{doc}")  # no row: no audit
    env.call(app, "PATCH", path, json_body={"name": "x"}, if_match='"1"')
    env.call(app, "DELETE", path, if_match='"2"')
    env.call(app, "DELETE", path, if_match='"3"')  # idempotent: no audit

    actions = [
        row["action"]
        for row in env.audit(
            "COLLECTION_CREATED",
            "COLLECTION_UPDATED",
            "COLLECTION_ARCHIVED",
            "COLLECTION_DOCUMENT_ATTACHED",
            "COLLECTION_DOCUMENT_DETACHED",
        )
    ]
    assert actions == [
        "COLLECTION_CREATED",
        "COLLECTION_DOCUMENT_ATTACHED",
        "COLLECTION_DOCUMENT_DETACHED",
        "COLLECTION_UPDATED",
        "COLLECTION_ARCHIVED",
    ]
    assert all(row["outcome"] == "SUCCESS" for row in env.audit("COLLECTION_CREATED"))


def test_archive_keeps_memberships_documents_and_originals(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    doc = env.upload_ok(app, collection_ids=[cid])
    before = env.footprint()
    assert env.call(app, "DELETE", f"/v1/collections/{cid}", if_match='"1"').status_code == 204
    assert env.membership_rows(cid) == [(doc, ALICE)]
    assert env.footprint() == before
    content = env.call(app, "GET", f"/v1/documents/{doc}")
    assert content.status_code == 200


def test_document_scoped_responses_never_expose_storage_keys(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    doc = env.upload_ok(app, collection_ids=[cid])
    for response in (
        env.call(app, "GET", f"/v1/collections/{cid}/documents"),
        env.call(app, "GET", f"/v1/collections/{cid}"),
    ):
        assert "object_key" not in response.text
        assert "s3://" not in response.text
    assert doc in env.call(app, "GET", f"/v1/collections/{cid}/documents").text


def test_create_timestamps_are_utc_and_monotonic_fields_present(env: Env) -> None:
    app = env.app()
    body = env.create(app)
    created = datetime.fromisoformat(body["created_at"].replace("Z", "+00:00"))
    assert created.utcoffset() == timedelta(0)
    assert body["updated_at"] == body["created_at"]


def _walk(app: FastAPI, env: Env, path: str, limit: int) -> list[str]:
    """Follow next_cursor to the end. Returns every ID in order."""
    separator = "&" if "?" in path else "?"
    seen: list[str] = []
    cursor: str | None = None
    while True:
        query = f"{path}{separator}limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        page = env.call(app, "GET", query).json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return seen


def test_cursor_keeps_microseconds_and_equal_values_for_collections(env: Env) -> None:
    app = env.app()
    base = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    stamps = [
        base,
        base,
        base + timedelta(microseconds=1),
        base + timedelta(microseconds=1),
        base + timedelta(microseconds=2),
        base + timedelta(microseconds=999_999),
    ]
    ids = [env.insert_collection_at(f"m{i}", ts) for i, ts in enumerate(stamps)]
    for limit in (1, 2, 3):
        seen = _walk(app, env, "/v1/collections", limit)
        assert len(seen) == len(set(seen)) == len(ids), limit
        assert sorted(seen) == sorted(ids), limit


def test_cursor_keeps_microseconds_and_equal_values_for_members(env: Env) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    docs = [env.upload_ok(app, title=f"doc {i}") for i in range(6)]
    base = datetime(2026, 5, 6, 7, 8, 9, tzinfo=UTC)
    stamps = [
        base,
        base,
        base + timedelta(microseconds=1),
        base + timedelta(microseconds=1),
        base + timedelta(microseconds=2),
        base + timedelta(microseconds=999_999),
    ]
    for doc, ts in zip(docs, stamps, strict=True):
        env.insert_membership(cid, doc, ALICE)
        env.sql(
            "UPDATE documents SET created_at = :ts WHERE tenant_id = :t AND id = :d",
            ts=ts,
            d=UUID(doc),
        )
    for limit in (1, 2, 3):
        seen = _walk(app, env, f"/v1/collections/{cid}/documents", limit)
        assert len(seen) == len(set(seen)) == len(docs), limit
        assert sorted(seen) == sorted(docs), limit


def test_detach_deletes_an_existing_membership_even_when_the_document_is_unreadable(
    env: Env,
) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    bob_private = env.upload_ok(app, user=BOB, visibility="PRIVATE")
    # The membership exists, but Alice cannot read Bob's PRIVATE document.
    env.insert_membership(cid, bob_private, BOB)
    response = env.call(app, "DELETE", f"/v1/collections/{cid}/documents/{bob_private}")
    assert response.status_code == 204, response.text
    assert env.membership_rows(cid) == []
    assert len(env.audit("COLLECTION_DOCUMENT_DETACHED")) == 1


def test_detach_of_unreadable_document_without_membership_stays_404_and_unaudited(
    env: Env,
) -> None:
    app = env.app()
    cid = env.create(app)["id"]
    bob_private = env.upload_ok(app, user=BOB, visibility="PRIVATE")
    problem(
        env.call(app, "DELETE", f"/v1/collections/{cid}/documents/{bob_private}"),
        404,
        DOCUMENT_NOT_FOUND,
    )
    assert env.audit("COLLECTION_DOCUMENT_DETACHED") == []


def test_patch_with_unchanged_values_is_a_noop_and_a_real_change_bumps_once(env: Env) -> None:
    app = env.app()
    cid = env.create(app, "Same", description="d", context_type="PROCESS", context_id="P1")["id"]
    path = f"/v1/collections/{cid}"
    same = env.call(
        app,
        "PATCH",
        path,
        json_body={
            "name": "Same",
            "description": "d",
            "context_type": "PROCESS",
            "context_id": "P1",
        },
        if_match='"1"',
    )
    assert same.status_code == 200, same.text
    assert same.headers["etag"] == '"1"'
    assert same.json()["row_revision"] == 1
    assert env.audit("COLLECTION_UPDATED") == []

    real = env.call(
        app, "PATCH", path, json_body={"name": "Changed", "description": "d"}, if_match='"1"'
    )
    assert real.status_code == 200, real.text
    assert real.headers["etag"] == '"2"'
    assert len(env.audit("COLLECTION_UPDATED")) == 1

    repeat = env.call(app, "PATCH", path, json_body={"name": "Changed"}, if_match='"2"')
    assert repeat.status_code == 200
    assert repeat.headers["etag"] == '"2"'
    assert len(env.audit("COLLECTION_UPDATED")) == 1
