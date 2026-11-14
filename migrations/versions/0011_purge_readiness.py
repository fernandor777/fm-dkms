"""Purge readiness columns on documents (S11-016b, design v0.3.0 Stage 1.1 "Purge readiness").

Revision ID: 0011_purge_readiness
Revises: 0010_validity_relations
Create Date: 2026-11-14

The DDL and the CHECK constraint live in the checked-in file
migrations/sql/0011_purge_readiness.sql, which is read by a path relative to this file. Both
files are pinned in migrations/checksums.json.

What this revision does NOT do (recorded in docs/adr/014-stage11-as-built-mapping.md, addendum for
S11-016b):
  - No backfill. Existing documents keep purge_state NULL ("not purged") and legal_hold false.
  - No grant and no trigger. dkms_runtime has no UPDATE on either column, and nothing sets them
    in Stage 1.1. Purge execution, the tombstone and the Stage 2 grant are out of scope (ADR-015).
  - No index. The read predicates test purge_state IS NULL on rows already reached by key.
  - legal_hold has no read effect. It is stored only.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6). The downgrade never refuses, but
it LOSES DATA. It drops the documents.purge_state column and its CHECK, and the documents.legal_hold
column, so every stored purge_state and legal_hold value is deleted. Nothing in Stage 1.1 writes
them, so a Stage 1.1 database loses nothing. After a Stage 2 purge has set purge_state, a downgrade
would make the purged document readable again and is not a rollback option. The downgrade never
touches original objects, document rows other than these two columns, versions, chunks, generations,
relations or any other table.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0011_purge_readiness"
down_revision: str | None = "0010_validity_relations"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0011_purge_readiness.sql"


def _script_text() -> str:
    """The checked-in script without its final ';' (Alembic appends one when it executes text)."""
    text = SQL_PATH.read_text(encoding="utf-8").rstrip()
    return text.removesuffix(";")


def upgrade() -> None:
    script = _script_text()
    if context.is_offline_mode():
        # `alembic upgrade head --sql`: emit the script text verbatim (no connection exists).
        op.execute(script)
    else:
        # Online: run the multi-statement script through the DBAPI with no bind parameters.
        op.get_bind().exec_driver_sql(script)


def downgrade() -> None:
    # Drops only what upgrade() created. The CHECK is dropped explicitly before its column. No
    # CASCADE is used, so nothing else can be dropped by accident. This deletes every purge_state
    # and legal_hold value (see the module docstring).
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_purge_state")
    op.execute("ALTER TABLE documents DROP COLUMN legal_hold")
    op.execute("ALTER TABLE documents DROP COLUMN purge_state")
