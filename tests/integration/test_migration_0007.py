"""S11-011a: migration 0007 (collection TENANT visibility) on real PostgreSQL.

Covers (design v0.3.0 section 5.2 and DKMS-011, ADR-014 decision 6):
  (a) upgrade of a populated 0006 database keeps every collection, membership, document, version
      and visibility value unchanged;
  (b) after the upgrade, PRIVATE to TENANT and TENANT to PRIVATE succeed for the owner role and for
      dkms_runtime, and dkms_runtime may create a TENANT collection;
  (c) owner, tenant, identity, parent and created_by changes are still refused by the trigger, and
      name, description and context stay writable as in 0002;
  (d) a visibility outside PRIVATE and TENANT is refused (CHECK on insert, trigger on update);
  (e) downgrade with no TENANT collection succeeds and restores the 0002 CHECK, guard function and
      runtime grants, and drops the new index;
  (f) downgrade with a TENANT collection refuses and changes nothing;
  (g) upgrade, downgrade, upgrade round trip on a populated database.

Seeding is direct SQL as the migrator (schema owner). Upgrade and downgrade tests use their own
throwaway database (the empty_db fixture). Trigger and grant tests use the shared migrated database.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, IntegrityConstraintViolation

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

HEAD_REVISION = "0010_validity_relations"
PREVIOUS_REVISION = "0006_upload_idempotency"
INDEX_NAME = "ix_collections_tenant_visibility_listing"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


@contextmanager
def connect(dsn: str) -> Iterator[Conn]:
    """Non-autocommit connection. Tests commit or roll back explicitly; close never commits."""
    conn: Conn = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(dsn: str) -> Iterator[Conn]:
    """Commit when the block completes; an exception inside the block rolls back on close."""
    with connect(dsn) as conn:
        yield conn
        conn.commit()


def scalar(conn: Conn, statement: str, params: tuple[Any, ...] = ()) -> Any:
    row = conn.execute(statement, params).fetchone()
    assert row is not None
    return row[0]


def current_versions(dsn: str) -> list[str]:
    with connect(dsn) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


def visibility_check_definition(dsn: str) -> str:
    with connect(dsn) as conn:
        return str(
            scalar(
                conn,
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_collections_visibility'",
            )
        )


def index_count(dsn: str) -> int:
    with connect(dsn) as conn:
        return int(
            scalar(
                conn,
                "SELECT count(*) FROM pg_indexes "
                "WHERE tablename = 'collections' AND indexname = %s",
                (INDEX_NAME,),
            )
        )


def runtime_can_update_visibility(dsn: str) -> bool:
    with connect(dsn) as conn:
        return bool(
            scalar(
                conn,
                "SELECT has_column_privilege("
                "'dkms_runtime', 'collections', 'visibility', 'UPDATE')",
            )
        )


def snapshot(dsn: str) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table the migration must not change, in a stable order."""
    with connect(dsn) as conn:
        return {
            "collections": conn.execute("SELECT * FROM collections ORDER BY id").fetchall(),
            "collection_documents": conn.execute(
                "SELECT * FROM collection_documents ORDER BY tenant_id, collection_id, document_id"
            ).fetchall(),
            # The 0001 column set. 0010 adds valid_from and valid_to; they are not part of the
            # rows this migration must leave alone, so they are not selected (S11-015a).
            "documents": conn.execute(
                "SELECT id, tenant_id, owner_user_id, title, description, doc_type, language, "
                "metadata, visibility, lifecycle_status, current_version_id, search_version_id, "
                "row_revision, created_by, created_at, updated_at FROM documents ORDER BY id"
            ).fetchall(),
            "versions": conn.execute("SELECT * FROM document_versions ORDER BY id").fetchall(),
        }


def insert_collection(
    conn: Conn,
    *,
    tenant_id: str,
    visibility: str = "PRIVATE",
    name: str = "Permits 2026",
    context: bool = False,
) -> uuid.UUID:
    coll_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO collections (id, tenant_id, owner_user_id, name, visibility, context_type, "
        "context_id, context_system, created_by) "
        "VALUES (%s, %s, 'alice', %s, %s, %s, %s, %s, 'alice')",
        (
            coll_id,
            tenant_id,
            name,
            visibility,
            "PERMIT_PROCESS" if context else None,
            "BUILDING_PERMIT" if context else None,
            "GEOPERMIT" if context else None,
        ),
    )
    return coll_id


