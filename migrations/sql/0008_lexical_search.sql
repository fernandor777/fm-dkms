-- =============================================================================
-- 0008_lexical_search (S11-014a, design v0.3.0 sections 5.2 and 7.6, DKMS-014; ADR-014 decisions 5
-- and 6).
--
-- Reversible. This file is executed by migrations/versions/0008_lexical_search.py. Its downgrade
-- refuses while any processing_jobs row has kind REFRESH_LEXICAL (nothing is altered when it
-- refuses). Otherwise it drops only what this file creates: the chunk_identifiers table, the
-- chunks.search_vector_simple column with its GIN index, the dkms_es, dkms_en and dkms_simple text
-- search configurations, and the REFRESH_LEXICAL CHECK value. The new tables and columns are
-- derived data. The downgrade never drops the unaccent or pg_trgm extensions, and never touches
-- originals, documents, document versions, extractions, index generations or existing chunk rows.
--
-- Changes:
--   Extensions unaccent and pg_trgm. Both are trusted extensions (PostgreSQL 13 and later), so the
--     migrator creates them when it has CREATE on the database. Otherwise the migration stops with a
--     hint to pre-create them, as 0003 does for vector.
--   Text search configurations dkms_es, dkms_en and dkms_simple (design 7.6). Each copies its built-in
--     configuration and maps hword, hword_part and word through unaccent first. Accents and case are
--     folded, so unaccented queries match accented text. dkms_simple does not stem.
--   chunks.search_vector_simple TSVECTOR, NULLABLE, with GIN index ix_chunks_search_vector_simple
--     (ADR-014 decision 5). Chunks are immutable (trg_chunks_no_update), so existing rows cannot be
--     backfilled here, and every existing row keeps NULL. The backfill is a new generation copy in
--     S11-014e. NOT NULL is NOT set here and stays deferred; the ADR-014 addendum for S11-014a records it.
--   chunk_identifiers (design 5.2): identifier rows of a chunk. The composite foreign key
--     (tenant_id, chunk_id) to chunks makes the identifier row share the chunk's tenant. Immutable,
--     like chunks and chunk_embeddings: staged only into a BUILDING generation, never updated, deleted
--     only while the generation is not READY, never truncated.
--   processing_jobs.ck_processing_jobs_kind also accepts REFRESH_LEXICAL. No handler exists yet
--     (S11-014e). The claim query in src/dkms/adapters/db/repositories/jobs.py claims only
--     INDEX_VERSION and REINDEX_VERSION, so a REFRESH_LEXICAL row is never leased.
--
-- Index creation: plain CREATE INDEX, not CONCURRENTLY. The migration runs in one transaction
-- (migrations/env.py). CONCURRENTLY needs a non-transactional block, and Alembic's autocommit block
-- commits the work before it unconditionally. A later failure would then leave DDL applied while
-- alembic_version still says 0007. The GIN index therefore holds a SHARE lock on chunks while it
-- builds. Recorded as a deviation in the ADR-014 addendum for S11-014a.
--
-- Roles: this script runs as the schema owner/migrator. dkms_runtime gets SELECT, INSERT and DELETE on
-- chunk_identifiers. DELETE is guarded by a trigger, the same as chunk_embeddings. No UPDATE and no
-- TRUNCATE for any role. chunks gets no new grant: the table-level INSERT from 0003 already covers the
-- new column, and no UPDATE is granted on chunks.
--
-- Naming: pk_ / ck_ / fk_ / ix_ / trg_ names; every row carries tenant_id.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline (--sql)
-- emits it verbatim. Keep percent signs and colons out of this file.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Extensions. Created here when the migrator may do so. They are never ALTERed or UPDATEd by a
-- migration, and no downgrade drops them, because other objects may use them later.
-- -----------------------------------------------------------------------------
DO $$
BEGIN
  BEGIN
    EXECUTE 'CREATE EXTENSION IF NOT EXISTS unaccent';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE EXCEPTION USING
      MESSAGE = 'cannot create extension unaccent: the extension must be pre-created by a privileged bootstrap (CREATE EXTENSION unaccent) before migration 0008',
      HINT = 'Run CREATE EXTENSION unaccent as a superuser in the dkms database, then migrate again.',
      ERRCODE = 'insufficient_privilege';
  END;
  BEGIN
    EXECUTE 'CREATE EXTENSION IF NOT EXISTS pg_trgm';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE EXCEPTION USING
      MESSAGE = 'cannot create extension pg_trgm: the extension must be pre-created by a privileged bootstrap (CREATE EXTENSION pg_trgm) before migration 0008',
      HINT = 'Run CREATE EXTENSION pg_trgm as a superuser in the dkms database, then migrate again.',
      ERRCODE = 'insufficient_privilege';
  END;
END;
$$;

-- -----------------------------------------------------------------------------
-- Text search configurations (design 7.6, verbatim). Each copies its built-in configuration, then
-- maps the word token types through unaccent before the stemmer (or simple, which only lowercases).
-- -----------------------------------------------------------------------------
CREATE TEXT SEARCH CONFIGURATION dkms_es (COPY = spanish);
ALTER TEXT SEARCH CONFIGURATION dkms_es
  ALTER MAPPING FOR hword, hword_part, word WITH unaccent, spanish_stem;

CREATE TEXT SEARCH CONFIGURATION dkms_en (COPY = english);
ALTER TEXT SEARCH CONFIGURATION dkms_en
  ALTER MAPPING FOR hword, hword_part, word WITH unaccent, english_stem;

CREATE TEXT SEARCH CONFIGURATION dkms_simple (COPY = simple);
ALTER TEXT SEARCH CONFIGURATION dkms_simple
  ALTER MAPPING FOR hword, hword_part, word WITH unaccent, simple;

