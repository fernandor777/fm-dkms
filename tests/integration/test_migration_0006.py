"""S11-013c: migration 0006 (upload_idempotency) on real PostgreSQL.

Covers (ADR-014 decisions 3 and 6, ADR-012 addendum):
  (a) upgrade of a populated 0005 database: every existing upload_operations row gets
      expires_at = created_at + 48 hours and key_epoch = 1; content_sha256 and
      request_body_sha256 stay NULL; expires_at becomes NOT NULL; the index exists; and no
      existing column or row changes;
  (b) downgrade to 0005 on the populated database drops only the new columns and the index; the
      upload_operations rows, the documents, the document versions and the original object keys are
      unchanged;
  (c) the upgrade round trip after the downgrade backfills again;
  (d) downgrade refuses (and changes nothing) while a superseded key epoch (key_epoch > 1) exists;
  (e) runtime role: inserts may carry the new columns; digests must be lowercase sha-256, expires_at
      is required, key_epoch >= 1, and one key has at most one row per epoch; no DELETE is granted;
      the UPDATE grants are unchanged.

Seeding is direct SQL as the migrator (schema owner). Each upgrade or downgrade test uses its own
throwaway database (the empty_db fixture). The runtime test uses the shared migrated database.
"""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, NotNullViolation, UniqueViolation
from psycopg.types.json import Jsonb

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

HEAD_REVISION = "0007_collection_visibility"
PREVIOUS_REVISION = "0005_generation_embedding_status"
RunAlembic = Callable[..., subprocess.CompletedProcess[str]]
Conn = psycopg.Connection[Any]

# Every column that exists before 0006. Snapshots compare exactly these.
OPERATION_COLUMNS = (
    "id, tenant_id, actor_user_id, endpoint_scope, idempotency_key, request_hash, status, "
    "lease_until, document_id, version_id, object_key, result_status, result_body, created_at, "
    "updated_at"
)
NEW_COLUMNS = {"content_sha256", "request_body_sha256", "expires_at", "key_epoch"}
ZERO_HASH = "0" * 64


def tenant() -> str:
    return f"tenant-{uuid.uuid4().hex[:12]}"


@contextmanager
def transaction(dsn: str) -> Iterator[Conn]:
    """Commit when the block completes; an exception inside the block rolls back on close."""
    conn: Conn = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def scalar(conn: Conn, statement: str, params: tuple[Any, ...] = ()) -> Any:
    row = conn.execute(statement, params).fetchone()
    assert row is not None
    return row[0]


def current_versions(dsn: str) -> list[str]:
    with transaction(dsn) as conn:
        return [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]


def upload_columns(dsn: str) -> set[str]:
    with transaction(dsn) as conn:
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'upload_operations'"
        ).fetchall()
    return {row[0] for row in rows}


def snapshot(dsn: str) -> dict[str, Any]:
    """Every pre-0006 column of upload_operations, plus the documents and original versions."""
    with transaction(dsn) as conn:
        return {
            "operations": conn.execute(
                f"SELECT {OPERATION_COLUMNS} FROM upload_operations ORDER BY id"
            ).fetchall(),
            "documents": conn.execute(
                "SELECT id, title, row_revision FROM documents ORDER BY id"
            ).fetchall(),
            "versions": conn.execute(
                "SELECT id, object_key, sha256, size_bytes, version_number FROM document_versions "
                "ORDER BY id"
            ).fetchall(),
        }


def seed_populated(target: DatabaseTarget) -> None:
    """One document with one original, and one upload_operations row per status, fixed times."""
    t = tenant()
    doc_id, version_id = uuid.uuid4(), uuid.uuid4()
    doc_id_text = str(doc_id)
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
            (version_id, t, doc_id, f"originals/{uuid.uuid4()}", ZERO_HASH),
        )
        for index, status in enumerate(("COMMITTED", "IN_PROGRESS", "ABANDONED")):
            lease = datetime.now(UTC) + timedelta(minutes=5) if status == "IN_PROGRESS" else None
            committed = status == "COMMITTED"
            conn.execute(
                f"INSERT INTO upload_operations ({OPERATION_COLUMNS}) VALUES "
                "(%s, %s, 'alice', 'POST /v1/documents', %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "now() - make_interval(days => %s), now() - make_interval(days => %s))",
                (
                    uuid.uuid4(),
                    t,
                    f"key-{index}",
                    ZERO_HASH,
                    status,
                    lease,
                    doc_id,
                    version_id,
                    f"originals/{uuid.uuid4()}",
                    202 if committed else None,
                    Jsonb({"document_id": doc_id_text}) if committed else None,
                    index + 1,
                    index + 1,
                ),
            )