def seed_populated_0006(target: DatabaseTarget) -> tuple[str, uuid.UUID]:
    """One document with an original, two PRIVATE collections (one with context) and a membership.

    Returns (tenant_id, id of the contextual collection).
    """
    t = tenant()
    doc_id, version_id = uuid.uuid4(), uuid.uuid4()
    with transaction(target.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
            "VALUES (%s, %s, 'alice', 'Building permit', 'en', 'alice')",
            (doc_id, t),
        )
        conn.execute(
            "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
            "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
            "created_by) VALUES (%s, %s, %s, 1, %s, %s, 1024, 'application/pdf', 'permit.pdf', "
            "'QUEUED', 'alice')",
            (version_id, t, doc_id, f"originals/{uuid.uuid4()}", "0" * 64),
        )
        insert_collection(conn, tenant_id=t, name="Regulations")
        contextual = insert_collection(conn, tenant_id=t, name="Process", context=True)
        conn.execute(
            "INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by) "
            "VALUES (%s, %s, %s, 'alice')",
            (t, contextual, doc_id),
        )
    return t, contextual


def seeded_collection(target: DatabaseTarget, visibility: str = "PRIVATE") -> tuple[str, uuid.UUID]:
    """Commit one collection (owner connection) and return (tenant_id, collection_id)."""
    t = tenant()
    with transaction(target.migrator_dsn) as conn:
        coll = insert_collection(conn, tenant_id=t, visibility=visibility)
    return t, coll


def set_visibility(dsn: str, tenant_id: str, coll: uuid.UUID, value: str) -> None:
    with transaction(dsn) as conn:
        conn.execute(
            "UPDATE collections SET visibility = %s WHERE tenant_id = %s AND id = %s",
            (value, tenant_id, coll),
        )


def read_visibility(dsn: str, coll: uuid.UUID) -> str:
    with connect(dsn) as conn:
        return str(scalar(conn, "SELECT visibility FROM collections WHERE id = %s", (coll,)))


# ---------------------------------------------------------------------------
# (a) Populated 0006 upgrade keeps every row
# ---------------------------------------------------------------------------


def test_populated_0006_upgrade_keeps_every_row_and_visibility(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    seed_populated_0006(empty_db)
    before = snapshot(empty_db.migrator_dsn)
    assert len(before["collections"]) == 2
    assert len(before["collection_documents"]) == 1

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]

    assert snapshot(empty_db.migrator_dsn) == before
    with connect(empty_db.migrator_dsn) as conn:
        assert scalar(conn, "SELECT count(*) FROM collections WHERE visibility <> 'PRIVATE'") == 0
    assert "'TENANT'" in visibility_check_definition(empty_db.migrator_dsn)
    assert index_count(empty_db.migrator_dsn) == 1


# ---------------------------------------------------------------------------
# (b) PRIVATE <-> TENANT succeeds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["migrator", "runtime"])
def test_visibility_flips_private_to_tenant_and_back(
    migrated_db: DatabaseTarget, role: str
) -> None:
    dsn = migrated_db.migrator_dsn if role == "migrator" else migrated_db.runtime_dsn
    t, coll = seeded_collection(migrated_db)

    set_visibility(dsn, t, coll, "TENANT")
    assert read_visibility(migrated_db.migrator_dsn, coll) == "TENANT"

    set_visibility(dsn, t, coll, "PRIVATE")
    assert read_visibility(migrated_db.migrator_dsn, coll) == "PRIVATE"


def test_runtime_can_create_a_tenant_collection(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    coll = uuid.uuid4()
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "INSERT INTO collections (id, tenant_id, owner_user_id, name, visibility, created_by) "
            "VALUES (%s, %s, 'alice', 'Regulation library', 'TENANT', 'alice')",
            (coll, t),
        )
    assert read_visibility(migrated_db.migrator_dsn, coll) == "TENANT"


def test_runtime_has_exactly_the_visibility_column_grant(migrated_db: DatabaseTarget) -> None:
    assert runtime_can_update_visibility(migrated_db.migrator_dsn)
    with connect(migrated_db.migrator_dsn) as conn:
        update_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.column_privileges "
                "WHERE grantee = 'dkms_runtime' AND table_name = 'collections' "
                "AND privilege_type = 'UPDATE'"
            )
        }
    assert update_columns == {
        "name",
        "description",
        "context_type",
        "context_id",
        "context_system",
        "lifecycle_status",
        "row_revision",
        "updated_at",
        "visibility",
    }


# ---------------------------------------------------------------------------
# (c) Identity fields stay immutable; name and context stay writable (as in 0002)
# ---------------------------------------------------------------------------

IDENTITY_UPDATES: list[tuple[str, Any]] = [
    ("id", uuid.uuid4()),
    ("tenant_id", "other-tenant"),
    ("owner_user_id", "mallory"),
    ("created_by", "mallory"),
    ("created_at", datetime(2000, 1, 1, tzinfo=UTC)),
    ("parent_id", uuid.uuid4()),
]


@pytest.mark.parametrize(("column", "value"), IDENTITY_UPDATES, ids=lambda v: str(v))
def test_identity_update_still_raises_after_0007(
    migrated_db: DatabaseTarget, column: str, value: Any
) -> None:
    _, coll = seeded_collection(migrated_db)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                f"UPDATE collections SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, coll),
            )
            conn.commit()
        conn.rollback()
    assert read_visibility(migrated_db.migrator_dsn, coll) == "PRIVATE"


