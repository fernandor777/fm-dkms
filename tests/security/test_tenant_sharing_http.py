"""S11-011d: TENANT sharing over HTTP, security view (real PostgreSQL and HTTP S3).

Every request goes through Starlette's TestClient with the runtime role, so identity headers,
problem handlers, the authorization predicates and the audit writes run for real. Published
content is built through the real staging and publication code (``integration.helpers_indexing``),
because keyword search needs chunks in the active generation. Search here is KEYWORD mode only:
no embedding is called, so no fake vector is involved and the results prove authorization, not
retrieval quality.

Covered (design v0.3.0, DKMS-011):
1. A same-tenant user reads, lists and searches a TENANT document; a PRIVATE one is a uniform 404
   and absent from lists and search. PATCH PRIVATE -> TENANT -> PRIVATE takes effect on the next
   request for read, list and search.
2. Another user attaches a TENANT document to her own collection; a PRIVATE document is a uniform
   404 on attach; append and PATCH on the TENANT document are the uniform 404 and change nothing.
3. A TENANT collection is readable with its members. Hidden members add no entry, no count and no
   page boundary: the member response with and without a hidden member is identical.
4. Another user cannot PATCH, archive, attach to or detach from a TENANT collection (uniform 404).
5. Another tenant (the same subject ID, or its admin) gets the uniform 404 or zero results for
   every object, search included. ``scope=shared`` never lists a PRIVATE collection of another
   user, even for an admin of the same tenant.
6. DOCUMENT_VISIBILITY_CHANGED and COLLECTION_VISIBILITY_CHANGED rows carry only old and new in
   their metadata: no title, filename, marker or collection name.

The HTTP authorization matrix over every route is tests/e2e/authz_matrix.py (S11-011d).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionService
from dkms.application.document_service import DocumentService
from dkms.application.document_visibility_service import DocumentVisibilityService
from dkms.application.read_service import ReadService
from dkms.application.search_service import SearchService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body
from integration import conftest as db_fixtures
from integration.helpers_indexing import Env

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Reuse the migrated throwaway database and the S3 store from tests/integration/conftest.py.
admin_dsn = db_fixtures.admin_dsn
runtime_base_dsn = db_fixtures.runtime_base_dsn
migrated_db = db_fixtures.migrated_db
s3_test_settings = db_fixtures.s3_test_settings
s3_store = db_fixtures.s3_store

ALICE = factories.USER_ALICE
BOB = factories.USER_BOB
ADMIN = factories.USER_ADMIN
ADMIN_ROLES = "DKMS_ADMIN"
ALPHABET = "abcdefghij"
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _letters(hex_text: str) -> str:
    """A lowercase, letters-only token: one lexeme for the keyword search."""
    return "".join(ALPHABET[int(ch, 16) % len(ALPHABET)] for ch in hex_text)


def _problem(response: Any) -> dict[str, Any]:
    """The problem body without the per-request fields."""
    body: dict[str, Any] = dict(response.json())
    body.pop("request_id", None)
    body.pop("instance", None)
    return body


def assert_uniform_404(denied: Any, missing: Any, code: str | None = None) -> None:
    """Denied is the same 404 problem as a never-existing resource, never a 403."""
    assert denied.status_code == 404, denied.text
    assert missing.status_code == 404, missing.text
    assert denied.headers["content-type"] == "application/problem+json"
    assert _problem(denied) == _problem(missing), (denied.text, missing.text)
    if code is not None:
        assert denied.json()["code"] == code, denied.text


def ids_of(response: Any) -> set[str]:
    assert response.status_code == 200, response.text
    return {str(item["id"]) for item in response.json()["items"]}


@dataclass(frozen=True)
class Published:
    """One indexed document: its IDs and the strings that must never leak to other users."""

    document_id: UUID
    version_id: UUID
    title: str
    marker: str
    filename: str


class Ctx:
    """One tenant pair per test. Tenant B is never populated by this module."""

    def __init__(
        self,
        *,
        client: TestClient,
        env: Env,
        runtime: Engine,
        tenant_a: str,
        tenant_b: str,
    ) -> None:
        self.client = client
        self.env = env
        self.runtime = runtime
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b

    # -- requests ---------------------------------------------------------------------

    def call(
        self,
        method: str,
        path: str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
        roles: str | None = None,
        json_body: Any = None,
        if_match: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        headers = {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant_a}
        if roles is not None:
            headers["X-User-Roles"] = roles
        if if_match is not None:
            headers["If-Match"] = if_match
        return self.client.request(method, path, json=json_body, headers=headers, params=params)

    def etag(self, document_id: UUID | str, user: str = ALICE) -> str:
        """The current document ETag, from the body's row_revision (GET sends no ETag)."""
        body = self.call("GET", f"/v1/documents/{document_id}", user=user).json()
        return f'"{body["row_revision"]}"'

    def set_visibility(
        self,
        document_id: UUID | str,
        value: str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
        roles: str | None = None,
        if_match: str | None = None,
    ) -> Any:
        return self.call(
            "PATCH",
            f"/v1/documents/{document_id}",
            user=user,
            tenant=tenant,
            roles=roles,
            json_body={"visibility": value},
            if_match=if_match or self.etag(document_id),
        )

    def append(
        self,
        document_id: UUID | str,
        *,
        expected: UUID | str,
        user: str = ALICE,
        tenant: str | None = None,
        roles: str | None = None,
    ) -> Any:
        metadata = json.dumps({"expected_current_version_id": str(expected)}).encode("utf-8")
        body = upload_body(b"Another user tries to append.\n", filename="x.txt", metadata=metadata)
        headers = {
            "X-User-Id": user,
            "X-Tenant-Id": tenant or self.tenant_a,
            "Idempotency-Key": f"share-{uuid4().hex[:20]}",
            "Content-Type": CONTENT_TYPE,
        }
        if roles is not None:
            headers["X-User-Roles"] = roles
        return self.client.post(
            f"/v1/documents/{document_id}/versions", content=body, headers=headers
        )

    def new_collection(
        self,
        name: str,
        visibility: str | None = None,
        *,
        user: str = ALICE,
        tenant: str | None = None,
    ) -> str:
        body: dict[str, Any] = {"name": name}
        if visibility is not None:
            body["visibility"] = visibility
        response = self.call("POST", "/v1/collections", user=user, tenant=tenant, json_body=body)
        assert response.status_code == 201, response.text
        collection_id: str = response.json()["id"]
        return collection_id

    def attach(
        self,
        collection_id: UUID | str,
        document_id: UUID | str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
    ) -> Any:
        return self.call(
            "POST",
            f"/v1/collections/{collection_id}/documents",
            user=user,
            tenant=tenant,
            json_body={"document_id": str(document_id)},
        )

    def members(
        self,
        collection_id: UUID | str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        return self.call(
            "GET",
            f"/v1/collections/{collection_id}/documents",
            user=user,
            tenant=tenant,
            params=params,
        )

    def search(
        self,
        query: str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
        roles: str | None = None,
        collection_ids: list[UUID | str] | None = None,
    ) -> Any:
        body: dict[str, Any] = {"query": query, "mode": "keyword", "limit": 20}
        if collection_ids is not None:
            body["filters"] = {"collection_ids": [str(c) for c in collection_ids]}
        return self.call(
            "POST",
            "/v1/knowledge/search",
            user=user,
            tenant=tenant,
            roles=roles,
            json_body=body,
        )

    def hits(self, response: Any) -> set[str]:
        assert response.status_code == 200, response.text
        return {str(row["document_id"]) for row in response.json()["results"]}

    # -- fixtures and inspection -------------------------------------------------------

    def publish(self, owner: str, *, visibility: str) -> Published:
        """A published (READY) document of tenant A, built by the real staging and publication."""
        tag = uuid4().hex
        marker = "sharemark" + _letters(tag[:12])
        title = f"Dossier {marker}"
        filename = "guide.md"
        doc = self.env.new_document(tenant=self.tenant_a, owner=owner)
        with self.env.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE documents SET title = :title, visibility = :vis, language = 'en' "
                    "WHERE tenant_id = :t AND id = :d"
                ),
                {"title": title, "vis": visibility, "t": self.tenant_a, "d": doc.document_id},
            )
        body = f"# {title}\n\nPermit note {marker}. Fence setback requirements.\n".encode()
        version_id = self.env.add_version(doc, data=body)
        self.env.publish(self.env.stage_version(doc, version_id))
        return Published(
            document_id=doc.document_id,
            version_id=version_id,
            title=title,
            marker=marker,
            filename=filename,
        )

    def versions_of(self, document_id: UUID | str) -> list[dict[str, Any]]:
        response = self.call("GET", f"/v1/documents/{document_id}/versions")
        assert response.status_code == 200, response.text
        items: list[dict[str, Any]] = response.json()["items"]
        return items

    def audit(self, *actions: str) -> list[dict[str, Any]]:
        with self.runtime.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT action, outcome, document_id::text AS document_id,
                           collection_id::text AS collection_id, actor_user_id, metadata
                    FROM audit_events
                    WHERE tenant_id = :t AND action = ANY(:actions)
                    ORDER BY occurred_at, id
                    """
                ),
                {"t": self.tenant_a, "actions": list(actions)},
            ).mappings()
            return [dict(row) for row in rows]


@pytest.fixture(scope="module")
def runtime(migrated_db: Any) -> Iterator[Engine]:
    """The runtime role: every request and every read in this module."""
    engine = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=8, max_overflow=16)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def ctx(runtime: Engine, s3_store: Any, s3_test_settings: Settings, migrated_db: Any) -> Ctx:
    settings = s3_test_settings.model_copy(
        update={
            "environment": "test",
            "database_url": SecretStr(_sqla(migrated_db.runtime_dsn)),
        }
    )
    factory = build_sessionmaker(runtime)
    policy = settings.tenant_sharing_policy()
    app: FastAPI = create_app(
        settings,
        services=ServiceContainer(
            settings,
            document_service=DocumentService(factory, s3_store, settings),
            version_service=VersionService(factory, s3_store, settings),
            read_service=ReadService(factory, s3_store, settings),
            collection_service=CollectionService(factory, sharing=policy),
            document_visibility_service=DocumentVisibilityService(factory, sharing=policy),
            # Keyword mode only: no query embedding is requested, so no embedder is wired.
            search_service=SearchService(factory, embedder=None),
        ),
    )
    tag = uuid4().hex[:10]
    return Ctx(
        client=TestClient(app, raise_server_exceptions=False),
        env=Env(runtime, s3_store),
        runtime=runtime,
        tenant_a=f"share-a-{tag}",
        tenant_b=f"share-b-{tag}",
    )


# ----------------------------------------------------------------------- 1. read, list, search


def test_same_tenant_user_reads_lists_and_searches_a_tenant_document(ctx: Ctx) -> None:
    shared = ctx.publish(ALICE, visibility="TENANT")
    private = ctx.publish(ALICE, visibility="PRIVATE")
    path = f"/v1/documents/{shared.document_id}"

    read = ctx.call("GET", path, user=BOB)
    assert read.status_code == 200, read.text
    assert read.json()["id"] == str(shared.document_id)
    assert read.json()["visibility"] == "TENANT"

    assert str(shared.document_id) in ids_of(ctx.call("GET", "/v1/documents", user=BOB))
    assert str(private.document_id) not in ids_of(ctx.call("GET", "/v1/documents", user=BOB))

    assert ctx.hits(ctx.search(shared.marker, user=BOB)) == {str(shared.document_id)}
    assert ctx.hits(ctx.search(private.marker, user=BOB)) == set()
    # Positive control: the owner finds her PRIVATE document with the same query.
    assert ctx.hits(ctx.search(private.marker, user=ALICE)) == {str(private.document_id)}


def test_private_document_is_a_uniform_404_for_another_user_and_absent_from_lists_and_search(
    ctx: Ctx,
) -> None:
    private = ctx.publish(ALICE, visibility="PRIVATE")
    path = f"/v1/documents/{private.document_id}"
    missing = f"/v1/documents/{uuid4()}"

    for suffix in ("", "/versions", "/processing"):
        denied = ctx.call("GET", path + suffix, user=BOB)
        absent = ctx.call("GET", missing + suffix, user=BOB)
        assert_uniform_404(denied, absent, code="DOCUMENT_NOT_FOUND")

    assert str(private.document_id) not in ids_of(ctx.call("GET", "/v1/documents", user=BOB))
    hidden = ctx.search(private.marker, user=BOB)
    unmatched = ctx.search("neverpublishedtokenxyz", user=BOB)
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["results"] == unmatched.json()["results"] == []


def test_flip_private_tenant_private_takes_effect_on_the_next_request(ctx: Ctx) -> None:
    doc = ctx.publish(ALICE, visibility="PRIVATE")
    path = f"/v1/documents/{doc.document_id}"
    doc_id = str(doc.document_id)

    assert ctx.call("GET", path, user=BOB).status_code == 404
    assert ctx.hits(ctx.search(doc.marker, user=BOB)) == set()

    up = ctx.set_visibility(doc.document_id, "TENANT")
    assert up.status_code == 200, up.text
    assert ctx.call("GET", path, user=BOB).status_code == 200
    assert ctx.hits(ctx.search(doc.marker, user=BOB)) == {doc_id}
    assert doc_id in ids_of(ctx.call("GET", "/v1/documents", user=BOB))

    down = ctx.set_visibility(doc.document_id, "PRIVATE", if_match=up.headers["etag"])
    assert down.status_code == 200, down.text
    assert ctx.call("GET", path, user=BOB).status_code == 404
    assert ctx.hits(ctx.search(doc.marker, user=BOB)) == set()
    assert doc_id not in ids_of(ctx.call("GET", "/v1/documents", user=BOB))


# ----------------------------------------------------------------------- 2. attach, append, PATCH


def test_another_user_attaches_a_tenant_document_but_not_a_private_one_and_cannot_append_or_patch(
    ctx: Ctx,
) -> None:
    shared = ctx.publish(ALICE, visibility="TENANT")
    private = ctx.publish(ALICE, visibility="PRIVATE")
    bob_collection = ctx.new_collection("Bob collection", user=BOB)

    attached = ctx.attach(bob_collection, shared.document_id, user=BOB)
    assert attached.status_code == 201, attached.text
    assert ids_of(ctx.members(bob_collection, user=BOB)) == {str(shared.document_id)}

    # Attach of A's PRIVATE document: the uniform 404 (same body as an absent document).
    assert_uniform_404(
        ctx.attach(bob_collection, private.document_id, user=BOB),
        ctx.attach(bob_collection, uuid4(), user=BOB),
    )
    assert ids_of(ctx.members(bob_collection, user=BOB)) == {str(shared.document_id)}

    # Append a version to A's TENANT document: the uniform 404, no version created.
    assert_uniform_404(
        ctx.append(shared.document_id, expected=shared.version_id, user=BOB),
        ctx.append(uuid4(), expected=uuid4(), user=BOB),
        code="DOCUMENT_NOT_FOUND",
    )
    assert len(ctx.versions_of(shared.document_id)) == 1

    # PATCH visibility of A's TENANT document: the uniform 404 for a fresh and a stale ETag alike.
    bob_etag = ctx.etag(shared.document_id, user=BOB)
    assert_uniform_404(
        ctx.set_visibility(shared.document_id, "PRIVATE", user=BOB, if_match=bob_etag),
        ctx.set_visibility(uuid4(), "PRIVATE", user=BOB, if_match='"1"'),
        code="DOCUMENT_NOT_FOUND",
    )
    owner_view = ctx.call("GET", f"/v1/documents/{shared.document_id}", user=ALICE).json()
    assert owner_view["visibility"] == "TENANT"
    assert f'"{owner_view["row_revision"]}"' == bob_etag
    assert ctx.audit("DOCUMENT_VISIBILITY_CHANGED") == []


# ----------------------------------------------------------------------- 3. shared collections


def _walk_pages(ctx: Ctx, collection_id: str, user: str) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(20):
        params: dict[str, Any] = {"limit": 1}
        if cursor is not None:
            params["cursor"] = cursor
        response = ctx.members(collection_id, user=user, params=params)
        assert response.status_code == 200, response.text
        pages.append(response.json())
        cursor = response.json()["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("member pages did not end")


def test_hidden_members_leave_no_entry_count_or_page_boundary_in_a_shared_collection(
    ctx: Ctx,
) -> None:
    shared = ctx.publish(ALICE, visibility="TENANT")
    hidden = ctx.publish(ALICE, visibility="PRIVATE")
    with_hidden = ctx.new_collection("Shared with a hidden member", "TENANT")
    without_hidden = ctx.new_collection("Shared without the hidden member", "TENANT")
    for document in (shared, hidden):
        assert ctx.attach(with_hidden, document.document_id).status_code == 201
    assert ctx.attach(without_hidden, shared.document_id).status_code == 201

    got = ctx.call("GET", f"/v1/collections/{with_hidden}", user=BOB)
    assert got.status_code == 200, got.text
    assert got.json()["visibility"] == "TENANT"

    # The owner sees both members; Bob sees only the readable one.
    assert ids_of(ctx.members(with_hidden, user=ALICE)) == {
        str(shared.document_id),
        str(hidden.document_id),
    }
    bob_with = ctx.members(with_hidden, user=BOB)
    bob_without = ctx.members(without_hidden, user=BOB)
    assert ids_of(bob_with) == {str(shared.document_id)}
    # No count, total or extra field: the body is the same as for the collection that never had
    # the hidden member (the same readable document in both).
    assert set(bob_with.json()) == {"items", "next_cursor"}
    assert bob_with.json() == bob_without.json()
    # Page by page, one item at a time: the same boundaries, no empty page, no cursor for the
    # hidden member.
    assert _walk_pages(ctx, with_hidden, BOB) == _walk_pages(ctx, without_hidden, BOB)
    assert len(_walk_pages(ctx, with_hidden, BOB)) == 1

    # Search through the shared collection: the hidden document never comes back.
    assert ctx.hits(ctx.search(hidden.marker, user=BOB, collection_ids=[with_hidden])) == set()
    assert ctx.hits(ctx.search(shared.marker, user=BOB, collection_ids=[with_hidden])) == {
        str(shared.document_id)
    }


# ----------------------------------------------------------------------- 4. manage denied


def test_another_user_cannot_patch_archive_attach_or_detach_a_tenant_collection(
    ctx: Ctx,
) -> None:
    shared = ctx.publish(ALICE, visibility="TENANT")
    cid = ctx.new_collection("Alice tenant collection", "TENANT")
    assert ctx.attach(cid, shared.document_id).status_code == 201
    before = ctx.call("GET", f"/v1/collections/{cid}", user=ALICE).json()
    etag = f'"{before["row_revision"]}"'
    assert ctx.call("GET", f"/v1/collections/{cid}", user=BOB).status_code == 200

    path = f"/v1/collections/{cid}"
    missing = f"/v1/collections/{uuid4()}"

    assert_uniform_404(
        ctx.call("PATCH", path, user=BOB, json_body={"name": "Bob renamed"}, if_match=etag),
        ctx.call("PATCH", missing, user=BOB, json_body={"name": "Bob renamed"}, if_match=etag),
        code="COLLECTION_NOT_FOUND",
    )
    assert_uniform_404(
        ctx.call("PATCH", path, user=BOB, json_body={"visibility": "PRIVATE"}, if_match=etag),
        ctx.call("PATCH", missing, user=BOB, json_body={"visibility": "PRIVATE"}, if_match=etag),
        code="COLLECTION_NOT_FOUND",
    )
    assert_uniform_404(
        ctx.call("DELETE", path, user=BOB, if_match=etag),
        ctx.call("DELETE", missing, user=BOB, if_match=etag),
        code="COLLECTION_NOT_FOUND",
    )
    assert_uniform_404(
        ctx.attach(cid, shared.document_id, user=BOB),
        ctx.attach(uuid4(), shared.document_id, user=BOB),
    )
    assert_uniform_404(
        ctx.call("DELETE", f"{path}/documents/{shared.document_id}", user=BOB),
        ctx.call("DELETE", f"{missing}/documents/{shared.document_id}", user=BOB),
    )

    after = ctx.call("GET", path, user=ALICE).json()
    assert after["name"] == before["name"]
    assert after["visibility"] == "TENANT"
    assert after["status"] == "ACTIVE"
    assert after["row_revision"] == before["row_revision"]
    assert ids_of(ctx.members(cid, user=ALICE)) == {str(shared.document_id)}
    assert ctx.audit("COLLECTION_VISIBILITY_CHANGED", "COLLECTION_UPDATED") == []


# ----------------------------------------------------------------------- 5. cross-tenant


@pytest.mark.parametrize(
    "persona",
    [
        pytest.param("same_subject", id="tenant-b-same-subject"),
        pytest.param("admin", id="tenant-b-admin"),
    ],
)
def test_other_tenant_gets_the_uniform_404_or_zero_results_for_every_object(
    ctx: Ctx, persona: str
) -> None:
    shared = ctx.publish(ALICE, visibility="TENANT")
    private = ctx.publish(ALICE, visibility="PRIVATE")
    shared_collection = ctx.new_collection("Tenant A shared", "TENANT")
    private_collection = ctx.new_collection("Tenant A private")
    assert ctx.attach(shared_collection, shared.document_id).status_code == 201
    assert ctx.attach(private_collection, private.document_id).status_code == 201

    user, roles = (ALICE, None) if persona == "same_subject" else (ADMIN, ADMIN_ROLES)
    tb = ctx.tenant_b
    doc_etag = ctx.etag(shared.document_id)
    coll_etag = (
        f'"{ctx.call("GET", f"/v1/collections/{shared_collection}").json()["row_revision"]}"'
    )
    doc_id, coll_id, rnd = str(shared.document_id), shared_collection, str(uuid4())

    checks: list[tuple[str, str, dict[str, Any]]] = [
        ("GET", "/v1/documents/{d}", {}),
        ("GET", "/v1/documents/{d}/versions", {}),
        ("GET", "/v1/documents/{d}/processing", {}),
        (
            "PATCH",
            "/v1/documents/{d}",
            {"json_body": {"visibility": "PRIVATE"}, "if_match": doc_etag},
        ),
        ("GET", "/v1/collections/{c}", {}),
        ("GET", "/v1/collections/{c}/documents", {}),
        ("PATCH", "/v1/collections/{c}", {"json_body": {"name": "x"}, "if_match": coll_etag}),
        ("DELETE", "/v1/collections/{c}", {"if_match": coll_etag}),
        ("POST", "/v1/collections/{c}/documents", {"json_body": {"document_id": doc_id}}),
        ("DELETE", "/v1/collections/{c}/documents/{d}", {}),
    ]
    for method, template, kwargs in checks:
        denied = ctx.call(
            method,
            template.format(d=doc_id, c=coll_id),
            user=user,
            tenant=tb,
            roles=roles,
            **kwargs,
        )
        absent = ctx.call(
            method,
            template.format(d=rnd, c=rnd),
            user=user,
            tenant=tb,
            roles=roles,
            **kwargs,
        )
        assert_uniform_404(denied, absent)

    assert_uniform_404(
        ctx.append(
            shared.document_id, expected=shared.version_id, user=user, tenant=tb, roles=roles
        ),
        ctx.append(uuid4(), expected=uuid4(), user=user, tenant=tb, roles=roles),
    )

    # Search: no result for the tenant A markers, and a foreign collection filter is the
    # same not-found as a missing one.
    assert ctx.hits(ctx.search(shared.marker, user=user, tenant=tb, roles=roles)) == set()
    assert ctx.hits(ctx.search(private.marker, user=user, tenant=tb, roles=roles)) == set()
    foreign = ctx.search(shared.marker, user=user, tenant=tb, roles=roles, collection_ids=[coll_id])
    absent_scope = ctx.search(
        shared.marker, user=user, tenant=tb, roles=roles, collection_ids=[rnd]
    )
    assert_uniform_404(foreign, absent_scope)

    # Lists: tenant B holds nothing, so every list is empty.
    assert ids_of(ctx.call("GET", "/v1/documents", user=user, tenant=tb, roles=roles)) == set()
    assert ids_of(ctx.call("GET", "/v1/collections", user=user, tenant=tb, roles=roles)) == set()
    assert (
        ids_of(
            ctx.call(
                "GET",
                "/v1/collections",
                user=user,
                tenant=tb,
                roles=roles,
                params={"scope": "shared"},
            )
        )
        == set()
    )

    # Tenant A is untouched by the attempts above.
    owner = ctx.call("GET", f"/v1/documents/{doc_id}", user=ALICE).json()
    assert owner["visibility"] == "TENANT"
    assert owner["row_revision"] == int(doc_etag.strip('"'))
    assert ctx.audit("DOCUMENT_VISIBILITY_CHANGED") == []


# ----------------------------------------------------------------------- scope=shared


def test_scope_shared_never_lists_another_users_private_collection_even_for_an_admin(
    ctx: Ctx,
) -> None:
    alice_private = ctx.new_collection("alice private", "PRIVATE", user=ALICE)
    alice_tenant = ctx.new_collection("alice shared", "TENANT", user=ALICE)
    bob_private = ctx.new_collection("bob private", "PRIVATE", user=BOB)
    bob_tenant = ctx.new_collection("bob shared", "TENANT", user=BOB)

    def scope(
        user: str, value: str, *, tenant: str | None = None, roles: str | None = None
    ) -> set[str]:
        response = ctx.call(
            "GET",
            "/v1/collections",
            user=user,
            tenant=tenant,
            roles=roles,
            params={"scope": value, "limit": 100},
        )
        assert response.status_code == 200, response.text
        assert response.json()["next_cursor"] is None
        return {str(item["id"]) for item in response.json()["items"]}

    assert scope(BOB, "shared") == {alice_tenant}
    assert scope(ALICE, "shared") == {bob_tenant}
    assert scope(ADMIN, "shared", roles=ADMIN_ROLES) == {alice_tenant, bob_tenant}
    assert alice_private not in scope(ADMIN, "shared", roles=ADMIN_ROLES)
    assert bob_private not in scope(ADMIN, "shared", roles=ADMIN_ROLES)
    assert scope(ALICE, "mine") == {alice_private, alice_tenant}
    # Positive control: the admin can see the PRIVATE collections in the unfiltered list, so
    # their absence from "shared" is the scope rule and not a missing row.
    assert scope(ADMIN, "all", roles=ADMIN_ROLES) == {
        alice_private,
        alice_tenant,
        bob_private,
        bob_tenant,
    }
    # Another tenant: nothing, whatever the scope and role.
    for scope_value in ("shared", "mine", "all"):
        assert scope(ALICE, scope_value, tenant=ctx.tenant_b) == set()
        assert scope(ADMIN, scope_value, tenant=ctx.tenant_b, roles=ADMIN_ROLES) == set()


# ----------------------------------------------------------------------- 6. audit


def test_visibility_changes_are_audited_with_only_old_and_new(ctx: Ctx) -> None:
    doc = ctx.publish(ALICE, visibility="PRIVATE")
    coll_name = "Audit collection CA7"
    coll = ctx.new_collection(coll_name, "PRIVATE")

    up = ctx.set_visibility(doc.document_id, "TENANT")
    assert up.status_code == 200, up.text
    down = ctx.set_visibility(doc.document_id, "PRIVATE", if_match=up.headers["etag"])
    assert down.status_code == 200, down.text
    current = ctx.call("GET", f"/v1/collections/{coll}", user=ALICE).json()
    flip = ctx.call(
        "PATCH",
        f"/v1/collections/{coll}",
        user=ALICE,
        json_body={"visibility": "TENANT"},
        if_match=f'"{current["row_revision"]}"',
    )
    assert flip.status_code == 200, flip.text

    doc_rows = ctx.audit("DOCUMENT_VISIBILITY_CHANGED")
    assert [row["metadata"] for row in doc_rows] == [
        {"old": "PRIVATE", "new": "TENANT"},
        {"old": "TENANT", "new": "PRIVATE"},
    ]
    coll_rows = ctx.audit("COLLECTION_VISIBILITY_CHANGED")
    assert [row["metadata"] for row in coll_rows] == [{"old": "PRIVATE", "new": "TENANT"}]
    for row in doc_rows:
        assert row["outcome"] == "SUCCESS"
        assert row["document_id"] == str(doc.document_id)
        assert row["actor_user_id"] == ALICE
    for row in coll_rows:
        assert row["outcome"] == "SUCCESS"
        assert row["collection_id"] == coll
        assert row["actor_user_id"] == ALICE

    # Only old and new in the metadata; no title, filename, marker or collection name anywhere.
    needles = [doc.title, doc.marker, doc.filename, coll_name]
    for row in doc_rows + coll_rows:
        assert set(row["metadata"]) == {"old", "new"}, row
        serialized = json.dumps({k: str(v) for k, v in row.items()})
        for needle in needles:
            assert needle not in serialized, f"{row['action']} leaks {needle!r}"
