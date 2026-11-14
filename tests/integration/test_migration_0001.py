"""MVP-006: migration 0001 (documents, versions, references, uploads, audit) on real PostgreSQL.

Covers: Alembic empty->head, offline SQL, deferred tenant-safe pointers, immutability of
original fields, append-only audit/originals, column/table grants for dkms_runtime, value
bounds, idempotency uniqueness, rollback, and an ORM smoke test through the runtime role.
Each test uses fresh random tenant/document IDs, so tests in the module do not interact.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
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
    StringDataRightTruncation,
    UniqueViolation,
)
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from dkms.adapters.db.models import (
    AuditEventRow,
    DocumentRow,
    DocumentVersionRow,
    UploadOperationRow,
)

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

HEAD_REVISION = "0009_generation_lexical_fp"
VALID_SHA = "0123456789abcdef" * 4  # 64 lowercase hex characters
MIGRATION_SQL = (
    Path(__file__).resolve().parents[2] / "migrations" / "sql" / "0001_documents_uploads_audit.sql"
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


def insert_document(
    conn: psycopg.Connection[Any],
    *,
    tenant_id: str,
    document_id: uuid.UUID | None = None,
    metadata: str = "{}",
    visibility: str = "PRIVATE",
    lifecycle_status: str = "ACTIVE",
    language: str = "en",
    title: str = "Building permit",
    current_version_id: uuid.UUID | None = None,
    search_version_id: uuid.UUID | None = None,
) -> uuid.UUID:
    doc_id = document_id or uuid.uuid4()
    conn.execute(
        """INSERT INTO documents (id, tenant_id, owner_user_id, title, language, metadata,
               visibility, lifecycle_status, current_version_id, search_version_id, created_by)
           VALUES (%s, %s, 'alice', %s, %s, %s::jsonb, %s, %s, %s, %s, 'alice')""",
        (
            doc_id,
            tenant_id,
            title,
            language,
            metadata,
            visibility,
            lifecycle_status,
            current_version_id,
            search_version_id,
        ),
    )
    return doc_id


def insert_version(
    conn: psycopg.Connection[Any],
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    version_number: int = 1,
    object_key: str | None = None,
    sha256: str = VALID_SHA,
    size_bytes: int = 1024,
    mime_type: str = "application/pdf",
    filename: str = "permit.pdf",
    index_status: str = "STORED",
    version_id: uuid.UUID | None = None,
) -> uuid.UUID:
    ver_id = version_id or uuid.uuid4()
    conn.execute(
        """INSERT INTO document_versions (id, tenant_id, document_id, version_number, object_key,
               sha256, size_bytes, mime_type, original_filename, index_status, created_by)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'alice')""",
        (
            ver_id,
            tenant_id,
            document_id,
            version_number,
            object_key or f"originals/{uuid.uuid4()}/{uuid.uuid4()}",
            sha256,
            size_bytes,
            mime_type,
            filename,
            index_status,
        ),
    )
    return ver_id


def seeded_version(target: DatabaseTarget, tenant_id: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Commit one document with one version in `tenant_id`; return (document_id, version_id)."""
    with connect(target.migrator_dsn) as conn:
        doc_id = insert_document(conn, tenant_id=tenant_id)
        ver_id = insert_version(conn, tenant_id=tenant_id, document_id=doc_id)
        conn.commit()
    return doc_id, ver_id


