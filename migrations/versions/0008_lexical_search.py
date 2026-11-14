"""Lexical search: unaccent and pg_trgm, dkms text search configurations, search_vector_simple,
chunk_identifiers and the REFRESH_LEXICAL job kind (S11-014a).

Revision ID: 0008_lexical_search
Revises: 0007_collection_visibility
Create Date: 2026-11-14

The DDL, configurations, triggers and runtime grants live in the checked-in file
migrations/sql/0008_lexical_search.sql, which is read by a path relative to this
file. Both files are pinned in migrations/checksums.json.

What this revision does NOT do (recorded in docs/adr/014-stage11-as-built-mapping.md,
addendum for S11-014a):
  - chunks.search_vector_simple stays NULLABLE. Chunks are immutable
    (trg_chunks_no_update), so the existing rows cannot be backfilled here. The
    backfill is a new generation copy in S11-014e. NOT NULL is deferred and may be
    enforced only for new generations by the application.
  - The GIN index is a plain CREATE INDEX, not CONCURRENTLY. The migration runs in
    one transaction, and an autocommit block would commit the DDL before it. See the
    header of the SQL file.

Reversible (docs/adr/014-stage11-as-built-mapping.md, decision 6). The downgrade
refuses (raises) while any processing_jobs row has kind REFRESH_LEXICAL, because the
0003 CHECK cannot represent it. Nothing is altered when it refuses. When it
proceeds, it drops only derived data: the chunk_identifiers table, the
chunks.search_vector_simple column with its index, and the dkms_es, dkms_en and
dkms_simple text search configurations. It restores the two-kind CHECK on
processing_jobs. It never drops the unaccent or pg_trgm extensions, and never
touches documents, document versions, original objects, extractions, index
generations or existing chunk rows.
"""

from pathlib import Path

from alembic import context, op

revision: str = "0008_lexical_search"
down_revision: str | None = "0007_collection_visibility"
branch_labels: str | None = None
depends_on: str | None = None

# migrations/versions/<this file> -> parents[1] is migrations/.
SQL_PATH: Path = Path(__file__).resolve().parents[1] / "sql" / "0008_lexical_search.sql"

# Raised before any change when a REFRESH_LEXICAL job exists. Plain SQL only: no colons and no
# percent signs, because op.execute() passes the text through SQLAlchemy text().
_REFUSE_REFRESH_LEXICAL_JOBS = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM processing_jobs WHERE kind = 'REFRESH_LEXICAL') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'cannot downgrade 0008 while REFRESH_LEXICAL jobs exist',
      DETAIL =
        'processing_jobs rows with kind REFRESH_LEXICAL must be resolved first; '
        || 'the downgrade does not change job data',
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
    # Lock first, so no REFRESH_LEXICAL row can appear between the check and the CHECK re-add. The
    # check raises before any change when such a row exists.
    op.execute("LOCK TABLE processing_jobs IN SHARE ROW EXCLUSIVE MODE")
    op.execute(_REFUSE_REFRESH_LEXICAL_JOBS)
    # Drops only what upgrade() created. No CASCADE is used, so nothing else can be dropped by
    # accident. DROP TABLE takes the table's triggers, indexes, constraints and grants with it.
    op.execute("DROP TABLE chunk_identifiers")
    op.execute("DROP FUNCTION dkms_require_building_chunk_identifier()")
    op.execute("DROP FUNCTION dkms_guard_chunk_identifier_delete()")
    op.execute("DROP INDEX ix_chunks_search_vector_simple")
    op.execute("ALTER TABLE chunks DROP COLUMN search_vector_simple")
    op.execute("ALTER TABLE processing_jobs DROP CONSTRAINT ck_processing_jobs_kind")
    op.execute(
        "ALTER TABLE processing_jobs ADD CONSTRAINT ck_processing_jobs_kind "
        "CHECK (kind IN ('INDEX_VERSION', 'REINDEX_VERSION'))"
    )
    op.execute("DROP TEXT SEARCH CONFIGURATION dkms_simple")
    op.execute("DROP TEXT SEARCH CONFIGURATION dkms_en")
    op.execute("DROP TEXT SEARCH CONFIGURATION dkms_es")
    # unaccent and pg_trgm are deliberately left installed.
