-- =============================================================================
-- 0005_generation_embedding_status (S11-012b, ADR-014 decisions 2 and 6).
--
-- Reversible. This file is executed by migrations/versions/0005_generation_embedding_status.py.
-- Its downgrade drops only generation_embedding_status and its own trigger functions. It never
-- touches index_generations, chunks, chunk_embeddings, document_versions, processing_jobs or any
-- original object. Migrations 0001-0004 stay forward-only (docs/adr/003-migrations.md).
--
-- Table generation_embedding_status: one row per (index generation, embedding profile) that
-- records how many chunk embeddings the generation has for that profile. A generation has exactly
-- one immutable profile today (ADR-014 decision 2), so a row must use the generation's own profile.
--
-- Backfill: every READY generation gets one COMPLETE row for its own profile. The backfill first
-- aborts if any READY generation lacks one chunk embedding per chunk for its own profile.
-- BUILDING and FAILED generations get no row.
--
-- Roles: this script runs as the schema owner/migrator. dkms_runtime receives SELECT and INSERT,
-- and UPDATE of the status fields only. It has no DELETE and no TRUNCATE.
--
-- Conventions: pk_ / ck_ / fk_ / ix_ / trg_ names; every row carries tenant_id.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline
-- (--sql) emits it verbatim. Keep percent signs and colons out of this file.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- generation_embedding_status (ADR-014 decision 2). Written by the backfill below and by the
-- publication service (S11-012c). COMPLETE and FAILED are terminal.
-- -----------------------------------------------------------------------------
CREATE TABLE generation_embedding_status (
  tenant_id text NOT NULL,
  index_generation_id uuid NOT NULL,
  embedding_profile_id uuid NOT NULL,
  state text NOT NULL,
  embedding_count integer NOT NULL,
  completed_at timestamptz NULL,
  CONSTRAINT pk_generation_embedding_status
    PRIMARY KEY (index_generation_id, embedding_profile_id),
  CONSTRAINT fk_generation_embedding_status_generation
    FOREIGN KEY (tenant_id, index_generation_id)
    REFERENCES index_generations (tenant_id, id),
  CONSTRAINT fk_generation_embedding_status_profile
    FOREIGN KEY (tenant_id, embedding_profile_id)
    REFERENCES embedding_profiles (tenant_id, id),
  CONSTRAINT ck_generation_embedding_status_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_generation_embedding_status_state
    CHECK (state IN ('BUILDING', 'COMPLETE', 'FAILED')),
  CONSTRAINT ck_generation_embedding_status_embedding_count
    CHECK (embedding_count >= 0),
  CONSTRAINT ck_generation_embedding_status_completed_at
    CHECK (state <> 'COMPLETE' OR completed_at IS NOT NULL)
);

-- Coverage and cutover queries (design 8.4): by tenant and profile, then by state.
CREATE INDEX ix_generation_embedding_status_profile
  ON generation_embedding_status (tenant_id, embedding_profile_id, state);

-- Insert: the profile must be the generation's own profile. A missing generation is left to
-- fk_generation_embedding_status_generation.
CREATE FUNCTION dkms_require_generation_profile_for_status()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_profile uuid;
BEGIN
  SELECT g.embedding_profile_id INTO gen_profile
  FROM index_generations g
  WHERE g.tenant_id = NEW.tenant_id AND g.id = NEW.index_generation_id;
  IF FOUND AND gen_profile IS DISTINCT FROM NEW.embedding_profile_id THEN
    RAISE EXCEPTION USING
      MESSAGE = 'generation_embedding_status profile must equal the index generation embedding profile',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Update: lineage is immutable, and COMPLETE and FAILED are terminal (as READY and FAILED are for
-- index_generations). The only legal change is BUILDING to COMPLETE or BUILDING to FAILED, with
-- the count and completion time.
CREATE FUNCTION dkms_guard_generation_embedding_status_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.index_generation_id IS DISTINCT FROM OLD.index_generation_id
     OR NEW.embedding_profile_id IS DISTINCT FROM OLD.embedding_profile_id THEN
    RAISE EXCEPTION USING
      MESSAGE = 'generation_embedding_status lineage fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF OLD.state IN ('COMPLETE', 'FAILED') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'generation_embedding_status in state ' || OLD.state || ' is terminal',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Delete: a COMPLETE row cannot be removed, because the cutover gate reads it. BUILDING and
