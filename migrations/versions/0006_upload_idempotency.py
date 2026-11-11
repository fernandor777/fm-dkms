"""Upload idempotency: key epochs, body digests and expiry on upload_operations (S11-013c).

Revision ID: 0006_upload_idempotency
Revises: 0005_generation_embedding_status
Create Date: 2026-11-10

The DDL and the backfill live in the checked-in file migrations/sql/0006_upload_idempotency.sql,
which is read by a path relative to this file. Both files are pinned in migrations/checksums.json.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6), with one refusal: the downgrade
raises when upload_operations holds a superseded key epoch (key_epoch > 1). The 0005 unique key
cannot represent two rows for one key, and deleting those ledger rows would destroy audit
history, so the operator must decide. The check runs before any change; nothing is altered when it
refuses. The downgrade never touches originals, documents, document versions or audit rows.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0006_upload_idempotency"
down_revision: str | None = "0005_generation_embedding_status"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0006_upload_idempotency.sql"

# Raised before any DDL when superseded key epochs exist. Plain SQL only: no colons and no
# percent signs, because op.execute() passes the text through SQLAlchemy text().
_REFUSE_SUPERSEDED_EPOCHS = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM upload_operations WHERE key_epoch > 1) THEN
    RAISE EXCEPTION USING
      MESSAGE = 'cannot downgrade 0006 while superseded key epochs exist',
      DETAIL = 'upload_operations rows with key_epoch greater than 1 must be resolved first',
      ERRCODE = 'feature_not_supported';
  END IF;
END
$$
"""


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
    # Refuse first: a DO block raises, which aborts the migration transaction before any change.
    op.execute(_REFUSE_SUPERSEDED_EPOCHS)
    # Drops only what upgrade() created. Dropping a column also drops its CHECK constraint. No
    # CASCADE is used, so nothing else can be dropped by accident.
    op.execute("DROP INDEX ix_upload_operations_expires_at")
    op.execute("ALTER TABLE upload_operations DROP CONSTRAINT uq_upload_operations_idempotency")
    op.execute(
        "ALTER TABLE upload_operations ADD CONSTRAINT uq_upload_operations_idempotency "
        "UNIQUE (tenant_id, actor_user_id, endpoint_scope, idempotency_key)"
    )
    op.execute("ALTER TABLE upload_operations DROP COLUMN key_epoch")
    op.execute("ALTER TABLE upload_operations DROP COLUMN expires_at")
    op.execute("ALTER TABLE upload_operations DROP COLUMN request_body_sha256")
    op.execute("ALTER TABLE upload_operations DROP COLUMN content_sha256")
