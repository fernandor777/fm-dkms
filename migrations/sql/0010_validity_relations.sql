-- =============================================================================
-- 0010_validity_relations (S11-015a, design v0.3.0 section 5.1 Stage 1.1 "Legal validity" and
-- "document_relations", DKMS-015, ADR-014 addendum S11-015a).
--
-- Reversible. This file is executed by migrations/versions/0010_validity_relations.py. Its downgrade
-- drops the document_relations table and the two documents columns. It never refuses. It LOSES data:
-- every stored valid_from and valid_to value and every document_relations row is deleted. Both are
-- user-entered legal metadata (a repeal date, a SUPERSEDES link), not originals, so the loss is
-- accepted and documented in docs/adr/014-stage11-as-built-mapping.md. Originals, document versions,
-- document rows (other than the two dropped columns), chunks, generations and jobs are not touched.
--
-- Changes to documents:
--   valid_from date NULL and valid_to date NULL. The instrument's entry-into-force and repeal dates,
--     not the file revision. ADD COLUMN has no default, so the table is not rewritten and every
--     existing row keeps NULL, which means "validity not recorded". No backfill.
--   ck_documents_valid_range: valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from.
--     A one-sided or empty range is allowed. Equal dates are allowed.
--   Mutability. dkms_runtime gets UPDATE on exactly these two columns (column-level grant, the same
--     way visibility and row_revision are granted in 0001 and 0007). No trigger guards them. The
--     application writes them with row_revision and audit (S11-015c). No other documents grant changes.
--
-- New table document_relations (DKMS-015): a directed link between two documents of one tenant.
--   Composite foreign keys (tenant_id, source_document_id) and (tenant_id, target_document_id) reference
--     documents (tenant_id, id). uq_documents_tenant_id (0001) already provides that unique key, so no
--     constraint is added to documents.
--   The primary key (tenant_id, source_document_id, target_document_id, relation_type) makes a duplicate
--     refused. The same pair may carry several relation types.
--   ck_document_relations_no_self refuses source = target.
--   relation_type is one of SUPERSEDES, AMENDS, REPEALS, RELATED.
--   Relations never grant access. Read and write rules are enforced by the application (S11-015c).
--   ix_document_relations_target (tenant_id, target_document_id, relation_type) serves the lookup of
--     incoming SUPERSEDES and REPEALS relations for the legally_superseded flag.
--   Privileges: dkms_runtime gets SELECT, INSERT and DELETE. There is no UPDATE grant, so a relation is
--     created or removed, never edited. No grant goes to PUBLIC.
--
-- Roles: this script runs as the schema owner/migrator. dkms_runtime gains the grants listed above.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline (--sql)
-- emits it verbatim. Keep percent signs and colons out of this file.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- documents: validity columns and their range CHECK. Nullable, no default, so no rewrite happens.
-- -----------------------------------------------------------------------------
ALTER TABLE documents
  ADD COLUMN valid_from date NULL,
  ADD COLUMN valid_to date NULL;

ALTER TABLE documents
  ADD CONSTRAINT ck_documents_valid_range
  CHECK (valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from);

-- -----------------------------------------------------------------------------
-- document_relations (DKMS-015). Rows are created and removed, never updated.
-- -----------------------------------------------------------------------------
CREATE TABLE document_relations (
  tenant_id text NOT NULL,
  source_document_id uuid NOT NULL,
  target_document_id uuid NOT NULL,
  relation_type text NOT NULL,
  effective_date date NULL,
  created_by text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_document_relations
    PRIMARY KEY (tenant_id, source_document_id, target_document_id, relation_type),
  CONSTRAINT fk_document_relations_source
    FOREIGN KEY (tenant_id, source_document_id) REFERENCES documents (tenant_id, id)
    ON DELETE RESTRICT,
  CONSTRAINT fk_document_relations_target
    FOREIGN KEY (tenant_id, target_document_id) REFERENCES documents (tenant_id, id)
    ON DELETE RESTRICT,
  CONSTRAINT ck_document_relations_relation_type
    CHECK (relation_type IN ('SUPERSEDES', 'AMENDS', 'REPEALS', 'RELATED')),
  CONSTRAINT ck_document_relations_no_self
    CHECK (source_document_id <> target_document_id),
  CONSTRAINT ck_document_relations_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_document_relations_created_by_format
    CHECK (char_length(created_by) BETWEEN 1 AND 128 AND created_by !~ '[\x01-\x1f\x7f]')
);

-- Incoming-relation lookup by target (the PK serves the source side).
CREATE INDEX ix_document_relations_target
  ON document_relations (tenant_id, target_document_id, relation_type);

-- -----------------------------------------------------------------------------
-- Privileges. The migration fails hard when the runtime role does not exist, so the grants can never
-- be silently skipped. No grant goes to PUBLIC.
-- -----------------------------------------------------------------------------
REVOKE ALL ON document_relations FROM PUBLIC;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0010 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
    -- document_relations: attach (INSERT), detach (DELETE) and read (SELECT). No UPDATE.
    GRANT SELECT, INSERT, DELETE ON document_relations TO dkms_runtime;
    -- documents: the two validity columns become writable. No other column is added.
    GRANT UPDATE (valid_from, valid_to) ON documents TO dkms_runtime;
END;
$$;
