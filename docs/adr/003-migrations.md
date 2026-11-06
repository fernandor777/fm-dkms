# ADR 003: Database migrations (Alembic only, roles, checksums)

Status: proposed (MVP-006). Date: 2026-11-05.

## Context

Plan section 4.2 selects Alembic as the single migration runner, with explicit PostgreSQL SQL
where SQLAlchemy cannot express the schema (composite deferrable foreign keys, triggers,
column-level grants). Plan section 5 requires schema owner and runtime roles to be separate.

## Decision

- **One runner.** Alembic revisions in `migrations/versions/`. Explicit SQL lives in
  `migrations/sql/`, read by the revision through a path relative to `migrations/`. No
  `create_all`, no startup DDL, no Flyway.
- **Forward-only.** Revision 0001 raises on downgrade. Recovery from a bad release is a tested
  backup/restore or a forward fix. Originals are never dropped to make a downgrade pass.
- **Migrator vs runtime roles.** The migrator is the `dkms` owner role (`DKMS_MIGRATION_DATABASE_URL`,
  read only by `migrations/env.py`). The API and worker use `dkms_runtime` (`DKMS_DATABASE_URL`),
  which is LOGIN without superuser, CREATEDB, CREATEROLE or BYPASSRLS, and has no CREATE on schema
  public. `infra/postgres-init/01-roles.sql` creates it. Runtime privileges are granted explicitly
  by each revision. PostgreSQL does not grant default privileges to the new role, so every revision
  that adds a table or a mutable column must grant it explicitly and add a permission test.
- **Column-level grants.** Original version fields (`document_id`, `version_number`,
  `object_key`, `sha256`, `size_bytes`, `mime_type`, `original_filename`, `created_by`,
  `created_at`) have no UPDATE grant to `dkms_runtime` and are also guarded by a trigger.
  Document identity and ownership fields (`owner_user_id`, `created_by`, `created_at`, `id`,
  `tenant_id`) are not updatable by runtime. Upload reservation identity, reservation keys and
  the `document_id`/`version_id` allocations are not updatable by runtime and are guarded by a
  trigger, so a replay always returns the same IDs. Audit events are INSERT and SELECT only.
  No revision in 0001 grants DELETE or TRUNCATE.
- **Missing runtime role is a hard failure.** Migration 0001 raises `undefined_object` if the
  `dkms_runtime` role does not exist, so the grants can never be silently skipped. Create the role
  with `infra/postgres-init/01-roles.sql` first (`make migrate` does this).
- **Checksums.** `migrations/checksums.json` records SHA-256 of every revision file and every
  `migrations/sql/*.sql`. `scripts/migration_checksums.py --check` runs in `make check` and fails on
  a changed or unrecorded file. A new revision is recorded explicitly with `--write` after review.
  Released files are never edited.
- **Single head.** `alembic heads` must show one head. Revision IDs stay within the 32-character
  `alembic_version` column.
- **Autogenerate disabled.** `migrations/env.py` sets `target_metadata = None`. The ORM models
  deliberately do not mirror CHECK constraints, triggers, deferred foreign keys or grants, so
  autogenerate and `alembic check` would be misleading. Every schema change is reviewed SQL.
- **Concurrency.** Online upgrades hold `pg_advisory_lock(727266000001)` (`MIGRATION_LOCK_ID`) for
  the whole run, so concurrent `alembic upgrade` processes serialize. Offline `--sql` takes no lock.
- **Checksum writes are add-only.** `scripts/migration_checksums.py --write` adds new entries and
  refuses to change any recorded digest, or to drop a recorded file (exit 1). The only exception is
  `--rebless-unreleased <REVISION>` for a revision that has never been released; it must name the
  revision explicitly. Released files are never re-blessed.
- **Evidence.** `alembic upgrade head --sql` output is reviewed manually.

## Consequences

- `make migrate` is the only migration entry point. It re-applies `01-roles.sql` before Alembic,
  because the Postgres init directory only runs on an empty data volume.
- Compose: `migrate` is a one-shot service. `api` waits for its successful completion (so
  `make infra-up` migrates first) and never migrates itself.
  The test stack runs `migrate` before the `test` service (`scripts/ci.sh`).
- Tests create a throwaway database per module and migrate it with the real Alembic CLI.
- Metadata size: the application enforces 16 KiB of compact canonical JSON (plan 5.1). The DB
  backstop is `octet_length(metadata::text) <= 32768` on `documents` and `audit_events`, because
  jsonb text output adds whitespace. A document at the application limit always inserts.