-- -----------------------------------------------------------------------------
-- chunks.search_vector_simple (ADR-014 decision 5). Nullable: no default, so ADD COLUMN does not
-- rewrite the table. Existing rows stay NULL, because chunks are immutable. The GIN index is plain
-- CREATE INDEX (see the header comment).
-- -----------------------------------------------------------------------------
ALTER TABLE chunks ADD COLUMN search_vector_simple tsvector NULL;

CREATE INDEX ix_chunks_search_vector_simple
  ON chunks USING gin (search_vector_simple);

-- -----------------------------------------------------------------------------
-- processing_jobs kind. The REFRESH_LEXICAL value is added; the constraint is replaced, not
-- altered. Existing rows hold only the two prior kinds, so the new CHECK validates.
-- -----------------------------------------------------------------------------
ALTER TABLE processing_jobs DROP CONSTRAINT ck_processing_jobs_kind;
ALTER TABLE processing_jobs ADD CONSTRAINT ck_processing_jobs_kind
  CHECK (kind IN ('INDEX_VERSION', 'REINDEX_VERSION', 'REFRESH_LEXICAL'));

-- -----------------------------------------------------------------------------
-- chunk_identifiers (design 5.2). identifier_kind names the source: a permit case, an article
-- reference, a BOE identifier, a cadastral reference, a generic code, the document title, or a
-- document_references.ref_id. identifier_norm is the normalized form used for matching; it is
-- written by the application (S11-014b/c), so the database checks only its length and control
-- characters. Lengths match the domain limits: titles up to 512 characters, reference IDs up to 256.
-- -----------------------------------------------------------------------------
CREATE TABLE chunk_identifiers (
  tenant_id text NOT NULL,
  chunk_id uuid NOT NULL,
  identifier_kind text NOT NULL,
  identifier_raw text NOT NULL,
  identifier_norm text NOT NULL,
  CONSTRAINT pk_chunk_identifiers
    PRIMARY KEY (chunk_id, identifier_norm, identifier_kind),
  CONSTRAINT fk_chunk_identifiers_chunk
    FOREIGN KEY (tenant_id, chunk_id) REFERENCES chunks (tenant_id, id),
  CONSTRAINT ck_chunk_identifiers_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_chunk_identifiers_identifier_kind
    CHECK (identifier_kind IN (
      'PERMIT_CASE', 'ARTICLE_REF', 'BOE_ID', 'CADASTRAL_REF', 'GENERIC_CODE', 'TITLE', 'DOCUMENT_REF'
    )),
  CONSTRAINT ck_chunk_identifiers_identifier_raw
    CHECK (char_length(identifier_raw) BETWEEN 1 AND 512 AND identifier_raw !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_chunk_identifiers_identifier_norm
    CHECK (char_length(identifier_norm) BETWEEN 1 AND 512 AND identifier_norm !~ '[\x01-\x1f\x7f]')
);

-- Exact match (B-tree) by tenant, and partial match by trigram similarity (design 7.6).
CREATE INDEX ix_chunk_identifiers_tenant_norm
  ON chunk_identifiers (tenant_id, identifier_norm);
CREATE INDEX ix_chunk_identifiers_norm_trgm
  ON chunk_identifiers USING gin (identifier_norm gin_trgm_ops);

-- Insert: the chunk's generation must be BUILDING (the staging rule of 0003). A missing chunk is left
-- to the composite foreign key.
CREATE FUNCTION dkms_require_building_chunk_identifier()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  SELECT g.status INTO gen_status
  FROM chunks c
  JOIN index_generations g
    ON g.tenant_id = c.tenant_id AND g.id = c.index_generation_id
  WHERE c.tenant_id = NEW.tenant_id AND c.id = NEW.chunk_id;
  IF FOUND AND gen_status <> 'BUILDING' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'chunk identifiers can only be staged for a BUILDING index generation',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Delete: refused while the chunk's generation is READY. BUILDING and FAILED cleanup is allowed.
CREATE FUNCTION dkms_guard_chunk_identifier_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  SELECT g.status INTO gen_status
  FROM chunks c
  JOIN index_generations g
    ON g.tenant_id = c.tenant_id AND g.id = c.index_generation_id
  WHERE c.tenant_id = OLD.tenant_id AND c.id = OLD.chunk_id;
  IF gen_status = 'READY' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'chunk identifiers of a READY index generation cannot be deleted',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END;
$$;

CREATE TRIGGER trg_chunk_identifiers_require_building
  BEFORE INSERT ON chunk_identifiers
  FOR EACH ROW EXECUTE FUNCTION dkms_require_building_chunk_identifier();

-- dkms_reject_operation is created by 0003 and blocks UPDATE and TRUNCATE for every role.
CREATE TRIGGER trg_chunk_identifiers_no_update
  BEFORE UPDATE ON chunk_identifiers
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_operation();

CREATE TRIGGER trg_chunk_identifiers_guard_delete
  BEFORE DELETE ON chunk_identifiers
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_chunk_identifier_delete();

CREATE TRIGGER trg_chunk_identifiers_no_truncate
  BEFORE TRUNCATE ON chunk_identifiers
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- Privileges. Owner-only by default, then explicit runtime grants. The migration fails hard when the
-- runtime role does not exist, so the runtime grants can never be silently skipped.
-- -----------------------------------------------------------------------------
REVOKE ALL ON chunk_identifiers FROM PUBLIC;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0008 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
  GRANT SELECT, INSERT, DELETE ON chunk_identifiers TO dkms_runtime;
END;
$$;
