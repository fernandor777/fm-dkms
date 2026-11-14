"""S11-015c: validity dates and document relations over HTTP (real PostgreSQL and HTTP S3).

Covers:
- PATCH /v1/documents/{id} with valid_from and valid_to: set, explicit-null clear, the range
  checked against the STORED values (422), If-Match 428/412, the no-op rule, one revision for a
  visibility plus validity patch, the two audit events with dates or values only, owner/admin only,
  and the currency block reflecting the new dates on GET.
- Upload metadata: optional valid_from/valid_to stored and echoed; an invalid range is 422 and
  creates nothing; Stage 1 metadata keeps NULL dates.
- Relations: create (no If-Match, 201), both directions, duplicates (409), self (422), delete (204,
  then 404), write on source and read on target (uniform 404), hidden other ends absent from lists,
  PRIVATE/TENANT flips visible on the next request, cross-tenant 404, audit rows with ids and type.

Requests go through Starlette's TestClient with the runtime role, so identity headers, problem
handlers, scope predicates and audit writes run for real. No embedding and no search are involved.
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
from dkms.application.document_relation_service import DocumentRelationService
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
TEXT = b"Resolucion sobre permisos de obra.\n"
TITLE = "Resolucion ZZ-9001 secret"
MAX_FILE = 64 * 1024
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
REPEAL_ON = "2026-03-01"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _rev(etag: str) -> int:
    return int(etag.strip('"'))


def _problem_body(response: Any) -> dict[str, Any]:
    body: dict[str, Any] = dict(response.json())
    body.pop("request_id", None)
    body.pop("instance", None)
    return body


def problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["code"] == code, body
    assert body["request_id"] == response.headers["x-request-id"]
    return body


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

    def app(self) -> FastAPI:
        settings = self.settings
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
                document_relation_service=DocumentRelationService(self.factory),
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
        params: dict[str, Any] | None = None,
    ) -> Any:
        headers = {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant}
        if roles is not None:
            headers["X-User-Roles"] = roles
        if if_match is not None:
            headers["If-Match"] = if_match
        client = TestClient(app, raise_server_exceptions=False)
        return client.request(method, path, json=json_body, headers=headers, params=params)

    def upload(
        self, app: FastAPI, *, user: str = ALICE, visibility: str = "PRIVATE", **extra: Any
    ) -> Any:
        metadata: dict[str, Any] = {
            "title": TITLE,
            "language": "es",
            "visibility": visibility,
            **extra,
        }
        body = upload_body(
            TEXT, filename="resolucion.txt", metadata=json.dumps(metadata).encode("utf-8")
        )
        headers = {
            "X-User-Id": user,
            "X-Tenant-Id": self.tenant,
            "Idempotency-Key": f"vr-{uuid4().hex[:20]}",
            "Content-Type": CONTENT_TYPE,
        }
        return TestClient(app, raise_server_exceptions=False).post(
            "/v1/documents", content=body, headers=headers
        )

    def upload_ok(self, app: FastAPI, **kwargs: Any) -> str:
        response = self.upload(app, **kwargs)
        assert response.status_code == 202, response.text
        document_id: str = response.json()["document_id"]
        return document_id

    def view(self, app: FastAPI, document_id: str, user: str = ALICE) -> Any:
        return self.call(app, "GET", f"/v1/documents/{document_id}", user=user)

    def revision(self, app: FastAPI, document_id: str, user: str = ALICE) -> str:
        body = self.view(app, document_id, user).json()
        return f'"{body["row_revision"]}"'

    def patch(
        self,
        app: FastAPI,
        document_id: str,
        body: dict[str, Any],
        *,
        if_match: str | None,
        user: str = ALICE,
        tenant: str | None = None,
        roles: str | None = None,
    ) -> Any:
        return self.call(
            app,
            "PATCH",
            f"/v1/documents/{document_id}",
            user=user,
            tenant=tenant,
            roles=roles,
            json_body=body,
            if_match=if_match,
        )

    def relation(
        self,
        app: FastAPI,
        source: str,
        target: str,
        relation_type: str = "SUPERSEDES",
        *,
        user: str = ALICE,
        effective_date: str | None = None,
        tenant: str | None = None,
    ) -> Any:
        body: dict[str, Any] = {"target_document_id": target, "relation_type": relation_type}
        if effective_date is not None:
            body["effective_date"] = effective_date
        return self.call(
            app,
            "POST",
            f"/v1/documents/{source}/relations",
            user=user,
            tenant=tenant,
            json_body=body,
        )

    def relations(
        self, app: FastAPI, document_id: str, *, user: str = ALICE, tenant: str | None = None
    ) -> Any:
        return self.call(
            app, "GET", f"/v1/documents/{document_id}/relations", user=user, tenant=tenant
        )

    def unlink(
        self,
        app: FastAPI,
        source: str,
        target: str,
        relation_type: str = "SUPERSEDES",
        *,
        user: str = ALICE,
        tenant: str | None = None,
    ) -> Any:
        return self.call(
            app,
            "DELETE",
            f"/v1/documents/{source}/relations",
            user=user,
            tenant=tenant,
            params={"target_document_id": target, "relation_type": relation_type},
        )

    def sql(self, statement: str, **params: Any) -> None:
        with self.owner.begin() as conn:
            conn.execute(text(statement), {"t": self.tenant, **params})

    def document_row(self, document_id: str) -> dict[str, Any]:
        with self.owner.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT valid_from, valid_to, row_revision, visibility, title "
                    "FROM documents WHERE tenant_id = :t AND id = :d"
                ),
                {"t": self.tenant, "d": UUID(document_id)},
            ).one()
        return dict(row._mapping)

    def relation_count(self) -> int:
        with self.owner.connect() as conn:
            total = conn.execute(
                text("SELECT count(*) FROM document_relations WHERE tenant_id = :t"),
                {"t": self.tenant},
            ).scalar_one()
        return int(total)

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
                    SELECT action, outcome, document_id::text AS document_id, actor_user_id,
                           request_id, metadata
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
        tenant=f"tenant-vr-{uuid4().hex[:12]}",
    )


# ----------------------------------------------------------------------- upload metadata


def test_upload_stores_and_echoes_optional_validity_dates(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app, valid_from="2026-01-15", valid_to="2026-06-01")
    body = env.view(app, document_id).json()
    assert body["valid_from"] == "2026-01-15"
    assert body["valid_to"] == "2026-06-01"
    assert body["currency"]["valid_from"] == "2026-01-15"
    assert body["currency"]["valid_to"] == "2026-06-01"
    row = env.document_row(document_id)
    assert row["valid_from"].isoformat() == "2026-01-15"
    assert row["valid_to"].isoformat() == "2026-06-01"


def test_stage1_upload_without_dates_keeps_null_validity(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    body = env.view(app, document_id).json()
    assert body["valid_from"] is None and body["valid_to"] is None
    assert body["currency"]["valid_from"] is None and body["currency"]["valid_to"] is None


def test_upload_with_a_reversed_range_is_422_and_creates_nothing(env: Env) -> None:
    app = env.app()
    before = env.document_count()
    response = env.upload(app, valid_from="2026-06-01", valid_to="2026-01-15")
    problem(response, 422, "VALIDATION_ERROR")
    assert env.document_count() == before


@pytest.mark.parametrize("bad", ["2026-02-30", "15/01/2026", 20260115])
def test_upload_with_a_malformed_date_is_422(env: Env, bad: Any) -> None:
    app = env.app()
    before = env.document_count()
    problem(env.upload(app, valid_from=bad), 422, "VALIDATION_ERROR")
    assert env.document_count() == before


# ----------------------------------------------------------------------- document PATCH: validity


def test_patch_sets_then_clears_dates_with_revisions_and_audit(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    path_etag = env.revision(app, document_id)
    rev = _rev(path_etag)

    set_both = env.patch(
        app,
        document_id,
        {"valid_from": "2026-01-15", "valid_to": "2026-06-01"},
        if_match=path_etag,
    )
    assert set_both.status_code == 200, set_both.text
    assert set_both.headers["etag"] == f'"{rev + 1}"'
    assert set_both.json()["valid_from"] == "2026-01-15"
    assert set_both.json()["valid_to"] == "2026-06-01"

    # Explicit null clears valid_to; valid_from (not named) is kept.
    cleared = env.patch(app, document_id, {"valid_to": None}, if_match=set_both.headers["etag"])
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["valid_from"] == "2026-01-15"
    assert cleared.json()["valid_to"] is None
    assert cleared.headers["etag"] == f'"{rev + 2}"'

    # GET and the currency block show the stored dates after each change.
    after = env.view(app, document_id).json()
    assert after["valid_to"] is None and after["currency"]["valid_to"] is None
    assert after["currency"]["valid_from"] == "2026-01-15"

    rows = env.audit("DOCUMENT_VALIDITY_CHANGED")
    assert len(rows) == 2
    assert rows[0]["metadata"] == {
        "old": {"valid_from": None, "valid_to": None},
        "new": {"valid_from": "2026-01-15", "valid_to": "2026-06-01"},
    }
    assert rows[1]["metadata"] == {
        "old": {"valid_from": "2026-01-15", "valid_to": "2026-06-01"},
        "new": {"valid_from": "2026-01-15", "valid_to": None},
    }
    for row in rows:
        assert row["outcome"] == "SUCCESS"
        assert row["document_id"] == document_id
        assert row["actor_user_id"] == ALICE
        assert TITLE not in json.dumps(row["metadata"])
    assert env.audit("DOCUMENT_VISIBILITY_CHANGED") == []


def test_patch_range_is_checked_against_the_stored_values_and_refused_with_422(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app, valid_to="2026-06-01")
    before = env.revision(app, document_id)

    # Only valid_from is named: the merged range (stored valid_to) is wrong.
    refused = env.patch(app, document_id, {"valid_from": "2026-07-01"}, if_match=before)
    problem(refused, 422, "VALIDATION_ERROR")
    # Both named in the body and reversed: refused by the request DTO before the service.
    reversed_body = env.patch(
        app,
        document_id,
        {"valid_from": "2026-07-01", "valid_to": "2026-01-01"},
        if_match=before,
    )
    problem(reversed_body, 422, "VALIDATION_ERROR")
    # A lone valid_to earlier than the stored valid_from: the same 422 from the service.
    env.sql(
        "UPDATE documents SET valid_from = '2026-03-01' WHERE tenant_id = :t AND id = :d",
        d=UUID(document_id),
    )
    problem(
        env.patch(app, document_id, {"valid_to": "2026-01-01"}, if_match=before),
        422,
        "VALIDATION_ERROR",
    )

    assert env.revision(app, document_id) == before
    assert env.audit("DOCUMENT_VALIDITY_CHANGED") == []


def test_patch_precondition_rules_apply_to_validity_changes(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    path = f"/v1/documents/{document_id}"
    current = env.revision(app, document_id)
    body = {"valid_from": "2026-01-15"}

    problem(env.call(app, "PATCH", path, json_body=body), 428, "PRECONDITION_REQUIRED")
    for bad in ('W/"1"', "*", "1", '""'):
        problem(env.patch(app, document_id, body, if_match=bad), 412, "PRECONDITION_FAILED")
    stale_rev = _rev(current) - 1
    problem(
        env.patch(app, document_id, body, if_match=f'"{stale_rev}"'),
        412,
        "PRECONDITION_FAILED",
    )
    assert env.patch(app, document_id, body, if_match=current).status_code == 200
    # The old ETag is now stale and the change is not applied twice.
    problem(
        env.patch(app, document_id, {"valid_from": "2026-02-01"}, if_match=current),
        412,
        "PRECONDITION_FAILED",
    )


def test_same_dates_are_a_noop_with_no_revision_bump_and_no_audit(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app, valid_from="2026-01-15", valid_to="2026-06-01")
    before = env.revision(app, document_id)
    same = env.patch(
        app,
        document_id,
        {"valid_from": "2026-01-15", "valid_to": "2026-06-01"},
        if_match=before,
    )
    assert same.status_code == 200, same.text
    assert same.headers["etag"] == before
    assert env.audit("DOCUMENT_VALIDITY_CHANGED") == []


def test_visibility_and_validity_in_one_patch_is_one_revision_and_two_audits(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    before = env.revision(app, document_id)
    rev = _rev(before)
    response = env.patch(
        app,
        document_id,
        {"visibility": "TENANT", "valid_from": "2026-01-15", "valid_to": "2026-06-01"},
        if_match=before,
    )
    assert response.status_code == 200, response.text
    assert response.headers["etag"] == f'"{rev + 1}"'
    assert response.json()["visibility"] == "TENANT"

    visibility = env.audit("DOCUMENT_VISIBILITY_CHANGED")
    validity = env.audit("DOCUMENT_VALIDITY_CHANGED")
    assert [row["metadata"] for row in visibility] == [{"old": "PRIVATE", "new": "TENANT"}]
    assert len(validity) == 1
    assert visibility[0]["request_id"] == validity[0]["request_id"]
    assert env.document_row(document_id)["row_revision"] == rev + 1


def test_only_the_owner_or_an_admin_may_patch_validity(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app, visibility="TENANT")
    before = env.revision(app, document_id)
    body = {"valid_from": "2026-01-15"}

    # Bob reads this TENANT document but may not write it: the uniform 404, nothing changes.
    problem(
        env.patch(app, document_id, body, if_match=before, user=BOB),
        404,
        "DOCUMENT_NOT_FOUND",
    )
    other_tenant = env.patch(app, document_id, body, if_match=before, tenant=f"{env.tenant}-other")
    problem(other_tenant, 404, "DOCUMENT_NOT_FOUND")
    assert env.revision(app, document_id) == before
    assert env.audit("DOCUMENT_VALIDITY_CHANGED") == []

    admin = env.patch(app, document_id, body, if_match=before, user=ADMIN, roles="DKMS_ADMIN")
    assert admin.status_code == 200, admin.text
    assert [row["actor_user_id"] for row in env.audit("DOCUMENT_VALIDITY_CHANGED")] == [ADMIN]


def test_archived_document_validity_patch_is_the_uniform_404(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    env.sql(
        "UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE tenant_id = :t AND id = :d",
        d=UUID(document_id),
    )
    problem(
        env.patch(app, document_id, {"valid_to": "2026-06-01"}, if_match='"1"'),
        404,
        "DOCUMENT_NOT_FOUND",
    )


def test_empty_patch_and_null_visibility_are_422(env: Env) -> None:
    app = env.app()
    document_id = env.upload_ok(app)
    before = env.revision(app, document_id)
    problem(env.patch(app, document_id, {}, if_match=before), 422, "VALIDATION_ERROR")
    problem(
        env.patch(app, document_id, {"visibility": None}, if_match=before),
        422,
        "VALIDATION_ERROR",
    )
    assert env.revision(app, document_id) == before


# ----------------------------------------------------------------------- relations


def _doc(env: Env, app: FastAPI, **kwargs: Any) -> str:
    """A new PRIVATE document of Alice unless the test names another owner or visibility."""
    return env.upload_ok(app, **kwargs)


def test_relation_create_list_both_directions_and_delete(env: Env) -> None:
    app = env.app()
    newer = _doc(env, app)
    older = _doc(env, app)
    revision_before = env.revision(app, newer)

    created = env.relation(app, newer, older, "SUPERSEDES", effective_date=REPEAL_ON)
    assert created.status_code == 201, created.text
    assert created.json() == {
        "document_id": older,
        "direction": "OUTGOING",
        "relation_type": "SUPERSEDES",
        "effective_date": REPEAL_ON,
        "created_at": created.json()["created_at"],
    }
    # Relations need no If-Match and do not change the source revision.
    assert env.revision(app, newer) == revision_before

    out = env.relations(app, newer).json()["items"]
    assert [(i["document_id"], i["direction"], i["relation_type"]) for i in out] == [
        (older, "OUTGOING", "SUPERSEDES")
    ]
    back = env.relations(app, older).json()["items"]
    assert [(i["document_id"], i["direction"], i["relation_type"]) for i in back] == [
        (newer, "INCOMING", "SUPERSEDES")
    ]

    # A different type between the same pair is a new relation (the key includes the type).
    assert env.relation(app, newer, older, "AMENDS").status_code == 201
    assert env.relation_count() == 2

    # Duplicate: 409, nothing new. Self: 422. Missing target: uniform 404.
    duplicate = env.relation(app, newer, older, "SUPERSEDES")
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "HTTP_ERROR"
    problem(env.relation(app, newer, newer, "RELATED"), 422, "VALIDATION_ERROR")
    assert env.relation_count() == 2

    removed = env.unlink(app, newer, older, "SUPERSEDES")
    assert removed.status_code == 204, removed.text
    assert env.unlink(app, newer, older, "SUPERSEDES").status_code == 404
    left = env.relations(app, newer).json()["items"]
    assert [i["relation_type"] for i in left] == ["AMENDS"]

    added = env.audit("DOCUMENT_RELATION_ADDED")
    removed_rows = env.audit("DOCUMENT_RELATION_REMOVED")
    assert len(added) == 2 and len(removed_rows) == 1
    assert added[0]["metadata"] == {"target_document_id": older, "relation_type": "SUPERSEDES"}
    assert removed_rows[0]["metadata"] == {
        "target_document_id": older,
        "relation_type": "SUPERSEDES",
    }
    assert removed_rows[0]["document_id"] == newer
    for row in added + removed_rows:
        assert TITLE not in json.dumps(row["metadata"])


def test_relation_to_a_missing_document_is_the_same_404_as_an_unreadable_one(env: Env) -> None:
    app = env.app()
    source = _doc(env, app)
    secret = _doc(env, app, user=BOB)  # PRIVATE to Bob: Alice cannot read it
    missing = str(uuid4())
    denied = env.relation(app, source, secret, "RELATED")
    absent = env.relation(app, source, missing, "RELATED")
    problem(denied, 404, "DOCUMENT_NOT_FOUND")
    problem(absent, 404, "DOCUMENT_NOT_FOUND")
    assert _problem_body(denied) == _problem_body(absent)
    assert env.relation_count() == 0


def test_list_of_an_unreadable_or_missing_document_is_the_uniform_404(env: Env) -> None:
    app = env.app()
    private = _doc(env, app, user=BOB)
    denied = env.relations(app, private)
    absent = env.relations(app, str(uuid4()))
    problem(denied, 404, "DOCUMENT_NOT_FOUND")
    assert _problem_body(denied) == _problem_body(absent)


def test_hidden_ends_are_absent_and_flips_take_effect_on_the_next_request(env: Env) -> None:
    app = env.app()
    shared = _doc(env, app, visibility="TENANT")
    secret = _doc(env, app, visibility="PRIVATE")
    empty = _doc(env, app, visibility="TENANT")

    # Alice relates her private document to the shared one, in both directions of the shared one.
    assert env.relation(app, secret, shared, "REPEALS").status_code == 201
    assert env.relation(app, shared, secret, "RELATED").status_code == 201

    # Bob reads the shared document but not the private end: nothing is listed, and the response
    # is the same empty envelope as for a document with no relations at all.
    hidden = env.relations(app, shared, user=BOB)
    assert hidden.status_code == 200
    assert hidden.json() == {"items": []}
    assert env.relations(app, empty, user=BOB).json() == {"items": []}
    alice_items = env.relations(app, shared).json()["items"]
    assert sorted(i["direction"] for i in alice_items) == ["INCOMING", "OUTGOING"]
    assert {i["document_id"] for i in alice_items} == {secret}

    # The private end becomes TENANT: visible to Bob on the next request, both directions.
    flipped = env.patch(app, secret, {"visibility": "TENANT"}, if_match=env.revision(app, secret))
    assert flipped.status_code == 200, flipped.text
    now_visible = env.relations(app, shared, user=BOB).json()["items"]
    assert sorted(i["direction"] for i in now_visible) == ["INCOMING", "OUTGOING"]
    assert {i["document_id"] for i in now_visible} == {secret}

    # Back to PRIVATE: hidden again at once.
    back = env.patch(app, secret, {"visibility": "PRIVATE"}, if_match=env.revision(app, secret))
    assert back.status_code == 200, back.text
    assert env.relations(app, shared, user=BOB).json() == {"items": []}


def test_relations_never_grant_read_access_to_the_other_end(env: Env) -> None:
    app = env.app()
    shared = _doc(env, app, visibility="TENANT")
    secret = _doc(env, app, visibility="PRIVATE")
    assert env.relation(app, shared, secret, "RELATED").status_code == 201
    problem(env.view(app, secret, user=BOB), 404, "DOCUMENT_NOT_FOUND")


def test_bob_cannot_create_or_delete_relations_on_alices_documents(env: Env) -> None:
    app = env.app()
    alice_shared = _doc(env, app, visibility="TENANT")
    alice_other = _doc(env, app, visibility="TENANT")
    bob_doc = _doc(env, app, user=BOB, visibility="PRIVATE")
    assert env.relation(app, alice_shared, alice_other, "AMENDS").status_code == 201

    # Bob can READ alice_shared but may not WRITE it (the source rule): uniform 404.
    problem(
        env.relation(app, alice_shared, bob_doc, "RELATED", user=BOB), 404, "DOCUMENT_NOT_FOUND"
    )
    problem(
        env.unlink(app, alice_shared, alice_other, "AMENDS", user=BOB), 404, "DOCUMENT_NOT_FOUND"
    )
    # Bob may create from his own document to a TENANT one of Alice's (read on target).
    assert env.relation(app, bob_doc, alice_shared, "RELATED", user=BOB).status_code == 201
    assert env.relation_count() == 2


def test_cross_tenant_relations_are_the_uniform_404(env: Env) -> None:
    app = env.app()
    mine = _doc(env, app, visibility="TENANT")
    theirs = _doc(env, app, visibility="TENANT")
    assert env.relation(app, mine, theirs, "RELATED").status_code == 201
    other = f"{env.tenant}-other"
    problem(env.relations(app, mine, tenant=other), 404, "DOCUMENT_NOT_FOUND")
    problem(env.relation(app, mine, theirs, "AMENDS", tenant=other), 404, "DOCUMENT_NOT_FOUND")
    problem(env.unlink(app, mine, theirs, "RELATED", tenant=other), 404, "DOCUMENT_NOT_FOUND")
    assert env.relation_count() == 1
