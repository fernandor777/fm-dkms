-- =============================================================================
-- 0003_index_pipeline (MVP-008, plan sections 5.1, 5.2, 5.3, 8.2, 8.3).
--
-- Forward-only. This file is executed verbatim by migrations/versions/0003_index_pipeline.py.
-- Its SHA-256 is pinned in migrations/checksums.json; never edit it after release (add a new
-- revision instead).
--
-- Tables: embedding_profiles, processing_jobs, index_generations, extractions, chunks,
-- chunk_embeddings. Deferred active-generation constraints are added to document_versions and
-- documents at the end (see "Deferred publication constraints").
--
-- Roles: this script runs as the schema owner/migrator (POSTGRES_USER). Runtime access is
-- granted at the end, column by column, to the runtime role dkms_runtime. dkms_runtime never
-- owns objects and has no DELETE on processing_jobs, index_generations, extractions or
-- embedding_profiles, and no UPDATE on chunks or chunk_embeddings.
--
-- Conventions: pk_ / uq_ / fk_ / ck_ / ix_ / trg_ names; every resource row carries tenant_id.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters
-- (op.get_bind().exec_driver_sql). Offline (--sql) emits it verbatim. Keep percent signs out:
-- psycopg interprets them whenever parameters are passed.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- pgvector. The extension is created here when the migrator may do so. It must never be
-- ALTERed or UPDATEd by a migration. If the migrator lacks the privilege, the database must
-- be bootstrapped by a privileged role first. The installed version must be 0.8.0 or newer.
-- -----------------------------------------------------------------------------
DO $$
BEGIN
  BEGIN
    EXECUTE 'CREATE EXTENSION IF NOT EXISTS vector';
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE EXCEPTION USING
      MESSAGE = 'cannot create extension vector: the extension must be pre-created by a privileged bootstrap (CREATE EXTENSION vector) before migration 0003',
      HINT = 'Run CREATE EXTENSION vector as a superuser in the dkms database, then migrate again.',
      ERRCODE = 'insufficient_privilege';
  END;
  IF string_to_array((SELECT extversion FROM pg_extension WHERE extname = 'vector'), '.')::integer[]
     < ARRAY[0, 8, 0]::integer[] THEN
    RAISE EXCEPTION USING
      MESSAGE = 'pgvector extension version must be 0.8.0 or newer',
      HINT = 'Install pgvector 0.8.0 or newer (infra/images.lock.json pins 0.8.7).',
      ERRCODE = 'feature_not_supported';
  END IF;
END;
$$;

-- -----------------------------------------------------------------------------
-- Helper functions
-- -----------------------------------------------------------------------------

-- Blocks an operation that the indexing state rules forbid for every role (DELETE, TRUNCATE, or
-- an UPDATE of an immutable staging row). Used as BEFORE triggers.
CREATE FUNCTION dkms_reject_operation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  RAISE EXCEPTION USING
    MESSAGE = TG_OP || ' on ' || TG_TABLE_NAME || ' is not allowed by the indexing state rules',
    ERRCODE = 'integrity_constraint_violation';
  RETURN NULL;
END;
$$;

-- Blocks changes to the identity of an embedding profile. Only `active` may change (plan 5.1).
CREATE FUNCTION dkms_guard_embedding_profile_identity()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.model_id IS DISTINCT FROM OLD.model_id
     OR NEW.model_revision IS DISTINCT FROM OLD.model_revision
     OR NEW.dimensions IS DISTINCT FROM OLD.dimensions
     OR NEW.normalized IS DISTINCT FROM OLD.normalized
     OR NEW.distance_metric IS DISTINCT FROM OLD.distance_metric
     OR NEW.preprocessing_hash IS DISTINCT FROM OLD.preprocessing_hash
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION USING
      MESSAGE = 'embedding_profiles identity fields are immutable; only active may change',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Blocks changes to the lineage of a processing job (plan 5.1). Lease, status and retry fields
-- stay writable.
CREATE FUNCTION dkms_guard_processing_job_lineage()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.document_id IS DISTINCT FROM OLD.document_id
     OR NEW.document_version_id IS DISTINCT FROM OLD.document_version_id
     OR NEW.kind IS DISTINCT FROM OLD.kind
     OR NEW.pipeline_fingerprint IS DISTINCT FROM OLD.pipeline_fingerprint
     OR NEW.run_key IS DISTINCT FROM OLD.run_key
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION USING
      MESSAGE = 'processing_jobs lineage fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Generation rows: lineage is immutable, and READY and FAILED are terminal (plan 5.3, 8.2).
