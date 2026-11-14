"""S11-015c: document relations, security view over HTTP (real PostgreSQL and HTTP S3).

Every request goes through Starlette's TestClient with the runtime role, so identity headers, the
scope predicates and the audit writes run for real. The items below are the authorization rules of
DKMS-015 for relations (relations never grant access):

1. Cross-tenant: another tenant, even with the same subject ID, cannot list, create or delete a
   relation of a document of this tenant. Every answer is the uniform 404.
2. Same tenant, not the owner: Bob cannot create or delete a relation on Alice's documents (write
   on the source), and cannot list the relations of Alice's PRIVATE document. On Alice's TENANT
   document he sees only the relations whose other end he can read.
3. A relation to a PRIVATE document of someone else is absent from every list, and creating one
   returns the same 404 as a document that does not exist.
4. PRIVATE and TENANT flips change what a list shows on the very next request, both directions.
5. Relation audit rows carry the IDs and the relation type only, never a title.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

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
from dkms.application.document_relation_service import DocumentRelationService
from dkms.application.document_service import DocumentService
from dkms.application.document_visibility_service import DocumentVisibilityService
from dkms.application.read_service import ReadService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body
from integration import conftest as db_fixtures

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Reuse the migrated throwaway database and the S3 store from tests/integration/conftest.py.
admin_dsn = db_fixtures.admin_dsn
runtime_base_dsn = db_fixtures.runtime_base_dsn
migrated_db = db_fixtures.migrated_db
s3_test_settings = db_fixtures.s3_test_settings
s3_store = db_fixtures.s3_store

ALICE = factories.USER_ALICE
BOB = factories.USER_BOB
TEXT = b"Expediente de relacion para la prueba de seguridad.\n"
PRIVATE_TITLE = "Expediente reservado PR-7741"
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _problem(response: Any) -> dict[str, Any]:
    body: dict[str, Any] = dict(response.json())
    body.pop("request_id", None)
    body.pop("instance", None)
    return body


def assert_uniform_404(denied: Any, missing: Any) -> None:
    """Denied is the same 404 problem as a never-existing document, never a 403."""
    assert denied.status_code == 404, denied.text
    assert missing.status_code == 404, missing.text
    assert denied.headers["content-type"] == "application/problem+json"
    assert _problem(denied) == _problem(missing), (denied.text, missing.text)
    assert denied.json()["code"] == "DOCUMENT_NOT_FOUND", denied.text


@pytest.fixture(scope="module")
def runtime(migrated_db: Any) -> Iterator[Engine]:
    """The runtime role: every request and every read in this module."""
    engine = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=8, max_overflow=16)
    try:
        yield engine
    finally:
        engine.dispose()


class Ctx:
    """One tenant pair per test. ``tenant_b`` is the other tenant of the same subject IDs."""

    def __init__(self, *, client: TestClient, runtime: Engine, tenant_a: str, tenant_b: str):
        self.client = client
        self.runtime = runtime
        self.tenant_a = tenant_a
        self.tenant_b = tenant_b

    def call(
        self,
        method: str,
        path: str,
        *,
        user: str = ALICE,
        tenant: str | None = None,
        json_body: Any = None,
        if_match: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        headers = {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant_a}
        if if_match is not None:
            headers["If-Match"] = if_match
        return self.client.request(method, path, json=json_body, headers=headers, params=params)

    def upload(
        self, *, user: str = ALICE, visibility: str = "PRIVATE", tenant: str | None = None
    ) -> str:
        metadata = {"title": PRIVATE_TITLE, "language": "es", "visibility": visibility}
        body = upload_body(
            TEXT, filename="expediente.txt", metadata=json.dumps(metadata).encode("utf-8")
        )
        headers = {
            "X-User-Id": user,
            "X-Tenant-Id": tenant or self.tenant_a,
            "Idempotency-Key": f"rel-{uuid4().hex[:20]}",
            "Content-Type": CONTENT_TYPE,
        }
        response = self.client.post("/v1/documents", content=body, headers=headers)
        assert response.status_code == 202, response.text
        document_id: str = response.json()["document_id"]
        return document_id

    def set_visibility(self, document_id: str, value: str, *, user: str = ALICE) -> None:
        current = self.call("GET", f"/v1/documents/{document_id}", user=user).json()
        response = self.call(
            "PATCH",
            f"/v1/documents/{document_id}",
            user=user,
            json_body={"visibility": value},
            if_match=f'"{current["row_revision"]}"',
        )
        assert response.status_code == 200, response.text

    def link(
        self,
        source: str,
        target: str,
        relation_type: str = "RELATED",
        *,
        user: str = ALICE,
        tenant: str | None = None,
    ) -> Any:
        return self.call(
            "POST",
            f"/v1/documents/{source}/relations",
            user=user,
            tenant=tenant,
            json_body={"target_document_id": target, "relation_type": relation_type},
        )

    def listed(self, document_id: str, *, user: str = ALICE, tenant: str | None = None) -> Any:
        return self.call("GET", f"/v1/documents/{document_id}/relations", user=user, tenant=tenant)

    def unlink(
        self,
        source: str,
        target: str,
        relation_type: str = "RELATED",
        *,
        user: str = ALICE,
        tenant: str | None = None,
    ) -> Any:
        return self.call(
            "DELETE",
            f"/v1/documents/{source}/relations",
            user=user,
            tenant=tenant,
            params={"target_document_id": target, "relation_type": relation_type},
        )

    def relation_rows(self, tenant: str) -> int:
        with self.runtime.connect() as conn:
            total = conn.execute(
                text("SELECT count(*) FROM document_relations WHERE tenant_id = :t"),
                {"t": tenant},
            ).scalar_one()
        return int(total)

    def audit(self, *actions: str) -> list[dict[str, Any]]:
        with self.runtime.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT action, outcome, document_id::text AS document_id, metadata
                    FROM audit_events
                    WHERE tenant_id = :t AND action = ANY(:actions)
                    ORDER BY occurred_at, id
                    """
                ),
                {"t": self.tenant_a, "actions": list(actions)},
            ).mappings()
            return [dict(row) for row in rows]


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
            document_relation_service=DocumentRelationService(factory),
        ),
    )
    tag = uuid4().hex[:10]
    return Ctx(
        client=TestClient(app, raise_server_exceptions=False),
        runtime=runtime,
        tenant_a=f"rel-a-{tag}",
        tenant_b=f"rel-b-{tag}",
    )


