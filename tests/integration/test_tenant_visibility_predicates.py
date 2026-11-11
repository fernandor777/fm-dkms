"""S11-011b: one authorization predicate for documents and collections, with TENANT visibility.

Real PostgreSQL (runtime role for every request and read; migrator role only for fixtures that
flip visibility or lifecycle, which the owner-only API does not yet expose: S11-011c).

Covered here:
- HTTP: a same-tenant user reads, lists and lists-by-collection a TENANT document; a PRIVATE
  document in a TENANT collection stays hidden and is not counted; mutations of a TENANT
  collection by a non-owner are the uniform 404; cross-tenant TENANT content is absent.
- Search scope (the SQL behind POST /v1/search): TENANT documents are searchable by another
  user; a document or collection turned back to PRIVATE drops out on the next snapshot; a
  collection-filtered search needs a readable collection AND a readable document.
- Repository and service layer: the collection list and member list apply the read predicate.
  The collection detail and collection list are NOT rendered over HTTP here: the response enum
  CollectionVisibility still lists only PRIVATE until S11-011c (see the report).
- Truth tables: every SQL predicate equals its pure Python mirror in
  dkms.domain.authorization over (tenant match, owner, visibility, lifecycle, admin).
  Document purge state is not part of the truth table: the column does not exist yet (S11-0xx).
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

import factories
from dkms.adapters.db.models import CollectionRow
from dkms.adapters.db.repositories.collections import CollectionLifecycleRepository
from dkms.adapters.db.scope import (
    ScopeNotFound,
    collection_membership_exists,
    collection_read_predicate,
    collection_search_predicate,
    eligible_chunks_stmt,
    get_owned_collection_stmt,
    get_readable_collection_stmt,
    get_readable_document_stmt,
    get_writable_document_stmt,
    readable_documents_stmt,
    resolve_scope,
    search_read_transaction,
)
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionError, CollectionService
from dkms.application.document_service import DocumentService
from dkms.application.read_service import ReadService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.domain.authorization import (
    CollectionFacts,
    DocumentFacts,
    can_manage_collection,
    can_read_collection,
    can_read_document,
    can_write_document,
)
from dkms.domain.collections import CreateCollectionCommand
from dkms.domain.documents import DocumentLifecycleStatus
from dkms.domain.identity import IdentityContext, Role
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.main import create_app
from integration.helpers_indexing import Env

pytestmark = [pytest.mark.integration, pytest.mark.security]

PRIVATE = "PRIVATE"
TENANT = "TENANT"
ACTIVE = DocumentLifecycleStatus.ACTIVE.value
ARCHIVED = DocumentLifecycleStatus.ARCHIVED.value
COLLECTION_NOT_FOUND = "COLLECTION_NOT_FOUND"
DOCUMENT_NOT_FOUND = "DOCUMENT_NOT_FOUND"
ALICE = factories.USER_ALICE
BOB = factories.USER_BOB
ADMIN_ROLES = frozenset({Role.DKMS_ADMIN.value})


def _identity(tenant: str, user: str, *, admin: bool = False) -> IdentityContext:
    return factories.make_identity(tenant, user, ADMIN_ROLES if admin else frozenset())


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _body(label: str) -> bytes:
    return (f"# Permiso {label}\n\n## Seccion 1\n\nTexto {label} con detalle normativo.\n").encode()


# ----------------------------------------------------------------------- SQL fixtures


def _insert_document(
    conn: psycopg.Connection[Any],
    tenant: str,
    owner: str,
    *,
    visibility: str,
    lifecycle: str = ACTIVE,
) -> UUID:
    doc_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, visibility, "
        "lifecycle_status, created_by) VALUES (%s, %s, %s, %s, 'es', %s, %s, %s)",
        (doc_id, tenant, owner, f"Titulo {doc_id.hex[:8]}", visibility, lifecycle, owner),
    )
    return doc_id


def _insert_collection(
    conn: psycopg.Connection[Any],
    tenant: str,
    owner: str,
    *,
    visibility: str,
    lifecycle: str = ACTIVE,
) -> UUID:
    coll_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO collections (id, tenant_id, owner_user_id, name, visibility, "
        "lifecycle_status, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (coll_id, tenant, owner, f"Coleccion {coll_id.hex[:8]}", visibility, lifecycle, owner),
    )
    return coll_id


@pytest.fixture(scope="module")
def runtime(migrated_db: Any) -> Iterator[Engine]:
    """Runtime-role engine on the migrated database: requests and reads run as dkms_runtime.

    The owner fixtures write to the same database, so no throwaway clone is used here.
    """
    engine = create_engine(_sqla(migrated_db.runtime_dsn))
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def owner_conn(migrated_db: Any) -> Iterator[psycopg.Connection[Any]]:
    """Migrator connection (autocommit off: each test commits its own fixture writes)."""
    with psycopg.connect(migrated_db.migrator_dsn, connect_timeout=10) as conn:
        yield conn
        conn.commit()


# ----------------------------------------------------------------------- HTTP app


@pytest.fixture
def api(runtime: Engine, s3_store: Any, s3_test_settings: Settings, migrated_db: Any) -> Any:
    settings = s3_test_settings.model_copy(
        update={
            "environment": "test",
            "database_url": SecretStr(_sqla(migrated_db.runtime_dsn)),
        }
    )
    factory = build_sessionmaker(runtime)
    app: FastAPI = create_app(
        settings,
        services=ServiceContainer(
            settings,
            document_service=DocumentService(factory, s3_store, settings),
            version_service=VersionService(factory, s3_store, settings),
            read_service=ReadService(factory, s3_store, settings),
            collection_service=CollectionService(factory),
        ),
    )
    return TestClient(app, raise_server_exceptions=False)


def _headers(identity: IdentityContext) -> dict[str, str]:
    headers = {"X-User-Id": identity.user_id, "X-Tenant-Id": identity.tenant_id}
    if identity.is_admin:
        headers["X-User-Roles"] = Role.DKMS_ADMIN.value
    return headers


def _without_request_id(response: Any) -> dict[str, Any]:
    body: dict[str, Any] = response.json()
    body.pop("request_id", None)
    return body


# ----------------------------------------------------------------------- HTTP scenario


@dataclass(frozen=True)
class HttpWorld:
    tenant_a: str
    tenant_b: str
    bob: IdentityContext
    b_alice: IdentityContext
    doc_tenant: UUID  # A/alice TENANT document
    doc_private: UUID  # A/alice PRIVATE document
    collection: UUID  # A/alice collection, TENANT, holds both documents


@pytest.fixture
def http_world(owner_conn: psycopg.Connection[Any]) -> HttpWorld:
    tag = uuid.uuid4().hex[:10]
    tenant_a, tenant_b = f"tenant-a-{tag}", f"tenant-b-{tag}"
    with owner_conn.cursor() as cur:
        doc_tenant = _insert_document(owner_conn, tenant_a, ALICE, visibility=TENANT)
        doc_private = _insert_document(owner_conn, tenant_a, ALICE, visibility=PRIVATE)
        collection = _insert_collection(owner_conn, tenant_a, ALICE, visibility=TENANT)
        for doc in (doc_tenant, doc_private):
            cur.execute(
                "INSERT INTO collection_documents (tenant_id, collection_id, document_id, "
                "added_by) VALUES (%s, %s, %s, %s)",
                (tenant_a, collection, doc, ALICE),
            )
    owner_conn.commit()
    return HttpWorld(
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        bob=_identity(tenant_a, BOB),
        b_alice=_identity(tenant_b, ALICE),
        doc_tenant=doc_tenant,
        doc_private=doc_private,
        collection=collection,
    )


def _set_document_visibility(conn: psycopg.Connection[Any], doc_id: UUID, value: str) -> None:
    conn.execute("UPDATE documents SET visibility = %s WHERE id = %s", (value, doc_id))
    conn.commit()


def _set_collection_visibility(conn: psycopg.Connection[Any], coll_id: UUID, value: str) -> None:
    conn.execute("UPDATE collections SET visibility = %s WHERE id = %s", (value, coll_id))
    conn.commit()


def test_bob_reads_and_lists_alice_tenant_document_but_not_her_private_one(
    api: TestClient, http_world: HttpWorld
) -> None:
    read = api.get(f"/v1/documents/{http_world.doc_tenant}", headers=_headers(http_world.bob))
    assert read.status_code == 200, read.text
    assert read.json()["id"] == str(http_world.doc_tenant)

    hidden = api.get(f"/v1/documents/{http_world.doc_private}", headers=_headers(http_world.bob))
    assert hidden.status_code == 404
    assert hidden.json()["code"] == DOCUMENT_NOT_FOUND

    listing = api.get("/v1/documents", headers=_headers(http_world.bob)).json()
    listed = {item["id"] for item in listing["items"]}
    assert str(http_world.doc_tenant) in listed
    assert str(http_world.doc_private) not in listed


def test_bob_lists_a_tenant_collection_and_sees_only_readable_members(
    api: TestClient, http_world: HttpWorld
) -> None:
    members = api.get(
        f"/v1/collections/{http_world.collection}/documents", headers=_headers(http_world.bob)
    )
    assert members.status_code == 200, members.text
    body = members.json()
    # The PRIVATE member is absent, and no count of hidden members is returned.
    assert {item["id"] for item in body["items"]} == {str(http_world.doc_tenant)}
    assert set(body) == {"items", "next_cursor"}

    by_collection = api.get(
        f"/v1/documents?collection_id={http_world.collection}", headers=_headers(http_world.bob)
    )
    assert by_collection.status_code == 200, by_collection.text
    assert {item["id"] for item in by_collection.json()["items"]} == {str(http_world.doc_tenant)}


def test_bob_cannot_mutate_a_tenant_collection_and_gets_the_uniform_404(
    api: TestClient, http_world: HttpWorld, owner_conn: psycopg.Connection[Any]
) -> None:
    path = f"/v1/collections/{http_world.collection}"
    missing_path = f"/v1/collections/{uuid.uuid4()}"
    doc = str(http_world.doc_tenant)
    bob = _headers(http_world.bob)
    if_match = {"If-Match": '"1"'}
    # (method, real path, missing path, kwargs); each real response must equal its missing twin.
    cases: list[tuple[str, str, str, dict[str, Any]]] = [
        ("PATCH", path, missing_path, {"json": {"name": "Bob rename"}, "headers": if_match}),
        ("DELETE", path, missing_path, {"headers": if_match}),
        ("POST", f"{path}/documents", f"{missing_path}/documents", {"json": {"document_id": doc}}),
        (
            "DELETE",
            f"{path}/documents/{doc}",
            f"{missing_path}/documents/{doc}",
            {},
        ),
    ]
    for method, real, missing, kwargs in cases:
        real_headers = {**bob, **kwargs.pop("headers", {})}
        response = api.request(method, real, headers=real_headers, **kwargs)
        twin = api.request(method, missing, headers=real_headers, **kwargs)
        assert response.status_code == 404, response.text
        assert twin.status_code == 404, twin.text
        assert _without_request_id(response) == _without_request_id(twin), method
        assert _without_request_id(response)["code"] == COLLECTION_NOT_FOUND

    with owner_conn.cursor() as cur:
        cur.execute(
            "SELECT name, lifecycle_status FROM collections WHERE id = %s",
            (http_world.collection,),
        )
        name, lifecycle = cur.fetchone()
        cur.execute(
            "SELECT document_id FROM collection_documents WHERE collection_id = %s",
            (http_world.collection,),
        )
        members = {row[0] for row in cur.fetchall()}
    owner_conn.commit()
    assert name.startswith("Coleccion ")
    assert lifecycle == ACTIVE
    assert members == {http_world.doc_tenant, http_world.doc_private}


def test_tenant_document_flipped_to_private_drops_out_on_the_next_request(
    api: TestClient, http_world: HttpWorld, owner_conn: psycopg.Connection[Any]
) -> None:
    _set_document_visibility(owner_conn, http_world.doc_tenant, PRIVATE)
    assert (
        api.get(
            f"/v1/documents/{http_world.doc_tenant}", headers=_headers(http_world.bob)
        ).status_code
        == 404
    )
    listed = {
        item["id"]
        for item in api.get("/v1/documents", headers=_headers(http_world.bob)).json()["items"]
    }
    assert str(http_world.doc_tenant) not in listed
    members = api.get(
        f"/v1/collections/{http_world.collection}/documents", headers=_headers(http_world.bob)
    ).json()["items"]
    assert members == []


def test_collection_flipped_to_private_hides_its_members_from_bob(
    api: TestClient, http_world: HttpWorld, owner_conn: psycopg.Connection[Any]
) -> None:
    _set_collection_visibility(owner_conn, http_world.collection, PRIVATE)
    members = api.get(
        f"/v1/collections/{http_world.collection}/documents", headers=_headers(http_world.bob)
    )
    assert members.status_code == 404
    assert members.json()["code"] == COLLECTION_NOT_FOUND
    filtered = api.get(
        f"/v1/documents?collection_id={http_world.collection}", headers=_headers(http_world.bob)
    )
    assert filtered.status_code == 404
    assert filtered.json()["code"] == COLLECTION_NOT_FOUND
    # Alice still reads her own collection and documents.
    alice = _identity(http_world.tenant_a, ALICE)
    assert (
        api.get(
            f"/v1/collections/{http_world.collection}/documents", headers=_headers(alice)
        ).status_code
        == 200
    )


def test_another_tenant_sees_none_of_the_tenant_content(
    api: TestClient, http_world: HttpWorld
) -> None:
    headers = _headers(http_world.b_alice)
    assert api.get(f"/v1/documents/{http_world.doc_tenant}", headers=headers).status_code == 404
    assert (
        api.get(f"/v1/collections/{http_world.collection}/documents", headers=headers).status_code
        == 404
    )
    listed = api.get("/v1/documents", headers=headers).json()["items"]
    assert str(http_world.doc_tenant) not in {item["id"] for item in listed}


# ----------------------------------------------------------------------- repository / service


def test_collection_list_shows_tenant_collections_and_drops_them_when_private(
    runtime: Engine,
    http_world: HttpWorld,
    owner_conn: psycopg.Connection[Any],
) -> None:
    def listed_for(identity: IdentityContext) -> set[UUID]:
        with Session(runtime) as session:
            rows = CollectionLifecycleRepository(session).page(
                identity, status=ACTIVE, context=None, after=None, limit=100
            )
            return {row.id for row in rows}

    assert http_world.collection in listed_for(http_world.bob)
    assert http_world.collection in listed_for(_identity(http_world.tenant_a, ALICE))
    assert http_world.collection not in listed_for(http_world.b_alice)
    _set_collection_visibility(owner_conn, http_world.collection, PRIVATE)
    assert http_world.collection not in listed_for(http_world.bob)


def test_read_by_id_is_readable_but_not_manageable_for_bob(
    runtime: Engine,
    http_world: HttpWorld,
) -> None:
    with Session(runtime) as session:
        bob_read = session.scalars(
            get_readable_collection_stmt(http_world.bob, http_world.collection)
        ).first()
        bob_manage = session.scalars(
            get_owned_collection_stmt(http_world.bob, http_world.collection)
        ).first()
        cross = session.scalars(
            get_readable_collection_stmt(http_world.b_alice, http_world.collection)
        ).first()
    assert bob_read is not None
    assert bob_manage is None
    assert cross is None


def test_member_listing_service_applies_the_document_predicate(
    runtime: Engine,
    http_world: HttpWorld,
) -> None:
    service = CollectionService(build_sessionmaker(runtime))
    page = service.list_members(http_world.bob, http_world.collection, after=None, limit=50)
    assert {item.view.id for item in page.items} == {http_world.doc_tenant}
    assert page.has_more is False


def test_mutations_of_a_tenant_collection_are_refused_at_the_service(
    runtime: Engine,
    http_world: HttpWorld,
) -> None:
    service = CollectionService(build_sessionmaker(runtime))
    with pytest.raises(CollectionError) as denied:
        service.archive(http_world.bob, http_world.collection, expected_revision=1)
    assert denied.value.code == COLLECTION_NOT_FOUND


# ----------------------------------------------------------------------- search scope


@dataclass(frozen=True)
class SearchWorld:
    env: Env
    sessions: sessionmaker[Session]
    tenant_a: str
    tenant_b: str
    bob: IdentityContext
    alice: IdentityContext
    b_alice: IdentityContext
    doc_tenant: UUID
    doc_private: UUID
    doc_tenant_b: UUID
    collection: UUID
    chunks: dict[str, set[UUID]]

    def chunks_of(self, doc_id: UUID) -> set[UUID]:
        rows = self.env.rows(
            "SELECT c.id FROM chunks c JOIN document_versions v "
            "ON v.id = c.document_version_id "
            "AND v.active_index_generation_id = c.index_generation_id "
            "WHERE c.document_id = :d",
            {"d": doc_id},
        )
        return {row[0] for row in rows}

    def run(self, identity: IdentityContext, collections: list[UUID] | None = None) -> list[UUID]:
        command = SearchCommand(
            query="permiso",
            mode="keyword",
            filters=SearchFilters(
                collection_ids=tuple(collections) if collections is not None else None,
                document_types=(),
                reference_type=None,
                reference_id=None,
                version_ids=(),
            ),
            version_scope="published",  # type: ignore[arg-type]
            limit=50,
        )
        with search_read_transaction(self.sessions) as session:
            scope = resolve_scope(session, identity, command, "published")
            return [row.id for row in session.scalars(eligible_chunks_stmt(scope))]


def _publish_doc(
    env: Env, tenant: str, owner: str, visibility: str, label: str
) -> tuple[Any, UUID]:
    doc = env.new_document(tenant=tenant, owner=owner)
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET visibility = :v WHERE tenant_id = :t AND id = :d"),
            {"v": visibility, "t": tenant, "d": doc.document_id},
        )
    version = env.add_version(doc, data=_body(label))
    env.publish(env.stage_version(doc, version))
    return doc, version


@pytest.fixture
def search_world(runtime: Engine, s3_store: Any) -> Iterator[SearchWorld]:
    env = Env(runtime, s3_store)
    tag = uuid.uuid4().hex[:10]
    tenant_a, tenant_b = f"tenant-a-{tag}", f"tenant-b-{tag}"
    alice = _identity(tenant_a, ALICE)
    bob = _identity(tenant_a, BOB)
    b_alice = _identity(tenant_b, ALICE)
    t_doc, _ = _publish_doc(env, tenant_a, ALICE, TENANT, "TA")
    p_doc, _ = _publish_doc(env, tenant_a, ALICE, PRIVATE, "PA")
    tb_doc, _ = _publish_doc(env, tenant_b, ALICE, TENANT, "TB")
    sessions = build_sessionmaker(runtime)
    service = CollectionService(sessions)
    collection = service.create(
        alice,
        CreateCollectionCommand(
            name="Plantillas",
            description=None,
            context_type=None,
            context_id=None,
            context_system=None,
        ),
    ).id
    service.attach(alice, collection, t_doc.document_id)
    service.attach(alice, collection, p_doc.document_id)
    # Owner is alice. The TENANT visibility is set by the migrator: S11-011c adds the API.
    with env.engine.begin() as conn:
        conn.execute(
            text("UPDATE collections SET visibility = 'TENANT' WHERE tenant_id = :t AND id = :c"),
            {"t": tenant_a, "c": collection},
        )
    world = SearchWorld(
        env=env,
        sessions=sessions,
        tenant_a=tenant_a,
        tenant_b=tenant_b,
        bob=bob,
        alice=alice,
        b_alice=b_alice,
        doc_tenant=t_doc.document_id,
        doc_private=p_doc.document_id,
        doc_tenant_b=tb_doc.document_id,
        collection=collection,
        chunks={},
    )
    world.chunks.update(
        t=world.chunks_of(t_doc.document_id),
        p=world.chunks_of(p_doc.document_id),
        tb=world.chunks_of(tb_doc.document_id),
    )
    assert world.chunks["t"] and world.chunks["p"] and world.chunks["tb"]
    yield world


def test_bob_searches_alice_tenant_document_and_never_her_private_one(
    search_world: SearchWorld,
) -> None:
    got = set(search_world.run(search_world.bob))
    assert search_world.chunks["t"] <= got
    assert not (search_world.chunks["p"] & got)
    assert not (search_world.chunks["tb"] & got)


def test_bob_collection_search_returns_only_the_readable_member(search_world: SearchWorld) -> None:
    got = set(search_world.run(search_world.bob, [search_world.collection]))
    assert search_world.chunks["t"] <= got
    assert not (search_world.chunks["p"] & got)
    # The count is exactly the TENANT member's chunks: a hidden member adds nothing.
    assert got == search_world.chunks["t"]


def test_tenant_document_turned_private_drops_out_of_bobs_search_at_commit(
    search_world: SearchWorld,
) -> None:
    with search_world.env.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET visibility = 'PRIVATE' WHERE tenant_id = :t AND id = :d"),
            {"t": search_world.tenant_a, "d": search_world.doc_tenant},
        )
    assert not (search_world.chunks["t"] & set(search_world.run(search_world.bob)))


def test_collection_turned_private_makes_bobs_collection_filter_not_found(
    search_world: SearchWorld,
) -> None:
    with search_world.env.engine.begin() as conn:
        conn.execute(
            text("UPDATE collections SET visibility = 'PRIVATE' WHERE tenant_id = :t AND id = :c"),
            {"t": search_world.tenant_a, "c": search_world.collection},
        )
    with pytest.raises(ScopeNotFound):
        search_world.run(search_world.bob, [search_world.collection])
    # The collection-independent search still returns the TENANT document itself.
    assert search_world.chunks["t"] <= set(search_world.run(search_world.bob))


def test_other_tenant_gets_zero_results_for_tenant_content(search_world: SearchWorld) -> None:
    got = set(search_world.run(search_world.b_alice))
    assert not (search_world.chunks["t"] & got)
    assert not (search_world.chunks["p"] & got)
    assert search_world.chunks["tb"] <= got  # its own TENANT document
    with pytest.raises(ScopeNotFound):
        search_world.run(search_world.b_alice, [search_world.collection])


# ----------------------------------------------------------------------- truth tables


def _identity_matrix(tenant_a: str, tenant_b: str) -> list[IdentityContext]:
    return [
        _identity(tenant, user, admin=admin)
        for tenant, user, admin in itertools.product(
            (tenant_a, tenant_b), (ALICE, BOB), (False, True)
        )
    ]


def test_collection_predicates_equal_the_python_mirror_over_the_full_truth_table(
    migrated_db: Any,
    runtime: Engine,
    owner_conn: psycopg.Connection[Any],
) -> None:
    tag = uuid.uuid4().hex[:10]
    tenant_a, tenant_b = f"tenant-a-{tag}", f"tenant-b-{tag}"
    cases: dict[UUID, tuple[str, str, str, str]] = {}
    for owner, visibility, lifecycle in itertools.product(
        (ALICE, BOB), (PRIVATE, TENANT), (ACTIVE, ARCHIVED)
    ):
        coll_id = _insert_collection(
            owner_conn, tenant_a, owner, visibility=visibility, lifecycle=lifecycle
        )
        cases[coll_id] = (tenant_a, owner, visibility, lifecycle)
    owner_conn.commit()
    identities = _identity_matrix(tenant_a, tenant_b)
    checked = 0
    with Session(runtime) as session:
        for identity in identities:
            for coll_id, (tenant, owner, visibility, lifecycle) in cases.items():
                facts = CollectionFacts(tenant, owner, visibility)
                read_sql = session.scalars(get_readable_collection_stmt(identity, coll_id)).first()
                search_sql = session.scalars(
                    select(CollectionRow).where(
                        CollectionRow.id == coll_id, collection_search_predicate(identity)
                    )
                ).first()
                manage_sql = session.scalars(get_owned_collection_stmt(identity, coll_id)).first()
                expected_read = can_read_collection(identity, facts)
                assert (read_sql is not None) is expected_read, (identity, facts)
                assert (search_sql is not None) is (expected_read and lifecycle == ACTIVE), (
                    identity,
                    facts,
                    lifecycle,
                )
                assert (manage_sql is not None) is can_manage_collection(identity, facts), (
                    identity,
                    facts,
                )
                checked += 1
    assert checked == len(identities) * len(cases) == 64


def test_document_predicates_equal_the_python_mirror_over_the_full_truth_table(
    owner_conn: psycopg.Connection[Any],
    runtime: Engine,
) -> None:
    tag = uuid.uuid4().hex[:10]
    tenant_a, tenant_b = f"tenant-a-{tag}", f"tenant-b-{tag}"
    cases: dict[UUID, tuple[str, str, str, str]] = {}
    for owner, visibility, lifecycle in itertools.product(
        (ALICE, BOB), (PRIVATE, TENANT), (ACTIVE, ARCHIVED)
    ):
        doc_id = _insert_document(
            owner_conn, tenant_a, owner, visibility=visibility, lifecycle=lifecycle
        )
        cases[doc_id] = (tenant_a, owner, visibility, lifecycle)
    owner_conn.commit()
    identities = _identity_matrix(tenant_a, tenant_b)
    checked = 0
    with Session(runtime) as session:
        for identity in identities:
            for doc_id, (tenant, owner, visibility, lifecycle) in cases.items():
                facts = DocumentFacts(tenant, owner, visibility)
                read_any = session.scalars(get_readable_document_stmt(identity, doc_id)).first()
                read_active = session.scalars(
                    get_readable_document_stmt(
                        identity, doc_id, lifecycle_status=DocumentLifecycleStatus.ACTIVE
                    )
                ).first()
                write_any = session.scalars(
                    get_writable_document_stmt(identity, doc_id, include_archived=True)
                ).first()
                expected_read = can_read_document(identity, facts)
                assert (read_any is not None) is expected_read, (identity, facts)
                assert (read_active is not None) is (expected_read and lifecycle == ACTIVE)
                assert (write_any is not None) is can_write_document(identity, facts), (
                    identity,
                    facts,
                )
                checked += 1
    assert checked == len(identities) * len(cases) == 64


def test_collection_filter_exists_is_document_AND_collection_over_the_full_truth_table(
    owner_conn: psycopg.Connection[Any],
    runtime: Engine,
) -> None:
    """Every document in every collection: the EXISTS yields a document only when both are readable.

    A readable collection never makes an unreadable document appear (invariant 13).
    """
    tag = uuid.uuid4().hex[:10]
    tenant_a, tenant_b = f"tenant-a-{tag}", f"tenant-b-{tag}"
    docs: dict[UUID, tuple[str, str, str, str]] = {}
    colls: dict[UUID, tuple[str, str, str, str]] = {}
    for owner, visibility, lifecycle in itertools.product(
        (ALICE, BOB), (PRIVATE, TENANT), (ACTIVE, ARCHIVED)
    ):
        docs[
            _insert_document(
                owner_conn, tenant_a, owner, visibility=visibility, lifecycle=lifecycle
            )
        ] = (
            tenant_a,
            owner,
            visibility,
            lifecycle,
        )
        colls[
            _insert_collection(
                owner_conn, tenant_a, owner, visibility=visibility, lifecycle=lifecycle
            )
        ] = (
            tenant_a,
            owner,
            visibility,
            lifecycle,
        )
    for doc_id, coll_id in itertools.product(docs, colls):
        owner_conn.execute(
            "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by) "
            "VALUES (%s, %s, %s, %s)",
            (tenant_a, coll_id, doc_id, "fixture"),
        )
    owner_conn.commit()
    checked = 0
    with Session(runtime) as session:
        for identity in _identity_matrix(tenant_a, tenant_b):
            for coll_id, (c_tenant, c_owner, c_vis, c_life) in colls.items():
                c_facts = CollectionFacts(c_tenant, c_owner, c_vis)
                visible_docs = set(
                    session.scalars(
                        readable_documents_stmt(identity).where(
                            collection_membership_exists(identity, [coll_id], active_only=True)
                        )
                    ).all()
                )
                expected = {
                    doc_id
                    for doc_id, (d_tenant, d_owner, d_vis, d_life) in docs.items()
                    if d_life == ACTIVE
                    and can_read_document(identity, DocumentFacts(d_tenant, d_owner, d_vis))
                    and can_read_collection(identity, c_facts)
                    and c_life == ACTIVE
                }
                got = {row.id for row in visible_docs}
                assert got == expected, (identity, c_facts, c_life)
                checked += 1
    assert checked == 64


def test_collection_read_predicate_text_has_tenant_first_and_no_lifecycle() -> None:
    identity = _identity("tenant-x", "user-x")
    compiled = str(
        collection_read_predicate(identity).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert compiled.startswith("collections.tenant_id = 'tenant-x' AND ")
    assert "lifecycle_status" not in compiled
    assert "collections.visibility = 'TENANT'" in compiled
    search = str(
        collection_search_predicate(identity).compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "collections.lifecycle_status = 'ACTIVE'" in search
