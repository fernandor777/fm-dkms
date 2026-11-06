-- =============================================================================
-- 0001_documents_uploads_audit (MVP-006, plan sections 4.2, 5.1, 5.2, 8.1).
--
-- Forward-only. This file is executed verbatim by migrations/versions/
-- 0001_documents_uploads_audit.py. Its SHA-256 is pinned in migrations/checksums.json;
-- never edit it after release (add a new revision instead).
--
-- Roles: this script runs as the schema owner/migrator (POSTGRES_USER). Runtime access is
-- granted at the end, column by column, to the NOLOGIN-free runtime role dkms_runtime
-- created by infra/postgres-init/01-roles.sql. dkms_runtime never owns objects.
--
-- Conventions: pk_ / uq_ / fk_ / ck_ / ix_ / trg_ names; every resource row carries tenant_id;
-- originals are never deleted (no DELETE/TRUNCATE for runtime, blocking triggers for everyone).
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters
-- (op.get_bind().exec_driver_sql). Offline (--sql) emits it verbatim. Keep percent signs out:
-- psycopg interprets them whenever parameters are passed.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Helper functions
-- -----------------------------------------------------------------------------

-- Number of top-level keys of a JSON object; 0 for any non-object value.
-- CHECK constraints cannot contain subqueries, hence this helper.
CREATE FUNCTION dkms_jsonb_object_key_count(value jsonb)
RETURNS integer
LANGUAGE sql
IMMUTABLE
AS $$
  SELECT CASE WHEN jsonb_typeof(value) = 'object'
              THEN (SELECT count(*)::integer FROM jsonb_object_keys(value))
              ELSE 0
         END
$$;

-- Blocks UPDATE, DELETE or TRUNCATE on append-only tables. Used as BEFORE triggers.
CREATE FUNCTION dkms_reject_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = TG_OP || ' on ' || TG_TABLE_NAME || ' is not allowed: original records are append-only',
    ERRCODE = 'integrity_constraint_violation';
  RETURN NULL;
END;
$$;

-- Blocks any change to the original-file fields of document_versions (plan 5.2).
-- id is included as well: a row identity must never change. Operational fields
-- (index_status, active_index_generation_id, error_code, error_summary) stay writable.
CREATE FUNCTION dkms_guard_version_original_fields()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.document_id IS DISTINCT FROM OLD.document_id
     OR NEW.version_number IS DISTINCT FROM OLD.version_number
     OR NEW.object_key IS DISTINCT FROM OLD.object_key
     OR NEW.sha256 IS DISTINCT FROM OLD.sha256
     OR NEW.size_bytes IS DISTINCT FROM OLD.size_bytes
     OR NEW.mime_type IS DISTINCT FROM OLD.mime_type
     OR NEW.original_filename IS DISTINCT FROM OLD.original_filename
     OR NEW.created_by IS DISTINCT FROM OLD.created_by
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION USING
      MESSAGE = 'document_versions original fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Blocks changes to the identity, reservation-key and allocation fields of upload_operations
-- (plan 8.1). Only lease, status and result fields stay writable. document_id and version_id
-- are allocated at reservation and must never change, so a replay returns the same IDs.
CREATE FUNCTION dkms_guard_upload_operation_keys()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.actor_user_id IS DISTINCT FROM OLD.actor_user_id
     OR NEW.endpoint_scope IS DISTINCT FROM OLD.endpoint_scope
     OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
     OR NEW.request_hash IS DISTINCT FROM OLD.request_hash
     OR NEW.object_key IS DISTINCT FROM OLD.object_key
     OR NEW.document_id IS DISTINCT FROM OLD.document_id
     OR NEW.version_id IS DISTINCT FROM OLD.version_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION USING
      MESSAGE = 'upload_operations identity, reservation and allocation fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- -----------------------------------------------------------------------------