-- The only legal change of a BUILDING row is BUILDING -> READY or BUILDING -> FAILED, plus
-- writes to chunk_count and ready_at. The CHECK constraints below tie ready_at and chunk_count
-- to the READY status.
CREATE FUNCTION dkms_guard_index_generation_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.document_id IS DISTINCT FROM OLD.document_id
     OR NEW.document_version_id IS DISTINCT FROM OLD.document_version_id
     OR NEW.job_id IS DISTINCT FROM OLD.job_id
     OR NEW.claim_generation IS DISTINCT FROM OLD.claim_generation
     OR NEW.pipeline_fingerprint IS DISTINCT FROM OLD.pipeline_fingerprint
     OR NEW.embedding_profile_id IS DISTINCT FROM OLD.embedding_profile_id
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION USING
      MESSAGE = 'index_generations lineage fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  IF OLD.status IN ('READY', 'FAILED') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'index_generations in status ' || OLD.status || ' is terminal',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- A READY generation is never deleted. BUILDING and FAILED generations may be cleaned up
-- (plan MVP-029); a referenced generation is still refused by its foreign keys.
CREATE FUNCTION dkms_guard_index_generation_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF OLD.status = 'READY' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'a READY index generation cannot be deleted',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END;
$$;

-- Extraction insert: the owning generation must be BUILDING. A missing generation is left to the
-- composite foreign key, which reports the cross-tenant or cross-version mismatch.
CREATE FUNCTION dkms_require_building_extraction()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  SELECT g.status INTO gen_status
  FROM index_generations g
  WHERE g.tenant_id = NEW.tenant_id AND g.id = NEW.index_generation_id;
  IF FOUND AND gen_status <> 'BUILDING' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'extractions can only be staged for a BUILDING index generation',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Extraction update. Lineage is immutable. While the generation is READY, only the single
-- status transition BUILDING -> READY or BUILDING -> FAILED is accepted.
CREATE FUNCTION dkms_guard_extraction_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
     OR NEW.index_generation_id IS DISTINCT FROM OLD.index_generation_id
     OR NEW.document_id IS DISTINCT FROM OLD.document_id
     OR NEW.document_version_id IS DISTINCT FROM OLD.document_version_id
     OR NEW.parser_id IS DISTINCT FROM OLD.parser_id
     OR NEW.parser_version IS DISTINCT FROM OLD.parser_version
     OR NEW.options_hash IS DISTINCT FROM OLD.options_hash
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION USING
      MESSAGE = 'extractions lineage fields are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  SELECT g.status INTO gen_status
  FROM index_generations g
  WHERE g.tenant_id = OLD.tenant_id AND g.id = OLD.index_generation_id;
  IF gen_status = 'READY'
     AND NOT (OLD.status = 'BUILDING' AND NEW.status IN ('READY', 'FAILED')) THEN
    RAISE EXCEPTION USING
      MESSAGE = 'extractions of a READY index generation are immutable',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Extraction delete: refused while the owning generation is READY.
CREATE FUNCTION dkms_guard_extraction_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  SELECT g.status INTO gen_status
  FROM index_generations g
  WHERE g.tenant_id = OLD.tenant_id AND g.id = OLD.index_generation_id;
  IF gen_status = 'READY' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'extractions of a READY index generation cannot be deleted',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END;
$$;

-- Chunk insert: the owning generation must be BUILDING (plan 5.3 staging rule).
CREATE FUNCTION dkms_require_building_chunk()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  SELECT g.status INTO gen_status
  FROM index_generations g
  WHERE g.tenant_id = NEW.tenant_id AND g.id = NEW.index_generation_id;
  IF FOUND AND gen_status <> 'BUILDING' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'chunks can only be staged for a BUILDING index generation',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NEW;
END;
$$;

-- Chunk delete: refused while the owning generation is READY (cleanup of BUILDING and FAILED
-- generations is allowed).
CREATE FUNCTION dkms_guard_chunk_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
BEGIN
  SELECT g.status INTO gen_status
  FROM index_generations g
  WHERE g.tenant_id = OLD.tenant_id AND g.id = OLD.index_generation_id;
  IF gen_status = 'READY' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'chunks of a READY index generation cannot be deleted',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END;