# Migration 0003 makes a non-NULL active generation READY and makes a search pointer require a
# READY active generation (plan 5.2). These statements create one READY generation with zero
# chunks through statements that dkms_runtime may run, so the helper works on both roles.
_PUBLISH_PROFILE_SQL = (
    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, dimensions, "
    "normalized, distance_metric, preprocessing_hash, active) "
    "VALUES (%(profile_id)s, %(tenant_id)s, 'BAAI/bge-m3', 'rev-0001', 1024, true, 'cosine', "
    "%(hash)s, true)"
)
_PUBLISH_JOB_SQL = (
    "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, kind, "
    "pipeline_fingerprint, run_key, status) VALUES (%(job_id)s, %(tenant_id)s, %(document_id)s, "
    "%(version_id)s, 'INDEX_VERSION', %(hash)s, %(run_key)s, 'SUCCEEDED')"
)
_PUBLISH_GENERATION_SQL = (
    "INSERT INTO index_generations (id, tenant_id, document_id, document_version_id, job_id, "
    "claim_generation, pipeline_fingerprint, embedding_profile_id, status) "
    "VALUES (%(gen_id)s, %(tenant_id)s, %(document_id)s, %(version_id)s, %(job_id)s, 1, "
    "%(hash)s, %(profile_id)s, 'BUILDING')"
)
_PUBLISH_READY_SQL = (
    "UPDATE index_generations SET status = 'READY', chunk_count = 0, ready_at = now() "
    "WHERE id = %(gen_id)s"
)
_PUBLISH_ACTIVATE_SQL = (
    "UPDATE document_versions SET active_index_generation_id = %(gen_id)s "
    "WHERE tenant_id = %(tenant_id)s AND id = %(version_id)s"
)


def publish_ready_generation(
    execute: Callable[[str, dict[str, Any]], object],
    *,
    tenant_id: str,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    activate: bool = True,
) -> uuid.UUID:
    """Create a READY generation (zero chunks) for the version; return its ID.

    `execute` runs one statement with named parameters. With activate=True the version's active
    pointer names the generation as well. The profile and job rows are created as needed.
    """
    params: dict[str, Any] = {
        "tenant_id": tenant_id,
        "document_id": document_id,
        "version_id": version_id,
        "profile_id": uuid.uuid4(),
        "job_id": uuid.uuid4(),
        "run_key": uuid.uuid4(),
        "gen_id": uuid.uuid4(),
        "hash": VALID_SHA,
    }
    execute(_PUBLISH_PROFILE_SQL, params)
    execute(_PUBLISH_JOB_SQL, params)
    execute(_PUBLISH_GENERATION_SQL, params)
    execute(_PUBLISH_READY_SQL, params)
    if activate:
        execute(_PUBLISH_ACTIVATE_SQL, params)
    gen_id: uuid.UUID = params["gen_id"]
    return gen_id


def count(conn: psycopg.Connection[Any], query: str, params: tuple[Any, ...] = ()) -> int:
    (value,) = conn.execute(query, params).fetchone()  # type: ignore[misc]
    return int(value)


# ---------------------------------------------------------------------------
# Alembic: empty -> head, single head, offline SQL
# ---------------------------------------------------------------------------


