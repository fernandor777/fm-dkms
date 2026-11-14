"""S11-011c: TENANT visibility over HTTP (real PostgreSQL and S3).

Covers the document PATCH (If-Match 428/412/200, owner or admin only, uniform 404 for everyone else,
archived documents refused, audit without titles), collection create and PATCH with TENANT, the
readers' view of a TENANT collection (same tenant 200, other tenant 404), the listing ``scope``
filter, and the optional sharing gate. Requests go through Starlette's TestClient, so identity
parsing, problem handlers, ETags and the threadpool run for real. Breadth is deliberately modest;
the full HTTP authorization matrix is S11-011d.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionService
from dkms.application.document_service import DocumentService
from dkms.application.document_visibility_service import DocumentVisibilityService
from dkms.application.read_service import ReadService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body

pytestmark = pytest.mark.integration

ALICE = factories.USER_ALICE
BOB = factories.USER_BOB
ADMIN = factories.USER_ADMIN
TEXT = b"Guia de permisos compartida.\n"
TITLE = "Zoning secret title"
MAX_FILE = 64 * 1024
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _rev(etag: str) -> int:
    """The integer revision of a strong ETag such as '"3"'."""
    return int(etag.strip('"'))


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
    """One tenant per test. Every request carries real identity headers."""

    def __init__(
        self, *, engine: Engine, owner: Engine, settings: Settings, store: Any, tenant: str
    ) -> None:
        self.engine = engine
        self.owner = owner
        self.settings = settings
        self.store = store
        self.tenant = tenant
        self.factory = build_sessionmaker(engine)

    def app(self, *, gate: bool = False) -> FastAPI:
        """An application whose services share one sharing policy (the gate on or off)."""
        settings = self.settings.model_copy(update={"tenant_visibility_requires_role": gate})
        policy = settings.tenant_sharing_policy()
        return create_app(
            settings,
            services=ServiceContainer(
                settings,
                document_service=DocumentService(self.factory, self.store, settings),
                version_service=VersionService(self.factory, self.store, settings),
                read_service=ReadService(self.factory, self.store, settings),
                collection_service=CollectionService(self.factory, sharing=policy),
                document_visibility_service=DocumentVisibilityService(self.factory, sharing=policy),
            ),
        )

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

    def upload(
        self,
        app: FastAPI,
        *,
        user: str = ALICE,
        visibility: str = "PRIVATE",
        title: str = TITLE,
        roles: str | None = None,
    ) -> Any:
        metadata = {"title": title, "language": "en", "visibility": visibility}
        body = upload_body(
            TEXT, filename="guide.txt", metadata=json.dumps(metadata).encode("utf-8")
        )
        headers = {
            "X-User-Id": user,
            "X-Tenant-Id": self.tenant,
            "Idempotency-Key": f"vis-{uuid4().hex[:20]}",
            "Content-Type": CONTENT_TYPE,
        }
        if roles is not None:
            headers["X-User-Roles"] = roles
        return TestClient(app, raise_server_exceptions=False).post(
            "/v1/documents", content=body, headers=headers
        )

    def upload_ok(self, app: FastAPI, **kwargs: Any) -> str:
        response = self.upload(app, **kwargs)
        assert response.status_code == 202, response.text
        document_id: str = response.json()["document_id"]
        return document_id

    def revision(self, app: FastAPI, document_id: str, user: str = ALICE) -> str:
        """The current document ETag, from the body's row_revision (the GET sends no ETag)."""
        body = self.call(app, "GET", f"/v1/documents/{document_id}", user=user).json()
        return f'"{body["row_revision"]}"'

    def sql(self, statement: str, **params: Any) -> None:
        with self.owner.begin() as conn:
            conn.execute(text(statement), {"t": self.tenant, **params})

    def document_count(self) -> int:
        with self.owner.connect() as conn:
            total = conn.execute(
                text("SELECT count(*) FROM documents WHERE tenant_id = :t"), {"t": self.tenant}
            ).scalar_one()
        return int(total)

    def audit(self, *actions: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT action, outcome, collection_id::text AS collection_id,
                           document_id::text AS document_id, actor_user_id,
                           metadata
                    FROM audit_events
                    WHERE tenant_id = :t AND action = ANY(:actions)
                    ORDER BY occurred_at, id
                    """
                ),
                {"t": self.tenant, "actions": list(actions)},
            ).mappings()
            return [dict(row) for row in rows]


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
        tenant=f"tenant-vis-{uuid4().hex[:12]}",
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


# ----------------------------------------------------------------------- document PATCH


def test_document_patch_etag_rules_and_response_shape(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    path = f"/v1/documents/{document_id}"
    current = env.revision(app, document_id)
    rev = _rev(current)

    # 428 when If-Match is absent; 412 when it is malformed or stale.
    body = {"visibility": "TENANT"}
    problem(env.call(app, "PATCH", path, json_body=body), 428, "PRECONDITION_REQUIRED")
    for bad in ('W/"2"', "*", "2", '""'):
        problem(
            env.call(app, "PATCH", path, json_body=body, if_match=bad),
            412,
            "PRECONDITION_FAILED",
        )
    problem(
        env.call(app, "PATCH", path, json_body=body, if_match=f'"{rev - 1}"'),
        412,
        "PRECONDITION_FAILED",
    )

    # 200 with the document view and the new strong ETag (revision + 1).
    response = env.call(app, "PATCH", path, json_body=body, if_match=current)
    assert response.status_code == 200, response.text
    assert response.headers["etag"] == f'"{rev + 1}"'
    view = response.json()
    assert view["id"] == document_id
    assert view["visibility"] == "TENANT"
    assert view["title"] == TITLE
    assert view["row_revision"] == rev + 1
    assert "object_key" not in view

    # The previous ETag is now stale.
    problem(
        env.call(app, "PATCH", path, json_body={"visibility": "PRIVATE"}, if_match=current),
        412,
        "PRECONDITION_FAILED",
    )


def test_flip_takes_effect_at_commit_for_other_readers(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    path = f"/v1/documents/{document_id}"
    assert env.call(app, "GET", path, user=BOB).status_code == 404

    flipped = env.call(
        app,
        "PATCH",
        path,
        json_body={"visibility": "TENANT"},
        if_match=env.revision(app, document_id),
    )
    assert flipped.status_code == 200, flipped.text
    bob_view = env.call(app, "GET", path, user=BOB)
    assert bob_view.status_code == 200
    assert bob_view.json()["visibility"] == "TENANT"

    back = env.call(
        app,
        "PATCH",
        path,
        json_body={"visibility": "PRIVATE"},
        if_match=env.revision(app, document_id),
    )
    assert back.status_code == 200, back.text
    assert env.call(app, "GET", path, user=BOB).status_code == 404


def test_only_the_owner_or_an_admin_may_change_visibility(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app, visibility="TENANT")
    path = f"/v1/documents/{document_id}"
    before = env.revision(app, document_id)

    # Bob reads this TENANT document but may not write it: the uniform 404, nothing changes.
    bob_try = env.call(
        app, "PATCH", path, user=BOB, json_body={"visibility": "PRIVATE"}, if_match=before
    )
    problem(bob_try, 404, "DOCUMENT_NOT_FOUND")
    # A user of another tenant with the same user ID sees nothing at all.
    other = env.call(
        app,
        "PATCH",
        path,
        user=ALICE,
        tenant=f"{env.tenant}-other",
        json_body={"visibility": "PRIVATE"},
        if_match=before,
    )
    problem(other, 404, "DOCUMENT_NOT_FOUND")
    assert env.revision(app, document_id) == before
    assert env.audit("DOCUMENT_VISIBILITY_CHANGED") == []

    # An admin of the same tenant may change it.
    admin = env.call(
        app,
        "PATCH",
        path,
        user=ADMIN,
        roles="DKMS_ADMIN",
        json_body={"visibility": "PRIVATE"},
        if_match=before,
    )
    assert admin.status_code == 200, admin.text
    rows = env.audit("DOCUMENT_VISIBILITY_CHANGED")
    assert [row["actor_user_id"] for row in rows] == [ADMIN]


def test_archived_and_unknown_documents_are_the_uniform_404(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    env.sql(
        "UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE tenant_id = :t AND id = :d",
        d=UUID(document_id),
    )
    body = {"visibility": "TENANT"}
    problem(
        env.call(app, "PATCH", f"/v1/documents/{document_id}", json_body=body, if_match='"2"'),
        404,
        "DOCUMENT_NOT_FOUND",
    )
    problem(
        env.call(app, "PATCH", f"/v1/documents/{uuid4()}", json_body=body, if_match='"2"'),
        404,
        "DOCUMENT_NOT_FOUND",
    )


def test_same_value_is_a_noop_and_each_real_change_is_audited_without_titles(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    path = f"/v1/documents/{document_id}"

    before = env.revision(app, document_id)
    same = env.call(app, "PATCH", path, json_body={"visibility": "PRIVATE"}, if_match=before)
    assert same.status_code == 200, same.text
    assert same.headers["etag"] == before
    assert env.audit("DOCUMENT_VISIBILITY_CHANGED") == []

    flip = env.call(app, "PATCH", path, json_body={"visibility": "TENANT"}, if_match=before)
    assert flip.status_code == 200, flip.text
    rows = env.audit("DOCUMENT_VISIBILITY_CHANGED")
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "SUCCESS"
    assert row["document_id"] == document_id
    assert row["metadata"] == {"old": "PRIVATE", "new": "TENANT"}
    # No title (or any other content) appears in the audit row.
    assert TITLE not in json.dumps({k: str(v) for k, v in row.items()})


# ----------------------------------------------------------------------- collections


def test_tenant_collection_is_readable_by_the_tenant_and_mutable_only_by_its_owner(
    env: Env,
) -> None:
    app = env.app()
    created = env.call(
        app, "POST", "/v1/collections", json_body={"name": "Permits", "visibility": "TENANT"}
    )
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    path = f"/v1/collections/{cid}"
    assert created.json()["visibility"] == "TENANT"
    assert created.headers["etag"] == '"1"'

    # Another user of the same tenant reads it (200) but cannot change it (404).
    bob_read = env.call(app, "GET", path, user=BOB)
    assert bob_read.status_code == 200, bob_read.text
    assert bob_read.json()["visibility"] == "TENANT"
    bob_rename = env.call(app, "PATCH", path, user=BOB, json_body={"name": "x"}, if_match='"1"')
    problem(bob_rename, 404, "COLLECTION_NOT_FOUND")
    bob_flip = env.call(
        app, "PATCH", path, user=BOB, json_body={"visibility": "PRIVATE"}, if_match='"1"'
    )
    problem(bob_flip, 404, "COLLECTION_NOT_FOUND")

    # A user of another tenant gets the uniform 404.
    other_tenant = env.call(app, "GET", path, tenant=f"{env.tenant}-other")
    problem(other_tenant, 404, "COLLECTION_NOT_FOUND")


def test_owner_changes_collection_visibility_with_audit_and_no_op_rules(env: Env) -> None:
    app = env.app()
    cid = env.call(app, "POST", "/v1/collections", json_body={"name": "Permits"}).json()["id"]
    path = f"/v1/collections/{cid}"
    assert env.call(app, "GET", path, user=BOB).status_code == 404

    # null is 422 (not clearable).
    null_try = env.call(app, "PATCH", path, json_body={"visibility": None}, if_match='"1"')
    problem(null_try, 422, "VALIDATION_ERROR")

    flip = env.call(app, "PATCH", path, json_body={"visibility": "TENANT"}, if_match='"1"')
    assert flip.status_code == 200, flip.text
    assert flip.json()["visibility"] == "TENANT"
    assert flip.headers["etag"] == '"2"'
    assert env.call(app, "GET", path, user=BOB).status_code == 200

    # Same value again: a no-op (200, same ETag, no audit row).
    again = env.call(app, "PATCH", path, json_body={"visibility": "TENANT"}, if_match='"2"')
    assert again.status_code == 200
    assert again.headers["etag"] == '"2"'

    changed = env.audit("COLLECTION_VISIBILITY_CHANGED")
    assert len(changed) == 1
    assert changed[0]["collection_id"] == cid
    assert changed[0]["metadata"] == {"old": "PRIVATE", "new": "TENANT"}
    assert "Permits" not in json.dumps({k: str(v) for k, v in changed[0].items()})

    back = env.call(app, "PATCH", path, json_body={"visibility": "PRIVATE"}, if_match='"2"')
    assert back.status_code == 200
    assert env.call(app, "GET", path, user=BOB).status_code == 404


def test_list_scope_never_reveals_other_users_private_collections(env: Env) -> None:
    app = env.app()

    def make(user: str, name: str, visibility: str) -> str:
        response = env.call(
            app,
            "POST",
            "/v1/collections",
            user=user,
            json_body={"name": name, "visibility": visibility},
        )
        assert response.status_code == 201, response.text
        cid: str = response.json()["id"]
        return cid

    alice_private = make(ALICE, "alice private", "PRIVATE")
    alice_tenant = make(ALICE, "alice shared", "TENANT")
    bob_private = make(BOB, "bob private", "PRIVATE")
    bob_tenant = make(BOB, "bob shared", "TENANT")

    def ids(user: str, scope: str | None = None) -> set[str]:
        query = "" if scope is None else f"?scope={scope}"
        response = env.call(app, "GET", f"/v1/collections{query}", user=user)
        assert response.status_code == 200, response.text
        return {item["id"] for item in response.json()["items"]}

    # Bob: his own (private and shared) and Alice's shared one, never Alice's private one.
    assert ids(BOB) == ids(BOB, "all") == {bob_private, bob_tenant, alice_tenant}
    assert ids(BOB, "mine") == {bob_private, bob_tenant}
    assert ids(BOB, "shared") == {alice_tenant}
    assert alice_private not in ids(BOB)

    assert ids(ALICE, "shared") == {bob_tenant}
    assert ids(ALICE, "mine") == {alice_private, alice_tenant}

    # Another tenant sees nothing.
    other = env.call(app, "GET", "/v1/collections", tenant=f"{env.tenant}-other")
    assert other.json()["items"] == []

    problem(env.call(app, "GET", "/v1/collections?scope=everyone"), 422, "VALIDATION_ERROR")


# ----------------------------------------------------------------------- sharing gate


def test_gate_on_refuses_tenant_for_non_admins_and_clearing_is_never_refused(env: Env) -> None:
    gated = env.app(gate=True)
    open_app = env.app(gate=False)

    # Bob cannot create a TENANT collection (403); a PRIVATE one is allowed.
    refused = env.call(
        gated,
        "POST",
        "/v1/collections",
        user=BOB,
        json_body={"name": "x", "visibility": "TENANT"},
    )
    problem(refused, 403, "HTTP_ERROR")
    allowed = env.call(gated, "POST", "/v1/collections", user=BOB, json_body={"name": "ok"})
    assert allowed.status_code == 201, allowed.text

    # Bob cannot upload a TENANT document: 403 before anything is written.
    before_docs = env.document_count()
    problem(env.upload(gated, user=BOB, visibility="TENANT"), 403, "HTTP_ERROR")
    assert env.document_count() == before_docs

    # Bob's PRIVATE document cannot be flipped to TENANT under the gate; the revision is kept.
    bob_doc = env.upload_ok(gated, user=BOB, visibility="PRIVATE")
    path = f"/v1/documents/{bob_doc}"
    bob_rev = env.revision(gated, bob_doc, user=BOB)
    flip = env.call(
        gated,
        "PATCH",
        path,
        user=BOB,
        json_body={"visibility": "TENANT"},
        if_match=bob_rev,
    )
    problem(flip, 403, "HTTP_ERROR")
    assert env.revision(gated, bob_doc, user=BOB) == bob_rev

    # An admin may share under the gate, and Bob then reads the TENANT document.
    admin_doc = env.upload_ok(gated, user=ADMIN, roles="DKMS_ADMIN", visibility="TENANT")
    assert env.call(gated, "GET", f"/v1/documents/{admin_doc}", user=BOB).status_code == 200

    # Clearing back to PRIVATE is never gated: Alice's TENANT document (created while the gate was
    # off) is flipped to PRIVATE by Alice, who is not an admin, under the gate.
    alice_tenant_doc = env.upload_ok(open_app, user=ALICE, visibility="TENANT")
    cleared = env.call(
        gated,
        "PATCH",
        f"/v1/documents/{alice_tenant_doc}",
        json_body={"visibility": "PRIVATE"},
        if_match=env.revision(gated, alice_tenant_doc),
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["visibility"] == "PRIVATE"
