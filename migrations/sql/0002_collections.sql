-- =============================================================================
-- 0002_collections (MVP-007, plan sections 5.1, 7.1).
--
-- Forward-only. This file is executed verbatim by migrations/versions/0002_collections.py.
-- Its SHA-256 is pinned in migrations/checksums.json; never edit it after release (add a new
-- revision instead).
--
-- Flat collections only: no parent hierarchy (parent_id must stay NULL), no unique name
-- constraint, PRIVATE visibility only. Membership is many-to-many and tenant-safe through
-- composite foreign keys to both resources. Archiving a collection keeps its memberships;
-- deleting a collection that still has memberships is refused (ON DELETE RESTRICT).
--
-- Roles: this script runs as the schema owner/migrator (POSTGRES_USER). Runtime access is
-- granted at the end to the runtime role dkms_runtime. dkms_runtime never owns objects.
--
-- Conventions: pk_ / uq_ / fk_ / ck_ / ix_ / trg_ names; every resource row carries tenant_id.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters
-- (op.get_bind().exec_driver_sql). Offline (--sql) emits it verbatim. Keep percent signs out:
-- psycopg interprets them whenever parameters are passed.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Helper functions
-- -----------------------------------------------------------------------------

-- Blocks changes to the identity and ownership fields of collections (plan 5.1). Lifecycle,
-- name, description, context and row_revision/updated_at stay writable (see the grants below).
CREATE FUNCTION dkms_guard_collection_identity()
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
      MESSAGE = 'collections identity, ownership, visibility and hierarchy fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Collection memberships are insert/delete only: any update of any column is refused.
CREATE FUNCTION dkms_reject_membership_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = 'collection_documents rows are immutable: attach or detach them instead',
    ERRCODE = 'integrity_constraint_violation';
  RETURN NULL;
END;
$$;

-- -----------------------------------------------------------------------------
-- collections (plan 5.1). Names need not be unique. Nonblank means at least one character that
-- is not whitespace; the regex form is used because btrim() would accept tabs and newlines.
-- -----------------------------------------------------------------------------
CREATE TABLE collections (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  owner_user_id text NOT NULL,
  name text NOT NULL,
  description text NULL,
  visibility text NOT NULL DEFAULT 'PRIVATE',
  parent_id uuid NULL,
  context_type text NULL,
  context_id text NULL,
  context_system text NULL,
  lifecycle_status text NOT NULL DEFAULT 'ACTIVE',
  row_revision bigint NOT NULL DEFAULT 1,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_collections PRIMARY KEY (id),
  CONSTRAINT uq_collections_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT ck_collections_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_collections_owner_user_id_format
    CHECK (char_length(owner_user_id) BETWEEN 1 AND 128 AND owner_user_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_collections_created_by_format
    CHECK (char_length(created_by) BETWEEN 1 AND 128 AND created_by !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_collections_name
    CHECK (char_length(name) BETWEEN 1 AND 200 AND name ~ '[^[:space:]]'),
  CONSTRAINT ck_collections_description_length
    CHECK (description IS NULL OR char_length(description) <= 4000),
  CONSTRAINT ck_collections_visibility CHECK (visibility = 'PRIVATE'),
  -- Flat collections only: no folder hierarchy in Stage 1.
  CONSTRAINT ck_collections_parent_id CHECK (parent_id IS NULL),
  CONSTRAINT ck_collections_context_type
    CHECK (context_type IS NULL
           OR (char_length(context_type) BETWEEN 1 AND 64 AND context_type ~ '[^[:space:]]')),
  CONSTRAINT ck_collections_context_id
    CHECK (context_id IS NULL
           OR (char_length(context_id) BETWEEN 1 AND 256 AND context_id ~ '[^[:space:]]')),
  CONSTRAINT ck_collections_context_system
    CHECK (context_system IS NULL
           OR (char_length(context_system) BETWEEN 1 AND 64 AND context_system ~ '[^[:space:]]')),
  -- Type and ID are both absent or both present.
  CONSTRAINT ck_collections_context_pair
    CHECK ((context_type IS NULL) = (context_id IS NULL)),
  -- A context system only makes sense together with a context reference.
  CONSTRAINT ck_collections_context_system_requires_pair
    CHECK (context_system IS NULL OR context_type IS NOT NULL),
  CONSTRAINT ck_collections_lifecycle_status CHECK (lifecycle_status IN ('ACTIVE', 'ARCHIVED')),
  CONSTRAINT ck_collections_row_revision CHECK (row_revision > 0)
);

-- Owner listing and state filter (same shape as ix_documents_owner_listing).
CREATE INDEX ix_collections_owner_listing
  ON collections (tenant_id, owner_user_id, lifecycle_status, created_at DESC, id DESC);

-- Context lookup: only rows that carry a context reference are indexed.
CREATE INDEX ix_collections_context_lookup
  ON collections (tenant_id, context_type, context_id)
  WHERE context_type IS NOT NULL;

CREATE TRIGGER trg_collections_guard_identity
  BEFORE UPDATE ON collections
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_collection_identity();

-- -----------------------------------------------------------------------------
-- collection_documents (plan 5.1): many-to-many membership. Rows are created and removed,
-- never updated. Both composite FKs use ON DELETE RESTRICT: a linked collection or document
-- cannot be deleted while the association exists. Collections are archived, not deleted.
-- -----------------------------------------------------------------------------
CREATE TABLE collection_documents (
  tenant_id text NOT NULL,
  collection_id uuid NOT NULL,
  document_id uuid NOT NULL,
  added_by text NOT NULL,
  added_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_collection_documents
    PRIMARY KEY (tenant_id, collection_id, document_id),
  CONSTRAINT fk_collection_documents_collection
    FOREIGN KEY (tenant_id, collection_id) REFERENCES collections (tenant_id, id)
    ON DELETE RESTRICT,
  CONSTRAINT fk_collection_documents_document
    FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
    ON DELETE RESTRICT,
  CONSTRAINT ck_collection_documents_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_collection_documents_added_by_format
    CHECK (char_length(added_by) BETWEEN 1 AND 128 AND added_by !~ '[\x01-\x1f\x7f]')
);

-- Reverse lookup: the collections that contain a document (the PK serves collection-side lookup).
CREATE INDEX ix_collection_documents_document
  ON collection_documents (tenant_id, document_id, collection_id);

CREATE TRIGGER trg_collection_documents_no_update
  BEFORE UPDATE ON collection_documents
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_membership_update();

-- -----------------------------------------------------------------------------
-- Privileges. Owner-only by default; then explicit runtime grants. The migration fails hard
-- when the runtime role does not exist, so the runtime grants can never be silently skipped.
-- No DELETE on collections and no TRUNCATE for dkms_runtime (archive instead of delete).
-- -----------------------------------------------------------------------------
REVOKE ALL ON collections, collection_documents FROM PUBLIC;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0002 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
    -- collections: read, create, and update of the whitelisted fields only. owner_user_id,
    -- tenant_id, id, created_by, created_at, parent_id and visibility are not granted.
    GRANT SELECT, INSERT ON collections TO dkms_runtime;
    GRANT UPDATE (name, description, context_type, context_id, context_system,
                  lifecycle_status, row_revision, updated_at)
      ON collections TO dkms_runtime;

    -- collection_documents: attach (INSERT) and detach (DELETE). No UPDATE.
    GRANT SELECT, INSERT, DELETE ON collection_documents TO dkms_runtime;
END;
$$;