def test_empty_database_upgrades_to_single_head(
    empty_db: DatabaseTarget, run_alembic: RunAlembic
) -> None:
    upgrade = run_alembic(empty_db.migrator_sqlalchemy_url, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr

    heads = run_alembic(empty_db.migrator_sqlalchemy_url, "heads")
    assert heads.returncode == 0, heads.stderr
    head_lines = [line for line in heads.stdout.splitlines() if "(head)" in line]
    assert head_lines == [f"{HEAD_REVISION} (head)"], heads.stdout

    current = run_alembic(empty_db.migrator_sqlalchemy_url, "current")
    assert current.returncode == 0, current.stderr
    assert f"{HEAD_REVISION} (head)" in current.stdout, current.stdout

    with connect(empty_db.migrator_dsn) as conn:
        versions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
    assert versions == [HEAD_REVISION]


def test_concurrent_upgrades_serialize_on_advisory_lock(empty_db: DatabaseTarget) -> None:
    """Two `alembic upgrade head` processes on one fresh database both succeed, one head only.

    env.py holds a session advisory lock across the migration, so the second process waits and
    then finds the database already at head. Without the lock both would try to create the schema.
    """
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "DKMS_MIGRATION_DATABASE_URL": empty_db.migrator_sqlalchemy_url}
    command = [sys.executable, "-m", "alembic", "-c", str(repo_root / "alembic.ini")]
    procs = [
        subprocess.Popen(
            [*command, "upgrade", "head"],
            cwd=repo_root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    outputs = [proc.communicate(timeout=300) for proc in procs]
    for proc, (_, err) in zip(procs, outputs, strict=True):
        assert proc.returncode == 0, err

    heads = subprocess.run(
        [*command, "heads"], cwd=repo_root, env=env, capture_output=True, text=True, check=True
    )
    assert [line for line in heads.stdout.splitlines() if "(head)" in line] == [
        f"{HEAD_REVISION} (head)"
    ]
    with connect(empty_db.migrator_dsn) as conn:
        versions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
    assert versions == [HEAD_REVISION]


def test_offline_sql_matches_checked_in_file(run_alembic: RunAlembic) -> None:
    """`alembic upgrade head --sql` needs no server and emits the checked-in SQL verbatim."""
    result = run_alembic(
        with_driver("postgresql://offline:offline@127.0.0.1:1/offline"),
        "upgrade",
        "head",
        "--sql",
    )
    assert result.returncode == 0, result.stderr
    ddl = MIGRATION_SQL.read_text(encoding="utf-8")
    assert ddl in result.stdout, "offline SQL does not contain the checked-in migration file"
    for needle in (
        "CREATE TABLE documents",
        "CREATE TABLE document_versions",
        "CREATE TABLE document_references",
        "CREATE TABLE upload_operations",
        "CREATE TABLE audit_events",
        "fk_documents_current_version",
        "fk_documents_search_version",
    ):
        assert needle in result.stdout, needle


# ---------------------------------------------------------------------------
# Tenant-safe pointers (deferred composite FKs)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("pointer", ["current_version_id", "search_version_id"])
def test_cross_tenant_pointer_fails_at_commit(migrated_db: DatabaseTarget, pointer: str) -> None:
    tenant_a, tenant_b = tenant(), tenant()
    doc_a, _ = seeded_version(migrated_db, tenant_a)
    _, ver_b = seeded_version(migrated_db, tenant_b)
    with connect(migrated_db.migrator_dsn) as conn:
        conn.execute(
            f"UPDATE documents SET {pointer} = %s WHERE tenant_id = %s AND id = %s",
            (ver_b, tenant_a, doc_a),
        )
        with pytest.raises(ForeignKeyViolation):
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize("pointer", ["current_version_id", "search_version_id"])
def test_same_tenant_wrong_document_pointer_fails_at_commit(
    migrated_db: DatabaseTarget, pointer: str
) -> None:
    t = tenant()
    _, ver_1 = seeded_version(migrated_db, t)
    doc_2, _ = seeded_version(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        conn.execute(
            f"UPDATE documents SET {pointer} = %s WHERE tenant_id = %s AND id = %s",
            (ver_1, t, doc_2),
        )
        with pytest.raises(ForeignKeyViolation):
            conn.commit()
        conn.rollback()


def test_same_document_pointer_succeeds(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    doc, ver = seeded_version(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        publish_ready_generation(
            lambda sql_text, p: conn.execute(sql_text, p),
            tenant_id=t,
            document_id=doc,
            version_id=ver,
        )
        conn.execute(
            "UPDATE documents SET current_version_id = %s, search_version_id = %s "
            "WHERE tenant_id = %s AND id = %s",
            (ver, ver, t, doc),
        )
        conn.commit()


def test_null_pointers_are_allowed(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t, current_version_id=None, search_version_id=None)
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        assert count(conn, "SELECT count(*) FROM documents WHERE id = %s", (doc,)) == 1


def test_document_version_and_pointers_in_one_transaction(migrated_db: DatabaseTarget) -> None:
    """Deferred FKs: the pointer may reference a row inserted later in the same transaction."""
    t = tenant()
    doc_id = uuid.uuid4()
    ver_id = uuid.uuid4()
    with connect(migrated_db.migrator_dsn) as conn:
        insert_document(
            conn,
            tenant_id=t,
            document_id=doc_id,
            current_version_id=ver_id,
            search_version_id=ver_id,
        )
        insert_version(conn, tenant_id=t, document_id=doc_id, version_id=ver_id)
        publish_ready_generation(
            lambda sql_text, p: conn.execute(sql_text, p),
            tenant_id=t,
            document_id=doc_id,
            version_id=ver_id,
        )
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT current_version_id, search_version_id FROM documents WHERE id = %s", (doc_id,)
        ).fetchone()
    assert row == (ver_id, ver_id)


# ---------------------------------------------------------------------------
# Uniqueness
# ---------------------------------------------------------------------------


def test_duplicate_object_key_fails(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    key = f"originals/{uuid.uuid4()}"
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        insert_version(conn, tenant_id=t, document_id=doc, version_number=1, object_key=key)
        with pytest.raises(UniqueViolation):
            insert_version(conn, tenant_id=t, document_id=doc, version_number=2, object_key=key)
        conn.rollback()


# ---------------------------------------------------------------------------
# Immutable originals vs writable operational fields
# ---------------------------------------------------------------------------

IMMUTABLE_UPDATES: list[tuple[str, str]] = [
    ("id", "uuid"),
    ("tenant_id", "other"),
    ("document_id", "other_document"),
    ("version_number", "99"),
    ("object_key", "changed-key"),
    ("sha256", "'" + "b" * 64 + "'"),
    ("size_bytes", "999"),
    ("mime_type", "'text/plain'"),
    ("original_filename", "'other.pdf'"),
    ("created_by", "'mallory'"),
    ("created_at", "'2000-01-01T00:00:00+00:00'"),
]


@pytest.mark.parametrize(("column", "value"), IMMUTABLE_UPDATES, ids=lambda v: str(v))
def test_original_field_update_is_blocked_by_trigger(
    migrated_db: DatabaseTarget, column: str, value: str
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        other_doc = insert_document(conn, tenant_id=t)
        ver = insert_version(conn, tenant_id=t, document_id=doc)
        conn.commit()
        new_value: Any
        if value == "uuid":
            new_value = uuid.uuid4()
        elif value == "other":
            new_value = tenant()
        elif value == "other_document":
            new_value = other_doc
        elif value == "changed-key":
            new_value = f"changed/{uuid.uuid4()}"
        elif value.startswith("'"):
            new_value = value.strip("'")
        else:
            new_value = int(value)
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                f"UPDATE document_versions SET {column} = %s WHERE id = %s",  # noqa: S608
                (new_value, ver),
            )
            conn.commit()
        conn.rollback()


def test_operational_fields_remain_writable(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        ver = insert_version(conn, tenant_id=t, document_id=doc, index_status="QUEUED")
        generation = publish_ready_generation(
            lambda sql_text, p: conn.execute(sql_text, p),
            tenant_id=t,
            document_id=doc,
            version_id=ver,
            activate=False,
        )
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "UPDATE document_versions SET index_status = 'FAILED', "
            "active_index_generation_id = %s, error_code = 'PARSE_FAILED', "
            "error_summary = 'unreadable page' WHERE id = %s",
            (generation, ver),
        )
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        row = conn.execute(
            "SELECT index_status, active_index_generation_id, error_code, error_summary "
            "FROM document_versions WHERE id = %s",
            (ver,),
        ).fetchone()
    assert row == ("FAILED", generation, "PARSE_FAILED", "unreadable page")


# ---------------------------------------------------------------------------
# Append-only: DELETE and TRUNCATE
# ---------------------------------------------------------------------------


def test_delete_of_version_is_blocked(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    _, ver = seeded_version(migrated_db, t)
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="append-only"):
            conn.execute("DELETE FROM document_versions WHERE id = %s", (ver,))
        conn.rollback()


def test_delete_of_document_is_blocked(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="append-only"):
            conn.execute("DELETE FROM documents WHERE id = %s", (doc,))
        conn.rollback()


def test_delete_and_update_of_audit_event_are_blocked(migrated_db: DatabaseTarget) -> None:
    event_id = uuid.uuid4()
    with connect(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO audit_events (id, tenant_id, actor_user_id, request_id, action, outcome) "
            "VALUES (%s, %s, 'alice', 'req-1', 'DOCUMENT_CREATE', 'ALLOWED')",
            (event_id, tenant()),
        )
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="append-only"):
            conn.execute("DELETE FROM audit_events WHERE id = %s", (event_id,))
        conn.rollback()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="append-only"):
            conn.execute("UPDATE audit_events SET outcome = 'DENIED' WHERE id = %s", (event_id,))
        conn.rollback()


@pytest.mark.parametrize(
    ("table", "error"),
    [
        # documents and document_versions are referenced by foreign keys, so PostgreSQL refuses
        # TRUNCATE before any trigger runs. The append-only trigger is the second line of defence.
        ("documents", FeatureNotSupported),
        ("document_versions", FeatureNotSupported),
        # audit_events has no inbound foreign key: the statement trigger itself must refuse it.
        ("audit_events", IntegrityConstraintViolation),
    ],
)
def test_truncate_is_blocked(
    migrated_db: DatabaseTarget, table: str, error: type[Exception]
) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(error):
            conn.execute(f"TRUNCATE {table}")  # noqa: S608
        conn.rollback()


def test_append_only_and_guard_triggers_are_installed(migrated_db: DatabaseTarget) -> None:
    expected = {
        ("documents", "trg_documents_no_delete"),
        ("documents", "trg_documents_no_truncate"),
        ("document_versions", "trg_document_versions_guard_original"),
        ("document_versions", "trg_document_versions_no_delete"),
        ("document_versions", "trg_document_versions_no_truncate"),
        ("audit_events", "trg_audit_events_no_update"),
        ("audit_events", "trg_audit_events_no_delete"),
        ("audit_events", "trg_audit_events_no_truncate"),
        ("upload_operations", "trg_upload_operations_guard_keys"),
    }
    with connect(migrated_db.migrator_dsn) as conn:
        rows = conn.execute(
            "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal"
        ).fetchall()
    assert expected <= {(relname, tgname) for relname, tgname in rows}


def test_rollback_removes_inserted_source_metadata(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        insert_version(conn, tenant_id=t, document_id=doc)
        conn.rollback()
    with connect(migrated_db.migrator_dsn) as conn:
        assert count(conn, "SELECT count(*) FROM documents WHERE tenant_id = %s", (t,)) == 0
        assert count(conn, "SELECT count(*) FROM document_versions WHERE tenant_id = %s", (t,)) == 0


# ---------------------------------------------------------------------------
# Value bounds and enums (CHECK constraints)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_sha", "error"),
    [
        ("A" * 64, CheckViolation),
        ("a" * 63, CheckViolation),
        # char(64) rejects a 65-character value before CHECK runs (SQLSTATE 22001).
        ("a" * 65, StringDataRightTruncation),
        ("g" * 64, CheckViolation),
        ("0123456789abcdef" * 3 + "0123456789ABCDEF", CheckViolation),
    ],
    ids=["uppercase", "short", "long", "non-hex", "mixed-case"],
)
def test_bad_sha256_fails(
    migrated_db: DatabaseTarget, bad_sha: str, error: type[Exception]
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        with pytest.raises(error):
            insert_version(conn, tenant_id=t, document_id=doc, sha256=bad_sha)
            conn.commit()
        conn.rollback()


def test_non_positive_version_and_size_fail(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        conn.commit()
    for kwargs in ({"version_number": 0}, {"size_bytes": 0}):
        with connect(migrated_db.migrator_dsn) as conn:
            with pytest.raises(CheckViolation):
                insert_version(conn, tenant_id=t, document_id=doc, **kwargs)
                conn.commit()
            conn.rollback()


@pytest.mark.parametrize(
    "metadata",
    [
        json.dumps({"blob": "x" * 33_000}),
        json.dumps({f"k{i}": i for i in range(51)}),
        "[]",
        '"not-an-object"',
        "42",
    ],
    ids=["over-32k-db-backstop", "over-50-keys", "array", "string", "number"],
)
def test_metadata_bounds_fail(migrated_db: DatabaseTarget, metadata: str) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation):
            insert_document(conn, tenant_id=tenant(), metadata=metadata)
            conn.commit()
        conn.rollback()


def test_document_at_application_limit_inserts(migrated_db: DatabaseTarget) -> None:
    """16384 compact canonical bytes (the application bound) is far below the 32 KiB DB backstop.

    jsonb text output adds one space after each colon, so the stored text is longer than the
    compact form. The application bound must never produce a DB rejection.
    """
    value = "x" * (16384 - len('{"note":""}'))
    compact = json.dumps({"note": value}, sort_keys=True, separators=(",", ":"))
    assert len(compact.encode("utf-8")) == 16384
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=tenant(), metadata=compact)
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        assert count(conn, "SELECT count(*) FROM documents WHERE id = %s", (doc,)) == 1


def test_audit_metadata_at_application_limit_inserts(migrated_db: DatabaseTarget) -> None:
    value = "x" * (16384 - len('{"note":""}'))
    with connect(migrated_db.migrator_dsn) as conn:
        conn.execute(
            "INSERT INTO audit_events (id, tenant_id, actor_user_id, request_id, action, outcome, "
            "metadata) VALUES (%s, %s, 'alice', 'req-big', 'DOCUMENT_CREATE', 'ALLOWED', "
            "%s::jsonb)",
            (uuid.uuid4(), tenant(), json.dumps({"note": value})),
        )
        conn.commit()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("visibility", "PUBLIC"),
        ("lifecycle_status", "DELETED"),
        ("language", "fr"),
        ("title", ""),
        ("title", "t" * 513),
    ],
)
def test_invalid_document_values_fail(migrated_db: DatabaseTarget, field: str, value: str) -> None:
    kwargs: dict[str, Any] = {field: value}
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation):
            insert_document(conn, tenant_id=tenant(), **kwargs)
            conn.commit()
        conn.rollback()