def _ids(response: Any) -> list[tuple[str, str]]:
    assert response.status_code == 200, response.text
    return [(item["document_id"], item["direction"]) for item in response.json()["items"]]


# ----------------------------------------------------------------------- 1. cross-tenant


def test_another_tenant_cannot_list_create_or_delete_relations(ctx: Ctx) -> None:
    mine = ctx.upload(visibility="TENANT")
    theirs = ctx.upload(visibility="TENANT")
    assert ctx.link(mine, theirs, "RELATED").status_code == 201
    before = ctx.relation_rows(ctx.tenant_a)

    # Same subject ID (Alice) in tenant B: nothing of tenant A is visible or writable.
    missing = str(uuid4())
    assert_uniform_404(
        ctx.listed(mine, tenant=ctx.tenant_b),
        ctx.listed(missing, tenant=ctx.tenant_b),
    )
    assert_uniform_404(
        ctx.link(mine, theirs, "AMENDS", tenant=ctx.tenant_b),
        ctx.link(missing, theirs, "AMENDS", tenant=ctx.tenant_b),
    )
    assert_uniform_404(
        ctx.unlink(mine, theirs, "RELATED", tenant=ctx.tenant_b),
        ctx.unlink(missing, theirs, "RELATED", tenant=ctx.tenant_b),
    )
    assert ctx.relation_rows(ctx.tenant_a) == before


def test_a_relation_cannot_point_across_tenants(ctx: Ctx) -> None:
    """A target of tenant B is not readable from tenant A: the uniform 404, no row."""
    mine = ctx.upload(visibility="TENANT")
    foreign = ctx.upload(tenant=ctx.tenant_b, visibility="TENANT")
    before_a = ctx.relation_rows(ctx.tenant_a)
    before_b = ctx.relation_rows(ctx.tenant_b)
    response = ctx.link(mine, foreign, "RELATED")
    assert_uniform_404(response, ctx.link(mine, str(uuid4()), "RELATED"))
    assert ctx.relation_rows(ctx.tenant_a) == before_a
    assert ctx.relation_rows(ctx.tenant_b) == before_b


# ----------------------------------------------------------------------- 2. same tenant, not owner


def test_bob_cannot_create_or_delete_relations_on_alices_documents(ctx: Ctx) -> None:
    alice_shared = ctx.upload(visibility="TENANT")
    alice_other = ctx.upload(visibility="TENANT")
    assert ctx.link(alice_shared, alice_other, "AMENDS").status_code == 201
    before = ctx.relation_rows(ctx.tenant_a)
    missing = str(uuid4())

    # Bob reads alice_shared (TENANT) but does not own it: write on the source is refused.
    assert_uniform_404(
        ctx.link(alice_shared, alice_other, "RELATED", user=BOB),
        ctx.link(missing, alice_other, "RELATED", user=BOB),
    )
    assert_uniform_404(
        ctx.unlink(alice_shared, alice_other, "AMENDS", user=BOB),
        ctx.unlink(missing, alice_other, "AMENDS", user=BOB),
    )
    assert ctx.relation_rows(ctx.tenant_a) == before