-- documents (plan 5.1). Pointer columns are nullable; their deferred composite FKs are added
-- after document_versions exists (see the ALTER TABLE statements below).
-- -----------------------------------------------------------------------------
CREATE TABLE documents (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  owner_user_id text NOT NULL,
  title text NOT NULL,
  description text NULL,
  doc_type text NULL,
  language text NOT NULL,
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
  visibility text NOT NULL DEFAULT 'PRIVATE',
  lifecycle_status text NOT NULL DEFAULT 'ACTIVE',
  current_version_id uuid NULL,
  search_version_id uuid NULL,
  row_revision bigint NOT NULL DEFAULT 1,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_documents PRIMARY KEY (id),
  CONSTRAINT uq_documents_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT ck_documents_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_documents_owner_user_id_format
    CHECK (char_length(owner_user_id) BETWEEN 1 AND 128 AND owner_user_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_documents_created_by_format
    CHECK (char_length(created_by) BETWEEN 1 AND 128 AND created_by !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_documents_title_length CHECK (char_length(title) BETWEEN 1 AND 512),
  CONSTRAINT ck_documents_description_length
    CHECK (description IS NULL OR char_length(description) <= 4000),
  CONSTRAINT ck_documents_doc_type_length
    CHECK (doc_type IS NULL OR char_length(doc_type) BETWEEN 1 AND 64),
  CONSTRAINT ck_documents_language CHECK (language IN ('en', 'es', 'und')),
  CONSTRAINT ck_documents_metadata_object CHECK (jsonb_typeof(metadata) = 'object'),
  -- Backstop only: the application enforces the 16 KiB compact canonical JSON bound (plan 5.1).
  -- The jsonb text form adds whitespace after separators, so this DB bound is 32 KiB. A document
  -- at the application limit must always insert; anything above 32 KiB is rejected here.
  CONSTRAINT ck_documents_metadata_size CHECK (octet_length(metadata::text) <= 32768),
  CONSTRAINT ck_documents_metadata_key_count
    CHECK (dkms_jsonb_object_key_count(metadata) <= 50),
  CONSTRAINT ck_documents_visibility CHECK (visibility IN ('PRIVATE', 'TENANT')),
  CONSTRAINT ck_documents_lifecycle_status CHECK (lifecycle_status IN ('ACTIVE', 'ARCHIVED')),
  CONSTRAINT ck_documents_row_revision CHECK (row_revision > 0)
);

CREATE INDEX ix_documents_owner_listing
  ON documents (tenant_id, owner_user_id, lifecycle_status, created_at DESC, id DESC);

CREATE INDEX ix_documents_tenant_visibility_listing
  ON documents (tenant_id, visibility, lifecycle_status, created_at DESC, id DESC);

-- documents DELETE and TRUNCATE are blocked for every role (originals are never deleted).
CREATE TRIGGER trg_documents_no_delete
  BEFORE DELETE ON documents
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_mutation();

CREATE TRIGGER trg_documents_no_truncate
  BEFORE TRUNCATE ON documents
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_mutation();

-- -----------------------------------------------------------------------------
-- document_versions (plan 5.1, 5.2). Original fields are immutable (trigger below).
-- active_index_generation_id is a plain nullable UUID until migration 0003, which adds its
-- composite FK to index_generations and the READY/ownership readiness trigger.
-- -----------------------------------------------------------------------------
CREATE TABLE document_versions (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  document_id uuid NOT NULL,
  version_number integer NOT NULL,
  object_key text NOT NULL,
  sha256 char(64) NOT NULL,
  size_bytes bigint NOT NULL,
  mime_type text NOT NULL,
  original_filename text NOT NULL,
  source_client text NULL,
  index_status text NOT NULL,
  active_index_generation_id uuid NULL,
  error_code text NULL,
  error_summary text NULL,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_document_versions PRIMARY KEY (id),
  CONSTRAINT uq_document_versions_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_document_versions_tenant_document_id UNIQUE (tenant_id, document_id, id),
  CONSTRAINT uq_document_versions_document_number UNIQUE (document_id, version_number),
  CONSTRAINT uq_document_versions_object_key UNIQUE (object_key),
  CONSTRAINT fk_document_versions_document
    FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
  CONSTRAINT ck_document_versions_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_document_versions_created_by_format
    CHECK (char_length(created_by) BETWEEN 1 AND 128 AND created_by !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_document_versions_source_client_format
    CHECK (source_client IS NULL
           OR (char_length(source_client) BETWEEN 1 AND 128 AND source_client !~ '[\x01-\x1f\x7f]')),
  CONSTRAINT ck_document_versions_version_number CHECK (version_number > 0),
  CONSTRAINT ck_document_versions_object_key_format
    CHECK (char_length(object_key) BETWEEN 1 AND 512 AND object_key !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_document_versions_sha256 CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_document_versions_size_bytes CHECK (size_bytes > 0),
  CONSTRAINT ck_document_versions_mime_type_length
    CHECK (char_length(mime_type) BETWEEN 1 AND 255),
  CONSTRAINT ck_document_versions_original_filename
    CHECK (char_length(original_filename) BETWEEN 1 AND 255
           AND original_filename !~ '[/\\]'
           AND original_filename NOT IN ('.', '..')),
  CONSTRAINT ck_document_versions_index_status
    CHECK (index_status IN ('STORED', 'QUEUED', 'PROCESSING', 'READY',
                            'RETRY_WAIT', 'FAILED', 'SUPERSEDED')),
  CONSTRAINT ck_document_versions_error_code
    CHECK (error_code IS NULL OR char_length(error_code) BETWEEN 1 AND 128),
  CONSTRAINT ck_document_versions_error_summary
    CHECK (error_summary IS NULL OR char_length(error_summary) <= 2000)
);

CREATE TRIGGER trg_document_versions_guard_original
  BEFORE UPDATE ON document_versions
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_version_original_fields();

CREATE TRIGGER trg_document_versions_no_delete
  BEFORE DELETE ON document_versions
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_mutation();

CREATE TRIGGER trg_document_versions_no_truncate
  BEFORE TRUNCATE ON document_versions
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_mutation();

-- Deferred pointer FKs (plan 5.2). DEFERRABLE INITIALLY DEFERRED lets one transaction create
-- document, version and pointer in any order; the check runs at COMMIT. MATCH SIMPLE (the
-- default): when the pointer column is NULL the check is skipped, so NULL pointers are allowed.
ALTER TABLE documents
  ADD CONSTRAINT fk_documents_current_version
    FOREIGN KEY (tenant_id, id, current_version_id)
    REFERENCES document_versions (tenant_id, document_id, id)
    DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE documents
  ADD CONSTRAINT fk_documents_search_version
    FOREIGN KEY (tenant_id, id, search_version_id)
    REFERENCES document_versions (tenant_id, document_id, id)
    DEFERRABLE INITIALLY DEFERRED;

-- -----------------------------------------------------------------------------
-- document_references (plan 5.1): external references, no external DB foreign key.
-- -----------------------------------------------------------------------------
CREATE TABLE document_references (
  tenant_id text NOT NULL,
  document_id uuid NOT NULL,
  ref_type text NOT NULL,
  ref_id text NOT NULL,
  relation_kind text NOT NULL DEFAULT 'RELATED',
  CONSTRAINT pk_document_references
    PRIMARY KEY (tenant_id, document_id, ref_type, ref_id, relation_kind),
  CONSTRAINT fk_document_references_document
    FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
  CONSTRAINT ck_document_references_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_document_references_ref_type_length
    CHECK (char_length(ref_type) BETWEEN 1 AND 64),
  CONSTRAINT ck_document_references_ref_id_length
    CHECK (char_length(ref_id) BETWEEN 1 AND 256),
  CONSTRAINT ck_document_references_relation_kind_length
    CHECK (char_length(relation_kind) BETWEEN 1 AND 64)
);

CREATE INDEX ix_document_references_ref
  ON document_references (tenant_id, ref_type, ref_id, document_id);

-- -----------------------------------------------------------------------------
-- upload_operations (plan 5.1, 8.1): idempotency reservation for object-before-metadata uploads.
-- document_id and version_id are allocations made before the resource exists, so they are
-- deliberately NOT foreign keys.
-- -----------------------------------------------------------------------------
CREATE TABLE upload_operations (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  actor_user_id text NOT NULL,
  endpoint_scope text NOT NULL,
  idempotency_key text NOT NULL,
  request_hash char(64) NOT NULL,
  status text NOT NULL,
  lease_until timestamptz NULL,
  document_id uuid NOT NULL,
  version_id uuid NOT NULL,
  object_key text NOT NULL,
  result_status integer NULL,
  result_body jsonb NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_upload_operations PRIMARY KEY (id),
  CONSTRAINT uq_upload_operations_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_upload_operations_idempotency
    UNIQUE (tenant_id, actor_user_id, endpoint_scope, idempotency_key),
  CONSTRAINT uq_upload_operations_object_key UNIQUE (object_key),
  CONSTRAINT ck_upload_operations_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_upload_operations_actor_user_id_format
    CHECK (char_length(actor_user_id) BETWEEN 1 AND 128 AND actor_user_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_upload_operations_endpoint_scope_format
    CHECK (char_length(endpoint_scope) BETWEEN 1 AND 128 AND endpoint_scope !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_upload_operations_idempotency_key_format
    CHECK (char_length(idempotency_key) BETWEEN 1 AND 128
           AND idempotency_key !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_upload_operations_request_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_upload_operations_status
    CHECK (status IN ('IN_PROGRESS', 'COMMITTED', 'ABANDONED')),
  CONSTRAINT ck_upload_operations_object_key_length
    CHECK (char_length(object_key) BETWEEN 1 AND 512),
  CONSTRAINT ck_upload_operations_result_status
    CHECK (result_status IS NULL OR result_status BETWEEN 100 AND 599),
  CONSTRAINT ck_upload_operations_result_body_object
    CHECK (result_body IS NULL OR jsonb_typeof(result_body) = 'object'),
  -- A COMMITTED reservation must hold the exact response to replay.
  CONSTRAINT ck_upload_operations_committed_result
    CHECK (status <> 'COMMITTED' OR (result_status IS NOT NULL AND result_body IS NOT NULL)),
  -- An IN_PROGRESS reservation must carry a lease.
  CONSTRAINT ck_upload_operations_in_progress_lease
    CHECK (status <> 'IN_PROGRESS' OR lease_until IS NOT NULL)
);

CREATE INDEX ix_upload_operations_status_lease
  ON upload_operations (status, lease_until);

CREATE TRIGGER trg_upload_operations_guard_keys
  BEFORE UPDATE ON upload_operations
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_upload_operation_keys();

-- -----------------------------------------------------------------------------
-- audit_events (plan 5.1): append-only. Resource IDs are nullable and have no foreign keys,
-- so denials can record a requested ID that does not exist.
-- -----------------------------------------------------------------------------
CREATE TABLE audit_events (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  document_id uuid NULL,
  collection_id uuid NULL,
  document_version_id uuid NULL,
  actor_user_id text NOT NULL,
  request_id text NOT NULL,
  action text NOT NULL,
  outcome text NOT NULL,
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
  occurred_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_audit_events PRIMARY KEY (id),
  CONSTRAINT ck_audit_events_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_audit_events_actor_user_id_format
    CHECK (char_length(actor_user_id) BETWEEN 1 AND 128 AND actor_user_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_audit_events_request_id_format
    CHECK (char_length(request_id) BETWEEN 1 AND 128 AND request_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_audit_events_action_length CHECK (char_length(action) BETWEEN 1 AND 64),
  CONSTRAINT ck_audit_events_outcome_length CHECK (char_length(outcome) BETWEEN 1 AND 64),
  CONSTRAINT ck_audit_events_metadata_object CHECK (jsonb_typeof(metadata) = 'object'),
  CONSTRAINT ck_audit_events_metadata_size CHECK (octet_length(metadata::text) <= 32768),
  CONSTRAINT ck_audit_events_metadata_key_count
    CHECK (dkms_jsonb_object_key_count(metadata) <= 50)
);

CREATE INDEX ix_audit_events_tenant_occurred
  ON audit_events (tenant_id, occurred_at DESC);

CREATE TRIGGER trg_audit_events_no_update
  BEFORE UPDATE ON audit_events
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_mutation();

CREATE TRIGGER trg_audit_events_no_delete
  BEFORE DELETE ON audit_events
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_mutation();

CREATE TRIGGER trg_audit_events_no_truncate
  BEFORE TRUNCATE ON audit_events
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_mutation();

-- -----------------------------------------------------------------------------
-- Privileges. Owner-only by default; then explicit runtime grants (column-level where
-- mutation is allowed). Guarded so the migration still applies on a database where the
-- runtime role has not been created; the runtime grants are then absent and tests fail.
-- No DELETE or TRUNCATE is granted to dkms_runtime on any table in this revision.
-- -----------------------------------------------------------------------------
REVOKE ALL ON documents, document_versions, document_references,
              upload_operations, audit_events FROM PUBLIC;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0001 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
    -- Read access to all new tables.
    GRANT SELECT ON documents, document_versions, document_references,
                    upload_operations, audit_events TO dkms_runtime;
    -- Creation of new rows.
    GRANT INSERT ON documents, document_versions, document_references,
                    upload_operations, audit_events TO dkms_runtime;

    -- documents: owner_user_id, created_by, created_at, id and tenant_id are NOT updatable.
    GRANT UPDATE (title, description, doc_type, language, metadata, visibility,
                  lifecycle_status, current_version_id, search_version_id,
                  row_revision, updated_at)
      ON documents TO dkms_runtime;

    -- document_versions: operational fields ONLY. Original fields are not granted at all,
    -- and the guard trigger blocks them for every role as a second line of defence.
    GRANT UPDATE (index_status, active_index_generation_id, error_code, error_summary)
      ON document_versions TO dkms_runtime;

    -- upload_operations: lease, status and result fields ONLY. Identity, reservation keys and
    -- the document/version allocations are not granted and are guarded by the trigger.
    GRANT UPDATE (status, lease_until, result_status, result_body, updated_at)
      ON upload_operations TO dkms_runtime;

    -- audit_events: INSERT and SELECT only (no UPDATE, no DELETE; triggers also block them).
END;
$$;