def test_invalid_version_index_status_fails(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        with pytest.raises(CheckViolation):
            insert_version(conn, tenant_id=t, document_id=doc, index_status="DONE")
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize("name", ["permit.pdf/../x", "a\\b.pdf", ".", ".."])
def test_invalid_original_filename_fails(migrated_db: DatabaseTarget, name: str) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        doc = insert_document(conn, tenant_id=t)
        with pytest.raises(CheckViolation):
            insert_version(conn, tenant_id=t, document_id=doc, filename=name)
            conn.commit()
        conn.rollback()


def test_visibility_tenant_and_valid_languages_succeed(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.migrator_dsn) as conn:
        for language in ("en", "es", "und"):
            insert_document(conn, tenant_id=tenant(), visibility="TENANT", language=language)
        conn.commit()


# ---------------------------------------------------------------------------
# Upload reservations (idempotency) and audit
# ---------------------------------------------------------------------------


def insert_upload_operation(
    conn: psycopg.Connection[Any],
    *,
    tenant_id: str,
    actor: str = "alice",
    scope: str = "POST /v1/documents",
    key: str = "idem-1",
    status: str = "IN_PROGRESS",
) -> uuid.UUID:
    op_id = uuid.uuid4()
    lease = datetime.now(UTC) + timedelta(minutes=15)
    result_status = 202 if status == "COMMITTED" else None
    result_body = json.dumps({"document_id": str(uuid.uuid4())}) if status == "COMMITTED" else None
    conn.execute(
        """INSERT INTO upload_operations (id, tenant_id, actor_user_id, endpoint_scope,
               idempotency_key, request_hash, status, lease_until, document_id, version_id,
               object_key, result_status, result_body, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                   now() + interval '48 hours')""",
        (
            op_id,
            tenant_id,
            actor,
            scope,
            key,
            VALID_SHA,
            status,
            lease if status == "IN_PROGRESS" else None,
            uuid.uuid4(),
            uuid.uuid4(),
            f"originals/{uuid.uuid4()}",
            result_status,
            result_body,
        ),
    )
    return op_id


def test_duplicate_idempotency_key_fails_but_other_scopes_succeed(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        insert_upload_operation(conn, tenant_id=t)
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(UniqueViolation):
            insert_upload_operation(conn, tenant_id=t)
            conn.commit()
        conn.rollback()
    with connect(migrated_db.migrator_dsn) as conn:
        insert_upload_operation(conn, tenant_id=t, actor="bob")
        insert_upload_operation(conn, tenant_id=t, scope="POST /v1/documents/{id}/versions")
        insert_upload_operation(conn, tenant_id=tenant())
        conn.commit()


def test_committed_upload_requires_result_and_in_progress_requires_lease(
    migrated_db: DatabaseTarget,
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation):
            conn.execute(
                """INSERT INTO upload_operations (id, tenant_id, actor_user_id, endpoint_scope,
                       idempotency_key, request_hash, status, document_id, version_id, object_key,
                       expires_at)
                   VALUES (%s, %s, 'alice', 'POST /v1/documents', 'k-x', %s, 'COMMITTED',
                           %s, %s, %s, now() + interval '48 hours')""",
                (
                    uuid.uuid4(),
                    t,
                    VALID_SHA,
                    uuid.uuid4(),
                    uuid.uuid4(),
                    f"originals/{uuid.uuid4()}",
                ),
            )
            conn.commit()
        conn.rollback()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(CheckViolation):
            conn.execute(
                """INSERT INTO upload_operations (id, tenant_id, actor_user_id, endpoint_scope,
                       idempotency_key, request_hash, status, document_id, version_id, object_key,
                       expires_at)
                   VALUES (%s, %s, 'alice', 'POST /v1/documents', 'k-y', %s, 'IN_PROGRESS',
                           %s, %s, %s, now() + interval '48 hours')""",
                (
                    uuid.uuid4(),
                    t,
                    VALID_SHA,
                    uuid.uuid4(),
                    uuid.uuid4(),
                    f"originals/{uuid.uuid4()}",
                ),
            )
            conn.commit()
        conn.rollback()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("tenant_id", "other-tenant"),
        ("document_id", str(uuid.uuid4())),
        ("version_id", str(uuid.uuid4())),
        ("actor_user_id", "mallory"),
        ("endpoint_scope", "other-scope"),
        ("idempotency_key", "other-key"),
        ("request_hash", "b" * 64),
        ("object_key", "changed"),
    ],
)
def test_upload_identity_fields_are_immutable(
    migrated_db: DatabaseTarget, column: str, value: str
) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        op_id = insert_upload_operation(conn, tenant_id=t)
        conn.commit()
    with connect(migrated_db.migrator_dsn) as conn:
        with pytest.raises(IntegrityConstraintViolation, match="immutable"):
            conn.execute(
                f"UPDATE upload_operations SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, op_id),
            )
            conn.commit()
        conn.rollback()