- The `char(64)` sha256 column rejects over-long values as a data error before CHECK runs.
- Trigger-level CHECKs are not used for TRUNCATE on FK-referenced tables: PostgreSQL refuses those
  statements first. The triggers remain as defence in depth.

## Unreleased revision reset

Revision 0001 has not been released. It was edited in place during MVP-006 review, so a
database that applied an earlier draft has a stale 0001. Developers reset only the persistent dev
volume, never a shared or released database:

```
docker compose -p dkms-dev -f compose.yaml down
docker volume rm dkms-dev-pgdata
make migrate
```

Never run `down -v` on `dkms-dev`. After 0001 is released, changes go in new revisions only.

## Revision 0002: collections (MVP-007)

`0002_collections` adds `collections` and `collection_documents` (plan 5.1). It is forward-only
and follows the 0001 conventions: explicit SQL in `migrations/sql/0002_collections.sql`, named
`pk_`/`uq_`/`fk_`/`ck_`/`ix_`/`trg_` constraints, and a hard failure when `dkms_runtime` is missing.

- **Flat only.** `parent_id` must be NULL, `visibility` must be `PRIVATE`, and names are not unique.
  There is no hierarchy and no unique-name constraint.
- **Context.** `context_type` and `context_id` are both NULL or both present. `context_system`
  requires the pair. Lengths are 1..64, 1..256 and 1..64, and values must contain a non-space
  character.
- **Memberships are tenant-safe.** Composite foreign keys `(tenant_id, collection_id)` and
  `(tenant_id, document_id)` use `ON DELETE RESTRICT`. A linked collection or document cannot be
  deleted, and archiving a collection keeps its memberships.
- **Membership rows are insert/delete only.** A trigger refuses any UPDATE, and `dkms_runtime`
  has no UPDATE grant on `collection_documents`.
- **Runtime grants.** `dkms_runtime` may SELECT and INSERT `collections` and UPDATE only
  `name, description, context_*, lifecycle_status, row_revision, updated_at`. It has no DELETE on
  `collections`. It may SELECT, INSERT and DELETE `collection_documents`. Identity, ownership and
  visibility are guarded by a trigger as a second line of defence.
- **No TRUNCATE trigger on `collection_documents`.** Memberships are not originals, and
  `dkms_runtime` has no TRUNCATE privilege. PostgreSQL refuses TRUNCATE of `collections` because
  it is referenced by a foreign key.

## Revision 0003: index pipeline (MVP-008)

`0003_index_pipeline` adds the durable indexing state (plan 5.1, 5.2, 5.3, 8.2, 8.3):
`embedding_profiles`, `processing_jobs`, `index_generations`, `extractions`, `chunks` and
`chunk_embeddings`. It is forward-only and follows the 0001/0002 conventions.

- **pgvector.** `CREATE EXTENSION IF NOT EXISTS vector` runs inside the migration. The migrator must
  be allowed to create it. If it is not, the migration fails and says that the extension must be
  pre-created by a privileged bootstrap (`CREATE EXTENSION vector` as a superuser). The installed
  `extversion` must be 0.8.0 or newer, or the migration raises. The migration never ALTERs or
  UPDATEs the extension. Stage 1 vectors are `vector(1024)` with no HNSW or IVFFlat index: retrieval
  is exact (plan 8.4).
- **Lineage.** Composite foreign keys carry document and version IDs, so a row cannot point at
  another tenant, document, version or generation. Generation, extraction and chunk relations
  include `(tenant_id, document_id, document_version_id, ...)`. A chunk's extraction must belong to
  its generation. A chunk embedding's profile must equal its generation's profile.
- **One active job per version.** A partial unique index covers `PENDING`, `LEASED` and
  `RETRY_WAIT`. A new job for the same version is allowed once the previous one is `SUCCEEDED` or
  `DEAD`. A job's lineage columns are immutable and jobs are never deleted.
- **Fenced generations.** `(job_id, claim_generation)` is unique. READY and FAILED generations are
  terminal. A generation's lineage is immutable. `ready_at` is set exactly when the status is READY,
  and `chunk_count` is set when it is READY.
- **Staging immutability.** Chunks and extractions are inserted only into a BUILDING generation.
  Chunks and chunk embeddings are never updated. They are deleted only while their generation is not
  READY, which is how cleanup of BUILDING and FAILED generations works (MVP-029). A READY generation
  is never deleted. A READY extraction is immutable, except that a status change from BUILDING to
  READY or FAILED is accepted while the generation is READY (the literal rule of 0003 plan 5.3).