def test_bob_lists_only_the_relations_whose_other_end_he_can_read(ctx: Ctx) -> None:
    shared = ctx.upload(visibility="TENANT")
    alice_private = ctx.upload(visibility="PRIVATE")
    alice_tenant = ctx.upload(visibility="TENANT")
    assert ctx.link(shared, alice_private, "REPEALS").status_code == 201
    assert ctx.link(alice_private, shared, "RELATED").status_code == 201
    assert ctx.link(shared, alice_tenant, "AMENDS").status_code == 201

    assert _ids(ctx.listed(shared, user=BOB)) == [(alice_tenant, "OUTGOING")]
    # Alice, the owner of the other end, sees all three.
    assert len(_ids(ctx.listed(shared))) == 3


def test_bob_cannot_list_relations_of_a_private_document_of_alice(ctx: Ctx) -> None:
    alice_private = ctx.upload(visibility="PRIVATE")
    other = ctx.upload(visibility="TENANT")
    assert ctx.link(alice_private, other, "RELATED").status_code == 201
    assert_uniform_404(
        ctx.listed(alice_private, user=BOB),
        ctx.listed(str(uuid4()), user=BOB),
    )


# ----------------------------------------------------------------------- 3. unreadable PRIVATE end


def test_relation_to_an_unreadable_private_document_is_absent_and_refused(ctx: Ctx) -> None:
    bob_doc = ctx.upload(user=BOB, visibility="PRIVATE")
    alice_private = ctx.upload(visibility="PRIVATE")
    # Bob cannot read Alice's PRIVATE document: creating a relation to it is the uniform 404.
    assert_uniform_404(
        ctx.link(bob_doc, alice_private, "RELATED", user=BOB),
        ctx.link(bob_doc, str(uuid4()), "RELATED", user=BOB),
    )
    assert ctx.relation_rows(ctx.tenant_a) == 0

    # Alice's relation to her own PRIVATE document from a TENANT one is absent for Bob.
    shared = ctx.upload(visibility="TENANT")
    assert ctx.link(shared, alice_private, "REPEALS").status_code == 201
    assert _ids(ctx.listed(shared, user=BOB)) == []
    assert _ids(ctx.listed(shared)) == [(alice_private, "OUTGOING")]


# ----------------------------------------------------------------------- 4. flips


def test_private_and_tenant_flips_change_the_list_on_the_next_request(ctx: Ctx) -> None:
    shared = ctx.upload(visibility="TENANT")
    target = ctx.upload(visibility="PRIVATE")
    assert ctx.link(shared, target, "RELATED").status_code == 201
    assert _ids(ctx.listed(shared, user=BOB)) == []

    ctx.set_visibility(target, "TENANT")
    assert _ids(ctx.listed(shared, user=BOB)) == [(target, "OUTGOING")]

    ctx.set_visibility(target, "PRIVATE")
    assert _ids(ctx.listed(shared, user=BOB)) == []
    assert ctx.call("GET", f"/v1/documents/{target}", user=BOB).status_code == 404


def test_incoming_ends_follow_the_flip_of_the_source(ctx: Ctx) -> None:
    source = ctx.upload(visibility="PRIVATE")
    shared = ctx.upload(visibility="TENANT")
    assert ctx.link(source, shared, "SUPERSEDES").status_code == 201
    assert _ids(ctx.listed(shared, user=BOB)) == []

    ctx.set_visibility(source, "TENANT")
    assert _ids(ctx.listed(shared, user=BOB)) == [(source, "INCOMING")]


# ----------------------------------------------------------------------- 5. audit content


def test_relation_audit_rows_carry_ids_and_type_only(ctx: Ctx) -> None:
    source = ctx.upload(visibility="TENANT")
    target = ctx.upload(visibility="TENANT")
    assert ctx.link(source, target, "AMENDS").status_code == 201
    assert ctx.unlink(source, target, "AMENDS").status_code == 204

    added = ctx.audit("DOCUMENT_RELATION_ADDED")
    removed = ctx.audit("DOCUMENT_RELATION_REMOVED")
    assert len(added) == 1 and len(removed) == 1
    assert added[0]["metadata"] == {"target_document_id": target, "relation_type": "AMENDS"}
    assert removed[0]["metadata"] == {"target_document_id": target, "relation_type": "AMENDS"}
    for row in added + removed:
        assert row["document_id"] == source
        assert PRIVATE_TITLE not in json.dumps(row, default=str)
