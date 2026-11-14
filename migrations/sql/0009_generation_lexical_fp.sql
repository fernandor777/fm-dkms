-- =============================================================================
-- 0009_generation_lexical_fp (S11-014e1, ADR-014 decision 6 and the S11-014e addendum).
--
-- Reversible. This file is executed by migrations/versions/0009_generation_lexical_fp.py. Its
-- downgrade drops only what this file creates: the trigger, its trigger function, the CHECK
-- constraint and the column. No original, document, document version, processing job, extraction,
-- chunk, chunk embedding or other index generation row is changed, and nothing is refused.
--
-- Purpose. Each index generation records the lexical identity it was built with: the SHA-256 of the
-- canonical JSON of the 'lexical' block of pipeline_identity (application/pipeline.py,
-- compute_lexical_fingerprint). The REFRESH_LEXICAL backfill (S11-014e) finds READY generations whose
-- value is NULL or differs from the current identity, and rebuilds their lexical artifacts.
--
-- Changes:
--   index_generations.lexical_fingerprint char(64) NULL, with CHECK ck_index_generations_lexical_fingerprint
--     (NULL, or 64 lower-case hexadecimal characters). ADD COLUMN has no default, so the table is not
--     rewritten. Every existing row keeps NULL: it was built before this column existed, so its lexical
--     identity is unknown and it is stale by definition. NULL is never treated as current.
--   Immutability. trg_index_generations_guard_lexical_fingerprint refuses any change of the column, in
--     every status and for every role that does not disable triggers (the migrator included). The value
--     is written once, by the INSERT that creates the BUILDING generation. The 0003 guard already refuses
--     every UPDATE of a READY or FAILED row. This trigger also covers BUILDING rows. It is a new function:
--     dkms_guard_index_generation_update (0003) is not edited.
--   Runtime privileges are not changed. dkms_runtime keeps the table-level SELECT and INSERT from 0003,
--     so its INSERT covers the new column. Its UPDATE grant is column-level (status, chunk_count,
--     ready_at), so it cannot UPDATE lexical_fingerprint. A new column gets no grant of its own.
--   No index. The backfill reads READY generations per tenant. uq_index_generations_tenant_id (tenant_id,
--     id) from 0003 already serves that access path, and no other query needs an index on the column.
--
-- Naming: ck_ / trg_ / fn names follow the conventions of 0003 and 0008.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline (--sql)
-- emits it verbatim, so keep colons and percent signs out of this file.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Column and CHECK. Nullable, no default, so existing rows stay NULL and no rewrite happens.
-- -----------------------------------------------------------------------------
ALTER TABLE index_generations ADD COLUMN lexical_fingerprint char(64) NULL;

ALTER TABLE index_generations ADD CONSTRAINT ck_index_generations_lexical_fingerprint
  CHECK (lexical_fingerprint IS NULL OR lexical_fingerprint ~ '^[0-9a-f]{64}$');

-- -----------------------------------------------------------------------------
-- Immutability. Fires only when the column is named in an UPDATE, and refuses any change of its
-- value. The comparison is IS DISTINCT FROM, so re-writing the same value is allowed.
-- -----------------------------------------------------------------------------
CREATE FUNCTION dkms_guard_index_generation_lexical_fingerprint()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.lexical_fingerprint IS DISTINCT FROM OLD.lexical_fingerprint THEN
    RAISE EXCEPTION USING
      MESSAGE = 'index_generations lexical_fingerprint is immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

CREATE TRIGGER trg_index_generations_guard_lexical_fingerprint
  BEFORE UPDATE OF lexical_fingerprint ON index_generations
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_index_generation_lexical_fingerprint();