- **Deferred publication constraints.** All are `DEFERRABLE INITIALLY DEFERRED`, so one transaction
  may set the generation READY, the active pointer and the search pointer in any order:
  - `fk_document_versions_active_generation` ties the active generation to its own document and
    version. A NULL pointer is skipped (MATCH SIMPLE).
  - `trg_document_versions_active_generation_ready` requires a non-NULL active generation to be READY.
  - `trg_documents_search_version_ready` requires a search pointer to name a version whose active
    generation is READY. A pointer to a missing version is left to the composite FK.
  - `trg_document_versions_searched_stays_published` refuses to unpublish (NULL or non-READY active
    generation) a version that is the search version of its document.
  - A historical READY generation of a SUPERSEDED version stays valid. Superseding never mutates or
    deletes a READY generation.
- **Runtime grants (explicit, column-level).** `embedding_profiles`: SELECT, INSERT, UPDATE(active).
  `processing_jobs`: SELECT, INSERT, UPDATE of the lease, status, retry and error columns.
  `index_generations`: SELECT, INSERT, UPDATE(status, chunk_count, ready_at). `extractions`: SELECT,
  INSERT, UPDATE of status and result columns. `chunks` and `chunk_embeddings`: SELECT, INSERT,
  DELETE. No DELETE on jobs, generations, extractions or profiles. No UPDATE on chunks or chunk
  embeddings. No TRUNCATE.
- **Profile seeding is not a migration.** `python -m dkms.cli seed-profile --tenant-id T` (or
  `make seed-profiles TENANT=T`) inserts the initial BGE-M3 profile with the migrator DSN. It uses
  the Settings default revision, the fixed identity in `dkms.cli.models`, and the SHA-256 of the
  documented `PREPROCESSING_SPEC`. It never downloads a model or contacts the network. It is
  idempotent. An active profile with a different identity is refused (exit 1).
- **Known limits, by design.** The database does not verify the chunk count against the number of
  chunks, the embedding content hash against the chunk hash, or the extraction status before a
  generation is marked READY. The publication service verifies these inside its locked transaction
  (plan 5.3).

### Consequence for migration 0001 tests

Migration 0001 tests written before 0003 set a search pointer to a version with no generation, and
set `active_index_generation_id` to an unknown generation. 0003 makes both invalid (plan 5.2). Those
tests must publish a READY generation first. They are not changed by this revision.

## Revision 0004: publication pointer lock

`0004_publication_lock` fixes a write skew in the 0003 deferred publication checks. It is
forward-only and follows the 0001-0003 conventions. Revision 0003 is released and unchanged.

- **The skew.** Under READ COMMITTED, one transaction sets `documents.search_version_id = V` and
  another sets `V.active_index_generation_id = NULL`. Each deferred check runs before the other
  transaction's write is visible, so both pass, and both commit. A document then points at a version
  with no READY active generation. `test_migration_0004.py` reproduced this on 0003 in both orders.
- **The fix.** `CREATE OR REPLACE FUNCTION` for the three 0003 trigger functions. Each takes
  `pg_advisory_xact_lock(hashtextextended('dkms_pub:' || tenant_id || ':' || version_id, 0))` as its
  first statement. The lock is exclusive and is released at COMMIT or ROLLBACK. The version is
  `NEW.id` for the active-generation check and the reverse check. For the search-pointer check it is
  the pointer value read at check time, which is `NEW.search_version_id` unless the transaction
  changed the pointer again. The state is read after the lock is taken, so the second checker sees
  the first checker's committed work. Triggers are unchanged; they keep the same function names.
- **Ordering.** A checker that takes the lock second waits for the first transaction to COMMIT or
  ROLLBACK, and then re-reads. If the first commits, the second sees its pointer and fails. If the
  first rolls back, the second passes.
- **Limits.** The lock protects only these three checks. Application code must not rely on it for
  other invariants. Transactions that take locks on several versions can deadlock; PostgreSQL
  detects this and aborts one of them. The lock adds one advisory lock per version update, which is
  the publication path, not a hot read path.
- **Privileges.** The functions keep the migrator as owner. `pg_advisory_xact_lock` and
  `hashtextextended` are executable by PUBLIC by default, so `dkms_runtime` needs no new grant.
