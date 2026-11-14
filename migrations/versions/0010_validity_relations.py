"""Legal validity columns and document_relations (S11-015a, DKMS-015).

Revision ID: 0010_validity_relations
Revises: 0009_generation_lexical_fp
Create Date: 2026-11-14

The DDL, CHECK constraints, index and runtime grants live in the checked-in file
migrations/sql/0010_validity_relations.sql, which is read by a path relative to this file. Both
files are pinned in migrations/checksums.json.

What this revision does NOT do (recorded in docs/adr/014-stage11-as-built-mapping.md, addendum for
S11-015a):
  - No backfill. Existing documents keep valid_from and valid_to NULL, which means "validity not
    recorded".
  - No trigger. valid_from and valid_to are guarded by the column grant only (dkms_runtime
    gets UPDATE on exactly these two columns). No other documents grant changes.
  - No change to search, read predicates, API schemas or OpenAPI. Those are later S11-015
    sub-tickets.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6). The downgrade never refuses,
but it LOSES DATA. It drops the document_relations table, so every relation row is deleted, and
it drops the documents.valid_from and documents.valid_to columns, so every stored validity date
is deleted. Both are user-entered legal metadata, not originals, and no original, document
version, chunk, generation or job depends on them. The loss is accepted by decision (ADR-014,
S11-015a addendum). A later upgrade starts with empty relations and NULL validity dates. The
downgrade never touches original objects, document rows other than the two dropped columns,
document versions, or any other table.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0010_validity_relations"
down_revision: str | None = "0009_generation_lexical_fp"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0010_validity_relations.sql"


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
    # Drops only what upgrade() created. Dropping the table removes its indexes and constraints.
    # The column grant is revoked before the columns are dropped, and the range CHECK is dropped
    # explicitly before its columns. No CASCADE is used, so nothing else can be dropped by accident.
    # This deletes every relation row and every validity date (see the module docstring).
    op.execute("DROP TABLE document_relations")
    op.execute("REVOKE UPDATE (valid_from, valid_to) ON documents FROM dkms_runtime")
    op.execute("ALTER TABLE documents DROP CONSTRAINT ck_documents_valid_range")
    op.execute("ALTER TABLE documents DROP COLUMN valid_to")
    op.execute("ALTER TABLE documents DROP COLUMN valid_from")
