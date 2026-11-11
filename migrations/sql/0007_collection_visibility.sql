-- =============================================================================
-- 0007_collection_visibility (S11-011a, design v0.3.0 sections 5.2 and 11, DKMS-011).
--
-- Reversible. This file is executed by migrations/versions/0007_collection_visibility.py.
-- Its downgrade refuses while any collection is TENANT-visible (nothing is altered to make it pass),
-- then restores the 0002 CHECK, trigger function and grants. It never touches documents, document
-- versions, original objects or collection_documents.
--
-- Changes to collections:
--   ck_collections_visibility: visibility IN ('PRIVATE', 'TENANT') replaces visibility = 'PRIVATE'.
--     Existing rows are PRIVATE, so no backfill is needed. A verification step aborts first if any
--     row holds a value outside the new set.
--   dkms_guard_collection_identity(): visibility is no longer frozen. It may change only between
--     PRIVATE and TENANT. The other guarded fields (id, tenant_id, owner_user_id, created_by,
--     created_at, parent_id) stay blocked exactly as in 0002. name, description, context and
--     lifecycle stay writable as in 0002.
--   ix_collections_tenant_visibility_listing (tenant_id, visibility, lifecycle_status). It uses plain
--     CREATE INDEX, not CONCURRENTLY, because CONCURRENTLY cannot run inside the migration
--     transaction. While the index builds, writes to collections wait on a SHARE lock.
--   GRANT UPDATE (visibility) to dkms_runtime. 0002 did not grant it. Owner and admin authorization
--     is enforced by the application (S11-011c), not by this grant.
--
-- Roles: this script runs as the schema owner/migrator. dkms_runtime gains exactly one column grant.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline
-- (--sql) emits it verbatim. Keep percent signs and colons out of this file.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Verification. Abort before the new CHECK is added if any row holds a value outside the new set.
-- The old CHECK was dropped above, so this is the first and only test of existing rows.
-- -----------------------------------------------------------------------------
ALTER TABLE collections DROP CONSTRAINT ck_collections_visibility;

DO $$
DECLARE
  offender record;
BEGIN
  SELECT c.id, c.visibility INTO offender
  FROM collections c
  WHERE c.visibility NOT IN ('PRIVATE', 'TENANT')
  LIMIT 1;
  IF FOUND THEN
    RAISE EXCEPTION USING
      MESSAGE = 'collections visibility migration aborted: collection ' || offender.id
                || ' has visibility ' || offender.visibility || ' outside PRIVATE and TENANT',
      HINT = 'Correct that row, then run the migration again. Nothing was changed.',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
END;
$$;

ALTER TABLE collections
  ADD CONSTRAINT ck_collections_visibility CHECK (visibility IN ('PRIVATE', 'TENANT'));

-- -----------------------------------------------------------------------------
-- Immutability guard (replaces the 0002 body; the trigger trg_collections_guard_identity still
-- points at this function). Only the visibility transition rule is new.
-- -----------------------------------------------------------------------------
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
     OR NEW.parent_id IS DISTINCT FROM OLD.parent_id THEN
    RAISE EXCEPTION USING
      MESSAGE = 'collections identity, ownership and hierarchy fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF NEW.visibility IS DISTINCT FROM OLD.visibility
     AND NOT (
       (OLD.visibility = 'PRIVATE' AND NEW.visibility = 'TENANT')
       OR (OLD.visibility = 'TENANT' AND NEW.visibility = 'PRIVATE')
     ) THEN
    RAISE EXCEPTION USING
      MESSAGE = 'collections visibility may only change between PRIVATE and TENANT',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- -----------------------------------------------------------------------------
-- Visibility listing index (design 5.2, DKMS-011). Plain CREATE INDEX: see the header comment.
-- -----------------------------------------------------------------------------
CREATE INDEX ix_collections_tenant_visibility_listing
  ON collections (tenant_id, visibility, lifecycle_status);

-- -----------------------------------------------------------------------------
-- Runtime grant. Only visibility is added; the rest of the 0002 grants are unchanged.
-- -----------------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0007 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
    GRANT UPDATE (visibility) ON collections TO dkms_runtime;
END;
$$;
