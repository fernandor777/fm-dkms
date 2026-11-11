"""MVP-007: migration 0002 (collections, collection_documents) on real PostgreSQL.

Covers: 0001 -> 0002 upgrade of a populated database, empty -> head, offline SQL, tenant-safe
composite memberships, many-to-many, duplicate association, value bounds (names, context pair,
parent, visibility), archive semantics, RESTRICT deletes, immutability guards, runtime grants
and an ORM smoke test through the runtime role. Each test uses fresh random tenant IDs.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import (
    CheckViolation,
    FeatureNotSupported,
    ForeignKeyViolation,
    InsufficientPrivilege,
    IntegrityConstraintViolation,
    UniqueViolation,
)
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from dkms.adapters.db.models import CollectionDocumentRow, CollectionRow, DocumentRow

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

HEAD_REVISION = "0005_generation_embedding_status"
PREVIOUS_REVISION = "0001_documents_uploads_audit"
MIGRATION_SQL = Path(__file__).resolve().parents[2] / "migrations" / "sql" / "0002_collections.sql"
MEMBERSHIP_COUNT = (
    "SELECT count(*) FROM collection_documents WHERE collection_id = %s AND document_id = %s"
)
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]


def with_driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@contextmanager
def connect(dsn: str) -> Iterator[psycopg.Connection[Any]]:
    """Non-autocommit connection. Tests commit or roll back explicitly; close never commits."""
    conn: psycopg.Connection[Any] = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
    finally:
        conn.close()


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


def count(conn: psycopg.Connection[Any], query: str, params: tuple[Any, ...] = ()) -> int:
    (value,) = conn.execute(query, params).fetchone()  # type: ignore[misc]
    return int(value)


def insert_document(conn: psycopg.Connection[Any], *, tenant_id: str) -> uuid.UUID:
    doc_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
        "VALUES (%s, %s, 'alice', 'Building permit', 'en', 'alice')",
        (doc_id, tenant_id),
    )
    return doc_id


def insert_collection(
    conn: psycopg.Connection[Any],
    *,
    tenant_id: str,
    collection_id: uuid.UUID | None = None,
    owner: str = "alice",
    name: str = "Permits 2026",
    description: str | None = None,
    parent_id: uuid.UUID | None = None,
    visibility: str = "PRIVATE",
    context_type: str | None = None,
    context_id: str | None = None,
    context_system: str | None = None,
) -> uuid.UUID:
    coll_id = collection_id or uuid.uuid4()
    conn.execute(
        """INSERT INTO collections (id, tenant_id, owner_user_id, name, description, parent_id,
               visibility, context_type, context_id, context_system, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            coll_id,
            tenant_id,
            owner,
            name,
            description,
            parent_id,
            visibility,
            context_type,
            context_id,
            context_system,
            owner,
        ),
    )
    return coll_id


def attach(
    conn: psycopg.Connection[Any],
    *,
    tenant_id: str,
    collection_id: uuid.UUID,
    document_id: uuid.UUID,
) -> None:
    conn.execute(
        "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by) "
        "VALUES (%s, %s, %s, 'alice')",
        (tenant_id, collection_id, document_id),
    )


def seeded_collection(target: DatabaseTarget, tenant_id: str) -> uuid.UUID:
    """Commit one collection (owner connection) in `tenant_id`."""
    with connect(target.migrator_dsn) as conn:
        coll = insert_collection(conn, tenant_id=tenant_id)
        conn.commit()
    return coll


