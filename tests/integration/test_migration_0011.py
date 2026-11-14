"""S11-016b: migration 0011 (purge readiness columns on documents) on real PostgreSQL 16.

Covers (ADR-014 addendum S11-016b, design v0.3.0 Stage 1.1 "Purge readiness"):
  (a) upgrade of a populated 0010 database keeps every document and version row unchanged, and
      every existing document reads purge_state NULL and legal_hold false;
  (b) purge_state is a nullable text column with the named CHECK ck_documents_purge_state, which
      accepts NULL, PURGE_REQUESTED and PURGED and refuses every other value; legal_hold is a
      NOT NULL boolean with default false;
  (c) dkms_runtime has NO UPDATE on either column (an UPDATE is refused with permission denied),
      can read both columns through its existing SELECT, and the column-level UPDATE set of
      documents is exactly the 0010 set. The table-level privileges are the 0001 ones;
  (d) no grant, no trigger and no index was added to documents or to any other table by 0011
      (compared with the 0010 state, captured before the upgrade);
  (e) downgrade on a populated database never refuses. It drops both columns and the CHECK, keeps
      every document row (the 0001 columns and the 0010 validity columns and relations) and deletes
      every purge_state and legal_hold value, the documented loss;
  (f) upgrade, downgrade, upgrade round trip: rows survive and the purge and hold values do not come
      back (the documented loss);
  (g) the offline SQL emission of the upgrade and of the downgrade works (no connection needed);
  (h) the ORM mapping of documents matches the database columns and nullability.

Seeding is direct SQL as the migrator (schema owner). Upgrade and downgrade tests use their own
throwaway database (empty_db). The other tests use the module's migrated database with fresh
tenants.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, NotNullViolation

from dkms.adapters.db.models import DocumentRow

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

THIS_REVISION = "0011_purge_readiness"
PREVIOUS_REVISION = "0010_validity_relations"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]

NEW_COLUMNS = ("purge_state", "legal_hold")
# The documents UPDATE grant for dkms_runtime at 0010: the 0001 set plus the two validity columns.
DOCUMENT_UPDATE_0010 = {
    "title",
    "description",
    "doc_type",
    "language",
    "metadata",
    "visibility",
    "lifecycle_status",
    "current_version_id",
    "search_version_id",
    "row_revision",
    "updated_at",
    "valid_from",
    "valid_to",
}
INSERT_DOCUMENT = (
    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by, "
    "purge_state, legal_hold) VALUES (%s, %s, 'alice', 'Permit', 'en', 'alice', %s, %s)"
)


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


def column_exists(dsn: str, table: str, column: str) -> bool:
    with connect(dsn) as conn:
        return bool(
            scalar(
                conn,
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = %s AND column_name = %s",
                (table, column),
            )
        )


def object_exists(dsn: str, name: str) -> bool:
    with connect(dsn) as conn:
        return bool(scalar(conn, "SELECT to_regclass(%s) IS NOT NULL", (name,)))


def constraint_definition(dsn: str, name: str) -> str | None:
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s", (name,)
        ).fetchone()
    return None if row is None else str(row[0])


def table_privileges(dsn: str, table: str, grantee: str) -> set[str]:
    with connect(dsn) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT privilege_type FROM information_schema.table_privileges "
                "WHERE table_name = %s AND grantee = %s",
                (table, grantee),
            )
        }


def runtime_update_columns(dsn: str, table: str) -> set[str]:
    with connect(dsn) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.column_privileges "
                "WHERE grantee = 'dkms_runtime' AND table_name = %s AND privilege_type = 'UPDATE'",
                (table,),
            )
        }


def privilege_catalogue(dsn: str) -> dict[str, list[tuple[Any, ...]]]:
    """Every table and column grant on the public schema, and every trigger and index on the
    tables that 0011 could have touched. Compared before and after the revision.

    The two new columns are left out of the column grants: information_schema lists the table
    owner's implicit privileges on them. ``test_new_columns_carry_only_the_owner_privileges``
    checks them on their own.
    """
    with connect(dsn) as conn:
        return {
            "table_grants": conn.execute(
                "SELECT table_name, grantee, privilege_type "
                "FROM information_schema.table_privileges WHERE table_schema = 'public' "
                "ORDER BY 1, 2, 3"
            ).fetchall(),
            "column_grants": conn.execute(
                "SELECT table_name, column_name, grantee, privilege_type "
                "FROM information_schema.column_privileges WHERE table_schema = 'public' "
                "AND NOT (table_name = 'documents' "
                "AND column_name IN ('purge_state', 'legal_hold')) "
                "ORDER BY 1, 2, 3, 4"
            ).fetchall(),
            "triggers": conn.execute(
                "SELECT tgrelid::regclass::text, tgname FROM pg_trigger "
                "WHERE NOT tgisinternal ORDER BY 1, 2"
            ).fetchall(),
            "indexes": conn.execute(
                "SELECT tablename, indexname FROM pg_indexes WHERE schemaname = 'public' "
                "ORDER BY 1, 2"
            ).fetchall(),
        }


def snapshot(dsn: str) -> dict[str, list[tuple[Any, ...]]]:
    """Every document and version row, read with the columns that exist since 0001 only.

    The validity and purge columns are not selected, so the same snapshot is valid before and after
    0010 and 0011.
    """
    with connect(dsn) as conn:
        return {
            "documents": conn.execute(
                "SELECT id, tenant_id, owner_user_id, title, description, doc_type, language, "
                "metadata::text, visibility, lifecycle_status, current_version_id, "
                "search_version_id, row_revision, created_by, created_at, updated_at "
                "FROM documents ORDER BY id"
            ).fetchall(),
            "versions": conn.execute(
                "SELECT id, tenant_id, document_id, version_number, object_key, sha256, "
                "size_bytes, mime_type, original_filename, index_status, created_by, created_at "
                "FROM document_versions ORDER BY id"
            ).fetchall(),
        }


def seed_document(
    dsn: str, tenant_id: str, *, purge_state: str | None = None, legal_hold: bool = False
) -> uuid.UUID:
    """A document at head with explicit purge values (both 0011 columns are always present)."""
    doc_id = uuid.uuid4()
    with transaction(dsn) as conn:
        conn.execute(INSERT_DOCUMENT, (doc_id, tenant_id, purge_state, legal_hold))
    return doc_id


def seed_plain_document_0010(conn: Conn, tenant_id: str, title: str) -> uuid.UUID:
    """A document with one version, in the 0010 column set (no purge columns exist yet)."""
    doc_id, version_id = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by, "
        "current_version_id) VALUES (%s, %s, 'alice', %s, 'en', 'alice', %s)",
        (doc_id, tenant_id, title, version_id),
    )
    conn.execute(
        "INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key, "
        "sha256, size_bytes, mime_type, original_filename, index_status, created_by) "
        "VALUES (%s, %s, %s, 1, %s, %s, 1024, 'application/pdf', 'permit.pdf', 'STORED', 'alice')",
        (version_id, tenant_id, doc_id, f"originals/{uuid.uuid4()}", "0" * 64),
    )
    return doc_id


def refused(
    dsn: str, statement: str, params: tuple[Any, ...], error: type[Exception], match: str
) -> None:
    """The statement must raise ``error`` (matching ``match``), and nothing is committed."""
    with connect(dsn) as conn:
        with pytest.raises(error, match=match):
            conn.execute(statement, params)
            conn.commit()
        conn.rollback()


# ---------------------------------------------------------------------------
# (a) Populated 0010 upgrade keeps every row; the purge and hold values are the defaults
# ---------------------------------------------------------------------------


def test_populated_0010_upgrade_keeps_every_row_and_sets_the_defaults(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    t1, t2 = tenant(), tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        seed_plain_document_0010(conn, t1, "Permit A")
        seed_plain_document_0010(conn, t1, "Permit B")
        seed_plain_document_0010(conn, t2, "Permit C")
    before = snapshot(empty_db.migrator_dsn)
    assert len(before["documents"]) == 3
    assert len(before["versions"]) == 3

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION)
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [THIS_REVISION]

    assert snapshot(empty_db.migrator_dsn) == before
    with connect(empty_db.migrator_dsn) as conn:
        values = conn.execute("SELECT purge_state, legal_hold FROM documents").fetchall()
    assert values == [(None, False)] * 3


# ---------------------------------------------------------------------------
# (b) Column shape, the CHECK and the NOT NULL
# ---------------------------------------------------------------------------


def test_new_columns_have_the_declared_type_nullability_and_default(
    migrated_db: DatabaseTarget,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        columns = conn.execute(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_name = 'documents' AND column_name IN ('purge_state', 'legal_hold') "
            "ORDER BY column_name"
        ).fetchall()
    assert columns == [
        ("legal_hold", "boolean", "NO", "false"),
        ("purge_state", "text", "YES", None),
    ]
    definition = constraint_definition(migrated_db.migrator_dsn, "ck_documents_purge_state")
    assert definition is not None
    assert "purge_state IS NULL" in definition
    assert "'PURGE_REQUESTED'" in definition
    assert "'PURGED'" in definition


@pytest.mark.parametrize("purge_state", [None, "PURGE_REQUESTED", "PURGED"])
def test_check_accepts_null_and_the_two_reserved_states(
    migrated_db: DatabaseTarget, purge_state: str | None
) -> None:
    doc = seed_document(migrated_db.migrator_dsn, tenant(), purge_state=purge_state)
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT purge_state, legal_hold FROM documents WHERE id = %s", (doc,)
        ).fetchone()
    assert row == (purge_state, False)


@pytest.mark.parametrize("purge_state", ["DELETED", "purged", "PURGE", ""])
def test_check_refuses_every_other_purge_state(
    migrated_db: DatabaseTarget, purge_state: str
) -> None:
    refused(
        migrated_db.migrator_dsn,
        INSERT_DOCUMENT,
        (uuid.uuid4(), tenant(), purge_state, False),
        CheckViolation,
        "ck_documents_purge_state",
    )


def test_legal_hold_is_not_nullable(migrated_db: DatabaseTarget) -> None:
    refused(
        migrated_db.migrator_dsn,
        INSERT_DOCUMENT,
        (uuid.uuid4(), tenant(), None, None),
        NotNullViolation,
        "legal_hold",
    )


def test_an_insert_that_omits_both_columns_takes_the_defaults(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    doc = uuid.uuid4()
    with transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by) "
            "VALUES (%s, %s, 'alice', 'Permit', 'en', 'alice')",
            (doc, t),
        )
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT purge_state, legal_hold FROM documents WHERE id = %s", (doc,)
        ).fetchone()
    assert row == (None, False)


# ---------------------------------------------------------------------------
# (c) Runtime grants: no UPDATE on either column, the 0010 UPDATE set is unchanged
# ---------------------------------------------------------------------------


def test_runtime_update_grant_on_documents_is_unchanged_by_0011(
    migrated_db: DatabaseTarget,
) -> None:
    assert runtime_update_columns(migrated_db.migrator_dsn, "documents") == DOCUMENT_UPDATE_0010
    assert not set(NEW_COLUMNS) & runtime_update_columns(migrated_db.migrator_dsn, "documents")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE documents SET purge_state = 'PURGE_REQUESTED' WHERE tenant_id = %s AND id = %s",
        "UPDATE documents SET legal_hold = true WHERE tenant_id = %s AND id = %s",
    ],
    ids=["purge_state", "legal_hold"],
)
def test_runtime_cannot_update_either_new_column(
    migrated_db: DatabaseTarget, statement: str
) -> None:
    t = tenant()
    doc = seed_document(migrated_db.migrator_dsn, t)
    refused(
        migrated_db.runtime_dsn,
        statement,
        (t, doc),
        InsufficientPrivilege,
        "permission denied",
    )
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT purge_state, legal_hold FROM documents WHERE id = %s", (doc,)
        ).fetchone()
    assert row == (None, False)


def test_runtime_can_read_both_new_columns_through_its_existing_select(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    doc = seed_document(migrated_db.migrator_dsn, t, purge_state="PURGED", legal_hold=True)
    with connect(migrated_db.runtime_dsn) as conn:
        row = conn.execute(
            "SELECT purge_state, legal_hold FROM documents WHERE tenant_id = %s AND id = %s",
            (t, doc),
        ).fetchone()
    assert row == ("PURGED", True)


def test_only_the_owner_can_update_the_new_columns(migrated_db: DatabaseTarget) -> None:
    """UPDATE on either new column belongs to the schema owner alone.

    The runtime role shows SELECT and INSERT on the two columns only because those are table-level
    grants from 0001, which cover every column. It has no UPDATE on them, at table or column level.
    """
    with connect(migrated_db.migrator_dsn) as conn:
        rows = conn.execute(
            "SELECT column_name, grantee, privilege_type FROM information_schema.column_privileges "
            "WHERE table_name = 'documents' AND column_name IN ('purge_state', 'legal_hold')"
        ).fetchall()
        owner = scalar(conn, "SELECT tableowner FROM pg_tables WHERE tablename = 'documents'")
    updaters = {grantee for _, grantee, privilege in rows if privilege == "UPDATE"}
    assert updaters <= {owner}, updaters
    runtime = {privilege for _, grantee, privilege in rows if grantee == "dkms_runtime"}
    assert runtime == {"SELECT", "INSERT"}


def test_table_privileges_on_documents_are_the_0001_set_and_nothing_goes_to_public(
    migrated_db: DatabaseTarget,
) -> None:
    # SELECT and INSERT are table-level (0001). UPDATE is column-level only, so it is absent here.
    assert table_privileges(migrated_db.migrator_dsn, "documents", "dkms_runtime") == {
        "SELECT",
        "INSERT",
    }
    with connect(migrated_db.migrator_dsn) as conn:
        public = scalar(
            conn,
            "SELECT count(*) FROM information_schema.column_privileges "
            "WHERE table_name = 'documents' AND grantee = 'PUBLIC' "
            "AND column_name IN ('purge_state', 'legal_hold')",
        )
    assert public == 0


# ---------------------------------------------------------------------------
# (d) No grant, trigger or index was added by 0011 (compared with the 0010 state)
# ---------------------------------------------------------------------------


def test_upgrade_adds_no_grant_trigger_or_index(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    at_0010 = privilege_catalogue(empty_db.migrator_dsn)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    at_0011 = privilege_catalogue(empty_db.migrator_dsn)
    assert at_0011 == at_0010


# ---------------------------------------------------------------------------
# (e) Downgrade on a populated database: never refuses, loses only the two columns' values
# ---------------------------------------------------------------------------


def test_downgrade_with_purge_and_hold_values_drops_only_the_two_columns(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    t = tenant()
    seed_document(empty_db.migrator_dsn, t, purge_state="PURGE_REQUESTED")
    seed_document(empty_db.migrator_dsn, t, legal_hold=True)
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    for column in NEW_COLUMNS:
        assert not column_exists(empty_db.migrator_dsn, "documents", column)
    assert constraint_definition(empty_db.migrator_dsn, "ck_documents_purge_state") is None
    assert snapshot(empty_db.migrator_dsn) == before
    # The 0010 objects are unchanged: the relations table, the validity columns and the grants.
    assert object_exists(empty_db.migrator_dsn, "document_relations")
    assert column_exists(empty_db.migrator_dsn, "documents", "valid_from")
    assert runtime_update_columns(empty_db.migrator_dsn, "documents") == DOCUMENT_UPDATE_0010


# ---------------------------------------------------------------------------
# (f) Round trip: rows survive; the purge and hold values do not come back
# ---------------------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip_keeps_rows_and_documents_the_loss(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    t = tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        seed_plain_document_0010(conn, t, "Permit A")
    catalogue_0010 = privilege_catalogue(empty_db.migrator_dsn)

    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    assert privilege_catalogue(empty_db.migrator_dsn) == catalogue_0010
    seed_document(empty_db.migrator_dsn, t, purge_state="PURGED", legal_hold=True)
    before_downgrade = snapshot(empty_db.migrator_dsn)
    assert len(before_downgrade["documents"]) == 2

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert snapshot(empty_db.migrator_dsn) == before_downgrade

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION)
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [THIS_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before_downgrade
    assert privilege_catalogue(empty_db.migrator_dsn) == catalogue_0010
    # The documented loss: the values went with the columns and the defaults come back.
    with connect(empty_db.migrator_dsn) as conn:
        values = conn.execute(
            "SELECT purge_state, legal_hold FROM documents ORDER BY id"
        ).fetchall()
    assert values == [(None, False), (None, False)]


# ---------------------------------------------------------------------------
# (g) Offline SQL emission (no connection)
# ---------------------------------------------------------------------------


def test_offline_upgrade_emits_the_columns_and_the_check_and_no_grant(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    emitted = run_alembic(
        empty_db.migrator_sqlalchemy_url,
        "upgrade",
        f"{PREVIOUS_REVISION}:{THIS_REVISION}",
        "--sql",
    )
    assert emitted.returncode == 0, emitted.stderr
    assert "ADD COLUMN purge_state text NULL" in emitted.stdout
    assert "ADD COLUMN legal_hold boolean NOT NULL DEFAULT false" in emitted.stdout
    assert "ck_documents_purge_state" in emitted.stdout
    assert "GRANT" not in emitted.stdout
    assert "TRIGGER" not in emitted.stdout


def test_offline_downgrade_emits_the_drops(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    emitted = run_alembic(
        empty_db.migrator_sqlalchemy_url,
        "downgrade",
        f"{THIS_REVISION}:{PREVIOUS_REVISION}",
        "--sql",
    )
    assert emitted.returncode == 0, emitted.stderr
    assert "DROP COLUMN legal_hold" in emitted.stdout
    assert "DROP COLUMN purge_state" in emitted.stdout


# ---------------------------------------------------------------------------
# (h) ORM mapping matches the database (S11-016b)
# ---------------------------------------------------------------------------


def test_orm_mapping_of_the_new_columns_matches_the_database(
    migrated_db: DatabaseTarget,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        db_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'documents'"
            )
        }
    assert {column.name for column in DocumentRow.__table__.columns} == db_columns
    assert DocumentRow.__table__.c.purge_state.nullable is True
    assert DocumentRow.__table__.c.legal_hold.nullable is False
    assert DocumentRow.__table__.c.legal_hold.server_default is not None