# ---------------------------------------------------------------------------
# Runtime role (dkms_runtime): grants, no DDL, no deletes, no audit mutation
# ---------------------------------------------------------------------------


def test_runtime_role_is_not_privileged(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.runtime_dsn) as conn:
        row = conn.execute(
            "SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, rolcanlogin "
            "FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        conn.rollback()
    assert row == (False, False, False, False, True)


def test_runtime_cannot_create_tables(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("CREATE TABLE runtime_probe (id int)")
        conn.rollback()


def test_runtime_cannot_delete_documents_or_versions(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    doc, _ = seeded_version(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("DELETE FROM documents WHERE id = %s", (doc,))
        conn.rollback()
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("DELETE FROM document_versions WHERE document_id = %s", (doc,))
        conn.rollback()


@pytest.mark.parametrize(
    ("column", "value"),
    [("sha256", "c" * 64), ("object_key", "changed-by-runtime"), ("original_filename", "x.pdf")],
)
def test_runtime_cannot_update_original_version_fields(
    migrated_db: DatabaseTarget, column: str, value: str
) -> None:
    t = tenant()
    _, ver = seeded_version(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute(
                f"UPDATE document_versions SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, ver),
            )
            conn.commit()
        conn.rollback()


def test_runtime_can_update_operational_version_fields(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    _, ver = seeded_version(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE document_versions SET index_status = 'QUEUED', error_code = NULL WHERE id = %s",
            (ver,),
        )
        conn.commit()


def test_runtime_document_metadata_update_is_allowed(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    doc, _ = seeded_version(migrated_db, t)
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE documents SET title = 'Renamed', row_revision = row_revision + 1 WHERE id = %s",
            (doc,),
        )
        conn.commit()


@pytest.mark.parametrize("column", ["document_id", "version_id"])
def test_runtime_cannot_change_upload_allocations(migrated_db: DatabaseTarget, column: str) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        op_id = insert_upload_operation(conn, tenant_id=t)
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute(
                f"UPDATE upload_operations SET {column} = %s WHERE id = %s",  # noqa: S608
                (uuid.uuid4(), op_id),
            )
            conn.commit()
        conn.rollback()


def test_runtime_can_update_upload_lease_and_status(migrated_db: DatabaseTarget) -> None:
    t = tenant()
    with connect(migrated_db.migrator_dsn) as conn:
        op_id = insert_upload_operation(conn, tenant_id=t)
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "UPDATE upload_operations SET lease_until = now() + interval '5 minutes', "
            "updated_at = now() WHERE id = %s",
            (op_id,),
        )
        conn.commit()


def test_runtime_cannot_update_or_delete_audit_but_can_insert(migrated_db: DatabaseTarget) -> None:
    event_id = uuid.uuid4()
    with connect(migrated_db.runtime_dsn) as conn:
        conn.execute(
            "INSERT INTO audit_events (id, tenant_id, actor_user_id, request_id, action, outcome, "
            "metadata) VALUES (%s, %s, 'alice', 'req-2', 'DOCUMENT_CREATE', 'ALLOWED', "
            '\'{"k": "v"}\'::jsonb)',
            (event_id, tenant()),
        )
        conn.commit()
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("UPDATE audit_events SET outcome = 'DENIED' WHERE id = %s", (event_id,))
        conn.rollback()
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("DELETE FROM audit_events WHERE id = %s", (event_id,))
        conn.rollback()


def test_runtime_cannot_truncate(migrated_db: DatabaseTarget) -> None:
    with connect(migrated_db.runtime_dsn) as conn:
        with pytest.raises(InsufficientPrivilege):
            conn.execute("TRUNCATE document_versions")
        conn.rollback()


# ---------------------------------------------------------------------------
# ORM smoke: SQLAlchemy models through the runtime role
# ---------------------------------------------------------------------------


def test_orm_round_trip_as_runtime_role(migrated_db: DatabaseTarget) -> None:
    assert "metadata" in DocumentRow.__table__.c  # attribute metadata_json maps SQL "metadata"
    engine = create_engine(with_driver(migrated_db.runtime_dsn))
    t = tenant()
    doc_id, ver_id, event_id, op_id = (uuid.uuid4() for _ in range(4))
    metadata = {"project": "Oak St", "tags": ["permit", "es"], "count": 2}
    try:
        with Session(engine) as session, session.begin():
            session.add(
                DocumentRow(
                    id=doc_id,
                    tenant_id=t,
                    owner_user_id="alice",
                    title="Permit application",
                    language="es",
                    metadata_json=metadata,
                    created_by="alice",
                    current_version_id=ver_id,
                    search_version_id=ver_id,
                )
            )
            session.flush()
            session.add(
                DocumentVersionRow(
                    id=ver_id,
                    tenant_id=t,
                    document_id=doc_id,
                    version_number=1,
                    object_key=f"originals/{uuid.uuid4()}",
                    sha256=VALID_SHA,
                    size_bytes=2048,
                    mime_type="application/pdf",
                    original_filename="solicitud.pdf",
                    index_status="QUEUED",
                    created_by="alice",
                )
            )
            session.flush()
            # The runtime role publishes a READY generation for the version before the pointers.
            publish_ready_generation(
                lambda sql_text, p: session.connection().exec_driver_sql(sql_text, p),
                tenant_id=t,
                document_id=doc_id,
                version_id=ver_id,
            )
            session.add(
                AuditEventRow(
                    id=event_id,
                    tenant_id=t,
                    document_id=doc_id,
                    actor_user_id="alice",
                    request_id="req-orm",
                    action="DOCUMENT_CREATE",
                    outcome="ALLOWED",
                    metadata_json={"source": "orm"},
                )
            )
            session.add(
                UploadOperationRow(
                    id=op_id,
                    tenant_id=t,
                    actor_user_id="alice",
                    endpoint_scope="POST /v1/documents",
                    idempotency_key="orm-1",
                    request_hash=VALID_SHA,
                    status="IN_PROGRESS",
                    lease_until=datetime.now(UTC) + timedelta(minutes=15),
                    document_id=doc_id,
                    version_id=ver_id,
                    object_key=f"originals/{uuid.uuid4()}",
                    expires_at=datetime.now(UTC) + timedelta(hours=48),
                )
            )
        with Session(engine) as session:
            loaded = session.scalars(select(DocumentRow).where(DocumentRow.id == doc_id)).one()
            assert loaded.metadata_json == metadata
            assert loaded.current_version_id == ver_id
            audit = session.scalars(select(AuditEventRow).where(AuditEventRow.id == event_id)).one()
            assert audit.metadata_json == {"source": "orm"}
    finally:
        engine.dispose()
