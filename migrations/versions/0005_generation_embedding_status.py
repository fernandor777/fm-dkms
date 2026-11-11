"""Per-generation embedding coverage, backfilled from READY generations (S11-012b).

Revision ID: 0005_generation_embedding_status
Revises: 0004_publication_lock
Create Date: 2026-11-10

The DDL, constraints, triggers, backfill and runtime grants live in the checked-in file
migrations/sql/0005_generation_embedding_status.sql, which is read by a path relative to this
file. Both files are pinned in migrations/checksums.json.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6). ADR-003 forward-only applies to
0001-0004 only. The downgrade drops only generation_embedding_status and its trigger functions. It
never touches index_generations, chunks, chunk_embeddings, document_versions, processing_jobs or
any original object.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0005_generation_embedding_status"
down_revision: str | None = "0004_publication_lock"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = (
    Path(__file__).resolve().parents[1] / "sql" / "0005_generation_embedding_status.sql"
)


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
    # Drops only what upgrade() created. The table's constraints, indexes, triggers and grants go
    # with it. DROP TABLE without CASCADE refuses if anything else depends on the table, so no
    # other object can be dropped by accident. The trigger functions are dropped after the table.
    op.execute("DROP TABLE generation_embedding_status")
    op.execute("DROP FUNCTION dkms_require_generation_profile_for_status()")
    op.execute("DROP FUNCTION dkms_guard_generation_embedding_status_update()")
    op.execute("DROP FUNCTION dkms_guard_generation_embedding_status_delete()")
