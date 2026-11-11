-- =============================================================================
-- 0006_upload_idempotency (S11-013c, ADR-014 decision 3, design 5.2 and 8.1, ADR-012 addendum).
--
-- Reversible. This file is executed by migrations/versions/0006_upload_idempotency.py. Its
-- downgrade drops only the columns and the index added here. It never touches original objects,
-- documents, document versions or audit rows. It refuses (raises) when superseded key epochs
-- exist, because the 0005 unique key cannot hold them; no row is deleted to make it pass.
--
-- Columns added to upload_operations:
--   content_sha256 char(64) NULL: sha-256 of the received FILE part, written at reservation for new
--     rows. Rows written before this revision stay NULL, because their object is not read here.
--   request_body_sha256 char(64) NULL: sha-256 of every byte of the received multipart BODY
--     (framing included), as streamed. Written at reservation for new rows. It is the value a
--     replay's Content-Digest is compared with. It is NOT part of request_hash.
--   expires_at timestamptz: end of the replay window. Backfilled as created_at + 48 hours, the
--     default of DKMS_IDEMPOTENCY_TTL_HOURS. Set NOT NULL only after the backfill.
--   key_epoch integer NOT NULL DEFAULT 1, CHECK (key_epoch >= 1): the epoch of the idempotency key.
--     An expired key starts a new epoch (ADR-012 addendum). Existing rows are epoch 1.
--
-- Constraint changes:
--   uq_upload_operations_idempotency is replaced by the same four columns plus key_epoch. Several
--   rows for one key are allowed only with distinct epochs. The one-live-row rule (at most one
--   non-expired row per key) is enforced by the application under SELECT ... FOR UPDATE of the
--   newest row, because now() is not allowed in a partial index predicate.
--   ix_upload_operations_expires_at: index for the expiry sweeper.
--
-- Roles: this script runs as the schema owner. dkms_runtime keeps its existing grants. The table
-- level INSERT grant covers the new columns, and no new UPDATE grant is needed.
--
-- Execution: online upgrades send this text through the DBAPI with no bind parameters. Offline
-- (--sql) emits it verbatim. Keep percent signs out of this file.
-- =============================================================================

ALTER TABLE upload_operations
  ADD COLUMN content_sha256 char(64) NULL,
  ADD COLUMN request_body_sha256 char(64) NULL,
  ADD COLUMN expires_at timestamptz NULL,
  ADD COLUMN key_epoch integer NOT NULL DEFAULT 1;

ALTER TABLE upload_operations
  ADD CONSTRAINT ck_upload_operations_content_sha256
    CHECK (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$'),
  ADD CONSTRAINT ck_upload_operations_request_body_sha256
    CHECK (request_body_sha256 IS NULL OR request_body_sha256 ~ '^[0-9a-f]{64}$'),
  ADD CONSTRAINT ck_upload_operations_key_epoch CHECK (key_epoch >= 1);

-- Backfill. The guard trigger (0001) fences only identity, reservation and allocation fields, so
-- this UPDATE touches expires_at alone.
UPDATE upload_operations
SET expires_at = created_at + interval '48 hours'
WHERE expires_at IS NULL;

ALTER TABLE upload_operations ALTER COLUMN expires_at SET NOT NULL;

ALTER TABLE upload_operations
  DROP CONSTRAINT uq_upload_operations_idempotency,
  ADD CONSTRAINT uq_upload_operations_idempotency
    UNIQUE (tenant_id, actor_user_id, endpoint_scope, idempotency_key, key_epoch);

CREATE INDEX ix_upload_operations_expires_at ON upload_operations (expires_at);
