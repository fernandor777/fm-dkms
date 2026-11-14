"""S11-015a: migration 0010 (validity columns and document_relations) on real PostgreSQL 16.

Covers (ADR-014 addendum S11-015a, design v0.3.0 Stage 1.1 legal validity and relations):
  (a) upgrade of a populated 0009 database keeps every document and version row unchanged, and
      the two validity columns are NULL for every existing document;
  (b) valid_from and valid_to are nullable DATE columns with the named CHECK
      ck_documents_valid_range, which refuses an inverted range and accepts NULL, one-sided,
      equal and later ranges;
  (c) document_relations: a self relation is refused (ck_document_relations_no_self); a cross-tenant
      source or target is refused by its composite foreign key; an unknown document is refused; a
      duplicate primary key is refused while a second relation type for the same pair is allowed; a
      relation_type outside the four values is refused;
  (d) dkms_runtime can INSERT, SELECT and DELETE relations and cannot UPDATE them; no grant goes to
      PUBLIC; the table has exactly the primary key and ix_document_relations_target;
  (e) the documents UPDATE grant for dkms_runtime is the 0001 set plus valid_from and valid_to, and
      nothing else. The runtime can set a valid range, and the range CHECK still applies to it;
  (f) downgrade on a populated database never refuses. It drops the table and the two columns and
      keeps every document and version row, and the 0009 objects stay in place. The loss of relation
      rows and validity dates is the documented downgrade behaviour;
  (g) upgrade, downgrade, upgrade round trip keeps every document row, and the relations and
      validity dates do not come back (the documented loss);
  (h) the offline SQL emission of the revision works (no connection needed).

Seeding is direct SQL as the migrator (schema owner). Upgrade and downgrade tests use their own
throwaway database (empty_db). The other tests use the module's migrated database with fresh
tenants.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import (
    CheckViolation,
    ForeignKeyViolation,
    InsufficientPrivilege,
    UniqueViolation,
)

from dkms.adapters.db.models import DocumentRelationRow, DocumentRow

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

THIS_REVISION = "0010_validity_relations"
PREVIOUS_REVISION = "0009_generation_lexical_fp"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]

RELATION_TYPES = ("SUPERSEDES", "AMENDS", "REPEALS", "RELATED")
# documents UPDATE grant for dkms_runtime as of 0001. 0010 adds valid_from and valid_to only.
EXPECTED_DOCUMENT_UPDATE_0001 = {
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
}
REL_INSERT = (
    "INSERT INTO document_relations (tenant_id, source_document_id, target_document_id, "
    "relation_type, effective_date, created_by) VALUES (%s, %s, %s, %s, %s, 'alice')"
)
REL_COUNT = (
    "SELECT count(*) FROM document_relations WHERE tenant_id = %s AND source_document_id = %s "
    "AND target_document_id = %s AND relation_type = %s"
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


def object_exists(dsn: str, name: str) -> bool:
    with connect(dsn) as conn:
        return bool(scalar(conn, "SELECT to_regclass(%s) IS NOT NULL", (name,)))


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


def function_exists(dsn: str, name: str) -> bool:
    with connect(dsn) as conn:
        return bool(scalar(conn, "SELECT count(*) > 0 FROM pg_proc WHERE proname = %s", (name,)))


def constraint_definition(dsn: str, name: str) -> str | None:
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s", (name,)
        ).fetchone()
    return None if row is None else str(row[0])


def index_names(dsn: str, table: str) -> set[str]:
    with connect(dsn) as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = %s", (table,)
            )
        }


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


def snapshot(dsn: str) -> dict[str, list[tuple[Any, ...]]]:
    """Every document and version row, read with the columns that exist since 0001 only.

    The validity columns are not selected, so the same snapshot is valid before and after 0010.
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


def seed_document_0009(conn: Conn, tenant_id: str, title: str) -> uuid.UUID:
    """A document with one version and its current pointer, in the 0009 column set."""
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


def insert_document(
    conn: Conn,
    tenant_id: str,
    *,
    valid_from: date | None = None,
    valid_to: date | None = None,
) -> uuid.UUID:
    """A document at head, with explicit validity values (NULL by default)."""
    doc_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by, "
        "valid_from, valid_to) VALUES (%s, %s, 'alice', 'Building permit', 'en', 'alice', %s, %s)",
        (doc_id, tenant_id, valid_from, valid_to),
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