$$;

-- Chunk embedding insert: the chunk's generation must be BUILDING, and the embedding must use
-- the generation's embedding profile. A missing chunk is left to the composite foreign key.
CREATE FUNCTION dkms_require_building_chunk_embedding()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  gen_status text;
  gen_profile uuid;
BEGIN
  SELECT g.status, g.embedding_profile_id INTO gen_status, gen_profile
  FROM chunks c
  JOIN index_generations g
    ON g.tenant_id = c.tenant_id AND g.id = c.index_generation_id
  WHERE c.tenant_id = NEW.tenant_id AND c.id = NEW.chunk_id;
  IF FOUND THEN
    IF gen_status <> 'BUILDING' THEN
      RAISE EXCEPTION USING
        MESSAGE = 'chunk embeddings can only be staged for a BUILDING index generation',
        ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF gen_profile IS DISTINCT FROM NEW.embedding_profile_id THEN
      RAISE EXCEPTION USING
        MESSAGE = 'chunk embedding profile must equal the index generation embedding profile',
        ERRCODE = 'integrity_constraint_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

-- Chunk embedding delete: refused while the chunk's generation is READY.
CREATE FUNCTION dkms_guard_chunk_embedding_delete()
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
      MESSAGE = 'chunk embeddings of a READY index generation cannot be deleted',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN OLD;
END;
$$;

