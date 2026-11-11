"""Collection TENANT visibility: CHECK, identity guard, index and runtime grant (S11-011a).

Revision ID: 0007_collection_visibility
Revises: 0006_upload_idempotency
Create Date: 2026-11-10

The DDL, verification and runtime grant live in the checked-in file
migrations/sql/0007_collection_visibility.sql, which is read by a path relative to this
file. Both files are pinned in migrations/checksums.json.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6). The downgrade refuses (raises)
while any collection has visibility TENANT, because the 0002 CHECK cannot represent it. Nothing is
altered when it refuses, and no row is changed to make it pass; the operator must make those
collections PRIVATE first. The downgrade never touches documents, document versions, original
objects or collection_documents.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0007_collection_visibility"
down_revision: str | None = "0006_upload_idempotency"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0007_collection_visibility.sql"

# Raised before any change when a TENANT collection exists. Plain SQL only: no colons and no
# percent signs, because op.execute() passes the text through SQLAlchemy text().
_REFUSE_TENANT_COLLECTIONS = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM collections WHERE visibility = 'TENANT') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'cannot downgrade 0007 while collections with visibility TENANT exist',
      DETAIL =
        'make those collections PRIVATE first; the downgrade does not change collection data',
      ERRCODE = 'feature_not_supported';
  END IF;
END
$$
"""

# The 0002 identity guard, verbatim (its body is restored on downgrade).
_RESTORE_0002_GUARD = """
CREATE OR REPLACE FUNCTION dkms_guard_collection_identity()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR NEW.parent_id IS DISTINCT FROM OLD.parent_id
     OR NEW.visibility IS DISTINCT FROM OLD.visibility THEN
    RAISE EXCEPTION USING
      MESSAGE =
        'collections identity, ownership, visibility and hierarchy fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;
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
    # Refuse first, under a lock so no TENANT row can appear before the CHECK is re-added.
    op.execute("LOCK TABLE collections IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_TENANT_COLLECTIONS)
    # Drops and restores only what upgrade() changed. No CASCADE is used.
    op.execute("DROP INDEX ix_collections_tenant_visibility_listing")
    op.execute("ALTER TABLE collections DROP CONSTRAINT ck_collections_visibility")
    op.execute(
        "ALTER TABLE collections ADD CONSTRAINT ck_collections_visibility "
        "CHECK (visibility = 'PRIVATE')"
    )
    op.execute(_RESTORE_0002_GUARD)
    op.execute("REVOKE UPDATE (visibility) ON collections FROM dkms_runtime")
