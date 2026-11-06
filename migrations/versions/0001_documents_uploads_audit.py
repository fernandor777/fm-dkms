"""documents, document_versions, document_references, upload_operations, audit_events (MVP-006).

Revision ID: 0001_documents_uploads_audit
Revises:
Create Date: 2026-11-05

The DDL, constraints, triggers and runtime grants live in the checked-in file
migrations/sql/0001_documents_uploads_audit.sql, which is read by a path relative to this
file. Both files are pinned in migrations/checksums.json. Forward-only: see
docs/adr/003-migrations.md.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0001_documents_uploads_audit"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0001_documents_uploads_audit.sql"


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
        # SQLAlchemy text() is deliberately bypassed, so its bind-parameter parsing never sees
        # the script (it does not treat colon-letter sequences in comments or literals as binds).
        op.get_bind().exec_driver_sql(script)


def downgrade() -> None:
    raise NotImplementedError(
        "0001_documents_uploads_audit is forward-only. Recover with a tested backup/restore "
        "or a forward fix; never drop originals to make a downgrade pass "
        "(docs/adr/003-migrations.md)."
    )