def test_populated_0005_upgrade_backfills_expiry_and_keeps_rows(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    first = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION)
    assert first.returncode == 0, first.stderr
    seed_populated(empty_db)
    before = snapshot(empty_db.migrator_dsn)
    assert len(before["operations"]) == 3

    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]

    # Existing rows keep every pre-0006 value; only the two new columns are added.
    assert snapshot(empty_db.migrator_dsn) == before
    assert NEW_COLUMNS <= upload_columns(empty_db.migrator_dsn)
    with transaction(empty_db.migrator_dsn) as conn:
        counted = conn.execute(
            "SELECT count(*), "
            "count(*) FILTER (WHERE expires_at = created_at + interval '48 hours'), "
            "count(*) FILTER (WHERE content_sha256 IS NULL AND request_body_sha256 IS NULL), "
            "count(*) FILTER (WHERE key_epoch = 1) FROM upload_operations"
        ).fetchone()
        assert counted is not None
        total, expiring, unhashed, first_epoch = counted
        nullable = scalar(
            conn,
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'upload_operations' AND column_name = 'expires_at'",
        )
        index_count = scalar(
            conn,
            "SELECT count(*) FROM pg_indexes WHERE tablename = 'upload_operations' "
            "AND indexname = 'ix_upload_operations_expires_at'",
        )
    assert total == 3
    assert expiring == 3, "every existing row expires 48 hours after it was created"
    assert unhashed == 3, "existing rows have no recorded digests"
    assert first_epoch == 3, "existing rows are key epoch 1"
    assert nullable == "NO"
    assert index_count == 1


def test_downgrade_to_0005_drops_only_the_new_columns_and_keeps_rows(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db)
    before_columns = upload_columns(empty_db.migrator_dsn)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)
    assert downgrade.returncode == 0, downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [PREVIOUS_REVISION]
    assert upload_columns(empty_db.migrator_dsn) == before_columns
    assert not (NEW_COLUMNS & upload_columns(empty_db.migrator_dsn))
    assert snapshot(empty_db.migrator_dsn) == before
    with transaction(empty_db.migrator_dsn) as conn:
        index_count = scalar(
            conn,
            "SELECT count(*) FROM pg_indexes WHERE tablename = 'upload_operations' "
            "AND indexname = 'ix_upload_operations_expires_at'",
        )
    assert index_count == 0


def test_downgrade_refuses_while_a_superseded_key_epoch_exists(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    # A second epoch for an existing COMMITTED key, as an expired key would create it.
    with transaction(empty_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO upload_operations (id, tenant_id, actor_user_id, endpoint_scope, "
            "idempotency_key, request_hash, status, document_id, version_id, object_key, "
            "result_status, result_body, expires_at, key_epoch) "
            "SELECT %s, tenant_id, actor_user_id, endpoint_scope, idempotency_key, request_hash, "
            "'ABANDONED', %s, %s, %s, NULL, NULL, now(), 2 FROM upload_operations "
            "WHERE status = 'COMMITTED'",
            (uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), f"originals/{uuid.uuid4()}"),
        )
    before = snapshot(empty_db.migrator_dsn)

    downgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION)

    assert downgrade.returncode != 0
    assert "superseded key epochs" in downgrade.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    # One alembic run is one transaction: the 0007 step is rolled back with the 0006 refusal.
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert NEW_COLUMNS <= upload_columns(empty_db.migrator_dsn)
    assert snapshot(empty_db.migrator_dsn) == before


