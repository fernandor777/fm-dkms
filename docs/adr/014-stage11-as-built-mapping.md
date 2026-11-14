# ADR 014: Stage 1.1 as-built mapping and migration policy (S11-001)

Status: accepted (S11-001). Date: 2026-11-10. Decides how Stage 1.1 (design v0.3.0 §11, DKMS-011..017)
maps onto the as-built Stage 1 schema. It supersedes ADR-003 for migrations 0005 and later only.
Migrations 0001–0004 stay forward-only and are unchanged.

## Context

Design v0.3.0 specifies new tables and states (ACTIVE/RETIRED generations, `generation_embedding_status`,
`idempotency_keys`, `chunk_identifiers`, `document_relations`). The as-built Stage 1 already has
equivalents under other names. Design §11 says to map and extend rather than duplicate. The as-built
audit and an advisory review (read-only) found the points below. Every trigger, grant and check that
keys on the current states is in migrations 0003 and 0004.

## Decisions

1. **Generation lifecycle: keep BUILDING/READY/FAILED.** ACTIVE is READY and pointed to by
   `document_versions.active_index_generation_id`. RETIRED is READY and not pointed to. Reason: safety
   triggers, grants, publication checks and the search predicate all key on `status = 'READY'`
   (0003, 0004; `scope.py`). Adding states would rewrite about ten functions and create a second
   source of truth. The database already enforces one active generation per version through the single
   pointer column and its composite FK. Optional read-only view `index_generation_lifecycle` for operators.
   No migration for state; search results are unchanged by construction.

2. **`generation_embedding_status`: add the table (migration 0005).** Each generation has exactly one
   immutable profile today, and publication already refuses missing embeddings. The backfill writes
   `COMPLETE` for each READY generation with its own profile. It aborts first if any READY generation
   has missing embeddings. Publication writes the row in the same transaction. The semantic branch joins
   on `state = 'COMPLETE'`.

3. **Idempotency: keep `upload_operations`, its statuses and its error codes; add columns.** Clients
   see `UPLOAD_IN_PROGRESS` (OpenAPI, `api/errors.py`, `docs/contracts.md`), so no rename.
   Add `content_sha256 char(64) NULL` and `expires_at timestamptz` (backfilled as `created_at + TTL`).
   Mapping recorded in `docs/contracts.md`: IN_PROGRESS→IN_PROGRESS, COMMITTED→COMPLETED,
   `lease_until`→`locked_until`, `UPLOAD_IN_PROGRESS`≡`IDEMPOTENCY_KEY_IN_PROGRESS`.
   ABANDONED stays terminal (ADR-012). The design's "delete the row" is not adopted, because orphan
   cleanup depends on those rows. The expiry sweeper therefore only marks rows; reuse of an expired key
   is decided in S11-013c and recorded there.

4. **Poison jobs: the reaper writes `WORKER_CRASH_LOOP`** on the job, the audit event and the version
   when a lease expires with `attempts >= max_attempts`. `LEASE_EXPIRED` stays a recognised legacy value.
   Historical rows are not rewritten. The cap logic is already correct and a published version is never
   demoted.

5. **Lexical: add a new nullable `search_vector_simple` column; do not rebuild `identifier_vector`.**
   `identifier_vector` is `to_tsvector('simple')` without accent folding and Stage 1 queries it that way.
   A new column lets search keep the old vectors until each generation is refreshed (DKMS-014).
   Chunks are immutable (`trg_chunks_no_update`), so the refresh path in S11-014e must be chosen
   there: a new generation with embeddings copied (no model call) is the default. Relaxing the immutability
   trigger for lexical columns is rejected unless S11-014e shows the copy path is infeasible.
   Migration: `ADD COLUMN` nullable; `CREATE INDEX CONCURRENTLY` in a non-transactional Alembic block;
   `SET NOT NULL` only after the backfill.

6. **Migration policy (user decision, 2026-11-10): migrations 0005 and later are reversible.** Each has
   a `downgrade()` that is tested on a populated database and never drops or alters original objects.
   Migrations 0001–0004 keep the forward-only rule of ADR-003. Released revisions are never edited.

