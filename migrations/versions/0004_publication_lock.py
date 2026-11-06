"""Serialize the publication pointer checks on the version (write skew fix).

Revision ID: 0004_publication_lock
Revises: 0003_index_pipeline
Create Date: 2026-11-06

Replaces the three deferred trigger functions of 0003 (CREATE OR REPLACE, same names, so the
triggers are unchanged). Each takes a transaction-scoped advisory lock keyed on the version first.
The SQL lives in migrations/sql/0004_publication_lock.sql. Both files are pinned in
migrations/checksums.json. Forward-only: see docs/adr/003-migrations.md.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0004_publication_lock"
down_revision: str | None = "0003_index_pipeline"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0004_publication_lock.sql"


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
    raise NotImplementedError(
        "0004_publication_lock is forward-only. Recover with a tested backup/restore or a forward "
        "fix; never drop originals to make a downgrade pass (docs/adr/003-migrations.md)."
    )