def test_upgrade_after_downgrade_round_trips_and_backfills_again(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", PREVIOUS_REVISION).returncode == 0
    )
    seed_populated(empty_db)
    assert run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head").returncode == 0
    assert (
        run_alembic(empty_db.migrator_sqlalchemy_url, "downgrade", PREVIOUS_REVISION).returncode
        == 0
    )
    before = snapshot(empty_db.migrator_dsn)

    again = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert again.returncode == 0, again.stderr
    assert current_versions(empty_db.migrator_dsn) == [HEAD_REVISION]
    assert snapshot(empty_db.migrator_dsn) == before
    with transaction(empty_db.migrator_dsn) as conn:
        expiring = scalar(
            conn,
            "SELECT count(*) FROM upload_operations "
            "WHERE expires_at = created_at + interval '48 hours'",
        )
    assert expiring == 3


def test_runtime_inserts_carry_the_new_columns_and_checks_hold(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    valid = "a" * 64
    expires = datetime.now(UTC) + timedelta(hours=48)

    def insert(
        content_sha256: str | None,
        expires_at: datetime | None,
        *,
        body_sha256: str | None = None,
        key: str | None = None,
        epoch: int | None = None,
    ) -> None:
        with transaction(migrated_db.runtime_dsn) as conn:
            conn.execute(
                "INSERT INTO upload_operations (id, tenant_id, actor_user_id, endpoint_scope, "
                "idempotency_key, request_hash, status, lease_until, document_id, version_id, "
                "object_key, created_at, updated_at, content_sha256, request_body_sha256, "
                "expires_at, key_epoch) "
                "VALUES (%s, %s, 'alice', 'POST /v1/documents', %s, %s, 'IN_PROGRESS', "
                "now() + make_interval(mins => 5), %s, %s, %s, now(), now(), %s, %s, %s, "
                "COALESCE(%s, 1))",
                (
                    uuid.uuid4(),
                    t,
                    key or f"key-{uuid.uuid4().hex[:8]}",
                    ZERO_HASH,
                    uuid.uuid4(),
                    uuid.uuid4(),
                    f"originals/{uuid.uuid4()}",
                    content_sha256,
                    body_sha256,
                    expires_at,
                    epoch,
                ),
            )

    insert(valid, expires, body_sha256=valid)
    insert(None, expires)  # NULL digest is allowed (legacy and digest-less rows)
    with pytest.raises(CheckViolation):
        insert("A" * 64, expires)  # the stored format is lowercase hex only
    with pytest.raises(CheckViolation):
        insert("z" * 64, expires)
    with pytest.raises(CheckViolation):
        insert(valid, expires, body_sha256="B" * 64)  # the body digest has the same format rule
    with pytest.raises(CheckViolation):
        insert(valid, expires, epoch=0)  # key_epoch starts at 1
    with pytest.raises(NotNullViolation):
        insert(valid, None)  # expires_at is required for every new row

    # One row per key epoch; a later epoch of the same key is allowed.
    key = f"epoch-{uuid.uuid4().hex[:8]}"
    insert(None, expires, key=key, epoch=1)
    with pytest.raises(UniqueViolation):
        insert(None, expires, key=key, epoch=1)
    insert(None, expires, key=key, epoch=2)

    with transaction(migrated_db.migrator_dsn) as conn:
        stored = scalar(
            conn,
            "SELECT count(*) FROM upload_operations WHERE tenant_id = %s AND content_sha256 = %s",
            (t, valid),
        )
    assert stored == 1


def test_runtime_privileges_are_unchanged_by_0006(migrated_db: DatabaseTarget) -> None:
    with transaction(migrated_db.migrator_dsn) as conn:
        table_rows = conn.execute(
            "SELECT privilege_type FROM information_schema.table_privileges "
            "WHERE grantee = 'dkms_runtime' AND table_name = 'upload_operations'"
        ).fetchall()
        update_columns = conn.execute(
            "SELECT column_name FROM information_schema.column_privileges "
            "WHERE grantee = 'dkms_runtime' AND table_name = 'upload_operations' "
            "AND privilege_type = 'UPDATE'"
        ).fetchall()
    assert {row[0] for row in table_rows} == {"SELECT", "INSERT"}
    assert {row[0] for row in update_columns} == {
        "status",
        "lease_until",
        "result_status",
        "result_body",
        "updated_at",
    }
    with pytest.raises(InsufficientPrivilege), transaction(migrated_db.runtime_dsn) as conn:
        conn.execute("DELETE FROM upload_operations")
