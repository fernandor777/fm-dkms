"""MVP-009: SQL authorization scope versus the pure policy, on real PostgreSQL.

Seeds documents, versions and collections through the migrator role, then checks that the SQL
builders in ``dkms.adapters.db.scope`` return exactly the rows that ``dkms.domain.authorization``
allows, for the tenant/owner/visibility/admin matrix. Also checks the compiled SQL structure
(tenant comparison is a top-level AND term), the forged document/version pair, and the uniform
404 body through an ASGI route that uses ``get_identity``.

S11-011b adds a source guard: no module under ``src/dkms`` other than ``adapters/db/scope.py``
may write an authorization predicate over ``owner_user_id`` or a TENANT ``visibility``. The
pure mirror ``domain/authorization.py`` is the only exception (reference only, truth-table tested).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import psycopg
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, True_

import factories
from dkms.adapters.db.models import DocumentRow
from dkms.adapters.db.scope import (
    collection_owner_predicate,
    collection_read_predicate,
    collection_search_predicate,
    document_read_predicate,
    document_write_predicate,
    get_owned_collection_stmt,
    get_readable_document_stmt,
    get_writable_document_stmt,
    readable_documents_stmt,
    readable_version_stmt,
)
from dkms.api.dependencies import get_identity, require_found
from dkms.api.errors import ErrorCode
from dkms.config import Settings
from dkms.domain.authorization import (
    CollectionFacts,
    DocumentFacts,
    can_manage_collection,
    can_read_document,
    can_write_document,
)
from dkms.domain.documents import DocumentLifecycleStatus
from dkms.domain.identity import IdentityContext
from dkms.main import create_app
from integration import conftest as db_fixtures
from integration.conftest import DatabaseTarget

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Reuse the migrated throwaway database fixtures from tests/integration/conftest.py. They are
# aliased rather than imported by name so that tests can take them as arguments.
admin_dsn = db_fixtures.admin_dsn
runtime_base_dsn = db_fixtures.runtime_base_dsn
migrated_db = db_fixtures.migrated_db

PRIVATE = "PRIVATE"
TENANT = "TENANT"
ADMIN_ROLES = frozenset({"DKMS_ADMIN"})


def _driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@dataclass(frozen=True)
class Doc:
    label: str
    id: uuid.UUID
    version_id: uuid.UUID
    tenant: str
    owner: str
    visibility: str
    title: str

    @property
    def facts(self) -> DocumentFacts:
        return DocumentFacts(self.tenant, self.owner, self.visibility)


@dataclass(frozen=True)
class Coll:
    label: str
    id: uuid.UUID
    tenant: str
    owner: str

    @property
    def facts(self) -> CollectionFacts:
        return CollectionFacts(self.tenant, self.owner, PRIVATE)


@dataclass(frozen=True)
class Seed:
    identities: dict[str, IdentityContext]
    docs: dict[str, Doc]
    collections: dict[str, Coll]


def _identity(tenant: str, user: str, *, admin: bool = False) -> IdentityContext:
    return factories.make_identity(tenant, user, ADMIN_ROLES if admin else frozenset())


@pytest.fixture(scope="module")
def seed(migrated_db: DatabaseTarget) -> Iterator[Seed]:
    """Two tenants; Alice and Bob own documents in each; one PRIVATE and one TENANT each."""
    tag = uuid.uuid4().hex[:10]
    tenant_a = f"tenant-a-{tag}"
    tenant_b = f"tenant-b-{tag}"
    alice, bob, admin = factories.USER_ALICE, factories.USER_BOB, factories.USER_ADMIN

    identities = {
        "A_ALICE": _identity(tenant_a, alice),
        "A_BOB": _identity(tenant_a, bob),
        "B_ALICE": _identity(tenant_b, alice),
        "A_ADMIN": _identity(tenant_a, admin, admin=True),
        "B_ADMIN": _identity(tenant_b, admin, admin=True),
    }
    docs: dict[str, Doc] = {}
    collections: dict[str, Coll] = {}
    with psycopg.connect(migrated_db.migrator_dsn, connect_timeout=10) as conn:
        for tenant, tname in ((tenant_a, "A"), (tenant_b, "B")):
            for owner, oname in ((alice, "alice"), (bob, "bob")):
                for vis in (PRIVATE, TENANT):
                    label = f"{tname}-{oname}-{vis[0]}"
                    doc = _insert_document(conn, tenant, owner, vis, label)
                    docs[label] = doc
            for owner, oname in ((alice, "alice"), (bob, "bob")):
                label = f"{tname}-{oname}-coll"
                collections[label] = _insert_collection(conn, tenant, owner, label)
    yield Seed(identities=identities, docs=docs, collections=collections)


def _insert_document(
    conn: psycopg.Connection[Any], tenant: str, owner: str, visibility: str, label: str
) -> Doc:
    doc_id = uuid.uuid4()
    version_id = uuid.uuid4()
    title = f"TITLE {label} {uuid.uuid4().hex[:8]}"
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, visibility, "
        "created_by) VALUES (%s, %s, %s, %s, 'es', %s, %s)",
        (doc_id, tenant, owner, title, visibility, owner),
    )
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key, "
        "sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
        "VALUES (%s, %s, %s, 1, %s, %s, 10, 'text/plain', 'guide.txt', 'STORED', %s)",
        (version_id, tenant, doc_id, f"orig/{uuid.uuid4()}", "a" * 64, owner),
    )
    return Doc(label, doc_id, version_id, tenant, owner, visibility, title)


def _insert_collection(conn: psycopg.Connection[Any], tenant: str, owner: str, label: str) -> Coll:
    coll_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO collections (id, tenant_id, owner_user_id, name, created_by) "
        "VALUES (%s, %s, %s, %s, %s)",
        (coll_id, tenant, owner, label, owner),
    )
    return Coll(label, coll_id, tenant, owner)


@pytest.fixture(scope="module")
def runtime_engine(migrated_db: DatabaseTarget) -> Iterator[Engine]:
    engine = create_engine(_driver(migrated_db.runtime_dsn))
    yield engine
    engine.dispose()


# Explicit expectations (plan 2): read = same tenant AND (owner OR TENANT OR admin);
# write = same tenant AND (owner OR admin). Written out, not recomputed from the policy.
EXPECTED_READ: dict[str, set[str]] = {
    "A_ALICE": {"A-alice-P", "A-alice-T", "A-bob-T"},
    "A_BOB": {"A-alice-T", "A-bob-P", "A-bob-T"},
    "B_ALICE": {"B-alice-P", "B-alice-T", "B-bob-T"},
    "A_ADMIN": {"A-alice-P", "A-alice-T", "A-bob-P", "A-bob-T"},
    "B_ADMIN": {"B-alice-P", "B-alice-T", "B-bob-P", "B-bob-T"},
}
EXPECTED_WRITE: dict[str, set[str]] = {
    "A_ALICE": {"A-alice-P", "A-alice-T"},
    "A_BOB": {"A-bob-P", "A-bob-T"},
    "B_ALICE": {"B-alice-P", "B-alice-T"},
    "A_ADMIN": {"A-alice-P", "A-alice-T", "A-bob-P", "A-bob-T"},
    "B_ADMIN": {"B-alice-P", "B-alice-T", "B-bob-P", "B-bob-T"},
}
EXPECTED_MANAGE: dict[str, set[str]] = {
    "A_ALICE": {"A-alice-coll"},
    "A_BOB": {"A-bob-coll"},
    "B_ALICE": {"B-alice-coll"},
    "A_ADMIN": {"A-alice-coll", "A-bob-coll"},
    "B_ADMIN": {"B-alice-coll", "B-bob-coll"},
}
IDENTITY_NAMES = ["A_ALICE", "A_BOB", "B_ALICE", "A_ADMIN", "B_ADMIN"]


def _ids(seed: Seed, labels: set[str]) -> set[uuid.UUID]:
    return {seed.docs[label].id for label in labels}


@pytest.mark.parametrize("name", IDENTITY_NAMES)
def test_list_query_returns_exactly_the_expected_documents(
    seed: Seed, runtime_engine: Engine, name: str
) -> None:
    identity = seed.identities[name]
    with Session(runtime_engine) as session:
        rows = session.scalars(readable_documents_stmt(identity)).all()
    got = {row.id for row in rows if row.id in _ids(seed, set(seed.docs))}
    assert got == _ids(seed, EXPECTED_READ[name])


@pytest.mark.parametrize("name", IDENTITY_NAMES)
def test_get_by_id_matches_expected_read_and_write(
    seed: Seed, runtime_engine: Engine, name: str
) -> None:
    identity = seed.identities[name]
    with Session(runtime_engine) as session:
        for label, doc in seed.docs.items():
            read_row = session.scalars(get_readable_document_stmt(identity, doc.id)).first()
            write_row = session.scalars(get_writable_document_stmt(identity, doc.id)).first()
            assert (read_row is not None) is (label in EXPECTED_READ[name]), label
            assert (write_row is not None) is (label in EXPECTED_WRITE[name]), label


@pytest.mark.parametrize("name", IDENTITY_NAMES)
def test_sql_result_equals_pure_policy_for_whole_matrix(
    seed: Seed, runtime_engine: Engine, name: str
) -> None:
    identity = seed.identities[name]
    with Session(runtime_engine) as session:
        for doc in seed.docs.values():
            read_sql = session.scalars(get_readable_document_stmt(identity, doc.id)).first()
            write_sql = session.scalars(get_writable_document_stmt(identity, doc.id)).first()
            assert (read_sql is not None) is can_read_document(identity, doc.facts)
            assert (write_sql is not None) is can_write_document(identity, doc.facts)
        for coll in seed.collections.values():
            manage_sql = session.scalars(get_owned_collection_stmt(identity, coll.id)).first()
            assert (manage_sql is not None) is can_manage_collection(identity, coll.facts)


@pytest.mark.parametrize("name", IDENTITY_NAMES)
def test_owned_collection_query_matches_expected(
    seed: Seed, runtime_engine: Engine, name: str
) -> None:
    identity = seed.identities[name]
    with Session(runtime_engine) as session:
        got = {
            label
            for label, coll in seed.collections.items()
            if session.scalars(get_owned_collection_stmt(identity, coll.id)).first() is not None
        }
    assert got == EXPECTED_MANAGE[name]


@pytest.mark.parametrize("name", IDENTITY_NAMES)
def test_forged_document_version_pairs_never_match(
    seed: Seed, runtime_engine: Engine, name: str
) -> None:
    """A version matches only when it belongs to the path document and that document is readable."""
    identity = seed.identities[name]
    with Session(runtime_engine) as session:
        for doc_label, doc in seed.docs.items():
            for other in seed.docs.values():
                row = session.scalars(
                    readable_version_stmt(identity, doc.id, other.version_id)
                ).first()
                same_doc = other.id == doc.id
                expected = same_doc and doc_label in EXPECTED_READ[name]
                assert (row is not None) is expected, (doc_label, other.label)


def test_archived_documents_are_excluded_from_list_but_not_from_get_by_id(
    migrated_db: DatabaseTarget, runtime_engine: Engine
) -> None:
    tenant = f"tenant-arch-{uuid.uuid4().hex[:10]}"
    with psycopg.connect(migrated_db.migrator_dsn, connect_timeout=10) as conn:
        active = _insert_document(conn, tenant, factories.USER_ALICE, TENANT, "arch-active")
        archived = _insert_document(conn, tenant, factories.USER_ALICE, TENANT, "arch-old")
        conn.execute(
            "UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE id = %s", (archived.id,)
        )
    alice = _identity(tenant, factories.USER_ALICE)
    with Session(runtime_engine) as session:
        listed = {row.id for row in session.scalars(readable_documents_stmt(alice)).all()}
        archived_list = {
            row.id
            for row in session.scalars(
                readable_documents_stmt(alice, lifecycle_status=DocumentLifecycleStatus.ARCHIVED)
            ).all()
        }
        by_id = session.scalars(get_readable_document_stmt(alice, archived.id)).first()
        by_id_active_only = session.scalars(
            get_readable_document_stmt(
                alice, archived.id, lifecycle_status=DocumentLifecycleStatus.ACTIVE
            )
        ).first()
        write_default = session.scalars(get_writable_document_stmt(alice, archived.id)).first()
        write_included = session.scalars(
            get_writable_document_stmt(alice, archived.id, include_archived=True)
        ).first()
        write_active = session.scalars(get_writable_document_stmt(alice, active.id)).first()
    assert listed == {active.id}
    assert archived_list == {archived.id}
    # Read by ID returns archived documents unless an ACTIVE filter is requested.
    assert by_id is not None
    assert by_id_active_only is None
    # Write by ID excludes archived documents unless include_archived is set.
    assert write_default is None
    assert write_included is not None
    assert write_active is not None


def _top_level_and_terms(predicate: Any) -> list[Any]:
    """The AND terms of a predicate; a predicate that is not an AND group is its own term."""
    if isinstance(predicate, BooleanClauseList) and predicate.operator is operators.and_:
        return list(predicate.clauses)
    return [predicate]


def _is_tenant_equality(term: Any) -> bool:
    return (
        isinstance(term, BinaryExpression)
        and term.operator is operators.eq
        and getattr(term.left, "key", None) == "tenant_id"
    )


def _literal_sql(clause: Any) -> str:
    """PostgreSQL text with bound values inlined, so tests do not depend on param names."""
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def _mentions_tenant(term: Any) -> bool:
    return "tenant_id" in _literal_sql(term)


@pytest.mark.parametrize(
    ("builder", "table"),
    [
        (document_read_predicate, "documents"),
        (document_write_predicate, "documents"),
        (collection_owner_predicate, "collections"),
        (collection_read_predicate, "collections"),
    ],
    ids=[
        "document_read",
        "document_write",
        "collection_owner",
        "collection_read",
    ],
)
@pytest.mark.parametrize("admin", [False, True], ids=["member", "admin"])
def test_tenant_comparison_is_the_only_top_level_tenant_term(
    builder: Any, table: str, admin: bool
) -> None:
    identity = _identity("tenant-check", "user-check", admin=admin)
    predicate = builder(identity)
    terms = _top_level_and_terms(predicate)

    # Exactly one top-level AND term compares tenant_id, and it binds the identity tenant.
    tenant_terms = [t for t in terms if _is_tenant_equality(t)]
    assert len(tenant_terms) == 1
    assert tenant_terms[0].left.table.name == table
    assert tenant_terms[0].right.value == "tenant-check"

    # Every other top-level term is free of tenant comparisons. An OR group is parenthesized;
    # the admin term is a constant (no column reference).
    for term in terms:
        if term is tenant_terms[0]:
            continue
        assert not _mentions_tenant(term)
        if isinstance(term, BooleanClauseList) and term.operator is operators.or_:
            compiled = _literal_sql(term)
            assert compiled.startswith("(") and compiled.endswith(")")
        else:
            assert isinstance(term, True_) or not isinstance(term, BooleanClauseList)

    # Textual form: tenant comparison first, joined by a top-level AND, nothing ORed before it.
    # Documents carry the S11-016b purge gate as the second top-level AND term, before the group.
    compiled = _literal_sql(predicate)
    tenant_text = f"{table}.tenant_id = 'tenant-check'"
    assert compiled.startswith(tenant_text + " AND ")
    rest = compiled[len(tenant_text) + len(" AND ") :]
    if table == "documents":
        gate = f"{table}.purge_state IS NULL"
        assert rest.startswith(gate + " AND "), rest
        rest = rest[len(gate) + len(" AND ") :]
    assert "tenant_id" not in rest
    if " OR " in rest:
        assert rest.startswith("(") and rest.endswith(")")


def test_compiled_read_predicate_text_for_member_and_admin() -> None:
    # S11-016b: the purge gate is the second AND term for the member and for the admin.
    member = _identity("tenant-x", "user-x")
    admin = _identity("tenant-x", "user-x", admin=True)
    member_text = _literal_sql(document_read_predicate(member))
    assert member_text == (
        "documents.tenant_id = 'tenant-x' AND documents.purge_state IS NULL AND "
        "(documents.owner_user_id = 'user-x' OR documents.visibility = 'TENANT')"
    )
    admin_text = _literal_sql(document_read_predicate(admin))
    assert (
        admin_text == "documents.tenant_id = 'tenant-x' AND documents.purge_state IS NULL AND true"
    )
    assert " OR " not in admin_text


@pytest.mark.parametrize("admin", [False, True], ids=["member", "admin"])
def test_aliased_document_predicate_is_the_same_authority_on_the_alias(admin: bool) -> None:
    """S11-015d: the alias carries the same terms; only the table name in the SQL changes."""
    identity = _identity("tenant-alias", "user-alias", admin=admin)
    superseder = aliased(DocumentRow, name="superseding_document")
    default_text = _literal_sql(document_read_predicate(identity))
    aliased_text = _literal_sql(document_read_predicate(identity, superseder))
    assert aliased_text == default_text.replace("documents.", "superseding_document.")
    terms = _top_level_and_terms(document_read_predicate(identity, superseder))
    tenant_terms = [t for t in terms if _is_tenant_equality(t)]
    assert len(tenant_terms) == 1
    assert tenant_terms[0].left.table.name == "superseding_document"
    assert tenant_terms[0].right.value == "tenant-alias"


# --- ASGI: uniform 404 and 401 through get_identity -----------------------------------------


def _build_app(engine: Engine) -> FastAPI:
    app = create_app(Settings(_env_file=None))

    @app.get("/test/documents/{document_id}")
    def read_document(
        document_id: uuid.UUID,
        identity: Annotated[IdentityContext, Depends(get_identity)],
    ) -> dict[str, str]:
        with Session(engine) as session:
            row = require_found(
                session.scalars(get_readable_document_stmt(identity, document_id)).first(),
                ErrorCode.DOCUMENT_NOT_FOUND,
            )
            return {"document_id": str(row.id), "title": row.title}

    return app


@pytest.fixture(scope="module")
def client(runtime_engine: Engine) -> TestClient:
    return TestClient(_build_app(runtime_engine), raise_server_exceptions=False)


def _headers(identity: IdentityContext) -> dict[str, str]:
    headers = {"X-User-Id": identity.user_id, "X-Tenant-Id": identity.tenant_id}
    if identity.is_admin:
        headers["X-User-Roles"] = "DKMS_ADMIN"
    return headers


def _denial_shape(response: Any) -> tuple[int, str, dict[str, Any]]:
    body = response.json()
    body.pop("request_id")
    return response.status_code, response.headers["content-type"], body


def test_missing_identity_is_401(client: TestClient, seed: Seed) -> None:
    doc = seed.docs["A-alice-T"]
    response = client.get(f"/test/documents/{doc.id}")
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"
    assert doc.title not in response.text


def test_permitted_reader_gets_document(client: TestClient, seed: Seed) -> None:
    doc = seed.docs["A-alice-T"]
    response = client.get(f"/test/documents/{doc.id}", headers=_headers(seed.identities["A_BOB"]))
    assert response.status_code == 200
    assert response.json()["title"] == doc.title


@pytest.mark.parametrize(
    ("viewer", "target"),
    [
        ("A_BOB", "A-alice-P"),  # same tenant, PRIVATE, not owner
        ("B_ALICE", "A-alice-T"),  # same user ID, other tenant
        ("A_ADMIN", "B-alice-P"),  # admin does not cross tenants
        ("B_ALICE", "A-bob-T"),  # TENANT visibility never crosses tenants
    ],
)
def test_inaccessible_document_is_indistinguishable_from_missing(
    client: TestClient, seed: Seed, viewer: str, target: str
) -> None:
    identity = seed.identities[viewer]
    doc = seed.docs[target]
    denied = client.get(f"/test/documents/{doc.id}", headers=_headers(identity))
    missing = client.get(f"/test/documents/{uuid.uuid4()}", headers=_headers(identity))

    assert denied.status_code == 404
    assert _denial_shape(denied) == _denial_shape(missing)
    body = _denial_shape(denied)[2]
    assert body["code"] == "DOCUMENT_NOT_FOUND"
    assert body["detail"] == "Document not found."
    assert doc.title not in denied.text
    assert doc.tenant not in denied.text
    assert doc.title not in missing.text


# --- S11-011b: one authority for owner/visibility predicates --------------------------------

SRC_DKMS = Path(__file__).resolve().parents[2] / "src" / "dkms"
SCOPE_MODULE = "adapters/db/scope.py"
# Pure Python mirror of the SQL predicates: reference only, checked by the integration truth table
# (tests/integration/test_tenant_visibility_predicates.py). It is the only other allowed place.
REFERENCE_MIRROR_MODULES = frozenset({"domain/authorization.py"})
INLINE_AUTHZ_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bowner_user_id\s*(==|!=)"),
    re.compile(r"\bowner_user_id\s*=\s*[:%'\"]"),
    re.compile(r"\bowner_user_id\s*\.\s*in_\("),
    re.compile(r"\bvisibility\s*(==|!=|=)\s*[^\n]*\bTENANT\b"),
)


def _inline_authz_lines(text: str) -> list[int]:
    """1-based line numbers that write an owner or TENANT-visibility predicate."""
    hits: list[int] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if any(pattern.search(line) for pattern in INLINE_AUTHZ_PATTERNS):
            hits.append(number)
    return hits


def test_inline_authz_detector_flags_predicates_and_ignores_constructors() -> None:
    flagged = [
        "stmt.where(DocumentRow.owner_user_id == identity.user_id)",
        'text("SELECT 1 FROM d WHERE owner_user_id = :u")',
        'text("WHERE owner_user_id = %s")',
        "c.visibility == 'TENANT'",
        "where(visibility = 'TENANT')",
        "x = facts.visibility == DocumentVisibility.TENANT.value",
        "CollectionRow.owner_user_id.in_(ids)",
    ]
    ignored = [
        "DocumentRow(tenant_id=t, owner_user_id=owner_user_id, visibility=visibility)",
        "    owner_user_id=identity.user_id,",
        "visibility: Literal['PRIVATE', 'TENANT']",
        "is_owner = identity.user_id == facts.owner_user_id",
        "_COLLECTION_TENANT_VISIBILITY = 'TENANT'",
    ]
    for line in flagged:
        assert _inline_authz_lines(line) == [1], line
    for line in ignored:
        assert _inline_authz_lines(line) == [], line


def test_no_inline_owner_or_tenant_predicate_outside_scope_module() -> None:
    """Fails when any src/dkms module, other than scope.py and the reference mirror, writes one."""
    assert SRC_DKMS.is_dir(), SRC_DKMS
    offenders: list[str] = []
    scanned = 0
    for path in sorted(SRC_DKMS.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(SRC_DKMS).as_posix()
        if relative == SCOPE_MODULE or relative in REFERENCE_MIRROR_MODULES:
            continue
        scanned += 1
        for number in _inline_authz_lines(path.read_text(encoding="utf-8")):
            offenders.append(f"{relative}:{number}")
    assert scanned > 20, "the guard must scan the whole package"
    assert offenders == [], "authorization predicate outside scope.py: " + ", ".join(offenders)


def test_scope_module_is_the_single_collection_predicate_authority() -> None:
    scope_text = (SRC_DKMS / SCOPE_MODULE).read_text(encoding="utf-8")
    assert scope_text.count("def collection_read_predicate(") == 1
    assert scope_text.count("def collection_search_predicate(") == 1
    assert scope_text.count("def collection_owner_predicate(") == 1
    # The read predicate is the only place TENANT visibility grants collection access.
    assert "CollectionRow.visibility == _COLLECTION_TENANT_VISIBILITY" in scope_text
    assert scope_text.count("CollectionRow.visibility ==") == 1


def test_collection_search_predicate_is_read_and_active_in_that_order() -> None:
    """Search adds lifecycle ACTIVE after the same tenant-first read predicate (S11-011b)."""
    identity = _identity("tenant-check", "user-check")
    compiled = _literal_sql(collection_search_predicate(identity))
    read_text = _literal_sql(collection_read_predicate(identity))
    assert compiled == f"{read_text} AND collections.lifecycle_status = 'ACTIVE'"
    assert compiled.startswith("collections.tenant_id = 'tenant-check' AND (")


# --- S11-016b: every reader of the documents table applies the purge gate ---------------------

DOCUMENT_TABLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:FROM|JOIN)\s+documents\b", re.IGNORECASE),
    re.compile(r"\bDocumentRow\b"),
)
PURGE_GATE_TOKEN = "purge_state"
# A module built on one of these scope.py builders inherits the gate, because scope.py applies it.
SCOPE_BUILDER_TOKENS: tuple[str, ...] = (
    "document_read_predicate",
    "document_write_predicate",
    "readable_documents_stmt",
    "get_readable_document_stmt",
    "get_writable_document_stmt",
    "readable_version_stmt",
    "eligible_chunks_stmt",
    "eligible_identifier_chunks_stmt",
    "eligible_chunk_ids_subquery",
    "hydrate_chunks_stmt",
    "legally_superseded_column",
    "legally_superseded_exists",
    "join_current_version",
    "add_currency",
)
# The ORM mapping issues no statement, so it reads nothing and needs no gate.
MAPPING_ONLY_PREFIXES: tuple[str, ...] = ("adapters/db/models/",)


def _reads_documents_without_gate(text: str) -> bool:
    """True when a module reads the documents table and has neither the gate nor a scope builder.

    A module passes when its text mentions ``purge_state`` (an inline gate) or one of the
    ``SCOPE_BUILDER_TOKENS`` (the gate comes from scope.py). This is a module-level check: it cannot
    prove every statement of a passing module, so the S11-016b audit table is the per-place record.
    """
    if not any(pattern.search(text) for pattern in DOCUMENT_TABLE_PATTERNS):
        return False
    if PURGE_GATE_TOKEN in text:
        return False
    return not any(re.search(rf"\b{token}\b", text) for token in SCOPE_BUILDER_TOKENS)


def test_document_reader_detector_flags_a_reader_without_the_gate() -> None:
    flagged = [
        'text("SELECT id FROM documents WHERE tenant_id = :tenant")',
        "stmt = select(DocumentRow).where(DocumentRow.tenant_id == tenant_id)",
        'text("SELECT 1 FROM document_versions v JOIN documents d ON d.id = v.document_id")',
    ]
    passing = [
        'text("SELECT id FROM documents WHERE tenant_id = :t AND purge_state IS NULL")',
        "stmt = select(DocumentRow).where(document_read_predicate(identity))",
        "stmt = select(ChunkRow).where(*eligible_chunks_stmt(scope).whereclause)",
        'text("SELECT id FROM document_versions WHERE tenant_id = :tenant")',
        "relation = DocumentRelationRow.target_document_id",
    ]
    for text_value in flagged:
        assert _reads_documents_without_gate(text_value), text_value
    for text_value in passing:
        assert not _reads_documents_without_gate(text_value), text_value


def test_every_documents_reader_outside_scope_applies_the_gate() -> None:
    """Fails when a new src/dkms module reads ``documents`` inline and omits the purge gate."""
    offenders: list[str] = []
    scanned = 0
    for path in sorted(SRC_DKMS.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(SRC_DKMS).as_posix()
        if relative == SCOPE_MODULE or relative in REFERENCE_MIRROR_MODULES:
            continue
        if relative.startswith(MAPPING_ONLY_PREFIXES):
            continue
        scanned += 1
        if _reads_documents_without_gate(path.read_text(encoding="utf-8")):
            offenders.append(relative)
    assert scanned > 20, "the guard must scan the whole package"
    assert offenders == [], "documents reader without the purge gate: " + ", ".join(offenders)


def test_scope_applies_the_gate_in_both_document_predicates() -> None:
    """The gate is written once in scope.py and used by the read and the write predicate."""
    scope_text = (SRC_DKMS / SCOPE_MODULE).read_text(encoding="utf-8")
    assert scope_text.count("def _not_purged(") == 1
    assert scope_text.count("_not_purged(document)") == 1
    assert scope_text.count("_not_purged(DocumentRow)") == 1
    assert "DocumentRow.purge_state" not in scope_text.split("def _not_purged(")[0]
