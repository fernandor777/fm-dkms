"""Generation lexical identity: index_generations.lexical_fingerprint (S11-014e1).

Revision ID: 0009_generation_lexical_fp
Revises: 0008_lexical_search
Create Date: 2026-11-14

The DDL, CHECK constraint, immutability trigger and its function live in the checked-in file
migrations/sql/0009_generation_lexical_fp.sql, which is read by a path relative to this file. Both
files are pinned in migrations/checksums.json.

What this revision does NOT do (recorded in docs/adr/014-stage11-as-built-mapping.md, addendum for
S11-014e1):
  - No backfill. Existing generations keep NULL, which means "lexical identity unknown, stale". The
    REFRESH_LEXICAL job (S11-014e) rebuilds them with a new generation copy.
  - No grant change. dkms_runtime keeps INSERT (table-level, from 0003) and has no UPDATE on
    the column.
  - No index. See the header of the SQL file.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6). The downgrade never refuses. It
drops the column, so the lexical identity values are lost. That is safe: the values are derived
metadata about how a generation was built, no original, chunk, embedding, job or READY state depends
on them, and a NULL value is treated as stale. A later upgrade therefore sees every generation as
stale and rebuilds it. The downgrade drops only the trigger, its function, the CHECK constraint and
the column. It never touches index_generations rows or any other table.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0009_generation_lexical_fp"
down_revision: str | None = "0008_lexical_search"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0009_generation_lexical_fp.sql"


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
    # Drops only what upgrade() created. The trigger is dropped before its function. The column
    # drop removes the CHECK constraint with it; the constraint is dropped first, explicitly.
    # No CASCADE is used, so nothing else can be dropped by accident.
    op.execute("DROP TRIGGER trg_index_generations_guard_lexical_fingerprint ON index_generations")
    op.execute("DROP FUNCTION dkms_guard_index_generation_lexical_fingerprint()")
    op.execute(
        "ALTER TABLE index_generations DROP CONSTRAINT ck_index_generations_lexical_fingerprint"
    )
    op.execute("ALTER TABLE index_generations DROP COLUMN lexical_fingerprint")