def seed_relations(dsn: str, tenant_id: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Three documents with validity values and two relations between them, at head."""
    with transaction(dsn) as conn:
        a = insert_document(
            conn, tenant_id, valid_from=date(2026, 1, 1), valid_to=date(2026, 12, 31)
        )
        b = insert_document(conn, tenant_id, valid_from=date(2025, 1, 1))
        c = insert_document(conn, tenant_id)
        conn.execute(REL_INSERT, (tenant_id, a, b, "SUPERSEDES", date(2026, 1, 1)))
        conn.execute(REL_INSERT, (tenant_id, c, a, "RELATED", None))
    return a, b, c


# ---------------------------------------------------------------------------
# (a) Populated 0009 upgrade keeps every row; validity is NULL for existing documents
# ---------------------------------------------------------------------------


def test_populated_0009_upgrade_keeps_every_row_and_leaves_validity_null(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    t1, t2 = tenant(), tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        seed_document_0009(conn, t1, "Permit A")
        seed_document_0009(conn, t1, "Permit B")
        seed_document_0009(conn, t2, "Permit C")
    before = snapshot(empty_db.migrator_dsn)
    assert len(before["documents"]) == 3
    assert len(before["versions"]) == 3

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION)
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [THIS_REVISION]

    assert snapshot(empty_db.migrator_dsn) == before
    with connect(empty_db.migrator_dsn) as conn:
        validity = conn.execute("SELECT valid_from, valid_to FROM documents").fetchall()
        relations = scalar(conn, "SELECT count(*) FROM document_relations")
    assert validity == [(None, None)] * 3
    assert relations == 0


# ---------------------------------------------------------------------------
# (b) Column shape and the range CHECK
# ---------------------------------------------------------------------------


def test_validity_columns_are_nullable_dates_with_the_named_range_check(
    migrated_db: DatabaseTarget,
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        columns = conn.execute(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'documents' AND column_name IN ('valid_from', 'valid_to') "
            "ORDER BY column_name"
        ).fetchall()
    assert columns == [("valid_from", "date", "YES"), ("valid_to", "date", "YES")]
    definition = constraint_definition(migrated_db.migrator_dsn, "ck_documents_valid_range")
    assert definition is not None
    assert "valid_to >= valid_from" in definition
    assert "valid_to IS NULL" in definition
    assert "valid_from IS NULL" in definition


@pytest.mark.parametrize(
    ("valid_from", "valid_to"),
    [
        (None, None),
        (date(2026, 1, 1), None),
        (None, date(2026, 1, 1)),
        (date(2026, 1, 1), date(2026, 1, 1)),
        (date(2026, 1, 1), date(2030, 12, 31)),
    ],
    ids=["both-null", "from-only", "to-only", "equal", "later"],
)
def test_range_check_accepts_empty_one_sided_equal_and_later_ranges(
    migrated_db: DatabaseTarget, valid_from: date | None, valid_to: date | None
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, t, valid_from=valid_from, valid_to=valid_to)
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT valid_from, valid_to FROM documents WHERE id = %s", (doc,)
        ).fetchone()
    assert row == (valid_from, valid_to)


def test_range_check_refuses_valid_to_before_valid_from(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    refused(
        migrated_db.migrator_dsn,
        "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, created_by, "
        "valid_from, valid_to) VALUES (%s, %s, 'alice', 'Permit', 'en', 'alice', %s, %s)",
        (uuid.uuid4(), t, date(2026, 5, 2), date(2026, 5, 1)),
        CheckViolation,
        "ck_documents_valid_range",
    )


def test_runtime_update_still_hits_the_range_check(migrated_db: DatabaseTarget) -> None:
    """The runtime may write the columns (section e), but the CHECK applies to its writes too."""
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, t, valid_from=date(2026, 1, 1), valid_to=date(2026, 6, 1))
    refused(
        migrated_db.runtime_dsn,
        "UPDATE documents SET valid_from = %s WHERE tenant_id = %s AND id = %s",
        (date(2026, 7, 1), t, doc),
        CheckViolation,
        "ck_documents_valid_range",
    )
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute("SELECT valid_from, valid_to FROM documents WHERE id = %s", (doc,))
        assert row.fetchone() == (date(2026, 1, 1), date(2026, 6, 1))


# ---------------------------------------------------------------------------
# (c) document_relations: self, cross-tenant, duplicate key, relation type
# ---------------------------------------------------------------------------


def test_table_shape_has_the_primary_key_and_the_target_index_only(
    migrated_db: DatabaseTarget,
) -> None:
    names = index_names(migrated_db.migrator_dsn, "document_relations")
    assert names == {"pk_document_relations", "ix_document_relations_target"}
    with connect(migrated_db.migrator_dsn) as conn:
        definition = scalar(
            conn,
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_document_relations_target'",
        )
    assert "(tenant_id, target_document_id, relation_type)" in definition


def test_self_relation_is_refused(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, t)
    refused(
        migrated_db.migrator_dsn,
        REL_INSERT,
        (t, doc, doc, "REPEALS", None),
        CheckViolation,
        "ck_document_relations_no_self",
    )


def test_cross_tenant_source_or_target_is_refused_by_the_composite_foreign_keys(
    migrated_db: DatabaseTarget,
) -> None:
    t1, t2 = tenant(), tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        in_t1 = insert_document(conn, t1)
        in_t2 = insert_document(conn, t2)
    # The unique key that both composite foreign keys reference already exists (0001).
    with connect(migrated_db.migrator_dsn) as conn:
        unique_keys = scalar(
            conn,
            "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_documents_tenant_id' "
            "AND contype = 'u'",
        )
    assert unique_keys == 1
    # Exactly one side is wrong in each case, so the named constraint is the one that fails.
    refused(
        migrated_db.migrator_dsn,
        REL_INSERT,
        (t1, in_t2, in_t1, "SUPERSEDES", None),
        ForeignKeyViolation,
        "fk_document_relations_source",
    )
    refused(
        migrated_db.migrator_dsn,
        REL_INSERT,
        (t1, in_t1, in_t2, "SUPERSEDES", None),
        ForeignKeyViolation,
        "fk_document_relations_target",
    )
    # The same rule for the runtime role: the INSERT is refused, whatever the grants are.
    refused(
        migrated_db.runtime_dsn,
        REL_INSERT,
        (t2, in_t1, in_t2, "AMENDS", None),
        ForeignKeyViolation,
        "fk_document_relations_source",
    )


def test_unknown_document_in_the_same_tenant_is_refused(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, t)
    refused(
        migrated_db.migrator_dsn,
        REL_INSERT,
        (t, doc, uuid.uuid4(), "RELATED", None),
        ForeignKeyViolation,
        "fk_document_relations_target",
    )


def test_duplicate_primary_key_is_refused_and_a_second_type_for_the_same_pair_is_allowed(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        a = insert_document(conn, t)
        b = insert_document(conn, t)
        conn.execute(REL_INSERT, (t, a, b, "SUPERSEDES", date(2026, 3, 1)))
    refused(
        migrated_db.migrator_dsn,
        REL_INSERT,
        (t, a, b, "SUPERSEDES", None),
        UniqueViolation,
        "pk_document_relations",
    )
    with transaction(migrated_db.migrator_dsn) as conn:
        conn.execute(REL_INSERT, (t, a, b, "AMENDS", None))
    with connect(migrated_db.migrator_dsn) as conn:
        assert scalar(conn, REL_COUNT, (t, a, b, "SUPERSEDES")) == 1
        assert scalar(conn, REL_COUNT, (t, a, b, "AMENDS")) == 1


@pytest.mark.parametrize("relation_type", ["OVERRIDES", "supersedes", ""])
def test_relation_type_outside_the_four_values_is_refused(
    migrated_db: DatabaseTarget, relation_type: str
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        a = insert_document(conn, t)
        b = insert_document(conn, t)
    refused(
        migrated_db.migrator_dsn,
        REL_INSERT,
        (t, a, b, relation_type, None),
        CheckViolation,
        "ck_document_relations_relation_type",
    )


def test_all_four_relation_types_are_accepted(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        a = insert_document(conn, t)
        b = insert_document(conn, t)
        for relation_type in RELATION_TYPES:
            conn.execute(REL_INSERT, (t, a, b, relation_type, None))
    with connect(migrated_db.migrator_dsn) as conn:
        assert (
            scalar(conn, "SELECT count(*) FROM document_relations WHERE tenant_id = %s", (t,)) == 4
        )


# ---------------------------------------------------------------------------
# (d) Runtime privileges: SELECT, INSERT, DELETE on relations; no UPDATE; no PUBLIC
# ---------------------------------------------------------------------------


def test_relation_grants_are_select_insert_and_delete_with_nothing_for_public(
    migrated_db: DatabaseTarget,
) -> None:
    assert table_privileges(migrated_db.migrator_dsn, "document_relations", "dkms_runtime") == {
        "SELECT",
        "INSERT",
        "DELETE",
    }
    with connect(migrated_db.migrator_dsn) as conn:
        public_grants = scalar(
            conn,
            "SELECT count(*) FROM information_schema.table_privileges "
            "WHERE table_name = 'document_relations' AND grantee = 'PUBLIC'",
        )
    assert public_grants == 0


def test_runtime_can_insert_and_delete_a_relation_but_not_update_it(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        a = insert_document(conn, t)
        b = insert_document(conn, t)
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(REL_INSERT, (t, a, b, "REPEALS", date(2026, 4, 1)))
    refused(
        migrated_db.runtime_dsn,
        "UPDATE document_relations SET effective_date = %s WHERE tenant_id = %s "
        "AND source_document_id = %s AND target_document_id = %s AND relation_type = %s",
        (date(2026, 5, 1), t, a, b, "REPEALS"),
        InsufficientPrivilege,
        "permission denied",
    )
    with transaction(migrated_db.runtime_dsn) as conn:
        read_back = conn.execute(
            "SELECT effective_date FROM document_relations WHERE tenant_id = %s "
            "AND source_document_id = %s AND target_document_id = %s AND relation_type = %s",
            (t, a, b, "REPEALS"),
        ).fetchall()
        assert read_back == [(date(2026, 4, 1),)]
        deleted = conn.execute(
            "DELETE FROM document_relations WHERE tenant_id = %s AND source_document_id = %s "
            "AND target_document_id = %s AND relation_type = %s",
            (t, a, b, "REPEALS"),
        ).rowcount
    assert deleted == 1
    with connect(migrated_db.migrator_dsn) as conn:
        assert scalar(conn, REL_COUNT, (t, a, b, "REPEALS")) == 0


# ---------------------------------------------------------------------------
# (e) documents: runtime may write the validity columns, nothing else is added
# ---------------------------------------------------------------------------


def test_runtime_update_grant_on_documents_is_the_0001_set_plus_the_validity_columns(
    migrated_db: DatabaseTarget,
) -> None:
    assert runtime_update_columns(migrated_db.migrator_dsn, "documents") == (
        EXPECTED_DOCUMENT_UPDATE_0001 | {"valid_from", "valid_to"}
    )


def test_runtime_can_set_validity_and_is_still_refused_on_the_other_document_fields(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with transaction(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, t)
    with transaction(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE documents SET valid_from = %s, valid_to = %s, "
            "row_revision = row_revision + 1, updated_at = now() WHERE tenant_id = %s AND id = %s",
            (date(2024, 2, 1), date(2025, 2, 1), t, doc),
        )
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT valid_from, valid_to, row_revision FROM documents WHERE id = %s", (doc,)
        ).fetchone()
    assert row == (date(2024, 2, 1), date(2025, 2, 1), 2)
    refused(
        migrated_db.runtime_dsn,
        "UPDATE documents SET created_by = 'mallory' WHERE tenant_id = %s AND id = %s",
        (t, doc),
        InsufficientPrivilege,
        "permission denied",
    )
    refused(
        migrated_db.runtime_dsn,
        "UPDATE documents SET owner_user_id = 'mallory' WHERE tenant_id = %s AND id = %s",
        (t, doc),
        InsufficientPrivilege,
        "permission denied",
    )


# ---------------------------------------------------------------------------
# (f) Downgrade on a populated database: never refuses, drops only the 0010 objects
# ---------------------------------------------------------------------------


def test_downgrade_with_relations_present_drops_only_the_0010_objects(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    seed_relations(empty_db.migrator_dsn, tenant())
    with connect(empty_db.migrator_dsn) as conn:
        assert scalar(conn, "SELECT count(*) FROM document_relations") == 2
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert not object_exists(empty_db.migrator_dsn, "document_relations")
    assert not column_exists(empty_db.migrator_dsn, "documents", "valid_from")
    assert not column_exists(empty_db.migrator_dsn, "documents", "valid_to")
    assert constraint_definition(empty_db.migrator_dsn, "ck_documents_valid_range") is None
    assert snapshot(empty_db.migrator_dsn) == before
    # The 0009 objects and the 0001 documents grants are unchanged.
    assert column_exists(empty_db.migrator_dsn, "index_generations", "lexical_fingerprint")
    assert function_exists(empty_db.migrator_dsn, "dkms_guard_index_generation_lexical_fingerprint")
    assert (
        runtime_update_columns(empty_db.migrator_dsn, "documents") == EXPECTED_DOCUMENT_UPDATE_0001
    )


# ---------------------------------------------------------------------------
# (g) Round trip: documents survive; relations and validity dates do not come back
# ---------------------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip_keeps_documents_and_documents_the_loss(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION).returncode == 0
    seed_relations(empty_db.migrator_dsn, tenant())
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert snapshot(empty_db.migrator_dsn) == before

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", THIS_REVISION)
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [THIS_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before
    # The documented loss: the relations and the validity dates were dropped with their objects.
    with connect(empty_db.migrator_dsn) as conn:
        validity = conn.execute("SELECT valid_from, valid_to FROM documents").fetchall()
        relations = scalar(conn, "SELECT count(*) FROM document_relations")
    assert validity == [(None, None)] * 3
    assert relations == 0
    # The grants are restored with the objects.
    assert {"valid_from", "valid_to"} <= runtime_update_columns(empty_db.migrator_dsn, "documents")
    t = tenant()
    with transaction(empty_db.migrator_dsn) as conn:
        a = insert_document(conn, t)
        b = insert_document(conn, t)
    with transaction(empty_db.runtime_dsn) as conn:
        conn.execute(REL_INSERT, (t, a, b, "RELATED", None))


# ---------------------------------------------------------------------------
# (h) Offline SQL emission of this revision
# ---------------------------------------------------------------------------


def test_offline_sql_emission_contains_the_columns_the_table_and_the_grants(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    emitted = run_alembic(
        empty_db.migrator_sqlalchemy_url,
        "upgrade",
        f"{PREVIOUS_REVISION}:{THIS_REVISION}",
        "--sql",
    )
    assert emitted.returncode == 0, emitted.stderr
    assert "ADD COLUMN valid_from date NULL" in emitted.stdout
    assert "CREATE TABLE document_relations" in emitted.stdout
    assert "GRANT UPDATE (valid_from, valid_to) ON documents TO dkms_runtime" in emitted.stdout


# ---------------------------------------------------------------------------
# (i) ORM mappings match the database (S11-015b)
# ---------------------------------------------------------------------------


def test_orm_mappings_match_the_database_columns(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        db_document_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'documents'"
            )
        }
        db_relation_columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'document_relations'"
            )
        }
        db_relation_pk = {
            row[0]
            for row in conn.execute(
                "SELECT kcu.column_name FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON kcu.constraint_name = tc.constraint_name "
                "AND kcu.table_schema = tc.table_schema "
                "WHERE tc.table_name = 'document_relations' AND tc.constraint_type = 'PRIMARY KEY'"
            )
        }
    assert {column.name for column in DocumentRow.__table__.columns} == db_document_columns
    assert {column.name for column in DocumentRelationRow.__table__.columns} == db_relation_columns
    assert DocumentRow.__table__.c.valid_from.nullable is True
    assert DocumentRow.__table__.c.valid_to.nullable is True
    assert {column.name for column in DocumentRelationRow.__table__.primary_key.columns} == {
        "tenant_id",
        "source_document_id",
        "target_document_id",
        "relation_type",
    }
    assert db_relation_pk == {
        "tenant_id",
        "source_document_id",
        "target_document_id",
        "relation_type",
    }