-- FAILED rows may be cleaned up.
CREATE FUNCTION dkms_guard_generation_embedding_status_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF OLD.state = 'COMPLETE' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'a COMPLETE generation_embedding_status row cannot be deleted',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END;
$$;

CREATE TRIGGER trg_generation_embedding_status_require_profile
  BEFORE INSERT ON generation_embedding_status
  FOR EACH ROW EXECUTE FUNCTION dkms_require_generation_profile_for_status();

CREATE TRIGGER trg_generation_embedding_status_guard_update
  BEFORE UPDATE ON generation_embedding_status
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_generation_embedding_status_update();

CREATE TRIGGER trg_generation_embedding_status_guard_delete
  BEFORE DELETE ON generation_embedding_status
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_generation_embedding_status_delete();

CREATE TRIGGER trg_generation_embedding_status_no_truncate
  BEFORE TRUNCATE ON generation_embedding_status
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- Backfill (ADR-014 decision 2). Lock the tables the check reads, so no staging or publication
-- transaction changes them between the check and the insert. The lock ends at COMMIT.
-- -----------------------------------------------------------------------------
LOCK TABLE index_generations, chunks, chunk_embeddings IN SHARE ROW EXCLUSIVE MODE;

-- Abort first. For each READY generation, the chunk count must equal chunk_count, and the number
-- of chunk embeddings for the generation's own profile must equal that count too. The first
-- offender stops the migration, so nothing is inserted.
DO $$
DECLARE
  offender record;
BEGIN
  FOR offender IN
    SELECT g.id AS generation_id
    FROM index_generations g
    WHERE g.status = 'READY'
      AND (
        (SELECT count(*)
         FROM chunks c
         WHERE c.tenant_id = g.tenant_id AND c.index_generation_id = g.id)
          IS DISTINCT FROM g.chunk_count
        OR
        (SELECT count(*)
         FROM chunk_embeddings e
         JOIN chunks c ON c.tenant_id = e.tenant_id AND c.id = e.chunk_id
         WHERE c.tenant_id = g.tenant_id AND c.index_generation_id = g.id
           AND e.embedding_profile_id = g.embedding_profile_id)
          IS DISTINCT FROM g.chunk_count
      )
    ORDER BY g.id
  LOOP
    RAISE EXCEPTION USING
      MESSAGE = 'generation_embedding_status backfill aborted: READY index generation '
                || offender.generation_id
                || ' lacks one chunk embedding per chunk for its own profile',
      HINT = 'Repair or re-index that generation, then run the migration again. Nothing was changed.',
      ERRCODE = 'integrity_constraint_violation';
  END LOOP;
END;
$$;

-- One COMPLETE row per READY generation, for its own profile. completed_at is the generation's
-- ready_at (when its embeddings were already in place), not the migration time.
INSERT INTO generation_embedding_status
  (tenant_id, index_generation_id, embedding_profile_id, state, embedding_count, completed_at)
SELECT g.tenant_id, g.id, g.embedding_profile_id, 'COMPLETE', g.chunk_count, g.ready_at
FROM index_generations g
WHERE g.status = 'READY';

-- -----------------------------------------------------------------------------
-- Privileges. Owner-only by default; then explicit runtime grants. The migration fails hard when
-- the runtime role does not exist, so the runtime grants can never be silently skipped. No DELETE
-- and no TRUNCATE for dkms_runtime.
-- -----------------------------------------------------------------------------
REVOKE ALL ON generation_embedding_status FROM PUBLIC;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0005 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
  GRANT SELECT, INSERT ON generation_embedding_status TO dkms_runtime;
  GRANT UPDATE (state, embedding_count, completed_at) ON generation_embedding_status TO dkms_runtime;
END;
$$;