-- -----------------------------------------------------------------------------
-- embedding_profiles (plan 5.1). One active profile per tenant. Exact model identity is
-- immutable. Dimension, normalization and distance metric are fixed for Stage 1.
-- -----------------------------------------------------------------------------
CREATE TABLE embedding_profiles (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  model_id text NOT NULL,
  model_revision text NOT NULL,
  dimensions integer NOT NULL,
  normalized boolean NOT NULL,
  distance_metric text NOT NULL,
  preprocessing_hash char(64) NOT NULL,
  active boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_embedding_profiles PRIMARY KEY (id),
  CONSTRAINT uq_embedding_profiles_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT ck_embedding_profiles_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_embedding_profiles_model_id
    CHECK (char_length(model_id) BETWEEN 1 AND 256 AND model_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_embedding_profiles_model_revision
    CHECK (char_length(model_revision) BETWEEN 1 AND 128 AND model_revision !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_embedding_profiles_dimensions CHECK (dimensions = 1024),
  CONSTRAINT ck_embedding_profiles_normalized CHECK (normalized IS TRUE),
  CONSTRAINT ck_embedding_profiles_distance_metric CHECK (distance_metric = 'cosine'),
  CONSTRAINT ck_embedding_profiles_preprocessing_hash
    CHECK (preprocessing_hash ~ '^[0-9a-f]{64}$')
);

CREATE UNIQUE INDEX uq_embedding_profiles_one_active_per_tenant
  ON embedding_profiles (tenant_id)
  WHERE active;

CREATE TRIGGER trg_embedding_profiles_guard_identity
  BEFORE UPDATE ON embedding_profiles
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_embedding_profile_identity();

CREATE TRIGGER trg_embedding_profiles_no_delete
  BEFORE DELETE ON embedding_profiles
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_operation();

CREATE TRIGGER trg_embedding_profiles_no_truncate
  BEFORE TRUNCATE ON embedding_profiles
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- processing_jobs (plan 5.1, 8.2). Lineage is immutable. Jobs are never deleted.
-- The claim query (plan 8.2) is served by ix_processing_jobs_due and
-- ix_processing_jobs_lease_expiry.
-- -----------------------------------------------------------------------------
CREATE TABLE processing_jobs (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  document_id uuid NOT NULL,
  document_version_id uuid NOT NULL,
  kind text NOT NULL,
  pipeline_fingerprint char(64) NOT NULL,
  run_key uuid NOT NULL,
  status text NOT NULL,
  step text NULL,
  attempts integer NOT NULL DEFAULT 0,
  max_attempts integer NOT NULL DEFAULT 5,
  next_attempt_at timestamptz NOT NULL DEFAULT now(),
  lease_owner text NULL,
  lease_until timestamptz NULL,
  claim_generation bigint NOT NULL DEFAULT 0,
  last_error_code text NULL,
  last_error_detail text NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_processing_jobs PRIMARY KEY (id),
  CONSTRAINT uq_processing_jobs_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_processing_jobs_lineage
    UNIQUE (tenant_id, document_id, document_version_id, id),
  CONSTRAINT uq_processing_jobs_run
    UNIQUE (tenant_id, document_version_id, kind, pipeline_fingerprint, run_key),
  CONSTRAINT fk_processing_jobs_version
    FOREIGN KEY (tenant_id, document_id, document_version_id)
    REFERENCES document_versions (tenant_id, document_id, id),
  CONSTRAINT ck_processing_jobs_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_processing_jobs_kind
    CHECK (kind IN ('INDEX_VERSION', 'REINDEX_VERSION')),
  CONSTRAINT ck_processing_jobs_pipeline_fingerprint
    CHECK (pipeline_fingerprint ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_processing_jobs_status
    CHECK (status IN ('PENDING', 'LEASED', 'RETRY_WAIT', 'SUCCEEDED', 'DEAD')),
  CONSTRAINT ck_processing_jobs_step
    CHECK (step IS NULL OR char_length(step) BETWEEN 1 AND 64),
  CONSTRAINT ck_processing_jobs_max_attempts CHECK (max_attempts > 0),
  CONSTRAINT ck_processing_jobs_attempts CHECK (attempts BETWEEN 0 AND max_attempts),
  CONSTRAINT ck_processing_jobs_claim_generation CHECK (claim_generation >= 0),
  CONSTRAINT ck_processing_jobs_lease_owner_format
    CHECK (lease_owner IS NULL
           OR (char_length(lease_owner) BETWEEN 1 AND 128 AND lease_owner !~ '[\x01-\x1f\x7f]')),
  -- A LEASED job always names its owner and its expiry.
  CONSTRAINT ck_processing_jobs_leased_requires_lease
    CHECK (status <> 'LEASED' OR (lease_owner IS NOT NULL AND lease_until IS NOT NULL)),
  CONSTRAINT ck_processing_jobs_last_error_code
    CHECK (last_error_code IS NULL OR char_length(last_error_code) BETWEEN 1 AND 128),
  CONSTRAINT ck_processing_jobs_last_error_detail
    CHECK (last_error_detail IS NULL OR char_length(last_error_detail) <= 2000)
);

-- At most one non-terminal job per document version (plan 5.1, 5.3).
CREATE UNIQUE INDEX uq_processing_jobs_one_active_per_version
  ON processing_jobs (tenant_id, document_version_id)
  WHERE status IN ('PENDING', 'LEASED', 'RETRY_WAIT');

-- Claimable due jobs (PENDING or RETRY_WAIT).
CREATE INDEX ix_processing_jobs_due
  ON processing_jobs (next_attempt_at)
  WHERE status IN ('PENDING', 'RETRY_WAIT');

-- Expired leases (LEASED).
CREATE INDEX ix_processing_jobs_lease_expiry
  ON processing_jobs (lease_until)
  WHERE status = 'LEASED';

CREATE TRIGGER trg_processing_jobs_guard_lineage
  BEFORE UPDATE ON processing_jobs
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_processing_job_lineage();

CREATE TRIGGER trg_processing_jobs_no_delete
  BEFORE DELETE ON processing_jobs
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_operation();

CREATE TRIGGER trg_processing_jobs_no_truncate
  BEFORE TRUNCATE ON processing_jobs
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- index_generations (plan 5.1, 5.3). One generation per claim attempt. READY and FAILED are
-- terminal. A READY generation is never changed or deleted.
-- -----------------------------------------------------------------------------
CREATE TABLE index_generations (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  document_id uuid NOT NULL,
  document_version_id uuid NOT NULL,
  job_id uuid NOT NULL,
  claim_generation bigint NOT NULL,
  pipeline_fingerprint char(64) NOT NULL,
  embedding_profile_id uuid NOT NULL,
  status text NOT NULL,
  chunk_count integer NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  ready_at timestamptz NULL,
  CONSTRAINT pk_index_generations PRIMARY KEY (id),
  CONSTRAINT uq_index_generations_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_index_generations_lineage
    UNIQUE (tenant_id, document_id, document_version_id, id),
  CONSTRAINT uq_index_generations_job_claim UNIQUE (job_id, claim_generation),
  CONSTRAINT fk_index_generations_version
    FOREIGN KEY (tenant_id, document_id, document_version_id)
    REFERENCES document_versions (tenant_id, document_id, id),
  CONSTRAINT fk_index_generations_job
    FOREIGN KEY (tenant_id, document_id, document_version_id, job_id)
    REFERENCES processing_jobs (tenant_id, document_id, document_version_id, id),
  CONSTRAINT fk_index_generations_profile
    FOREIGN KEY (tenant_id, embedding_profile_id)
    REFERENCES embedding_profiles (tenant_id, id),
  CONSTRAINT ck_index_generations_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_index_generations_claim_generation CHECK (claim_generation >= 1),
  CONSTRAINT ck_index_generations_pipeline_fingerprint
    CHECK (pipeline_fingerprint ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_index_generations_status
    CHECK (status IN ('BUILDING', 'READY', 'FAILED')),
  CONSTRAINT ck_index_generations_chunk_count
    CHECK (chunk_count IS NULL OR chunk_count >= 0),
  CONSTRAINT ck_index_generations_chunk_count_when_ready
    CHECK (status <> 'READY' OR chunk_count IS NOT NULL),
  CONSTRAINT ck_index_generations_ready_at
    CHECK ((status = 'READY') = (ready_at IS NOT NULL))
);

CREATE INDEX ix_index_generations_profile
  ON index_generations (tenant_id, embedding_profile_id);

CREATE TRIGGER trg_index_generations_guard_update
  BEFORE UPDATE ON index_generations
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_index_generation_update();

CREATE TRIGGER trg_index_generations_guard_delete
  BEFORE DELETE ON index_generations
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_index_generation_delete();

CREATE TRIGGER trg_index_generations_no_truncate
  BEFORE TRUNCATE ON index_generations
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- extractions (plan 5.1). Exactly one extraction per generation. Retries create another
-- generation, never an overwrite of a READY extraction.
-- -----------------------------------------------------------------------------
CREATE TABLE extractions (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  index_generation_id uuid NOT NULL,
  document_id uuid NOT NULL,
  document_version_id uuid NOT NULL,
  parser_id text NOT NULL,
  parser_version text NOT NULL,
  options_hash char(64) NOT NULL,
  structured_json_object_key text NOT NULL,
  extracted_text_object_key text NULL,
  page_count integer NULL,
  language_detected text NOT NULL,
  status text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_extractions PRIMARY KEY (id),
  CONSTRAINT uq_extractions_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_extractions_generation UNIQUE (index_generation_id),
  CONSTRAINT uq_extractions_lineage
    UNIQUE (tenant_id, document_id, document_version_id, index_generation_id, id),
  CONSTRAINT fk_extractions_generation
    FOREIGN KEY (tenant_id, document_id, document_version_id, index_generation_id)
    REFERENCES index_generations (tenant_id, document_id, document_version_id, id),
  CONSTRAINT ck_extractions_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_extractions_parser_id
    CHECK (char_length(parser_id) BETWEEN 1 AND 128 AND parser_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_extractions_parser_version
    CHECK (char_length(parser_version) BETWEEN 1 AND 64 AND parser_version !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_extractions_options_hash CHECK (options_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_extractions_structured_json_object_key
    CHECK (char_length(structured_json_object_key) BETWEEN 1 AND 512
           AND structured_json_object_key !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_extractions_extracted_text_object_key
    CHECK (extracted_text_object_key IS NULL
           OR (char_length(extracted_text_object_key) BETWEEN 1 AND 512
               AND extracted_text_object_key !~ '[\x01-\x1f\x7f]')),
  CONSTRAINT ck_extractions_page_count
    CHECK (page_count IS NULL OR page_count >= 1),
  CONSTRAINT ck_extractions_language_detected
    CHECK (language_detected IN ('en', 'es', 'und')),
  CONSTRAINT ck_extractions_status
    CHECK (status IN ('BUILDING', 'READY', 'FAILED'))
);

CREATE TRIGGER trg_extractions_require_building
  BEFORE INSERT ON extractions
  FOR EACH ROW EXECUTE FUNCTION dkms_require_building_extraction();

CREATE TRIGGER trg_extractions_guard_update
  BEFORE UPDATE ON extractions
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_extraction_update();

CREATE TRIGGER trg_extractions_guard_delete
  BEFORE DELETE ON extractions
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_extraction_delete();

CREATE TRIGGER trg_extractions_no_truncate
  BEFORE TRUNCATE ON extractions
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- chunks (plan 5.1, 5.2, 8.3). Staged rows: inserted only into a BUILDING generation, never
-- updated, and deletable only while the generation is not READY. Offsets are half-open
-- Unicode character indices into the canonical text.
-- -----------------------------------------------------------------------------
CREATE TABLE chunks (
  id uuid NOT NULL,
  tenant_id text NOT NULL,
  document_id uuid NOT NULL,
  document_version_id uuid NOT NULL,
  index_generation_id uuid NOT NULL,
  extraction_id uuid NOT NULL,
  ordinal integer NOT NULL,
  content text NOT NULL,
  content_hash char(64) NOT NULL,
  page_start integer NULL,
  page_end integer NULL,
  section_path jsonb NOT NULL,
  char_start integer NULL,
  char_end integer NULL,
  token_count integer NOT NULL,
  source_locator jsonb NOT NULL,
  language_config text NOT NULL,
  search_vector tsvector NOT NULL,
  identifier_vector tsvector NOT NULL,
  CONSTRAINT pk_chunks PRIMARY KEY (id),
  CONSTRAINT uq_chunks_tenant_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_chunks_extraction_ordinal UNIQUE (extraction_id, ordinal),
  CONSTRAINT fk_chunks_generation
    FOREIGN KEY (tenant_id, document_id, document_version_id, index_generation_id)
    REFERENCES index_generations (tenant_id, document_id, document_version_id, id),
  CONSTRAINT fk_chunks_extraction
    FOREIGN KEY (tenant_id, document_id, document_version_id, index_generation_id, extraction_id)
    REFERENCES extractions (tenant_id, document_id, document_version_id, index_generation_id, id),
  CONSTRAINT ck_chunks_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_chunks_ordinal CHECK (ordinal >= 0),
  CONSTRAINT ck_chunks_content CHECK (length(content) > 0),
  CONSTRAINT ck_chunks_content_hash CHECK (content_hash ~ '^[0-9a-f]{64}$'),
  CONSTRAINT ck_chunks_page_range
    CHECK (page_start IS NULL OR page_end IS NULL
           OR (page_start >= 1 AND page_start <= page_end)),
  CONSTRAINT ck_chunks_char_range
    CHECK (char_start IS NULL OR char_end IS NULL
           OR (char_start >= 0 AND char_start < char_end)),
  CONSTRAINT ck_chunks_token_count CHECK (token_count > 0),
  CONSTRAINT ck_chunks_section_path CHECK (jsonb_typeof(section_path) = 'array'),
  CONSTRAINT ck_chunks_source_locator CHECK (jsonb_typeof(source_locator) = 'object'),
  CONSTRAINT ck_chunks_language_config
    CHECK (language_config IN ('english', 'spanish', 'simple'))
);

CREATE INDEX ix_chunks_search_vector
  ON chunks USING gin (search_vector);

CREATE INDEX ix_chunks_identifier_vector
  ON chunks USING gin (identifier_vector);

CREATE INDEX ix_chunks_generation_ordinal
  ON chunks (tenant_id, index_generation_id, ordinal);

CREATE TRIGGER trg_chunks_require_building
  BEFORE INSERT ON chunks
  FOR EACH ROW EXECUTE FUNCTION dkms_require_building_chunk();

CREATE TRIGGER trg_chunks_no_update
  BEFORE UPDATE ON chunks
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_operation();

CREATE TRIGGER trg_chunks_guard_delete
  BEFORE DELETE ON chunks
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_chunk_delete();

CREATE TRIGGER trg_chunks_no_truncate
  BEFORE TRUNCATE ON chunks
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- chunk_embeddings (plan 5.1). VECTOR(1024) fixes the dimension in the column type. No ANN
-- index in Stage 1: retrieval is exact (plan 8.4). Same staging rules as chunks.
-- -----------------------------------------------------------------------------
CREATE TABLE chunk_embeddings (
  tenant_id text NOT NULL,
  chunk_id uuid NOT NULL,
  embedding_profile_id uuid NOT NULL,
  embedding vector(1024) NOT NULL,
  content_hash char(64) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_chunk_embeddings
    PRIMARY KEY (tenant_id, chunk_id, embedding_profile_id),
  CONSTRAINT fk_chunk_embeddings_chunk
    FOREIGN KEY (tenant_id, chunk_id) REFERENCES chunks (tenant_id, id),
  CONSTRAINT fk_chunk_embeddings_profile
    FOREIGN KEY (tenant_id, embedding_profile_id)
    REFERENCES embedding_profiles (tenant_id, id),
  CONSTRAINT ck_chunk_embeddings_tenant_id_format
    CHECK (char_length(tenant_id) BETWEEN 1 AND 128 AND tenant_id !~ '[\x01-\x1f\x7f]'),
  CONSTRAINT ck_chunk_embeddings_content_hash CHECK (content_hash ~ '^[0-9a-f]{64}$')
);

CREATE INDEX ix_chunk_embeddings_profile
  ON chunk_embeddings (tenant_id, embedding_profile_id);

CREATE TRIGGER trg_chunk_embeddings_require_building
  BEFORE INSERT ON chunk_embeddings
  FOR EACH ROW EXECUTE FUNCTION dkms_require_building_chunk_embedding();

CREATE TRIGGER trg_chunk_embeddings_no_update
  BEFORE UPDATE ON chunk_embeddings
  FOR EACH ROW EXECUTE FUNCTION dkms_reject_operation();

CREATE TRIGGER trg_chunk_embeddings_guard_delete
  BEFORE DELETE ON chunk_embeddings
  FOR EACH ROW EXECUTE FUNCTION dkms_guard_chunk_embedding_delete();

CREATE TRIGGER trg_chunk_embeddings_no_truncate
  BEFORE TRUNCATE ON chunk_embeddings
  FOR EACH STATEMENT EXECUTE FUNCTION dkms_reject_operation();

-- -----------------------------------------------------------------------------
-- Deferred publication constraints (plan 5.2). Added after index_generations exists.
-- All of them are DEFERRABLE INITIALLY DEFERRED: they are checked at COMMIT, so one publication
-- transaction may set generation READY, the version pointer and the search pointer in any order.
-- -----------------------------------------------------------------------------

-- (a) The active generation of a version must belong to that same document and version.
-- MATCH SIMPLE: a NULL pointer skips the check.
ALTER TABLE document_versions
  ADD CONSTRAINT fk_document_versions_active_generation
    FOREIGN KEY (tenant_id, document_id, id, active_index_generation_id)
    REFERENCES index_generations (tenant_id, document_id, document_version_id, id)
    DEFERRABLE INITIALLY DEFERRED;

-- (b) A non-NULL active generation must be READY. The current row is read at commit time, so
-- a later change within the same transaction is what gets checked.
CREATE FUNCTION dkms_check_version_active_generation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  current_active uuid;
BEGIN
  SELECT v.active_index_generation_id INTO current_active
  FROM document_versions v
  WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.id;
  IF current_active IS NOT NULL AND NOT EXISTS (
    SELECT 1
    FROM index_generations g
    WHERE g.tenant_id = NEW.tenant_id
      AND g.document_id = NEW.document_id
      AND g.document_version_id = NEW.id
      AND g.id = current_active
      AND g.status = 'READY'
  ) THEN
    RAISE EXCEPTION USING
      MESSAGE = 'active_index_generation_id must reference a READY generation of the same version',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER trg_document_versions_active_generation_ready
  AFTER INSERT OR UPDATE OF active_index_generation_id ON document_versions
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION dkms_check_version_active_generation();

-- (c) A search pointer may only name a version whose active generation is READY. A pointer to a
-- missing version is left to fk_documents_search_version (the composite foreign key).
CREATE FUNCTION dkms_check_document_search_version()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  current_search uuid;
  version_active uuid;
  version_status text;
BEGIN
  SELECT d.search_version_id INTO current_search
  FROM documents d
  WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.id;
  IF current_search IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT v.active_index_generation_id, g.status INTO version_active, version_status
  FROM document_versions v
  LEFT JOIN index_generations g
    ON g.tenant_id = v.tenant_id
   AND g.document_id = v.document_id
   AND g.document_version_id = v.id
   AND g.id = v.active_index_generation_id
  WHERE v.tenant_id = NEW.tenant_id
    AND v.document_id = NEW.id
    AND v.id = current_search;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  IF version_active IS NULL OR version_status IS DISTINCT FROM 'READY' THEN
    RAISE EXCEPTION USING
      MESSAGE = 'search_version_id must reference a version whose active index generation is READY',
      ERRCODE = 'integrity_constraint_violation';
  END IF;
  RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER trg_documents_search_version_ready
  AFTER INSERT OR UPDATE OF search_version_id ON documents
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION dkms_check_document_search_version();

-- (c, reverse) A version that is the search pointer of its document cannot lose its READY
-- active generation (no un-publishing of a searched version).
CREATE FUNCTION dkms_check_unpublish_searched_version()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  current_active uuid;
BEGIN
  IF EXISTS (
    SELECT 1
    FROM documents d
    WHERE d.tenant_id = NEW.tenant_id AND d.search_version_id = NEW.id
  ) THEN
    SELECT v.active_index_generation_id INTO current_active
    FROM document_versions v
    WHERE v.tenant_id = NEW.tenant_id AND v.id = NEW.id;
    IF current_active IS NULL OR NOT EXISTS (
      SELECT 1
      FROM index_generations g
      WHERE g.tenant_id = NEW.tenant_id
        AND g.document_id = NEW.document_id
        AND g.document_version_id = NEW.id
        AND g.id = current_active
        AND g.status = 'READY'
    ) THEN
      RAISE EXCEPTION USING
        MESSAGE = 'cannot unpublish a version that is the search version of its document',
        ERRCODE = 'integrity_constraint_violation';
    END IF;
  END IF;
  RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER trg_document_versions_searched_stays_published
  AFTER UPDATE OF active_index_generation_id ON document_versions
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION dkms_check_unpublish_searched_version();

-- -----------------------------------------------------------------------------
-- Privileges. Owner-only by default; then explicit runtime grants. The migration fails hard
-- when the runtime role does not exist, so the runtime grants can never be silently skipped.
-- No DELETE on processing_jobs, index_generations, extractions or embedding_profiles, no UPDATE
-- on chunks or chunk_embeddings, and no TRUNCATE for dkms_runtime.
-- -----------------------------------------------------------------------------
REVOKE ALL ON embedding_profiles, processing_jobs, index_generations, extractions,
              chunks, chunk_embeddings FROM PUBLIC;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dkms_runtime') THEN
    RAISE EXCEPTION USING
      MESSAGE = 'role dkms_runtime does not exist; migration 0003 cannot grant runtime privileges',
      HINT = 'Create the role first with infra/postgres-init/01-roles.sql (make migrate does this), then migrate again.',
      ERRCODE = 'undefined_object';
  END IF;
    -- embedding_profiles: identity is immutable; only active changes.
    GRANT SELECT, INSERT ON embedding_profiles TO dkms_runtime;
    GRANT UPDATE (active) ON embedding_profiles TO dkms_runtime;

    -- processing_jobs: lineage is never granted for UPDATE.
    GRANT SELECT, INSERT ON processing_jobs TO dkms_runtime;
    GRANT UPDATE (status, step, attempts, next_attempt_at, lease_owner, lease_until,
                  claim_generation, last_error_code, last_error_detail, updated_at, max_attempts)
      ON processing_jobs TO dkms_runtime;

    -- index_generations: lifecycle fields only. Terminal states are enforced by trigger.
    GRANT SELECT, INSERT ON index_generations TO dkms_runtime;
    GRANT UPDATE (status, chunk_count, ready_at) ON index_generations TO dkms_runtime;

    -- extractions: result fields only.
    GRANT SELECT, INSERT ON extractions TO dkms_runtime;
    GRANT UPDATE (status, page_count, language_detected, structured_json_object_key,
                  extracted_text_object_key)
      ON extractions TO dkms_runtime;

    -- chunks and chunk_embeddings: staged rows are inserted and deleted (cleanup), never updated.
    GRANT SELECT, INSERT, DELETE ON chunks TO dkms_runtime;
    GRANT SELECT, INSERT, DELETE ON chunk_embeddings TO dkms_runtime;
END;
$$;