def seeded_membership(target: DatabaseTarget, tenant_id: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Commit one document attached to one collection; return (collection_id, document_id)."""
    with connect(target.migrator_dsn) as conn:
        coll = insert_collection(conn, tenant_id=tenant_id)
        doc = insert_document(conn, tenant_id=tenant_id)
        attach(conn, tenant_id=tenant_id, collection_id=coll, document_id=doc)
        conn.commit()
    return coll, doc


# ---------------------------------------------------------------------------
# Alembic: upgrade of a populated 0001 database, empty -> head, offline SQL
# ---------------------------------------------------------------------------


def test_populated_0001_database_upgrades_to_0002_with_rows_intact(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr

    t = tenant()
    with connect(empty_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        conn.execute(
            "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key,"
            " sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
            "VALUES (%s, %s, %s, 1, %s, %s, 1024, 'application/pdf', 'permit.pdf', 'STORED', "
            "'alice')",
            (uuid.uuid4(), t, doc, f"originals/{uuid.uuid4()}", "0" * 64),
        )
        conn.commit()

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr

    with connect(empty_db.migrator_dsn) as conn:
        assert count(conn, "SELECT count(*) FROM documents WHERE tenant_id = %s", (t,)) == 1
        assert count(conn, "SELECT count(*) FROM document_versions WHERE tenant_id = %s", (t,)) == 1
        assert count(conn, "SELECT count(*) FROM collections") == 0
        # The new tables are usable immediately after the upgrade.
        coll = insert_collection(conn, tenant_id=t)
        attach(conn, tenant_id=t, collection_id=coll, document_id=doc)
        conn.commit()
        assert (
            count(conn, "SELECT count(*) FROM collection_documents WHERE tenant_id = %s", (t,)) == 1
        )
        versions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
    assert versions == [HEAD_REVISION]


def test_empty_database_reaches_0002_head(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    heads = run_alembic(empty_db.migrator_sqlalchemy_url, "heads")
    assert [line for line in heads.stdout.splitlines() if "(head)" in line] == [
        f"{HEAD_REVISION} (head)"
    ], heads.stdout
    with connect(empty_db.migrator_dsn) as conn:
        assert count(conn, "SELECT count(*) FROM alembic_version") == 1
        assert conn.execute("SELECT to_regclass('collections') IS NOT NULL").fetchone() == (True,)
        assert conn.execute(
            "SELECT to_regclass('collection_documents') IS NOT NULL"
        ).fetchone() == (True,)


def test_offline_sql_contains_0002_script(run_alembic: RunAlembic) -> None:
    result = run_alembic(
        with_driver("postgresql://offline:offline@127.0.0.1:1/offline"),
        "upgrade",
        "head",
        "--sql",
    )
    assert result.returncode == 0, result.stderr
    assert MIGRATION_SQL.read_text(encoding="utf-8") in result.stdout
    for needle in (
        "CREATE TABLE collections",
        "CREATE TABLE collection_documents",
        "fk_collection_documents_collection",
        "fk_collection_documents_document",
        "ix_collections_context_lookup",
    ):
        assert needle in result.stdout, needle


# ---------------------------------------------------------------------------
# Catalog: named constraints, indexes, triggers, FK actions
# ---------------------------------------------------------------------------

EXPECTED_CONSTRAINTS = {
    "pk_collections",
    "uq_collections_tenant_id",
    "ck_collections_name",
    "ck_collections_parent_id",
    "ck_collections_visibility",
    "ck_collections_context_pair",
    "ck_collections_context_system_requires_pair",
    "pk_collection_documents",
    "fk_collection_documents_collection",
    "fk_collection_documents_document",
}
EXPECTED_INDEXES = {"ix_collections_owner_listing", "ix_collection_documents_document"}


def test_named_constraints_indexes_and_triggers_are_installed(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        constraints = {
            row[0]
            for row in conn.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid IN "
                "('collections'::regclass, 'collection_documents'::regclass)"
            )
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename IN "
                "('collections', 'collection_documents')"
            )
        }
        context_index = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_collections_context_lookup'"
        ).fetchone()
        triggers = {
            (row[0], row[1])
            for row in conn.execute(
                "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "WHERE NOT t.tgisinternal AND c.relname IN ('collections', 'collection_documents')"
            )
        }
        delete_actions = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT conname, confdeltype FROM pg_constraint WHERE conname IN "
                "('fk_collection_documents_collection', 'fk_collection_documents_document')"
            )
        }
    assert EXPECTED_CONSTRAINTS <= constraints, EXPECTED_CONSTRAINTS - constraints
    assert EXPECTED_INDEXES <= indexes, EXPECTED_INDEXES - indexes
    assert context_index is not None and "context_type IS NOT NULL" in context_index[0]
    assert {
        ("collections", "trg_collections_guard_identity"),
        ("collection_documents", "trg_collection_documents_no_update"),
    } <= triggers
    # 'r' = RESTRICT for both composite membership foreign keys.
    assert delete_actions == {
        "fk_collection_documents_collection": "r",
        "fk_collection_documents_document": "r",
    }


# ---------------------------------------------------------------------------
# Tenant-safe membership and many-to-many
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["migrator", "runtime"])
def test_cross_tenant_attach_fails(migrated_db: DatabaseTarget, role: str) -> None:
    """Collection in tenant A, document in tenant B, membership claims A: refused by the FK."""
    tenant_a, tenant_b = tenant(), tenant()
    coll = seeded_collection(migrated_db, tenant_a)
    with connect(migrated_db.migrator_dsn) as conn:
        doc_b = insert_document(conn, tenant_id=tenant_b)
        conn.commit()
    dsn = migrated_db.migrator_dsn if role == "migrator" else migrated_db.runtime_dsn
    with connect(dsn) as conn:
        with pytest.raises(ForeignKeyViolation):
            attach(conn, tenant_id=tenant_a, collection_id=coll, document_id=doc_b)
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize("role", ["migrator", "runtime"])
def test_mismatched_tenant_column_attach_fails(migrated_db: DatabaseTarget, role: str) -> None:
    """Membership row tenant_id B while the collection belongs to A: refused by the FK."""
    tenant_a, tenant_b = tenant(), tenant()
    coll = seeded_collection(migrated_db, tenant_a)
    with connect(migrated_db.migrator_dsn) as conn:
        doc_b = insert_document(conn, tenant_id=tenant_b)
        conn.commit()
    dsn = migrated_db.migrator_dsn if role == "migrator" else migrated_db.runtime_dsn
    with connect(dsn) as conn:
        with pytest.raises(ForeignKeyViolation):
            attach(conn, tenant_id=tenant_b, collection_id=coll, document_id=doc_b)
            conn.commit()
        conn.rollback()


def test_same_tenant_attach_succeeds(migrated_db: DatabaseTarget) -> None:
    coll, doc = seeded_membership(migrated_db, tenant())
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            count(
                conn,
                MEMBERSHIP_COUNT,
                (coll, doc),
            )
            == 1
        )


def test_duplicate_association_fails_and_on_conflict_keeps_one_row(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    coll, doc = seeded_membership(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(UniqueViolation):
            attach(conn, tenant_id=t, collection_id=coll, document_id=doc)
            conn.commit()
        conn.rollback()
    with connect(migrated_db.runtime_dsn) as conn:
        first = conn.execute(
            "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by) "
            "VALUES (%s, %s, %s, 'alice') ON CONFLICT DO NOTHING",
            (t, coll, doc),
        ).rowcount
        second = conn.execute(
            "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by) "
            "VALUES (%s, %s, %s, 'alice') ON CONFLICT DO NOTHING",
            (t, coll, doc),
        ).rowcount
        conn.commit()
    assert (first, second) == (0, 0)  # the membership already exists from seeded_membership
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            count(
                conn,
                MEMBERSHIP_COUNT,
                (coll, doc),
            )
            == 1
        )


def test_one_document_in_two_collections_and_one_collection_with_two_documents(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        coll_1 = insert_collection(conn, tenant_id=t, name="Inspections")
        coll_2 = insert_collection(conn, tenant_id=t, name="Zoning")
        doc_1 = insert_document(conn, tenant_id=t)
        doc_2 = insert_document(conn, tenant_id=t)
        attach(conn, tenant_id=t, collection_id=coll_1, document_id=doc_1)
        attach(conn, tenant_id=t, collection_id=coll_2, document_id=doc_1)
        attach(conn, tenant_id=t, collection_id=coll_1, document_id=doc_2)
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        in_two = conn.execute(
            "SELECT collection_id FROM collection_documents "
            "WHERE tenant_id = %s AND document_id = %s ORDER BY collection_id",
            (t, doc_1),
        ).fetchall()
        with_two = count(
            conn,
            "SELECT count(*) FROM collection_documents WHERE tenant_id = %s AND collection_id = %s",
            (t, coll_1),
        )
    assert sorted(row[0] for row in in_two) == sorted([coll_1, coll_2])
    assert with_two == 2


# ---------------------------------------------------------------------------
# Collection value rules
# ---------------------------------------------------------------------------


def test_non_null_parent_is_rejected(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_collections_parent_id"):
            insert_collection(conn, tenant_id=tenant(), parent_id=uuid.uuid4())
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize("visibility", ["TENANT", "PUBLIC", "private"])
def test_non_private_visibility_is_rejected(migrated_db: DatabaseTarget, visibility: str) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_collections_visibility"):
            insert_collection(conn, tenant_id=tenant(), visibility=visibility)
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize(
    ("name", "constraint"),
    [
        ("", "ck_collections_name"),
        ("   ", "ck_collections_name"),
        ("\t\n", "ck_collections_name"),
        ("x" * 201, "ck_collections_name"),
    ],
    ids=["empty", "spaces", "tabs-newlines", "too-long"],
)
def test_blank_or_oversized_name_is_rejected(
    migrated_db: DatabaseTarget, name: str, constraint: str
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match=constraint):
            insert_collection(conn, tenant_id=tenant(), name=name)
            conn.commit()
        conn.rollback()


def test_name_at_limit_and_duplicate_names_are_allowed(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        insert_collection(conn, tenant_id=t, name="x" * 200)
        insert_collection(conn, tenant_id=t, name="Same name")
        insert_collection(conn, tenant_id=t, name="Same name")
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        assert count(conn, "SELECT count(*) FROM collections WHERE tenant_id = %s", (t,)) == 3


def test_oversized_description_is_rejected(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_collections_description_length"):
            insert_collection(conn, tenant_id=tenant(), description="d" * 4001)
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize(
    ("context_type", "context_id", "context_system"),
    [
        ("permit_case", None, None),  # type without id
        (None, "CASE-1", None),  # id without type
        (None, None, "ERP"),  # system without pair
        ("permit_case", None, "ERP"),  # system with type only
        ("", "CASE-1", None),  # blank type
        ("permit_case", "   ", None),  # blank id
        ("permit_case", "CASE-1", ""),  # blank system
        ("t" * 65, "CASE-1", None),  # type too long
        ("permit_case", "i" * 257, None),  # id too long
        ("permit_case", "CASE-1", "s" * 65),  # system too long
    ],
    ids=[
        "type-only",
        "id-only",
        "system-only",
        "system-without-id",
        "blank-type",
        "blank-id",
        "blank-system",
        "type-too-long",
        "id-too-long",
        "system-too-long",
    ],
)
def test_invalid_context_combinations_are_rejected(
    migrated_db: DatabaseTarget,
    context_type: str | None,
    context_id: str | None,
    context_system: str | None,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_collections_"):
            insert_collection(
                conn,
                tenant_id=tenant(),
                context_type=context_type,
                context_id=context_id,
                context_system=context_system,
            )
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize(
    ("context_type", "context_id", "context_system"),
    [
        ("permit_case", "CASE-1", None),
        ("permit_case", "CASE-1", "ERP"),
        ("c" * 64, "i" * 256, "s" * 64),
    ],
    ids=["pair", "triple", "max-lengths"],
)
def test_valid_context_pair_and_triple_are_accepted(
    migrated_db: DatabaseTarget,
    context_type: str,
    context_id: str,
    context_system: str | None,
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        coll = insert_collection(
            conn,
            tenant_id=t,
            context_type=context_type,
            context_id=context_id,
            context_system=context_system,
        )
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        row = conn.execute(
            "SELECT context_type, context_id, context_system FROM collections WHERE id = %s",
            (coll,),
        ).fetchone()
    assert row == (context_type, context_id, context_system)


# ---------------------------------------------------------------------------
# Archive, delete restriction, and document deletion
# ---------------------------------------------------------------------------


def test_archive_keeps_associations(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll, doc = seeded_membership(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE collections SET lifecycle_status = 'ARCHIVED', "
            "row_revision = row_revision + 1, updated_at = now() WHERE tenant_id = %s AND id = %s",
            (t, coll),
        )
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        status = conn.execute(
            "SELECT lifecycle_status, row_revision FROM collections WHERE id = %s", (coll,)
        ).fetchone()
        members = count(
            conn,
            MEMBERSHIP_COUNT,
            (coll, doc),
        )
    assert status == ("ARCHIVED", 2)
    assert members == 1


def test_owner_delete_of_linked_collection_is_restricted(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll, doc = seeded_membership(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(ForeignKeyViolation):
            conn.execute("DELETE FROM collections WHERE tenant_id = %s AND id = %s", (t, coll))
            conn.commit()
        conn.rollback()
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            count(
                conn,
                MEMBERSHIP_COUNT,
                (coll, doc),
            )
            == 1
        )


def test_runtime_delete_of_collection_is_denied(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll = seeded_collection(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("DELETE FROM collections WHERE tenant_id = %s AND id = %s", (t, coll))
            conn.commit()
        conn.rollback()


def test_delete_of_document_with_memberships_is_blocked(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    _, doc = seeded_membership(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="append-only"):
            conn.execute("DELETE FROM documents WHERE tenant_id = %s AND id = %s", (t, doc))
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize(
    ("role", "table", "error"),
    [
        # collections is referenced by a foreign key: PostgreSQL refuses TRUNCATE for the owner.
        ("migrator", "collections", FeatureNotSupported),
        ("runtime", "collections", InsufficientPrivilege),
        ("runtime", "collection_documents", InsufficientPrivilege),
    ],
)
def test_truncate_is_refused(
    migrated_db: DatabaseTarget, role: str, table: str, error: type[Exception]
) -> None:
    dsn = migrated_db.migrator_dsn if role == "migrator" else migrated_db.runtime_dsn
    with connect(dsn) as conn:
        with pytest.raises(error):
            conn.execute(f"TRUNCATE {table}")  # noqa: S608
            conn.commit()
        conn.rollback()


# ---------------------------------------------------------------------------
# Immutability guards (owner connection: the triggers are the only defence here)
# ---------------------------------------------------------------------------

COLLECTION_IDENTITY_UPDATES: list[tuple[str, Any]] = [
    ("id", "new-id"),
    ("tenant_id", "other-tenant"),
    ("owner_user_id", "mallory"),
    ("created_by", "mallory"),
    ("created_at", datetime(2000, 1, 1, tzinfo=UTC)),
    ("parent_id", "new-id"),
    ("visibility", "TENANT"),
]


@pytest.mark.parametrize(("column", "value"), COLLECTION_IDENTITY_UPDATES, ids=lambda v: str(v))
def test_collection_identity_update_is_blocked_by_trigger(
    migrated_db: DatabaseTarget, column: str, value: Any
) -> None:
    t = tenant()
    coll = seeded_collection(migrated_db, t)
    new_value: Any = uuid.uuid4() if value == "new-id" else value
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                f"UPDATE collections SET {column} = %s WHERE id = %s",  # noqa: S608
                (new_value, coll),
            )
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize(
    ("column", "value"),
    [("added_by", "mallory"), ("added_at", datetime(2000, 1, 1, tzinfo=UTC))],
)
def test_membership_update_is_blocked_by_trigger(
    migrated_db: DatabaseTarget, column: str, value: Any
) -> None:
    t = tenant()
    coll, doc = seeded_membership(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                f"UPDATE collection_documents SET {column} = %s "  # noqa: S608
                "WHERE collection_id = %s AND document_id = %s",
                (value, coll, doc),
            )
            conn.commit()
        conn.rollback()


# ---------------------------------------------------------------------------
# Runtime role: grants
# ---------------------------------------------------------------------------


def test_runtime_can_create_and_read_collection(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll = uuid.uuid4()
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "INSERT INTO collections (id, tenant_id, owner_user_id, name, created_by) "
            "VALUES (%s, %s, 'alice', 'Inspections', 'alice')",
            (coll, t),
        )
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        row = conn.execute(
            "SELECT name, visibility, lifecycle_status, row_revision, parent_id "
            "FROM collections WHERE id = %s",
            (coll,),
        ).fetchone()
    assert row == ("Inspections", "PRIVATE", "ACTIVE", 1, None)


def test_runtime_can_update_whitelisted_collection_fields(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll = seeded_collection(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE collections SET name = 'Renamed', description = 'New text', "
            "context_type = 'permit_case', context_id = 'CASE-9', context_system = 'ERP', "
            "lifecycle_status = 'ARCHIVED', row_revision = row_revision + 1, updated_at = now() "
            "WHERE tenant_id = %s AND id = %s",
            (t, coll),
        )
        conn.commit()


@pytest.mark.parametrize(
    "column",
    ["owner_user_id", "visibility", "parent_id", "created_by", "tenant_id", "id", "created_at"],
)
def test_runtime_cannot_update_identity_or_visibility(
    migrated_db: DatabaseTarget, column: str
) -> None:
    t = tenant()
    coll = seeded_collection(migrated_db, t)
    value: Any = uuid.uuid4() if column in ("parent_id", "id") else "x"
    if column == "created_at":
        value = datetime(2000, 1, 1, tzinfo=UTC)
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute(
                f"UPDATE collections SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, coll),
            )
            conn.commit()
        conn.rollback()


def test_runtime_membership_attach_and_detach_are_allowed(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll = seeded_collection(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        attach(conn, tenant_id=t, collection_id=coll, document_id=doc)
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        first = conn.execute(
            "DELETE FROM collection_documents WHERE tenant_id = %s AND collection_id = %s "
            "AND document_id = %s",
            (t, coll, doc),
        ).rowcount
        # Detach is idempotent: a second DELETE of the missing row succeeds with zero rows.
        second = conn.execute(
            "DELETE FROM collection_documents WHERE tenant_id = %s AND collection_id = %s "
            "AND document_id = %s",
            (t, coll, doc),
        ).rowcount
        conn.commit()
    assert (first, second) == (1, 0)


def test_runtime_cannot_update_membership(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll, doc = seeded_membership(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute(
                "UPDATE collection_documents SET added_by = 'mallory' "
                "WHERE collection_id = %s AND document_id = %s",
                (coll, doc),
            )
            conn.commit()
        conn.rollback()


# ---------------------------------------------------------------------------
# ORM smoke: SQLAlchemy models through the runtime role
# ---------------------------------------------------------------------------


def test_orm_round_trip_as_runtime_role(migrated_db: DatabaseTarget) -> None:
    engine = create_engine(with_driver(migrated_db.runtime_dsn))
    t = tenant()
    doc_id, coll_id = uuid.uuid4(), uuid.uuid4()
    try:
        with Session(engine) as session, session.begin():
            session.add(
                DocumentRow(
                    id=doc_id,
                    tenant_id=t,
                    owner_user_id="alice",
                    title="Permit application",
                    language="en",
                    created_by="alice",
                )
            )
            session.flush()
            session.add(
                CollectionRow(
                    id=coll_id,
                    tenant_id=t,
                    owner_user_id="alice",
                    name="Permits 2026",
                    context_type="permit_case",
                    context_id="CASE-7",
                    context_system="ERP",
                    created_by="alice",
                )
            )
            session.flush()
            session.add(
                CollectionDocumentRow(
                    tenant_id=t,
                    collection_id=coll_id,
                    document_id=doc_id,
                    added_by="alice",
                )
            )
        with Session(engine) as session:
            loaded = session.scalars(select(CollectionRow).where(CollectionRow.id == coll_id)).one()
            assert loaded.name == "Permits 2026"
            assert loaded.lifecycle_status == "ACTIVE"
            assert loaded.row_revision == 1
            members = session.scalars(
                select(CollectionDocumentRow).where(CollectionDocumentRow.collection_id == coll_id)
            ).all()
            assert [m.document_id for m in members] == [doc_id]
    finally:
        engine.dispose()