## Recorded deltas from design v0.3.0

- Dead-job code is `LEASE_EXPIRED` today, to become `WORKER_CRASH_LOOP` (decision 4).
- Publication fencing also requires `lease_until > now()` (`jobs.py`); design §8.3 allows an expired
  unreclaimed lease. Stricter and safe; kept.
- Lexical matching uses only the chunk's own config (`postgres_search.py`); design §7.6 queries both
  `dkms_es` and `dkms_en`. Fixed in S11-014d.
- Job deduplication uses `run_key` plus a one-active-job-per-version index, not the design's
  `(version, kind, fingerprint)` key. REFRESH_LEXICAL dedup must use this scheme.
- `(extraction_id, ordinal)` is equivalent to `(index_generation_id, ordinal)` because extraction and
  generation are 1:1.
- Model migration (one profile per generation) requires re-chunking unless the embedding trigger is
  relaxed. Out of scope for Stage 1.1; deferred to Stage 2.

## Consequences

- Stage 1 API contracts unchanged; OpenAPI diff must show only additions (S11-013/011/015).
- Migration checksums and `tests/integration/test_migration_000N.py` required for each 0005+ revision.
- Open for S11-013c: TTL value for `expires_at` and whether an expired key becomes reusable.

## Addendum (S11-013b): parser timeout default

- Old default: `DKMS_PARSER_TIMEOUT_SECONDS` = 300.
- New default: `DKMS_PARSER_TIMEOUT_SECONDS` = 240.
- `DKMS_WORKER_LEASE_SECONDS` stays at 300.
- Reason: design §8.2 requires the per-page and per-document parser timeouts to be strictly shorter
  than the worker lease. At 300 s the two were equal, so a parse could outlive its lease.
- Enforcement: `Settings` rejects `parser_timeout_seconds >= worker_lease_seconds`.
- Consequence: very large OCR runs longer than 240 s are now counted as parser timeouts (`PARSER_TIMEOUT`).
  Operators may raise `DKMS_PARSER_TIMEOUT_SECONDS` only together with `DKMS_WORKER_LEASE_SECONDS`,
  keeping the parser timeout strictly below the lease.

## Addendum (S11-011c): TENANT visibility API

- **Surface (additive).** `CollectionVisibility` gains `TENANT`. New `PATCH /v1/documents/{id}` with
  `visibility` and `If-Match` (strong `row_revision` ETag). Collection create and PATCH accept
  `visibility`. `GET /v1/collections` gains `scope` (`mine`, `shared`, `all`; default `all`, which is the
  previous result set). No existing field, path or error code is removed or renamed.
- **Document PATCH authority.** Writers only: owner or same-tenant admin, ACTIVE documents
  (`document_write_predicate`). Anyone else gets the uniform 404. This matches version append. The
  design's "owner/admin" is therefore kept, and TENANT readers get no write.
- **Sharing gate.** `DKMS_TENANT_VISIBILITY_REQUIRES_ROLE` (bool, default `false`) and
  `DKMS_TENANT_SHARING_ROLES` (comma list, default `DKMS_ADMIN`). Design v0.3.0 section 9 names one
  optional role (`TENANT_VISIBILITY_REQUIRES_ROLE`, example `DKMS_PUBLISHER`). This ticket follows the
  packet instead: a boolean switch plus a list of known roles. `DKMS_PUBLISHER` does not exist, so an
  unknown role fails startup. The gate applies to every change to `TENANT` (create, upload, PATCH) and
  never to a change to `PRIVATE`.
- **Refusal code.** A refused `TENANT` change is `403` with `code: HTTP_ERROR`. No new `ErrorCode` value
  is added. A dedicated code (for example `TENANT_SHARING_FORBIDDEN`) would be an additive enum change
  and can follow if clients need to tell it apart.
- **Audit.** `DOCUMENT_VISIBILITY_CHANGED` and `COLLECTION_VISIBILITY_CHANGED`, metadata `old` and `new`
  only.
- **Known gap.** `GET /v1/documents/{id}` returns no `ETag` header (the body carries `row_revision`).
  Adding it is a follow-up and was not part of this ticket.