def test_identity_change_in_the_same_update_as_visibility_is_refused(
    migrated_db: DatabaseTarget,
) -> None:
    _, coll = seeded_collection(migrated_db)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                "UPDATE collections SET visibility = 'TENANT', owner_user_id = 'mallory' "
                "WHERE id = %s",
                (coll,),
            )
            conn.commit()
        conn.rollback()
    assert read_visibility(migrated_db.migrator_dsn, coll) == "PRIVATE"


def test_runtime_still_cannot_change_owner_or_parent(migrated_db: DatabaseTarget) -> None:
    _, coll = seeded_collection(migrated_db)
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("UPDATE collections SET owner_user_id = 'mallory' WHERE id = %s", (coll,))
            conn.commit()
        conn.rollback()
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute(
                "UPDATE collections SET parent_id = %s WHERE id = %s", (uuid.uuid4(), coll)
            )
            conn.commit()
        conn.rollback()


def test_name_description_and_context_remain_writable(migrated_db: DatabaseTarget) -> None:
    """As in 0002: rename and context edits are not blocked by the identity guard."""
    _, coll = seeded_collection(migrated_db)
    with transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE collections SET name = 'Renamed', description = 'New text', "
            "context_type = 'permit_case', context_id = 'CASE-9', context_system = 'ERP' "
            "WHERE id = %s",
            (coll,),
        )
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT name, description, context_type, context_id FROM collections WHERE id = %s",
            (coll,),
        ).fetchone()
    assert row == ("Renamed", "New text", "permit_case", "CASE-9")


# ---------------------------------------------------------------------------
# (d) Invalid visibility values are refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["PUBLIC", "private", "tenant", ""])
def test_invalid_visibility_on_insert_is_a_check_violation(
    migrated_db: DatabaseTarget, value: str
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_collections_visibility"):
            insert_collection(conn, tenant_id=tenant(), visibility=value)
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize("value", ["PUBLIC", "private"])
def test_invalid_visibility_on_update_is_refused_by_the_trigger(
    migrated_db: DatabaseTarget, value: str
) -> None:
    _, coll = seeded_collection(migrated_db, visibility="TENANT")
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="may only change"):
            conn.execute("UPDATE collections SET visibility = %s WHERE id = %s", (value, coll))
            conn.commit()
        conn.rollback()
    assert read_visibility(migrated_db.migrator_dsn, coll) == "TENANT"


# ---------------------------------------------------------------------------
# (e) Downgrade with no TENANT collection restores the 0002 contract
# ---------------------------------------------------------------------------


def test_downgrade_without_tenant_collections_restores_the_0002_contract(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    t, contextual = seed_populated_0006(empty_db)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    # Flip to TENANT and back: the table ends with no TENANT rows, which the downgrade requires.
    set_visibility(empty_db.migrator_dsn, t, contextual, "TENANT")
    set_visibility(empty_db.migrator_dsn, t, contextual, "PRIVATE")
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert index_count(empty_db.migrator_dsn) == 0
    definition = visibility_check_definition(empty_db.migrator_dsn)
    assert "'PRIVATE'" in definition and "TENANT" not in definition, definition
    assert not runtime_can_update_visibility(empty_db.migrator_dsn)
    with connect(empty_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation, match="ck_collections_visibility"):
            insert_collection(conn, tenant_id=tenant(), visibility="TENANT")
            conn.commit()
        conn.rollback()
    # The 0002 guard is back: visibility is frozen again.
    with connect(empty_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                "UPDATE collections SET visibility = 'TENANT' WHERE id = %s", (contextual,)
            )
            conn.commit()
        conn.rollback()
    assert snapshot(empty_db.migrator_dsn) == before


# ---------------------------------------------------------------------------
# (f) Downgrade with a TENANT collection refuses and changes nothing
# ---------------------------------------------------------------------------


def test_downgrade_refuses_while_a_tenant_collection_exists(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated_0006(empty_db)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    _, shared = seeded_collection(empty_db, visibility="TENANT")
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode != 0
    assert "visibility TENANT" in downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert index_count(empty_db.migrator_dsn) == 1
    assert "TENANT" in visibility_check_definition(empty_db.migrator_dsn)
    assert read_visibility(empty_db.migrator_dsn, shared) == "TENANT"
    assert snapshot(empty_db.migrator_dsn) == before


# ---------------------------------------------------------------------------
# (g) Round trip on a populated database
# ---------------------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip_keeps_every_row(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated_0006(empty_db)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert snapshot(empty_db.migrator_dsn) == before

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before
    assert index_count(empty_db.migrator_dsn) == 1
    assert runtime_can_update_visibility(empty_db.migrator_dsn)
