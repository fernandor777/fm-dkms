"""MVP-024: the shared authorized search scope on real PostgreSQL.

Seeds real published generations through IndexingService/PublicationService (via Env), staged-only
and FAILED generations, and collection membership through CollectionService. Expected sets are
computed from the version's own active generation (the publication state), never from the scope
SQL under test. Fakes are the same as the other indexing tests (deterministic embedder, word
tokenizer): this proves relational authorization only, not retrieval quality.

Nothing sleeps. The repeatable-read check uses a thread that is joined before the second read.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.models import ChunkRow
from dkms.adapters.db.repositories.indexing import IndexingRepository
from dkms.adapters.db.scope import (
    ScopeNotFound,
    eligible_chunks_stmt,
    hydrate_chunks_stmt,
    resolve_scope,
    search_read_transaction,
)
from dkms.adapters.db.session import build_sessionmaker
from dkms.application.collection_service import CollectionService
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain.collections import CreateCollectionCommand
from dkms.domain.identity import IdentityContext, Role
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

PERMIT_REF = ("PERMIT", "REF-1")


def _body(label: str, sections: int = 3) -> bytes:
    text_body = f"# Permiso {label}\n\n" + "\n\n".join(
        f"## Seccion {i}\n\nTexto {label} parrafo {i} con detalle normativo."
        for i in range(sections)
    )
    return text_body.encode("utf-8")


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


@dataclass
class World:
    env: Env
    sessions: sessionmaker[Session]
    collections_svc: CollectionService
    t1: str
    t2: str
    alice: IdentityContext
    bob: IdentityContext
    admin: IdentityContext
    other_tenant_alice: IdentityContext
    docs: dict[str, Doc]
    versions: dict[str, UUID]
    collections: dict[str, UUID]
    staged_only_chunks: dict[str, list[UUID]]

    # -- oracles (publication state, not scope SQL) -------------------------------------

    def active_chunks(self, version_key: str) -> set[UUID]:
        rows = self.env.rows(
            "SELECT c.id FROM chunks c JOIN document_versions v "
            "ON v.id = c.document_version_id "
            "AND v.active_index_generation_id = c.index_generation_id "
            "WHERE v.id = :v",
            {"v": self.versions[version_key]},
        )
        return {row[0] for row in rows}

    def all_chunks(self, version_key: str) -> list[UUID]:
        rows = self.env.rows(
            "SELECT id FROM chunks WHERE document_version_id = :v",
            {"v": self.versions[version_key]},
        )
        return [row[0] for row in rows]

    def chunks_of(self, *version_keys: str) -> set[UUID]:
        result: set[UUID] = set()
        for key in version_keys:
            result |= self.active_chunks(key)
        return result


def _identity(tenant: str, user: str, *, admin: bool = False) -> IdentityContext:
    roles = frozenset({Role.DKMS_ADMIN.value}) if admin else frozenset()
    return IdentityContext(tenant_id=tenant, user_id=user, roles=roles, request_id="req-scope")


def _create_command(name: str) -> CreateCollectionCommand:
    return CreateCollectionCommand(
        name=name, description=None, context_type=None, context_id=None, context_system=None
    )


def _make_doc(
    env: Env,
    tenant: str,
    owner: str,
    *,
    visibility: str = "PRIVATE",
    doc_type: str | None = None,
    refs: tuple[tuple[str, str], ...] = (),
) -> Doc:
    doc = env.new_document(tenant=tenant, owner=owner)
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET visibility = :vis, doc_type = :dt "
                "WHERE tenant_id = :t AND id = :d"
            ),
            {"vis": visibility, "dt": doc_type, "t": tenant, "d": doc.document_id},
        )
        for ref_type, ref_id in refs:
            conn.execute(
                text(
                    "INSERT INTO document_references (tenant_id, document_id, ref_type, ref_id) "
                    "VALUES (:t, :d, :rt, :ri)"
                ),
                {"t": tenant, "d": doc.document_id, "rt": ref_type, "ri": ref_id},
            )
    return doc


def _publish(env: Env, doc: Doc, label: str, data: bytes | None = None) -> UUID:
    version = env.add_version(doc, data=data if data is not None else _body(label))
    staged = env.stage_version(doc, version)
    env.publish(staged)
    return version


@pytest.fixture
def world(env: Env) -> Iterator[World]:
    t1 = f"tenant-a-{uuid4().hex[:10]}"
    t2 = f"tenant-b-{uuid4().hex[:10]}"
    sessions = build_sessionmaker(env.engine)
    collections_svc = CollectionService(sessions)
    alice = _identity(t1, "alice")
    bob = _identity(t1, "bob")
    admin = _identity(t1, "admin-1", admin=True)
    other_alice = _identity(t2, "alice")

    docs: dict[str, Doc] = {}
    versions: dict[str, UUID] = {}
    staged_only: dict[str, list[UUID]] = {}

    docs["A1"] = _make_doc(env, t1, "alice", doc_type="permit", refs=(PERMIT_REF,))
    versions["A1"] = _publish(env, docs["A1"], "A1")
    docs["A2"] = _make_doc(
        env, t1, "alice", visibility="TENANT", doc_type="letter", refs=(("PERMIT", "REF-2"),)
    )
    versions["A2"] = _publish(env, docs["A2"], "A2")
    docs["B1"] = _make_doc(env, t1, "bob")
    versions["B1"] = _publish(env, docs["B1"], "B1")
    docs["B2"] = _make_doc(env, t1, "bob", visibility="TENANT")
    versions["B2"] = _publish(env, docs["B2"], "B2")

    # D2: v1 published, then v2 published so that v1 is SUPERSEDED.
    docs["D2"] = _make_doc(env, t1, "alice", doc_type="permit", refs=(PERMIT_REF,))
    versions["D2v1"] = _publish(env, docs["D2"], "D2v1")
    versions["D2v2"] = _publish(env, docs["D2"], "D2v2")

    # D3: v1 published, v2 uploaded and staged (BUILDING) but never published.
    docs["D3"] = _make_doc(env, t1, "alice")
    versions["D3v1"] = _publish(env, docs["D3"], "D3v1")
    versions["D3v2"] = env.add_version(docs["D3"], data=_body("D3v2"))
    env.stage_version(docs["D3"], versions["D3v2"])

    # D4: generation FAILED (never READY, no pointer).
    docs["D4"] = _make_doc(env, t1, "alice")
    versions["D4v1"] = env.add_version(docs["D4"], data=_body("D4v1"))
    staged = env.stage_version(docs["D4"], versions["D4v1"])
    with UnitOfWork(sessions).transaction() as session:
        failed = IndexingRepository(session).mark_generation_failed(
            staged.lease, staged.receipt.generation_id
        )
    assert failed is True

    # D5: published, then archived.
    docs["D5"] = _make_doc(env, t1, "alice")
    versions["D5v1"] = _publish(env, docs["D5"], "D5v1")
    docs["S"] = _make_doc(env, t1, "alice", doc_type="letter")
    versions["Sv1"] = _publish(env, docs["S"], "Sv1")
    docs["X"] = _make_doc(env, t1, "alice", doc_type="other")
    versions["Xv1"] = _publish(env, docs["X"], "Xv1")
    # U: uploaded only (QUEUED), never staged.
    docs["U"] = _make_doc(env, t1, "alice")
    versions["Uv1"] = env.add_version(docs["U"], data=_body("Uv1"))

    # Other tenant: same owner name, TENANT-visible, published.
    docs["T2"] = _make_doc(env, t2, "alice", visibility="TENANT", doc_type="permit")
    versions["T2v1"] = _publish(env, docs["T2"], "T2v1")

    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET lifecycle_status = 'ARCHIVED' "
                "WHERE tenant_id = :t AND id = :d"
            ),
            {"t": t1, "d": docs["D5"].document_id},
        )
    for key in ("D3v2", "D4v1", "Uv1"):
        staged_only[key] = [
            row[0]
            for row in env.rows(
                "SELECT id FROM chunks WHERE document_version_id = :v", {"v": versions[key]}
            )
        ]

    # Collections (real service). C3 is archived after it holds X; C4 holds the unindexed U.
    collections: dict[str, UUID] = {}
    view: dict[str, Any] = {}
    for name in ("C1", "C2", "C3", "C4"):
        view[name] = collections_svc.create(alice, _create_command(name))
        collections[name] = view[name].id
    collections["CB"] = collections_svc.create(bob, _create_command("CB")).id
    collections["CT2"] = collections_svc.create(other_alice, _create_command("CT2")).id

    collections_svc.attach(alice, collections["C1"], docs["A1"].document_id)
    collections_svc.attach(alice, collections["C1"], docs["S"].document_id)
    collections_svc.attach(alice, collections["C2"], docs["S"].document_id)
    collections_svc.attach(alice, collections["C2"], docs["D2"].document_id)
    collections_svc.attach(alice, collections["C3"], docs["X"].document_id)
    collections_svc.attach(alice, collections["C4"], docs["U"].document_id)
    collections_svc.attach(bob, collections["CB"], docs["B1"].document_id)
    collections_svc.attach(other_alice, collections["CT2"], docs["T2"].document_id)
    collections_svc.archive(alice, collections["C3"], expected_revision=view["C3"].row_revision)

    yield World(
        env=env,
        sessions=sessions,
        collections_svc=collections_svc,
        t1=t1,
        t2=t2,
        alice=alice,
        bob=bob,
        admin=admin,
        other_tenant_alice=other_alice,
        docs=docs,
        versions=versions,
        collections=collections,
        staged_only_chunks=staged_only,
    )


# -- helpers ---------------------------------------------------------------------------------


def run(
    world: World,
    identity: IdentityContext,
    *,
    collections: list[UUID] | None = None,
    document_types: tuple[str, ...] = (),
    reference: tuple[str, str] | None = None,
    version_scope: str = "published",
    version_ids: tuple[UUID, ...] = (),
) -> list[UUID]:
    """Resolve and run the eligible query in one snapshot transaction; returns the row IDs."""
    command = SearchCommand(
        query="permiso",
        mode="keyword",
        filters=SearchFilters(
            collection_ids=tuple(collections) if collections is not None else None,
            document_types=document_types,
            reference_type=reference[0] if reference else None,
            reference_id=reference[1] if reference else None,
            version_ids=version_ids,
        ),
        version_scope=version_scope,  # type: ignore[arg-type]
        limit=10,
    )
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, identity, command, version_scope)  # type: ignore[arg-type]
        return [row.id for row in session.scalars(eligible_chunks_stmt(scope))]


def assert_exact(ids: list[UUID], expected: set[UUID]) -> None:
    assert len(ids) == len(set(ids)), "a chunk appeared more than once"
    assert set(ids) == expected


# -- expected sets ---------------------------------------------------------------------------


def test_alice_without_filters_sees_own_and_tenant_published_only(world: World) -> None:
    expected = world.chunks_of("A1", "A2", "B2", "Sv1", "D2v2", "D3v1", "Xv1")
    assert_exact(run(world, world.alice), expected)
    # Exclusions: superseded, staged, failed, archived, unindexed, bob private, other tenant.
    ids = set(run(world, world.alice))
    assert not ids & world.chunks_of("B1", "D2v1", "D5v1")
    assert not ids & set(world.staged_only_chunks["D3v2"])
    assert not ids & set(world.staged_only_chunks["D4v1"])
    assert not ids & set(world.staged_only_chunks["Uv1"])
    assert not ids & world.chunks_of("T2v1")


def test_bob_sees_his_own_and_tenant_documents_never_alice_private(world: World) -> None:
    assert_exact(run(world, world.bob), world.chunks_of("B1", "A2", "B2"))


def test_admin_of_tenant_sees_all_tenant_published_and_none_of_tenant_two(world: World) -> None:
    expected = world.chunks_of("A1", "A2", "B1", "B2", "Sv1", "D2v2", "D3v1", "Xv1")
    assert_exact(run(world, world.admin), expected)
    assert not set(run(world, world.admin)) & world.chunks_of("T2v1")


def test_other_tenant_user_sees_only_their_tenant(world: World) -> None:
    assert_exact(run(world, world.other_tenant_alice), world.chunks_of("T2v1"))


def test_collection_filter_c1(world: World) -> None:
    assert_exact(
        run(world, world.alice, collections=[world.collections["C1"]]), world.chunks_of("A1", "Sv1")
    )


def test_union_of_collections_c1_c2_returns_shared_document_once(world: World) -> None:
    ids = run(world, world.alice, collections=[world.collections["C1"], world.collections["C2"]])
    assert_exact(ids, world.chunks_of("A1", "Sv1", "D2v2"))


def test_collection_and_document_type(world: World) -> None:
    both = [world.collections["C1"], world.collections["C2"]]
    assert_exact(
        run(world, world.alice, collections=both, document_types=("permit",)),
        world.chunks_of("A1", "D2v2"),
    )
    assert_exact(
        run(world, world.alice, collections=both, document_types=("letter",)),
        world.chunks_of("Sv1"),
    )


def test_collection_and_reference_pair(world: World) -> None:
    both = [world.collections["C1"], world.collections["C2"]]
    assert_exact(
        run(world, world.alice, collections=both, reference=PERMIT_REF),
        world.chunks_of("A1", "D2v2"),
    )
    assert_exact(run(world, world.alice, reference=PERMIT_REF), world.chunks_of("A1", "D2v2"))
    assert_exact(run(world, world.alice, reference=("PERMIT", "REF-2")), world.chunks_of("A2"))


def test_explicit_version_scope_selects_superseded_version(world: World) -> None:
    assert_exact(
        run(world, world.alice, version_scope="explicit", version_ids=(world.versions["D2v1"],)),
        world.chunks_of("D2v1"),
    )
    assert_exact(
        run(
            world,
            world.alice,
            version_scope="explicit",
            version_ids=(world.versions["D2v1"], world.versions["D2v2"]),
        ),
        world.chunks_of("D2v1", "D2v2"),
    )


def test_explicit_readable_but_unindexed_version_yields_nothing_not_an_error(world: World) -> None:
    ids = run(world, world.alice, version_scope="explicit", version_ids=(world.versions["D3v2"],))
    assert ids == []


def test_explicit_staged_version_never_returns_staging_chunks(world: World) -> None:
    assert world.staged_only_chunks["D3v2"]
    ids = run(world, world.alice, version_scope="explicit", version_ids=(world.versions["D3v2"],))
    assert not set(ids) & set(world.staged_only_chunks["D3v2"])


def test_unindexed_collection_member_is_not_returned(world: World) -> None:
    assert run(world, world.alice, collections=[world.collections["C4"]]) == []


def test_admin_may_use_bob_collection_and_bob_cannot_use_alice_collection(world: World) -> None:
    assert_exact(
        run(world, world.admin, collections=[world.collections["CB"]]), world.chunks_of("B1")
    )
    with pytest.raises(ScopeNotFound):
        run(world, world.bob, collections=[world.collections["C1"]])


# -- whole-request failures ------------------------------------------------------------------


@pytest.mark.parametrize(
    "collection_key",
    ["CB", "C3", "CT2"],
    ids=["other-owner", "archived", "other-tenant"],
)
def test_unauthorized_collection_is_scope_not_found(world: World, collection_key: str) -> None:
    with pytest.raises(ScopeNotFound) as exc:
        run(world, world.alice, collections=[world.collections[collection_key]])
    assert str(exc.value) == "Search scope not found."


def test_nonexistent_collection_is_scope_not_found(world: World) -> None:
    with pytest.raises(ScopeNotFound):
        run(world, world.alice, collections=[uuid4()])


def test_mixed_valid_and_invalid_collections_fail_the_whole_request(world: World) -> None:
    valid = world.collections["C1"]
    for invalid in (world.collections["CB"], world.collections["C3"], uuid4()):
        with pytest.raises(ScopeNotFound):
            run(world, world.alice, collections=[valid, invalid])


@pytest.mark.parametrize(
    "version_key",
    ["B1", "T2v1", "D5v1"],
    ids=["bob-private", "other-tenant", "archived-document"],
)
def test_explicit_version_authorization(world: World, version_key: str) -> None:
    with pytest.raises(ScopeNotFound):
        run(
            world, world.alice, version_scope="explicit", version_ids=(world.versions[version_key],)
        )


def test_explicit_unknown_or_mixed_version_fails_the_whole_request(world: World) -> None:
    with pytest.raises(ScopeNotFound):
        run(world, world.alice, version_scope="explicit", version_ids=(uuid4(),))
    with pytest.raises(ScopeNotFound):
        run(
            world,
            world.alice,
            version_scope="explicit",
            version_ids=(world.versions["D2v1"], world.versions["B1"]),
        )


def test_bob_cannot_use_alice_private_explicit_version(world: World) -> None:
    with pytest.raises(ScopeNotFound):
        run(world, world.bob, version_scope="explicit", version_ids=(world.versions["D2v1"],))


# -- injection strings are values ------------------------------------------------------------


def test_injection_strings_are_values_and_tables_survive(world: World) -> None:
    assert run(world, world.alice, document_types=("' OR 1=1 --",)) == []
    assert run(world, world.alice, reference=("PERMIT", "x'; DROP TABLE chunks;--")) == []
    assert run(world, world.alice, reference=("PERMIT", "x' OR '1'='1")) == []
    count = world.env.scalar("SELECT count(*) FROM chunks WHERE tenant_id = :t", {"t": world.t1})
    assert count > 0
    assert world.env.scalar("SELECT to_regclass('public.chunks') IS NOT NULL") is True


# -- membership changes apply on the next call without reindexing --------------------------


def test_membership_change_applies_on_next_call_without_reindex(world: World) -> None:
    c1 = world.collections["C1"]
    before = world.env.rows(
        "SELECT count(*) FROM index_generations WHERE tenant_id = :t", {"t": world.t1}
    )
    assert_exact(run(world, world.alice, collections=[c1]), world.chunks_of("A1", "Sv1"))

    assert world.collections_svc.detach(world.alice, c1, world.docs["S"].document_id) is True
    assert_exact(run(world, world.alice, collections=[c1]), world.chunks_of("A1"))

    world.collections_svc.attach(world.alice, c1, world.docs["S"].document_id)
    assert_exact(run(world, world.alice, collections=[c1]), world.chunks_of("A1", "Sv1"))

    assert (
        world.env.rows(
            "SELECT count(*) FROM index_generations WHERE tenant_id = :t", {"t": world.t1}
        )
        == before
    )


def test_archived_collection_disappears_on_next_call(world: World) -> None:
    c2 = world.collections["C2"]
    assert_exact(run(world, world.alice, collections=[c2]), world.chunks_of("Sv1", "D2v2"))
    view = world.collections_svc.get(world.alice, c2)
    assert view is not None
    world.collections_svc.archive(world.alice, c2, expected_revision=view.row_revision)
    with pytest.raises(ScopeNotFound):
        run(world, world.alice, collections=[c2])


# -- hydration re-applies the same scope -----------------------------------------------------


def test_hydration_returns_only_in_scope_chunks(world: World) -> None:
    in_scope = world.all_chunks("A1")
    out_of_scope = (
        world.all_chunks("B1")
        + world.all_chunks("D2v1")
        + world.staged_only_chunks["D3v2"]
        + world.staged_only_chunks["D4v1"]
        + world.all_chunks("T2v1")
        + [uuid4()]
    )
    command = SearchCommand(
        query="permiso",
        mode="keyword",
        filters=SearchFilters(None, (), None, None, ()),
        version_scope="published",
        limit=10,
    )
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, command, "published")
        rows = session.scalars(hydrate_chunks_stmt(scope, in_scope + out_of_scope)).all()
        returned = {row.id for row in rows}
        assert returned == set(in_scope)
        assert all(isinstance(row, ChunkRow) for row in rows)


# -- snapshot: one REPEATABLE READ, READ ONLY transaction ------------------------------------


def test_search_transaction_is_repeatable_read_and_read_only(world: World) -> None:
    with search_read_transaction(world.sessions) as session:
        assert session.execute(text("SHOW transaction_isolation")).scalar_one() == "repeatable read"
        assert session.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
        with pytest.raises(DBAPIError, match="read-only"):
            session.execute(text("UPDATE documents SET title = title WHERE false"))


def test_repeatable_read_keeps_the_scope_stable_across_a_concurrent_detach_and_archive(
    world: World,
) -> None:
    c1 = world.collections["C1"]
    s_doc = world.docs["S"].document_id
    command = SearchCommand(
        query="permiso",
        mode="keyword",
        filters=SearchFilters((c1,), (), None, None, ()),
        version_scope="published",
        limit=10,
    )

    errors: list[BaseException] = []

    def concurrent_writer() -> None:
        # A separate connection: detach S from C1, then archive C1, and commit both.
        try:
            assert world.collections_svc.detach(world.alice, c1, s_doc) is True
            view = world.collections_svc.get(world.alice, c1)
            assert view is not None
            world.collections_svc.archive(world.alice, c1, expected_revision=view.row_revision)
        except BaseException as exc:  # surfaced below; a thread must not fail silently
            errors.append(exc)

    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, command, "published")
        first = [row.id for row in session.scalars(eligible_chunks_stmt(scope))]
        assert set(first) == world.chunks_of("A1", "Sv1")

        writer = threading.Thread(target=concurrent_writer)
        writer.start()
        writer.join()  # committed in the other connection before the second read
        assert errors == []

        second = [row.id for row in session.scalars(eligible_chunks_stmt(scope))]
        assert second == first  # same snapshot: the detach and archive are not visible here

    # A new transaction sees the change: the archived collection is no longer authorized.
    with pytest.raises(ScopeNotFound):
        run(world, world.alice, collections=[c1])
    assert_exact(
        run(world, world.alice, collections=[world.collections["C2"]]),
        world.chunks_of("Sv1", "D2v2"),
    )
