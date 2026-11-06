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
