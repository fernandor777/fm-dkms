-- =============================================================================
-- 0011_purge_readiness (S11-016b, design v0.3.0 section 1 "Stage 1.1 Purge readiness" and section
-- 5.5, ADR-014 addendum S11-016b). Columns and read exclusion only. Purge execution is Stage 2.
--
-- Reversible. This file is executed by migrations/versions/0011_purge_readiness.py. Its downgrade
-- drops the two documents columns (and the CHECK on the first). It never refuses. It LOSES data:
-- every purge_state value and every legal_hold value is deleted with its column. Nothing in Stage
-- 1.1 sets either column, so the loss is empty in a Stage 1.1 database. Once a purge_state value
-- exists, a downgrade would make the purged document readable again. Do not downgrade after a
-- Stage 2 purge has started (docs/adr/014-stage11-as-built-mapping.md, S11-016b addendum).
-- Originals, document versions, document rows (other than these two columns), chunks, generations
-- and jobs are not touched.
--
-- Changes to documents:
--   purge_state text NULL, with ck_documents_purge_state: NULL, 'PURGE_REQUESTED' or 'PURGED'.
--     ADD COLUMN without a default: no rewrite, every existing row keeps NULL ("not purged").
--     Nothing sets it in Stage 1.1. The read predicates in dkms.adapters.db.scope exclude every row
--     where it is not NULL, for every caller, including the owner and a same-tenant admin.
--   legal_hold boolean NOT NULL DEFAULT false. A constant default: PostgreSQL 11 and later store it
--     as a fast default, so the table is not rewritten and every existing row reads false. Stored
--     only: no read predicate, no API and no write path reads it in Stage 1.1.
--
-- Privileges. No grant and no trigger changes. dkms_runtime has SELECT and INSERT on documents at
-- table level (0001), so it can read both columns. It has NO UPDATE on either column: the 0001 and
-- 0010 column grants are unchanged. A Stage 2 purge will grant the write deliberately.
--
-- No index. Every read path tests purge_state IS NULL, which a partial index on IS NOT NULL cannot
-- serve, and the predicates are applied to primary-key lookups that already exist.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline (--sql)
-- emits it verbatim. Keep percent signs and colons out of this file.
-- =============================================================================

ALTER TABLE documents
  ADD COLUMN purge_state text NULL,
  ADD COLUMN legal_hold boolean NOT NULL DEFAULT false;

ALTER TABLE documents
  ADD CONSTRAINT ck_documents_purge_state
  CHECK (purge_state IS NULL OR purge_state IN ('PURGE_REQUESTED', 'PURGED'));
