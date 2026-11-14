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

## Addendum (S11-014a): lexical schema, migration 0008

Migration `0008_lexical_search` (`migrations/sql/0008_lexical_search.sql`) adds the extensions
`unaccent` and `pg_trgm`, the configurations `dkms_es`, `dkms_en` and `dkms_simple` (design 7.6),
`chunks.search_vector_simple`, the `chunk_identifiers` table, and `REFRESH_LEXICAL` in the
`processing_jobs` kind CHECK. The revision id is 19 characters, within `alembic_version` varchar(32).

- **`search_vector_simple` stays NULLABLE (decision 5).** `NOT NULL` is not set by 0008. Chunks are
  immutable (`trg_chunks_no_update`), so existing rows cannot be backfilled in place. The backfill path
  is a new generation copy in S11-014e. `NOT NULL` stays deferred. The application may enforce it for new
  generations only, after S11-014c writes the column.
- **Index: plain `CREATE INDEX`, not `CONCURRENTLY` (deviation from decision 5 wording).** Migrations run
  inside one transaction (`migrations/env.py`). An Alembic autocommit block commits all earlier work
  unconditionally, so a later failure would leave DDL applied while `alembic_version` still says 0007.
  The GIN index therefore holds a SHARE lock on `chunks` while it builds. This needs driver acceptance.
  The alternative is a separate non-transactional revision or an operator runbook.
- **`chunk_identifiers` (design 5.2).** The tenant guard is the composite foreign key
  `(tenant_id, chunk_id) -> chunks (tenant_id, id)`, the same technique as `chunk_embeddings`. Kinds:
  `PERMIT_CASE`, `ARTICLE_REF`, `BOE_ID`, `CADASTRAL_REF`, `GENERIC_CODE`, `TITLE`, `DOCUMENT_REF` (titles
  and `document_references.ref_id`). Lengths: raw up to 512 characters (the title limit), norm up to 512.
  Immutable: UPDATE and TRUNCATE are refused for every role, and rows may be inserted only into BUILDING
  generations.
- **Runtime DELETE on `chunk_identifiers` (reconciles the packet).** `dkms_runtime` has SELECT, INSERT
  and DELETE, with DELETE refused by trigger while the chunk's generation is READY. This mirrors
  `chunk_embeddings`. Without DELETE, the foreign key would block deleting the chunks of a BUILDING or
  FAILED generation.
- **`REFRESH_LEXICAL` (additive API surface).** `JobKind` gains `REFRESH_LEXICAL`. It therefore appears in
  the `JobKind` enum of the processing and reindex schemas and in `docs/openapi.json`. Nothing else in the
  OpenAPI document changes. The enum change is additive and the only public change in this ticket.
- **Claim is fail-safe for the new kind.** The dispatch point is the claim query
  (`CLAIM_SQL` in `adapters/db/repositories/jobs.py`). The worker runs one handler for every leased job, and
  `JobLease` carries no kind. Before this addendum, the claim took any kind, so a `REFRESH_LEXICAL` row
  would have run as an index job. The claim now selects `kind IN ('INDEX_VERSION', 'REINDEX_VERSION')`.
  A `REFRESH_LEXICAL` row therefore stays PENDING with zero attempts until the S11-014e handler exists.
- **Open point for S11-014e.** `uq_processing_jobs_one_active_per_version` covers every kind. A PENDING
  `REFRESH_LEXICAL` job blocks an `INDEX_VERSION` or `REINDEX_VERSION` job for the same version until it
  finishes. S11-014e must choose the dedup and ordering rule (the accepted decision says to use
  `run_key` with the one-active index) before enqueuing.
- **Downgrade (decision 6).** `0008` refuses only while a `REFRESH_LEXICAL` job row exists. It then drops
  derived data only: the `chunk_identifiers` table, `chunks.search_vector_simple` with its index, the three
  configurations, and the REFRESH_LEXICAL CHECK value. It keeps the `unaccent` and `pg_trgm` extensions.

## Addendum (S11-014c): index write path and pipeline fingerprint schema 3

- **Vectors on new chunks.** `search_vector` is built with `dkms_es` (`es`), `dkms_en` (`en`) or
  `dkms_simple` (`und`), from `lexical_config_for`. `search_vector_simple` is always built with
  `dkms_simple`. `identifier_vector` is unchanged (`to_tsvector('simple')`). `chunks.language_config`
  keeps `english`, `spanish` and `simple` (its CHECK is unchanged). The three config names are constants.
- **Identifier rows, same fenced transaction.** `insert_chunks_batch` writes the chunk rows and then the
  `chunk_identifiers` rows (`executemany`, `ON CONFLICT DO NOTHING`), after the same fence and
  BUILDING check. Pattern rows come from `extract_identifiers` with the enabled kinds. `TITLE` and
  `DOCUMENT_REF` rows are written for the ordinal-0 chunk only, so each generation holds one set. Empty
  norms, values over 512 characters and values with control characters are skipped. Values are never
  logged. A stale claim gets `LeaseLost` and writes nothing.
- **Inputs read once per job.** `documents.title` is added to the existing source-version read. The
  reference IDs are one `document_references` read, in the same DOWNLOAD read transaction. No object IO or
  model call is inside a transaction.
- **Settings wiring.** `IndexingService` parses `Settings.identifier_patterns` with `parse_identifier_kinds`
  at construction. `insert_chunks_batch` takes `identifier_kinds`, `document_title` and `reference_ids` as
  required keyword arguments, so no caller can drop identifiers silently.
- **Fingerprint schema 3 (version change).** `PIPELINE_SCHEMA_VERSION` 2 becomes 3, and
  `pipeline_identity()["lexical"]` holds `version` (`lexical-v1`), `configs` (`dkms_es`, `dkms_en`,
  `dkms_simple`), the sorted enabled `identifier_kinds`, and `pattern_set_fingerprint()`. Every job
  fingerprint changes. The project is pre-release and has no deployed data. Existing READY generations
  keep their old fingerprint and are refreshed by `REFRESH_LEXICAL` (S11-014e). Reindex dedup does not
  use the fingerprint. It is the one-active-job-per-version index (see "Recorded deltas" above), so a
  reindex of an unchanged version is accepted or refused with `REINDEX_ALREADY_RUNNING` as before.
- **Transitional query behaviour (open until S11-014d).** The lexical branch still queries each chunk's
  own configuration (`spanish`, `english`, `simple`) through `postgres_search.py`. A new chunk's
  `search_vector` is built with `dkms_*`, which unaccents. An accented query term therefore does not
  match the FTS vector until S11-014d switches the query side. Verified on PostgreSQL 16:
  `websearch_to_tsquery('spanish','edificación') @@ to_tsvector('dkms_es','...edificación...')` is false,
  and the unaccented `edificacion` is true. Exact identifiers still match through `identifier_vector`.
  Generations built before S11-014c keep their old vectors until refreshed.

## Addendum (S11-014d): query side of lexical and identifier search

- **Lexical query over both configs (closes the Stage 1 delta for new chunks).** For chunks with
  `search_vector_simple` set (S11-014c), the FTS match is `search_vector @@ (websearch dkms_es OR websearch
  dkms_en)` or `search_vector_simple @@ websearch dkms_simple` (design 7.6). The rank is the greatest
  `ts_rank_cd` over the matched vectors. Accented queries match accented text in `es` and `und` chunks.
- **Legacy chunks keep the Stage 1 predicate until refresh.** A chunk with `search_vector_simple IS NULL`
  still matches through its own config (`language_config`) or the `identifier_vector` simple branch, with the
  same score as before. No `dkms_*` config is used for it. Decision 5 is unchanged: the column stays nullable
  and the refresh is S11-014e.
- **Identifier branch (design 5.2 and 7.6).** Exact lookup on `chunk_identifiers (tenant_id, identifier_norm)`,
  joined to the eligible scope. Exact before trigram. TITLE and DOCUMENT_REF rows count, so a reference finds
  its first chunk. The trigram fallback applies only to a query norm with no exact row in scope and a length of
  at least 5, and only to partial input (see the deviation below). Constants are listed in `docs/contracts.md`
  (S11-014d section).
- **Deviation from design 7.6 (driver decision, S11-014d option B).** Design 7.6 says "falling back to trigram
  similarity >= 0.6 for partial input". The first implementation applied `%` at 0.6 to any norm with no exact
  row. The Stage 1.1 e2e acceptance module then showed that a full-length sibling identifier returned a visible
  document: `mvp030cenv2` (unpublished) returned `mvp030cenv1` (norms `MVP030CENV2`, `MVP030CENV1`, similarity
  about 0.8). The fallback therefore reads "partial input" as a strict prefix: the stored norm must be strictly
  longer than the query norm and start with it (`starts_with`, bound, no LIKE), and must also pass
  the `%` operator at 0.6. Sibling identifiers of equal length, and near misses such as `GP-2026-0143` against `GP-2026-0142`,
  never match. `GP-2026-014` still finds `GP20260142`. The acceptance assertions are unchanged. This deviation
  is recorded here and needs no new ADR unless the driver asks for one.
- **Three-branch RRF with `w_id`.** Default `w_id` is 2.0 (`DKMS_SEARCH_IDENTIFIER_WEIGHT`, finite and
  greater than zero). Keyword mode fuses the identifier and lexical branches. Its `score_type` stays
  `keyword_rank`, and the score remains the lexical `ts_rank_cd` (0.0 for identifier-only chunks). Semantic
  mode is unchanged. `ScoreType`, the API schema and `docs/openapi.json` are unchanged. The only public
  change is the setting.
- **Deliberate limits.** The identifier branch uses `identifier_vector` for no new chunk. The trigram fallback
  is not used for norms of 4 characters or fewer, and it is capped at four statements per query. The fused
  RRF order can place a trigram chunk with a strong lexical hit ahead of an exact chunk without one (see the
  S11-014d section of `docs/contracts.md`).

## Addendum (S11-014e1): generation lexical fingerprint, migration 0009

- **Column (additive, reversible).** Migration `0009_generation_lexical_fp` adds
  `index_generations.lexical_fingerprint char(64) NULL` with CHECK `ck_index_generations_lexical_fingerprint`
  (NULL, or 64 lower-case hexadecimal characters). It has no default, so the table is not rewritten.
  Existing generations keep NULL. NULL means "lexical identity unknown", so the generation is stale.
- **Value.** SHA-256 of the canonical JSON (sorted keys, compact, UTF-8) of `pipeline_identity()["lexical"]`,
  from `compute_lexical_fingerprint(settings)` in `application/pipeline.py`. The function is pure. It reads
  the identifier pattern setting and the static lexical pins, never the embedding manifest. `pipeline_identity()`
  now builds its `lexical` block with the same helper (`lexical_identity`), and its output is unchanged
  (pinned by `tests/unit/test_lexical_fingerprint_s11_014e1.py`). `PIPELINE_SCHEMA_VERSION` stays 3.
- **Write path.** `IndexingRepository.create_generation_and_extraction` takes a required keyword
  `lexical_fingerprint` (no default). It must be 64 lower-case hex characters, checked before any SQL. The
  INSERT that creates the BUILDING generation writes it. `IndexingService` passes the value computed from its
  settings. Nothing else writes the column.
- **Immutability (decision 6 guard, no edit to 0003).** New trigger
  `trg_index_generations_guard_lexical_fingerprint` (`BEFORE UPDATE OF lexical_fingerprint`), with its own
  function `dkms_guard_index_generation_lexical_fingerprint`, refuses every change of the value for every role
  that does not disable triggers. A rewrite of the same value is allowed. The 0003 lifecycle guard is not replaced.
  It still refuses every change to a READY or FAILED generation.
- **Runtime privileges unchanged.** `dkms_runtime` keeps table-level SELECT and INSERT from 0003, so the INSERT
  covers the column. Its UPDATE grant is column-level (status, chunk_count, ready_at), so it cannot UPDATE the
  column. A new column gets no grant of its own.
- **No index.** The backfill reads READY generations per tenant. `uq_index_generations_tenant_id (tenant_id, id)`
  from 0003 already serves that path, so no index is added.
- **Downgrade never refuses.** It drops the trigger, its function, the CHECK and the column. The values are
  derived metadata: no original, chunk, embedding, job or READY state depends on them. Losing them makes every
  generation NULL, which the backfill treats as stale, so the result is safe (it rebuilds, it never trusts).
- **Consequence for S11-014e2.** The backfill enqueues `REFRESH_LEXICAL` for READY generations whose value is NULL
  or differs from the current `compute_lexical_fingerprint(settings)`. The REFRESH_LEXICAL handler and the claim
  change are not part of S11-014e1.
- **Renumbering.** The lexical fingerprint took revision 0009. Stage 1.1 backlog names of the following revisions
  move by one: S11-015a becomes 0010 and S11-016b becomes 0011.

## Addendum (S11-014e2): claim by kind, kind dispatch and the refresh cap

- **Lease carries the kind.** `JobLease.kind` is required and must be a `JobKind` (`ValidationError` otherwise).
  The claim row maps `kind` from `RETURNING j.*`. No migration and no API change: the kind values already exist.
- **Two-phase claim, one transaction.** Phase 1 is the existing `CLAIM_SQL`, unchanged, for `INDEX_VERSION` and
  `REINDEX_VERSION`. Phase 2 claims `REFRESH_LEXICAL` only when phase 1 returns nothing and the cap is positive.
  Phase 2 takes `pg_advisory_xact_lock(0x444B4D5352464C31)` in its own statement, then runs the claim in a second
  statement. The count of live refresh leases (`lease_until > clock_timestamp()`) therefore reads a snapshot taken
  after the lock is granted. The claim uses the same fence, lease, `claim_generation + 1`, `attempts + 1`,
  `attempts < max_attempts` and `next_attempt_at` rules.
- **Index work wins (one guard beyond the packet).** Phase 2 also refuses while any index job is due by the phase 1
  predicate, including one that another transaction holds locked (phase 1 skips it, so without this guard a refresh
  would be leased while an index job is due). Index jobs at the attempt cap are not due and do not block.
- **Cap.** `DKMS_REFRESH_LEXICAL_MAX_LEASED` (`Settings.refresh_lexical_max_leased`, integer, default 1, minimum 0).
  `0` disables refresh claims (phase 2 is skipped without the lock). Expired leases do not count, so an expired
  refresh job is reclaimed normally. The cap is database-wide, not per worker.
- **Reaper and failure.** No code change. The reaper, `fail` and `mark_version_processing` never filter by kind, and a
  version with an active generation is never changed by a refresh job's claim, failure or dead-letter (tests in
  `tests/integration/test_refresh_lexical_claim_s11_014e2.py`).
- **Dispatch.** `dkms.worker.dispatch.KindDispatchHandler` is the worker's handler (built by `wiring.build_pipeline`).
  It maps `INDEX_VERSION` and `REINDEX_VERSION` to the existing `IndexingPipelineHandler`, and `REFRESH_LEXICAL` to
  `RefreshLexicalPlaceholderHandler`, which raises `TerminalJobError('REFRESH_LEXICAL_NOT_IMPLEMENTED')`. Any other
  kind raises `TerminalJobError('UNSUPPORTED_JOB_KIND')`. `should_stop` is passed through unchanged and `cancel()` is
  forwarded to the running handler. The placeholder is replaced by S11-014e3.
- **Metrics.** `REFRESH_LEXICAL_NOT_IMPLEMENTED` and `UNSUPPORTED_JOB_KIND` are added to the closed
  `dkms_dead_jobs_total` label set. The job gauges have no kind label and are unchanged; refresh jobs count in
  `queued` and `dead` like any other job.
- **Dedup unchanged.** `uq_processing_jobs_one_active_per_version` still covers every kind (a pending refresh blocks
  an index or reindex job on the same version). Enqueueing (the backfill) is S11-014e4, which may change the dedup rule (the packet decision).

## Addendum (S11-014e3): REFRESH_LEXICAL copy path, publication guard and the one artifact copy

- **Path (decision 5, copy).** `RefreshLexicalService` copies the version's ACTIVE READY generation into a new BUILDING
  generation for the same embedding profile. Chunks are copied by ordinal (content, hash, locators, offsets and page
  range identical). Lexical vectors and identifier rows are written again with the current configuration. Embeddings
  are copied in SQL (`INSERT ... SELECT`, joined by ordinal and content hash), so no model is called. Details:
  `docs/contracts.md`, S11-014e3 section.
- **Object IO exception (driver decision a, this addendum).** The refresh makes exactly two object calls: one bounded
  read of the source canonical artifact, and one write of a rebound copy of it under the NEW generation's own derived
  key (`derived_artifact_key`). Nothing else is read or written, and no transaction is open during either call. The
  exception is limited to this one artifact per refresh. Parsing, chunking and embedding stay forbidden.
- **Why.** The packet first reused the source artifact key. The artifact carries the source's generation and extraction
  IDs, so `ReadService` refused the refreshed version's extraction with `INTERNAL_ERROR`. Relaxing the read-path identity
  check was ruled out. Rebinding the artifact keeps that check intact.
- **Rebind (pure, `adapters/parsing/artifact.py`, `rebind_artifact`).** Loads the source with `load_artifact`, refuses
  any stored (version, generation, extraction) that is not the expected one, and re-serializes with `serialize_artifact`,
  the indexing writer. Changed: top-level `generation_id` and `extraction_id`, and every whole-string occurrence of the
  old IDs in the optional `identity` object (the indexing pipeline writes them there). Unchanged: version, source hash,
  parser, language, page count, canonical text, blocks, locators and warnings. A block text that contains an ID is never
  edited. A rebind to the same IDs reproduces the input bytes (tested).
- **Chunk IDs.** The artifact holds no chunk IDs (schema 1). Chunk IDs in the database follow the indexing chunker's
  scheme, `uuid5(extraction_id, str(ordinal))`, applied to the NEW extraction. The copy therefore gives the same chunk IDs
  an index of the new extraction would give.
- **Order of IO.** The source read and the rebind run before any row exists, so a refused source leaves nothing behind.
  The rebound write runs after the generation row exists (as indexing does), so every object of a failed claim belongs
  to a generation row.
- **Failure modes.** Missing or corrupt source (or over the read limit, or an identity mismatch): terminal
  `REFRESH_SOURCE_INVALID`, nothing created. Store outage on the read or the write: retryable `STORAGE_UNAVAILABLE`. A
  write refused as a conflict: terminal `ARTIFACT_WRITE_FAILED`. A write failure after the row exists marks that
  generation FAILED.
- **Orphans (tested).** A claim that fails after its write leaves one object under its own FAILED generation's prefix.
  The existing reconciler (`GenerationReconciler.sweep_generations`, FAILED phase, after the grace period) deletes the
  objects under that generation's own derived prefix and never touches the source's artifact. Covered by
  `tests/integration/test_refresh_lexical_s11_014e3.py::test_a_failed_claim_that_wrote_its_artifact_is_cleaned_by_the_reconciler`.
- **R1 resolved.** The refreshed extraction no longer shares its artifact key with the source generation. The retention
  coupling recorded earlier is gone: a future purge of the source generation's prefix cannot break a refreshed version.
- **Pipeline fingerprint of a refreshed generation (recorded deviation from design 8.4).** The refreshed generation keeps
  the job's (= source's) `pipeline_fingerprint`, as the packet requires. Its lexical identity is recorded in
  `lexical_fingerprint`. A later index or reindex job uses the current fingerprint. S11-014e4 must enqueue
  REFRESH_LEXICAL jobs with the source generation's pipeline fingerprint; otherwise the preflight refuses them with
  `REFRESH_SOURCE_INVALID`.
- **Publication check-and-swap.** `PublicationService.publish` takes `expected_active_generation_id` (keyword, default
  None). When given, the check runs under the version lock. A changed active generation is denied with
  `GENERATION_MISMATCH`, which the refresh handler maps to terminal `REFRESH_SOURCE_CHANGED` (whatever the cause; a
  separate denial code would be an additive change to `PUBLICATION_DENIAL_CODES`, not made here). Index jobs pass nothing
  and are unchanged. The source generation stays READY and is no longer active.
- **Already current.** The job is recorded SUCCEEDED in the preflight transaction, fenced by lease and claim generation,
  with no generation and no object IO. `JobRepository.succeed_fenced` is the only new SQL write of this step.
- **Source preconditions.** READY generation, READY extraction, COMPLETE embedding status, and the job's pipeline
  fingerprint equal to the source's. Otherwise `REFRESH_SOURCE_INVALID`.
- **Dead-job labels.** `REFRESH_SOURCE_INVALID`, `REFRESH_SOURCE_CHANGED` and the retryable `DATABASE_ERROR` (a database
  error inside a copy transaction; driver text is dropped because it can echo chunk content) are added to the closed set
  of `dkms_dead_jobs_total`. `REFRESH_LEXICAL_NOT_IMPLEMENTED` stays declared (no path produces it now).
- **Wiring.** `build_pipeline` builds one object store and passes it to the index pipeline and to the refresh service.
- **Scope kept.** No migration, no route, DTO or OpenAPI change, and no change to the read path or to the pointer rules.
- **Validation.** make check exit 0; make test-unit exit 0 (2463 passed); make test-integration exit 0 (996 passed, 1
  deselected, 0 xfailed: the blocker test now passes); make repo-checks exit 0 (8/8); make test-e2e exit 0 (3 of 3, 535
  passed each). Not run: mutation probes of the copy and the rebind.
- **Next.** S11-014e4 (backfill enqueue with the fingerprint rule above, runbook, ADR).

## Addendum (S11-014e4): REFRESH_LEXICAL backfill (operator CLI, runbook)

- **Surface (operator CLI only; no API change).** `python -m dkms.cli refresh-lexical enqueue [--apply]
  [--limit N] [--tenant-id T] [--retry-dead] [--page-size N]` and `refresh-lexical status`. Both use the
  runtime DSN (`DKMS_DATABASE_URL`) and never read the migrator DSN. Exit codes match `reconcile`: 0
  finished, 1 operational failure, 2 usage or configuration. No route, DTO or OpenAPI change.
- **No migration and no grant change.** `dkms_runtime` already has INSERT on `processing_jobs` (0003), the
  SELECT it needs on the read tables, and INSERT on `audit_events` (0001). The backfill runs with those.
- **One eligibility rule.** A version is enqueued when its ACTIVE generation is READY with
  `lexical_fingerprint` NULL or different from `compute_lexical_fingerprint(settings)`, its embedding status is
  COMPLETE, its extraction is READY, it has no PENDING, LEASED or RETRY_WAIT job of any kind, and its newest
  REFRESH_LEXICAL job is not DEAD (unless `--retry-dead`). The first failing check is the skip reason:
  `no_complete_embedding`, `extraction_not_ready`, `active_job_exists`, `dead_refresh_exists`. The classification
  SELECT and the guarded INSERT share the predicates (`adapters/db/repositories/refresh_backfill.py`).
- **Run keys and dedup (the S11-014e open point, decided).** `run_key = uuid5(REFRESH_RUN_KEY_NAMESPACE,
  "<source generation id>:<lexical fingerprint>")`. The namespace is a fixed UUID, pinned by a unit test. The
  unique index `uq_processing_jobs_run` and the one-active index make a rerun a no-op. The INSERT repeats the
  predicates and uses `ON CONFLICT DO NOTHING` without a target, so a race is absorbed (reported as
  `insert_conflict`). `--retry-dead` uses a fresh uuid4 key for a version whose newest refresh job is DEAD, since
  that job already holds the uuid5 key. The one-active index is unchanged: a pending refresh blocks a reindex of
  its version (`409 REINDEX_ALREADY_RUNNING`), and the runbook uses waves to keep that backlog small.
- **Pipeline fingerprint.** The job takes the SOURCE generation's `pipeline_fingerprint`, read in the INSERT. The
  e3 preflight refuses any other value (the S11-014e3 handoff).
- **Waves and limit.** Candidates are read in keyset pages ordered by the source generation `(created_at, id)`.
  Each wave is one short transaction. `--limit` (1..10000, default 100) bounds the eligible versions of one run;
  `--page-size` (1..1000, default 100) bounds a wave. The dry run runs in `SET TRANSACTION READ ONLY`.
- **Version state unchanged.** The backfill writes only `processing_jobs` rows and audit rows. It never changes
  a version's `index_status`, `error_code`, active pointer, a document, an extraction, a generation or a chunk.
- **Audit (new additive action).** `REFRESH_LEXICAL_ENQUEUED`: one row per tenant per committed wave, in the same
  transaction as its inserts, outcome `SUCCESS`, actor `system:reconcile` (the operator CLI identity used by the
  reconcile CLI), no document or version ID, metadata `{"enqueued": n, "retry_dead": bool}`. The mutation audit
  convention (same transaction; an audit failure aborts the wave) applies. No existing action is renamed.
- **Report.** JSON with `schema_version` 1 and counts only (contracts, S11-014e4). No tenant, document, version,
  generation or job identifier and no title, content or identifier value appears in stdout or stderr.
- **Not decided here (driver decision needed before production).** Archived documents (`lifecycle_status =
  'ARCHIVED'`) are not excluded. The packet's eligibility list does not name the lifecycle, and the refresh preflight
  does not check it either. An archived document's stale generation is therefore refreshed too. A skip reason
  for archived documents would be an additive change and needs its own decision.
- **Rollback facts (decision 6).** Migration 0009's downgrade is never refused and drops only the column. Migration
  0008's downgrade refuses while any `REFRESH_LEXICAL` job row exists, and processing jobs cannot be deleted. After
  the first enqueue on a database, 0008 can be undone only by restoring a backup taken before it. The runbook
  `docs/runbooks/refresh-lexical-backfill.md` records these facts with the commands.
- **Tests.** `tests/unit/test_cli_refresh_lexical_s11_014e4.py` (parsing, bounds, exit codes, stdout, no migrator
  read), `tests/unit/test_refresh_lexical_backfill_s11_014e4.py` (run keys, skip precedence, report shapes, bounds,
  statement guards), `tests/integration/test_refresh_lexical_backfill_s11_014e4.py` (real PostgreSQL as
  `dkms_runtime`: dry run writes nothing; apply and reapply; current and stale classification; pending REINDEX,
  active refresh, DEAD refresh with and without `--retry-dead`; extraction and embedding skips; tenant scope;
  limit and waves; source fingerprint and run key; guarded insert and run-key conflict with the classification
  bypassed; audit per tenant and wave; no identifiers in output; status counts; the end-to-end refresh through the
  real worker handler, then a quiet second enqueue).

## Addendum (S11-015a): legal validity columns and document_relations, migration 0010

- **Revision.** `0010_validity_relations` (`migrations/sql/0010_validity_relations.sql`, executed by
  `migrations/versions/0010_validity_relations.py`), down_revision `0009_generation_lexical_fp`. Renumbered from the
  Stage 1.1 draft name "0008" (see the S11-014a and S11-014e1 addenda).
- **Documents validity (additive, nullable).** `documents.valid_from date NULL` and `documents.valid_to date NULL`,
  with CHECK `ck_documents_valid_range`: `valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from`. They
  describe the instrument (entry into force and repeal), not the file revision. No default, so no rewrite; existing
  documents keep NULL, which means "validity not recorded". There is no backfill.
- **Mutability (grants only, no trigger).** `dkms_runtime` gets `UPDATE (valid_from, valid_to)` on `documents`, the
  same column-level pattern as `visibility` (0007) and `row_revision` (0001). No other documents grant changes. The
  range CHECK also applies to runtime writes. The application writes these fields with `row_revision` and audit
  (S11-015c).
- **document_relations (DKMS-015).** Columns `tenant_id`, `source_document_id`, `target_document_id`, `relation_type`
  (CHECK: `SUPERSEDES`, `AMENDS`, `REPEALS`, `RELATED`), `effective_date date NULL`, `created_by text`,
  `created_at timestamptz`. Primary key `(tenant_id, source_document_id, target_document_id, relation_type)`. Composite
  foreign keys `(tenant_id, source_document_id)` and `(tenant_id, target_document_id)` reference
  `documents (tenant_id, id)`, so a relation cannot cross tenants. That unique key already exists (`uq_documents_tenant_id`,
  0001), so no constraint was added to `documents`. `ck_document_relations_no_self` refuses `source = target`. Index
  `ix_document_relations_target (tenant_id, target_document_id, relation_type)` serves the incoming-relation lookup.
- **Privileges.** `dkms_runtime` gets SELECT, INSERT and DELETE on `document_relations`. There is no UPDATE grant, so a
  relation is created or removed, never edited. Nothing is granted to PUBLIC. Relations never grant access; the read and
  write rules (S11-015c, S11-015d) are enforced by the application.
- **No trigger on document_relations.** Unlike `collection_documents` (0002), the table has no no-update trigger. The
  runtime cannot UPDATE through its grants. The migrator can, as for every table it owns. This is a deliberate
  difference that the driver may reverse.
- **Downgrade never refuses, and it LOSES DATA (decision 6: reversible, with data loss, S11-015a).** The downgrade drops the
  `document_relations` table, so every relation row is deleted, and drops `valid_from` and `valid_to`, so every stored
  validity date is deleted. Both are user-entered legal metadata, not derived values and not originals. Nothing else
  depends on them. Originals, document versions, the other document columns, chunks, generations, jobs and
  extensions are untouched. Unlike 0009, whose dropped values are rebuilt by the backfill, this loss cannot be rebuilt
  by the system. An operator who needs the data must take a backup before the downgrade. A later upgrade starts with
  empty relations and NULL validity dates. Rolling back after data entry is therefore roll-forward or restore from
  backup. This addendum is the only record of that rule; the runbook does not yet mention 0010 (not in S11-015a scope).
- **Tests.** `tests/integration/test_migration_0010.py` (real PostgreSQL): populated 0009 upgrade keeps every row; the
  range CHECK and the runtime's write under it; self, cross-tenant, unknown-document, duplicate-key and type
  refusals; runtime INSERT, SELECT and DELETE without UPDATE; exact documents UPDATE grant set; downgrade with
  relations present keeps documents and the 0009 objects; upgrade, downgrade, upgrade round trip with the documented
  loss; offline SQL emission. The HEAD pins in the other migration test modules moved to `0010_validity_relations`.
  The 0009 test module pins its own revision where it asserts the 0009 state.
- **Not in this addendum.** No ORM mapping for the new columns or table, no API, schema, OpenAPI, search or read
  predicate change, no relation or validity endpoint. Those belong to S11-015b to S11-015d.

## Addendum (S11-015b): currency block on search and document reads (additive API, ORM mapping)

- **Scope.** The currency block of design 6.5: `is_latest_version`, `current_version_number`,
  `newer_version_status` (only when not latest), `valid_from`, `valid_to`. The search response adds
  `stale_result_count`. `legally_superseded` and `validity_status` are NOT implemented here (S11-015d
  and S11-015e); they are absent from the schema. Stage 1 clients ignore every added field. No migration. No endpoint.
- **ORM mapping (no DDL).** `DocumentRow` maps `valid_from` and `valid_to` (`Date`, nullable).
  `DocumentRelationRow` maps `document_relations` (four-column primary key, `effective_date`,
  `created_by`, `created_at`). `tests/integration/test_migration_0010.py` checks both against the
  database columns and the primary key.
- **Derivation (pure).** `dkms.domain.currency`: `newer_version_status(index_status)` maps
  STORED and QUEUED to QUEUED, PROCESSING to PROCESSING, RETRY_WAIT to RETRY_WAIT and FAILED to FAILED. Every other status (SUPERSEDED,
  or an unknown value) maps to nothing, so the field is omitted, and nothing is logged.
  `is_latest_version` is `version_id == documents.current_version_id` (false when there is no current
  pointer). `newer_version_status` is taken from the CURRENT version's index status, and only when the
  hit is not latest. `GET /v1/documents/{id}` describes its current version, so its block is latest by
  definition when a current version exists.
- **One statement.** The search hydration (`search_service._search_cited`) and the document reads
  (`ReadRepository.document_page`, `document_detail`) join `documents.current_version_id` to a second alias
  of `document_versions` (`dkms.adapters.db.currency`). The join is LEFT OUTER on the composite key
  `(tenant_id, document_id, id)`, which the deferred FK `fk_documents_current_version` makes exact. It
  is a primary-key lookup per row already fetched. It cannot remove or duplicate a row. No per-result
  query is added (an integration test counts statements for one and for three results).
- **Authorization unchanged.** `scope.py` stays the only read-predicate authority. The new join adds
  no predicate to the WHERE clause (a unit test compares the compiled WHERE text). The tenant term of
  the join is part of the ON clause only.
- **Document GET and lists.** `GET /v1/documents/{id}` returns `DocumentCurrencyDetailView` (the
  detail view plus `currency`). The list endpoints, the collection document list and the visibility
  PATCH response keep `DocumentDetailView` and expose no `currency`. The record that feeds them
  carries the block, so exposing it later is a DTO change only.
- **READY decision.** Publication sets `index_status = READY` together with the search pointer, so a
  READY current revision is already published and a hit on an older revision is a historical one. READY
  therefore maps to nothing: the field is omitted. `test_historical_hit_after_publish_omits_newer_status` pins it.
- **OpenAPI (additive).** `docs/openapi.json` gains `CurrencyView`, `NewerVersionStatus` and
  `DocumentCurrencyDetailView`, and the `SearchResult.currency` property. `SearchResponse` gains
  `stale_result_count` (required, integer, minimum 0). `GET /v1/documents/{id}` refers to
  `DocumentCurrencyDetailView`. No property is removed or renamed. The new `required` entries are the
  only changes to existing schemas, and they are additive for response models.
- **Tests.** `tests/unit/test_currency.py` (every `VersionIndexStatus` member has an expectation; omission
  and no logging; latest and non-latest derivation; DTO shape; compiled-SQL invariants),
  `tests/integration/test_currency_s11_015b.py` (real PostgreSQL: the four v2 states through the real
  queue, the published state, the historical scope, stale counts with hidden and other-tenant
  documents, document GET and list, ISO validity dates, statement count per request, absent current
  pointer). Existing pins edited, each forced by a required field or a regenerated snapshot, are listed in
  the S11-015b report.
- **Not in this addendum.** `legally_superseded` (S11-015d), `validity_status` and `filters.valid_on`
  (S11-015e), the relation and PATCH endpoints (S11-015c), the p95 overhead measurement (S11-015f).

## Addendum (S11-015c): validity PATCH, upload validity and document relations (additive API, no migration)

- **Scope.** `PATCH /v1/documents/{id}` takes `valid_from` and `valid_to` next to `visibility`. Upload metadata takes
  the same two optional dates. `/v1/documents/{id}/relations` gets GET (both directions, visible ends only), POST and
  DELETE. Audit actions `DOCUMENT_VALIDITY_CHANGED`, `DOCUMENT_RELATION_ADDED`, `DOCUMENT_RELATION_REMOVED`. No
  migration, no `ErrorCode` value, no change to `scope.py` or to any read predicate.
- **Range rule.** `valid_to` before `valid_from` is 422 `VALIDATION_ERROR`. For a PATCH the range is checked against the
  MERGED stored values under the row lock (a request naming only `valid_to` is checked with the stored `valid_from`).
  The same rule is the database CHECK (0010), which stays the last guard.
- **Null semantics.** An explicit null on a date clears it. `visibility: null` and `{}` are 422. Absent and null are
  distinguished by the set of fields the request sent, not by the value.
- **Revision and audit.** A patch that changes visibility or validity is one `row_revision` increment in one UPDATE,
  with one audit row per kind of change in the same transaction. A no-op stays a no-op (no revision, no audit).
  Relation writes do not change the source's `row_revision` or ETag, and create needs no `If-Match`.
- **Upload hash.** The idempotency request hash includes a validity date only when the client sent it. A Stage 1 request
  therefore hashes exactly as before S11-015c, and a retry of an in-flight Stage 1 upload still matches.
- **Relation authorization.** Create and delete: WRITE on the source (ACTIVE, owner or same-tenant admin, through the
  write predicate under `FOR NO KEY UPDATE`) AND READ on the target (`document_read_predicate`). `FOR NO KEY UPDATE`
  rather than `FOR UPDATE` avoids a deadlock between two reverse-direction creates, because `FOR UPDATE` conflicts with
  the `FOR KEY SHARE` that each insert's foreign-key check takes on the other document. Any failure is `404 DOCUMENT_NOT_FOUND`,
  never 403. List: READ on the path document, and only relations whose other end is readable, filtered in SQL by the
  same predicate applied to the other end. Relations grant no access.
- **Driver decision point (DELETE needs the target readable).** The backlog wording names write on the source only. The
  implementation also requires the target to be readable, so that a caller cannot learn that a relation to an unreadable
  document exists (204 versus 404), and so that DELETE follows the same visibility as the list. Cost: after a target is
  made PRIVATE again, the source's owner cannot remove the relation; an admin can. Alternative: drop the target check on
  DELETE (one line in `DocumentRelationService.remove`) and accept that existence of a relation to a UUID the caller
  already holds is observable. Decide before S11-017.
- **HTTP shape decisions.** DELETE takes `target_document_id` and `relation_type` as query parameters (no existing DELETE
  carries a body; the design fixes the path). Duplicate create is 409 with code `HTTP_ERROR`, the S11-011c precedent that
  avoids a new `ErrorCode` (`tests/contract/test_error_codes_contract.py` pins the list). A missing relation on DELETE is
  404 `NOT_FOUND`. The list is not paginated: it holds every visible relation of one document (no cursor, no count). A
  relation list read is not audited, because the issue names only the add and remove events.
- **Naming kept for OpenAPI.** The PATCH body class stays `DocumentVisibilityPatch` (its OpenAPI component name). Renaming
  it would remove a component from the published document, which the additive rule forbids. Its docstring states the
  scope.
- **OpenAPI.** Additive, with one relaxation: `visibility` is no longer required in the PATCH body and its schema is
  nullable (the server still refuses null). `DocumentDetailView` gains required nullable `valid_from` and `valid_to`.
- **Tests.** `tests/unit/test_validity_relations_s11_015c.py` (pure rules, DTOs, request hash regression, route
  mapping with fake services, OpenAPI). `tests/integration/test_validity_relations_s11_015c.py` (real PostgreSQL and S3:
  PATCH set, clear, range against stored values, If-Match 428/412, no-op, one revision for two audits, owner and admin,
  upload dates, relation CRUD, duplicate, self, hidden ends, flips, cross-tenant, audit content).
  `tests/security/test_relations_http.py` (cross-tenant, same-tenant non-owner, unreadable PRIVATE end, flips, audit).
  `tests/e2e/authz_matrix.py` gains the three relation routes (route count 22 to 25) and the relation cases; `world.py`
  creates the scratch relation for a DELETE success case, on scratch resources only.
- **Existing pins edited (additive).** `tests/contract/snapshots/create_document_metadata.json` and `document_view.json`
  (two date fields each, regenerated with `UPDATE_SNAPSHOTS=1`). `tests/e2e/test_authz_matrix.py` route count 22 to 25.
- **Not in this addendum.** `legally_superseded` (S11-015d), `validity_status` and `filters.valid_on` (S11-015e), the
  relation-based search flag, and any change to the search response.

## Addendum (S11-015d): legally_superseded through readable sources only (additive API, no migration)

- **Scope.** `legally_superseded` joins the currency block of every search hit and of `GET /v1/documents/{id}`.
  `stale_result_count` counts a result once when it is not latest OR legally superseded. No migration, no
  endpoint, no `ErrorCode`, no change to any WHERE term or to the list endpoints. `validity_status` and
  `filters.valid_on` are NOT part of this addendum (S11-015e).
- **Rule.** True iff a `document_relations` row exists with `target_document_id` = the document, the same tenant,
  `relation_type` in (`SUPERSEDES`, `REPEALS`), and its SOURCE document passes `document_read_predicate` for the
  caller. `AMENDS` and `RELATED` never set it. Archived sources follow the predicate: it has no lifecycle term.
- **Decision: omit the key when false.** The design v0.3.0 example (section 6.5) shows `"legally_superseded": false`.
  The acceptance criterion says the key is ABSENT when the superseding document is hidden. We follow the acceptance
  and omit the key whenever the value is false, so the wire never carries `false` or `null` for this field. A
  hidden superseder is then indistinguishable from none, which is the no-leak requirement. Clients read an absent
  key as false. `CurrencyView` uses `Field(exclude_if=...)` exactly as `newer_version_status` does. The OpenAPI
  property is optional with `default: false` (additive). The design example is not changed by this addendum.
- **One predicate authority, aliased.** `document_read_predicate(identity, document=DocumentRow)` takes the documents
  entity as an optional argument. The default keeps every existing caller unchanged. The flag reads the source
  through `aliased(DocumentRow, name="superseding_document")`. The alias changes only the table name in the SQL. The
  security test `tests/security/test_authorization_sql.py::test_aliased_document_predicate_is_the_same_authority_on_the_alias`
  pins that the alias carries the same terms. The source guard for inline owner and TENANT predicates still passes
  unchanged.
- **Shape.** One `EXISTS` in the SELECT list, correlated to the enclosing `documents` row by `(tenant_id, id)`,
  joining the relation to its source by the composite key `(tenant_id, source_document_id)`. It is added to the
  search hydration and to the document detail statement (`adapters/db/currency.py`, `legally_superseded_column`). It
  is not a WHERE term, so a unit test pins that the compiled WHERE clause is identical with and without it. No
  per-row query and no join that can multiply rows. The list endpoint does not compute the flag (list items carry no
  currency block), so `DocumentPageRow.legally_superseded` stays False there, by design.
- **Planner evidence (disposable PostgreSQL 16 with pgvector, 5000 documents, 400 relations, analyzed).** A
  single-document lookup (the GET statement) reads the relation through `ix_document_relations_target` with the
  target condition as the index condition, and the source through `uq_documents_tenant_id`. With sequential scans
  disabled for the EXPLAIN only, the planner chooses that index path. With the default planner a 200-row relations
  table is scanned sequentially, which is correct at that size. The integration test
  `test_the_document_read_finds_the_superseding_relation_through_the_target_index` pins that the index is usable.
  A tenant-wide statement (the search shape) is different. The planner rewrites the correlated EXISTS into one set
  built per statement from the tenant's SUPERSEDES and REPEALS rows (a hashed subplan). The result is identical
  (verified against an independent set query: zero mismatches), but the cost grows with the tenant's relation rows,
  not with the hit count. The relation table is small for legal links. S11-015f measures this on the pilot corpus. If
  it is not acceptable, the remedy is a different statement shape (not a different predicate), decided then.
- **Mutation probe (recorded).** The `document_read_predicate` term of the EXISTS was replaced by a non-null test
  (the source's owner and visibility terms dropped) on a copy, the focused integration run was executed, and four
  tests failed: `test_a_source_the_caller_cannot_read_leaves_no_trace`,
  `test_the_source_is_judged_by_the_document_read_predicate[other_member_hidden]`,
  `test_a_tenant_flip_of_the_source_is_visible_on_the_next_request` and `test_the_flag_adds_no_statement_per_result`.
  The file was restored and its SHA-256 matched the pre-probe copy.
- **Tests.** `tests/unit/test_currency.py` (count rule, omission, DTO, compiled EXISTS shape, WHERE unchanged).
  `tests/security/test_authorization_sql.py` (alias predicate). `tests/integration/test_legally_superseded_s11_015d.py`
  (real PostgreSQL and the HTTP routes): readable REPEALS acceptance; hidden PRIVATE source (no key, no count, no
  leak, owner and admin see it); TENANT flip by PATCH visible on the next request; archived readable source; the
  four relation types; the historical hit and the latest hit of a superseded document, each counted once; cross-tenant
  relation refused (404 over HTTP and the composite foreign key on a direct insert); result set, scores and order
  unchanged by relations; statement count equal for one and three results; the target-index usability check.
- **Existing pins edited (forced, additive).** `tests/unit/test_currency.py`: `test_legally_superseded_and_validity_status_are_not_accepted_in_stage_1_1`
  became `test_legally_superseded_is_omitted_when_false_and_present_when_true` (old: `legally_superseded` rejected by the
  DTO; new: accepted, omitted when false, sent when true) and `test_validity_status_is_not_accepted_in_stage_1_1` keeps
  only the `validity_status` rejection. `test_currency_from_mapping_reads_the_labelled_columns` gained the new label
  (the mapping now reads it). `add_currency` takes the identity (old: `add_currency(stmt)`, new: `add_currency(stmt,
  identity)`) in the two SQL-shape tests. The WHERE-clause test compares the `whereclause` object instead of splitting
  the compiled text on the first WHERE, because the new SELECT-list subquery has its own WHERE. Snapshots
  `tests/contract/snapshots/search_response.json` and `docs/openapi.json` gained the one optional property (additive,
  regenerated with `UPDATE_SNAPSHOTS=1` and `scripts/repo_checks.py --write-openapi`).
- **Not in this addendum.** `validity_status` and `filters.valid_on` (S11-015e). The p95 overhead and the tenant-wide
  plan measurement (S11-015f). Exposing the flag on the list endpoints (a DTO change only, if ever wanted).

## Addendum (S11-015e): validity_status, as_of and filters.valid_on (additive API, no migration)

- **Scope.** Every search hit and `GET /v1/documents/{id}` carry `currency.validity_status`. The search request takes
  `as_of` and `filters.valid_on`. The search response echoes `as_of`. `GET /v1/documents/{id}` takes `as_of`, and
  `GET /v1/documents` takes `valid_on`. No migration, no new `ErrorCode`, no change to any authorization term.
- **Status rule (pure, `dkms.domain.currency.validity_status`).** Both dates absent: `UNKNOWN`. `as_of` before
  `valid_from`: `NOT_YET_IN_FORCE`. `valid_to` present and `as_of` after it: `EXPIRED`. Otherwise `IN_FORCE`.
  `valid_to` is INCLUSIVE: `as_of == valid_to` is `IN_FORCE`. `valid_from` is inclusive for the same reason.
- **Date of the statuses.** The request `as_of`, else `filters.valid_on`, else today in the tenant time zone. When
  both `as_of` and `valid_on` are given they must be equal, otherwise 422 `VALIDATION_ERROR`. An impossible date is
  422 (`IsoDate` accepts `YYYY-MM-DD` text only). The search echoes the effective date in `as_of` (always present).
- **Tenant time zone.** `DKMS_TENANT_TIMEZONE` (default `UTC`) is ONE IANA zone for the whole deployment. There is no
  per-tenant zone table, and that is a recorded limitation. It is validated at startup (`zoneinfo`; `UTC` needs no
  tz database). "Today" comes from an injected clock (`dkms.application.tenant_calendar`). No wall-clock date
  clock existed in `src/` before this ticket. The injectable callable follows `job_gauges` and `subprocess_parser`.
  The container owns one calendar and passes it to every service that reads documents, so a request and its echo
  use one date.
- **Filter, not ranking.** `filters.valid_on` keeps the documents that are `IN_FORCE` or `UNKNOWN` on that date. It drops
  `EXPIRED` and `NOT_YET_IN_FORCE` documents. Undated documents are kept, by design: they are not judged. The filter
  is a term of the eligible statement (`adapters/db/scope.py`, `valid_on_predicate`, `_constrain`). Every branch
  reads that statement: keyword lexical and anchor, identifier, vector and hydration. So the filter applies before
  ranking and before the LIMIT. It is NOT a term of `document_read_predicate` and it edits no authorization term. The
  list uses the same term. Without `valid_on`, results are never re-ranked or hidden by validity.
- **Decisions taken by the driver and kept.** Validity is per document (every revision carries the same status for one
  date). The validity fields are judged on the request date only. Results are not re-ranked. `validity_status` is
  always present on the wire (never omitted and never null). `legally_superseded` keeps its omit-when-false rule.
- **Shape.** `CurrencyBlock.validity_status` is required. `derive_currency` and `document_currency` take a required
  `as_of`, and `currency_from_mapping` takes it too. Test constructions were updated (see the report). `SearchCommand`
  gets `as_of: date | None = None`, and `SearchFilters` gets `valid_on: date | None = None` (both defaulted, so the
  existing positional constructions keep working). `SearchResponse.as_of` is a required response field (additive).
- **Open choice (recorded, not changed).** `SEARCH_EXECUTED` filter counts keep their four keys. `valid_on` is not
  counted, because the audit metadata shape is pinned and the driver did not ask for a new key. A later audit change
  would be additive.
- **Planner.** The filter adds two NULL-safe comparisons on `documents` to the eligible statement, on a row already
  joined by primary key. It adds no join and no extra statement per result. Its cost is measured with the S11-015f
  p95 test, not here.
- **Mutation and tests.** `tests/unit/test_validity_status_s11_015e.py` (pure matrix and reference grid, timezone,
  config, DTO rules, SQL shape, HTTP wiring through fakes). `tests/integration/test_validity_status_s11_015e.py` (real
  PostgreSQL: statuses on hits and GET, `as_of` changes the status, `valid_on` in the keyword, identifier, lexical,
  vector and hybrid branches, inclusive boundaries, filter before the LIMIT, hidden and cross-tenant documents, list
  filter, default date from the zone over HTTP). No mutation probe was run for this addendum.
- **Existing pins edited (forced by the required fields or the new response field).** `tests/unit/test_currency.py`:
  positional `CurrencyBlock(...)` calls gained the status (`UNKNOWN` or `IN_FORCE`); `derive_currency`,
  `document_currency` and `currency_from_mapping` calls gained `as_of=`; the DTO expectations gained `validity_status`;
  `test_validity_status_is_not_accepted_in_stage_1_1` became `test_validity_status_is_required_and_must_be_one_of_the_four_values`
  (old: rejected; new: required and one of four values). `tests/unit/test_api_search_wiring.py`: `CurrencyBlock` gained
  `validity_status`; the body key set gained `as_of`; two exact currency dicts gained `validity_status`.
  `tests/unit/test_api_reads_wiring.py`: `CurrencyBlock` gained `validity_status`; `FakeReads.get_document` takes the
  `as_of` keyword. `tests/contract/test_api_schemas.py` and `test_contract_regressions.py`: currency dicts gained
  `validity_status`; the search response gained `as_of`. Snapshots `search_request`, `search_response` and
  `search_operation` were regenerated (additive). `docs/openapi.json` was regenerated (additive).
- **Not in this addendum.** Per-tenant zones, `valid_on` in audit metadata, and the p95 overhead measurement (S11-015f).

## Addendum (S11-016b): purge readiness columns and read exclusion (migration 0011, no API change)

- **Scope.** Two reserved columns on `documents` and the read and write exclusion of `purge_state IS NOT
  NULL` (design v0.3.0 Stage 1.1 "Purge readiness", and the first step of section 5.5). Purge EXECUTION is
  not here: no purge route, worker job, tombstone, DELETE grant, purge role, `idempotency_keys` decision or
  retention rule. The obstacles F-02, F-03 and F-04 of `docs/data-inventory.md` stay open; ADR-015 decides
  them (S11-016e). No API, DTO, error code or OpenAPI change.
- **Revision.** `0011_purge_readiness` (`migrations/sql/0011_purge_readiness.sql`, executed by
  `migrations/versions/0011_purge_readiness.py`), down_revision `0010_validity_relations`. The checksum
  manifest has 22 entries. The unreleased 0011 module was re-recorded once with
  `--rebless-unreleased 0011_purge_readiness` after a docstring-only line wrap made the first record stale.
  No 0010 digest changed.
- **Columns.** `purge_state text NULL` with `ck_documents_purge_state` (NULL, `PURGE_REQUESTED`, `PURGED`).
  `legal_hold boolean NOT NULL DEFAULT false`: a constant default, stored as a fast default on PostgreSQL
  11 and later, so the table is not rewritten and existing rows read false. No backfill.
- **No index (decision).** Every read path tests `purge_state IS NULL` on rows that it reaches by key
  (document id, version id, or the join from a version). A partial index `WHERE purge_state IS NOT NULL`
  cannot serve those reads, and no Stage 1.1 path scans purged rows. Stage 2 may add an index for its
  purge-plan scan, with its own migration.
- **Privileges (no change).** No GRANT and no trigger in 0011. `dkms_runtime` has table-level SELECT and
  INSERT on `documents` (0001), so it reads both columns. It has no UPDATE on either column (the column-level
  UPDATE set is the 0010 set; `tests/integration/test_migration_0011.py` pins this).
  **Observation for the driver (not changed).** The table-level INSERT grant also lets a runtime INSERT set
  `purge_state` or `legal_hold` at creation. The application never does (`DocumentRepository.insert_document`
  omits both; the ORM omits them). Closing it needs a column-level INSERT grant or a Stage 2 guard, which the
  packet excludes from this ticket. Recorded for ADR-015 (S11-016e).
- **One authority, extended.** `document_read_predicate` and `document_write_predicate` (`adapters/db/scope.py`)
  carry `documents.purge_state IS NULL` as the second top-level AND term, for every identity including a
  same-tenant admin. The alias argument (S11-015d) keeps the term, so the legally_superseded source is judged
  with it. `legal_hold` has NO term: it is stored only.
- **Decision: absent, not forbidden.** A purged document is the same uniform 404 as a missing or unreadable
  one (`DOCUMENT_NOT_FOUND`, the collection 404, the relation 404). Search and list omit it. No new code.
- **Decision: lifecycle and purge are separate gates.** ARCHIVED stays readable by ID, as in Stage 1.1. A
  purged document is excluded whatever its lifecycle status.
- **Decision: detach.** `CollectionService.detach` (`application/collection_service.py:436`) still removes an
  existing membership row of a purged document (the collection manager's own row; no document content is
  read or returned). With no row, `is_readable_document` gives 404. Stage 2 deletes memberships anyway
  (design 5.5 step 3d).
- **Decision: worker.** The gate sits in the worker's source reads, so a job for a purged document is refused
  before any staging, with an existing terminal code: `SOURCE_UNAVAILABLE` (indexing) and
  `REFRESH_SOURCE_INVALID` (refresh). The publication lock refuses a purged document (`VERSION_STATE`), so a
  generation staged before the purge never becomes active. The claim SQL is unchanged: a claimed job for a
  purged document is refused terminally rather than left pending.
- **Decision: refresh backfill.** `_ACTIVE_READY_JOIN` carries the gate. A purged document is never a
  candidate, never enqueued and never counted in the status.
- **Decision: background maintenance keeps running on purged rows.** The reconciler (upload sweep and
  generation sweep) fails stale BUILDING generations, deletes unreferenced objects and terminalises
  abandoned uploads. It returns no content and changes no document row. Stage 2 relies on this cleanup for
  the derived rows and the objects of a purged document, so the gate is not applied there.

**Reader audit (every place that reads `documents`, its versions, chunks, extractions or objects, outside
`scope.py` or with its own statement).** "Inherits" means the place is built on a `scope.py` builder that now
carries the gate (no edit). "Gate" means the place got an inline gate in this ticket. "Keep" means no gate
and the reason is given. Line numbers are for the S11-016b tree.

| # | Place (file:line) | Reads | Decision |
|---|---|---|---|
| 1 | `adapters/db/scope.py:114` `document_read_predicate` | documents | Gate added (line 129, `_not_purged`). |
| 2 | `scope.py:138` `document_write_predicate` | documents | Gate added (line 142). |
| 3 | `scope.py:234` `readable_documents_stmt` | documents | Inherits (list). |
| 4 | `scope.py:245` `get_readable_document_stmt` | documents | Inherits (GET, processing, attach-read). |
| 5 | `scope.py:265` `get_writable_document_stmt` | documents | Inherits (writers). |
| 6 | `scope.py:304` `readable_version_stmt` | versions | Inherits (download, extraction, chunks, version pair). |
| 7 | `scope.py:405` `resolve_scope` | versions, collections | Inherits for versions (`document_read_predicate`, line 454); collection check unchanged. |
| 8 | `scope.py:498` `_constrain` (eligible chunks) | chunks, documents | Inherits (every search branch). |
| 9 | `scope.py:577` `collection_membership_exists` | memberships | Keep: correlation only; the caller applies the document predicate. |
| 10 | `scope.py:479` `valid_on_predicate` | documents | Keep: a filter after the gate, not authorization. |
| 11 | `adapters/db/currency.py:89` `legally_superseded_exists` | relations, documents | Inherits: the source is judged by `document_read_predicate` on the alias (line 111); a purged source does not supersede. |
| 12 | `currency.py:77` `join_current_version`, `:139` `add_currency` | versions | Keep: joins the current version of a row the statement already authorized. |
| 13 | `adapters/db/repositories/reads.py:123` `document_page` | documents | Inherits (list, collection members). `valid_on` filter at :157 is after the gate. |
| 14 | `reads.py:176` `document_detail` | documents | Inherits. |
| 15 | `reads.py:195` `references_for` | references | Keep: called with IDs of an authorized page in the same transaction. |
| 16 | `reads.py:225` `is_readable_document` | documents | Inherits. |
| 17 | `reads.py:232` `version_page` | versions | Inherits (`document_read_predicate` in WHERE). |
| 18 | `reads.py:277` `readable_version` | versions | Inherits. |
| 19 | `reads.py:287` `readable_collection_statuses` | collections | Keep: collections only. |
| 20 | `adapters/db/repositories/documents.py:102` `set_current_version` | documents | Keep: runs after `lock_writable` in the same transaction. |
| 21 | `documents.py:140` `is_readable`, `:145` `find_writable`, `:152` `is_writable`, `:156` `lock_writable` | documents | Inherit (write predicate, gate added). |
| 22 | `documents.py:177` `version_belongs_to_document`, `:188` `next_version_number` | versions | Keep: called only after `lock_writable` (reindex, version append). |
| 23 | `adapters/db/repositories/collections.py:176` `lock_document_for_attach` | documents | Inherits (`document_read_predicate`, FOR SHARE). |
| 24 | `collections.py:62` `attach`, `:193` `insert_membership`, `:210` `membership_added_at`, `:220` `delete_membership` | memberships | Keep: membership rows, after the attach or manage lock; no document content. |
| 25 | `adapters/db/repositories/relations.py:88` `list_visible` | relations, documents | Inherits on the OTHER end (`document_read_predicate`, lines 108 and 123); the path end is checked by `document_relation_service.py:193`. |
| 26 | `application/document_relation_service.py:108`, `:160` `lock_writable`; `:110`, `:162` `is_readable` (target); `:193` `is_readable` (list) | documents | Inherit. |
| 27 | `application/document_visibility_service.py:121` `lock_writable`; `:220` `document_detail` | documents | Inherit (PATCH). |
| 28 | `application/reindex_service.py:92` `lock_writable` | documents | Inherit (reindex). |
| 29 | `application/version_service.py:202` `is_writable`, `:229` `find_writable`, `:257` `lock_writable` | documents | Inherit (version append). |
| 30 | `application/upload_protocol.py:601`, `:603` replay `is_writable` / `is_readable` | documents | Inherit (replayed upload; tested). |
| 31 | `application/collection_service.py:392` `lock_document_for_attach`; `:436` `is_readable_document` (detach); `:516` `get_readable` (collection) and `list_members` → `document_page` | documents | Inherit; detach is the decision above. |
| 32 | `application/read_service.py:381` `list_documents` | documents | Inherits (`document_page`). |
| 33 | `read_service.py:430` `get_document`, `:496` `processing` | documents | Inherit (`document_detail`). |
| 34 | `read_service.py:461` `list_versions` | versions | Inherits (`is_readable_document`, `version_page`). |
| 35 | `read_service.py:505` `processing` → `recent_jobs` (`repositories/processing.py:51`) | processing_jobs | Keep: IDs and codes only, reached after `document_detail` in the same transaction. |
| 36 | `read_service.py:598` `chunks`, `:644` `_active_evidence`, `:719` `resolve_download` | versions | Inherit (`readable_version`). |
| 37 | `read_service.py:602`, `:607` `chunks` and `:650` `_active_evidence` → `ProcessingRepository.active_evidence` (`processing.py:66`), `chunk_page` (`processing.py:136`) | versions, extractions, chunks | Gate added (`processing.py:118`, `:183`). Defence in depth; the callers authorize first. |
| 38 | `read_service.py:666` `_load_artifact`, `:679` object read; cache keyed by tenant and IDs | objects | Keep: reached only after authorization (rows 36, 37). Cache retention is F-12 (S11-016c). |
| 39 | `application/search_service.py:632` hydration `hydrate_chunks_stmt` + `add_currency` | chunks, documents | Inherits (eligible statement). |
| 40 | `adapters/db/postgres_search.py:319` `keyword_candidates_stmt`, `:437` `exact_identifier_norms_stmt`, `:449` `exact_identifier_chunks_stmt`, `:470` `trigram_identifier_chunks_stmt`, `:503` `identifier_candidates`, `:264` `_document_exact` | chunks, documents | Inherit (built on `eligible_chunks_stmt` / `eligible_identifier_chunks_stmt`). |
| 41 | `adapters/db/postgres_vector.py:97` `vector_candidates_stmt` | chunks, embeddings | Inherits. `:66` `load_active_profile` reads `embedding_profiles` only: Keep. |
| 42 | `repositories/indexing.py:200` `_LOAD_SOURCE_VERSION_SQL` | documents, versions | Gate added (`:216`). Callers: `indexing_service.py:234` (`SOURCE_UNAVAILABLE`), `refresh_lexical_service.py:408` (`REFRESH_SOURCE_INVALID`). |
| 43 | `indexing.py:220` `_LOAD_REFERENCE_IDS_SQL` | references | Keep: called only after a source row (`indexing_service.py:236`, `refresh_lexical_service.py:411`). |
| 44 | `indexing.py:339` `_READ_REFRESH_SOURCE_SQL` | versions, generations, extractions | Gate join added (`:361`, `:374`). Caller: `refresh_lexical_service.py:387` (`REFRESH_SOURCE_INVALID`). |
| 45 | `indexing.py:255` `_INSERT_CHUNK_SQL`, `:274` `_INSERT_IDENTIFIER_SQL`, `:379` `_SUMMARIZE_SOURCE_CHUNKS_SQL`, `:390` `_READ_SOURCE_CHUNKS_SQL`, `:414` `_COPY_EMBEDDINGS_SQL` | chunks, identifiers, embeddings | Keep: fenced staging of a job that passed the source check. Any output of a purged document is refused at publication (row 46). |
| 46 | `repositories/publication.py:31` `_LOCK_DOCUMENT_SQL` | documents | Gate added (`:34`). Caller: `publication_service.py:141` (`VERSION_STATE`). The choke point for visibility of worker output. |
| 47 | `publication.py:38` `_LOCK_VERSION_SQL`, `:45` `_SEARCH_POINTER_SQL`, `:64` `_LOCK_GENERATION_SQL`, `:158` `_ACTIVATE_VERSION_SQL`, `:169` `_PROMOTE_DOCUMENT_SQL` | versions, generations, documents | Keep: run only after the document lock of row 46 in the same transaction. |
| 48 | `repositories/processing.py:66` `active_evidence`, `:136` `chunk_page` | versions, chunks | Gate added (rows 37). |
| 49 | `repositories/refresh_backfill.py:28` `_ACTIVE_READY_JOIN` → `candidate_page` (`:162`), `insert_refresh_job` (`:180`), `count_active_generations` (`:210`) | versions, generations | Gate join added (`:35`-`:38`). `count_refresh_jobs` (`:221`) counts jobs only: Keep. |
| 50 | `application/refresh_lexical_backfill.py`, `cli/refresh_lexical.py` | (via row 49) | Inherit. |
| 51 | `repositories/jobs.py:22` `CLAIM_SQL`, `:58` `REFRESH_CLAIM_SQL` | processing_jobs | Keep: no document read. A purged document's job is claimed and then refused terminally (rows 42, 44). |
| 52 | `jobs.py:210` `_LOCK_VERSION_SQL`, `:217` `_VERSION_PROCESSING_SQL`, `:225` `_VERSION_FAILURE_SQL` | versions (index state) | Keep: index status of the leased job's own version, fenced by the claim; no content read or returned. |
| 53 | `repositories/reconcile.py:34`-`:49` locks, `:77` `_READ_SCOPE_SQL`, `:157` `scan_page`, `:207` `key_referenced`, `:244` `scan_generation_page`, `:294` `lock_job`, `:305` `lock_version_active`, `:322` `lock_generation`, `:366` `read_generation_scope` | upload_operations, generations, versions, keys | Keep: background maintenance (decision above). `application/reconcile_service.py` and `cli/reconcile.py` are the same. |
| 54 | `application/job_gauges.py` | processing_jobs | Keep: counts only. |
| 55 | `adapters/db/models/documents.py:20` `DocumentRow` (ORM) | documents | Keep: mapping only; no statement. Columns mirror the database (tested). |
| 56 | `api/**` | none | Keep: no SQL outside the services (`api/services.py:307` is `SELECT 1`). |
| 57 | `adapters/storage/s3.py`, `adapters/parsing/artifact.py` | objects | Keep: object IO. Keys are read only after rows 36 to 44. |

**Guard.** `tests/security/test_authorization_sql.py` extends the S11-011b source guard. A `src/dkms` module
that reads `documents` (a `FROM` or `JOIN documents`, or `DocumentRow`) must mention `purge_state` or one of
the `scope.py` builders; the ORM mapping package is exempt. A new module that reads documents inline without
either fails. The check is per module, not per statement: the table above is the per-place record.

**Tests.** `tests/integration/test_migration_0011.py` (23): populated 0010 upgrade keeps every row and the
defaults; the CHECK accepts NULL, `PURGE_REQUESTED` and `PURGED` and refuses others; `legal_hold` NOT NULL and
its default; runtime cannot UPDATE either column and can read both; only the owner holds UPDATE; no grant,
trigger or index added (catalogue compared with 0010); downgrade on a populated database never refuses and
drops the values; the round trip keeps rows and documents the loss; offline SQL for both directions; the ORM
mapping. `tests/integration/test_purge_readiness_s11_016b.py` (16): controls before the purge for every
identity; the purged document absent from list, GET, versions, processing, content, extraction, chunks;
search keyword (content, identifier, title), semantic and hybrid, and the candidate SQL (keyword, identifier,
vector) on a resolved scope; relations (list, create, delete, neighbour list); `legally_superseded` and
`valid_on`; collection lists and attach; PATCH, reindex, version append and the lock and predicate helpers;
replay of a committed upload; worker source load, publication lock, processing reads, queued index job,
mid-flight publication, refresh backfill; legal hold readable for every identity. Both purge values hide the
document. `tests/security/test_authorization_sql.py` (+3 guard tests, 2 pinned texts updated).

**Mutation probes (recorded, restored byte for byte).** Removing the gate from `document_read_predicate` fails
8 purge tests. From `document_write_predicate`: 6 (including the replay test). From the publication lock:
2 (publication refused; worker source reads). From `_LOAD_SOURCE_VERSION_SQL`: 2 (queued job; worker reads).
From `_ACTIVE_READY_JOIN`: 1 (refresh backfill). From the `processing.py` `active_evidence` gate: 1 (worker
reads). The `chunk_page` gate and the `_READ_REFRESH_SOURCE_SQL` gate were not probed separately.

**Existing tests edited (forced by the change, old to new).**
- `tests/integration/conftest.py`, `test_migration_0001.py`, `test_migration_0002.py`, `test_migration_0003.py`,
  `test_migration_0005.py`, `test_migration_0006.py`, `test_migration_0007.py`, `test_migration_0008.py`:
  `HEAD_REVISION = "0010_validity_relations"` becomes `HEAD_REVISION = "0011_purge_readiness"` (the head pin, as
  in S11-015a).
- `tests/security/test_authorization_sql.py::test_tenant_comparison_is_the_only_top_level_tenant_term`: for
  `documents` the rest of the text must start with `documents.purge_state IS NULL AND ` before the OR group
  (was: the OR group directly after the tenant term).
- `tests/security/test_authorization_sql.py::test_compiled_read_predicate_text_for_member_and_admin`: the
  member text gains `AND documents.purge_state IS NULL AND` before the group (was
  `documents.tenant_id = 'tenant-x' AND (documents.owner_user_id = ...)`); the admin text is pinned to
  `documents.tenant_id = 'tenant-x' AND documents.purge_state IS NULL AND true` (was a prefix check).
- `tests/unit/test_currency.py::test_legally_superseded_exists_is_correlated_and_uses_the_read_predicate`:
  the source predicate text on the alias gains `superseding_document.purge_state IS NULL AND` before the
  owner/TENANT group (the purged source does not supersede; was the tenant term directly before the group).
- `docs/data-inventory.md`: the `documents` schema line and the `documents` column table gain
  `purge_state` and `legal_hold`; the summary counts became 192 columns and TELEMETRY 37; the findings F-02,
  F-03, F-04, F-14 and F-19 gained a status line each (their verdicts are unchanged).

**Not in this addendum.** Purge execution and the tombstone (Stage 2), the purge role and DELETE grants,
the `idempotency_keys` decision and the owner and creator pseudonymisation (ADR-015, S11-016e), the
`legal_hold` refusal (409 `LEGAL_HOLD`), the retention window, the `dkms purge-plan` command (S11-016d), the
INSERT-privilege observation above (ADR-015), and the cache retention of F-12 (S11-016c).

## Addendum (S11-016c): leak fixes from the data inventory (no migration, no route or DTO change)

- **Scope.** Findings F-01, F-05, F-06, F-07, F-11, F-12, F-16, F-18 and F-20 of `docs/data-inventory.md`
  section 9. Each finding has a status line there with its test. No migration, route, parameter, DTO, error
  code or OpenAPI change. The OpenAPI snapshot is unchanged because the new header is not documented per
  route. Out of scope and unchanged: F-02, F-03, F-04, F-08, F-09, F-10, F-13, F-14, F-15, F-17, F-19 and
  F-21 (016d, 016e, 016f and the Stage 2 purge).
- **Engine (F-01).** `create_engine(..., hide_parameters=True)`. SQLAlchemy then writes a fixed notice in place
  of the bind values in every error, so a title or metadata value cannot reach a log through the driver text.
  The statement text stays. Both the API and the worker use `build_engine`.
- **Server log routing (F-01, F-05).** `src/dkms/telemetry/uvicorn_log_config.json` is the `--log-config` of the
  image CMD, of the gateway API service and of the e2e API process. It sends `uvicorn`, `uvicorn.error` and
  `uvicorn.access` through the DKMS JSON handler with `RedactingFilter`. The JSON formatter writes the exception
  class only, never traceback text, so driver text in a traceback cannot reach stderr.
  **Operator-visible change.** uvicorn lines are JSON now. The access lines go to stderr, where they used to go
  to stdout. A collector that reads only stdout must read stderr from this release on.
- **Access log without the query (F-05).** `AccessLogPathFilter` replaces the path-with-query argument with the
  path. The access log is kept (one line per request, status and client address), so operations still see
  requests. It is not turned off: `--no-access-log` would also remove the evidence of denied requests in
  `scripts/ci-gateway.sh`.
- **Redaction of mixed-case path runs (found by the gateway proof).** The access-line filter chain redacts a run
  of 40 or more characters that contains upper case, lower case and a digit. A path such as
  `/v1/collections/GWMARK-...` was redacted, which would have blinded the denied-request check. The gateway
  markers are lower case for this reason, and a unit test pins the rule. Document identifiers are lower-case
  UUIDs and are not affected. A mixed-case request path, such as an unknown `/V1/...` route, is still redacted in
  the access line.
- **Gateway logs (F-06, F-18).** The gateway access log drops `user=` and `tenant=`. `error_log` moves from
  `warn` to `crit`. Reproduced before the change: the `error` lines carried the request line with its query
  arguments. `crit` is the lowest level that writes none of them. **Trade-off, operator-visible:** connection and
  upstream error lines are no longer written. Failures stay visible through the access log (status 503 and
  `auth=`). Retention of both logs is ADR-015 (S11-016e).
- **Temporary directories (F-07).** `adapters/temp_dirs.py` is the one sweep rule. The worker sweeps `dkms-parse-*`
  and `dkms-stage-*` at start; the API sweeps `dkms-upload-*` at start (lifespan). Each process sweeps only the
  prefixes it creates. The rule is unchanged: real directories only, no symlinks followed or removed, mtime older
  than one hour, nothing outside the default temporary directory. Residual risk, the same as the original parse
  sweep: a directory of a live process whose mtime is older than an hour would be removed. The sweep runs once at
  start and only one worker or API process per temporary filesystem is the supported topology.
- **PostgreSQL server log (F-11).** `log_error_verbosity=terse` on `postgres` in `compose.yaml` and
  `compose.test.yaml`. Measured: the unique violation's `DETAIL: Key (...)` line is gone from the server log; the
  client still receives `DETAIL` (the existing tests read it there). **Residual, not fixed here:** `terse` does not
  suppress `STATEMENT` lines. A statement sent without bind parameters (for example `psql -c` with literal values)
  still logs its literal values on error. The application's statements use bind parameters and log as `$n`. A
  server-side `log_min_error_statement` setting would close this and is a decision for ADR-015 (S11-016e).
- **Artifact cache (F-12).** The key is `(tenant_id, document_id, version_id, generation_id, extraction_id)`.
  `_ArtifactCache.invalidate(document_id)` removes that document's entries and returns the count; a load in flight
  during any invalidation is returned to its caller but not retained (the epoch check, conservative by design).
  `ReadService.invalidate_artifacts` is the hook. Nothing calls it yet: the purge is Stage 2. The cache has no
  time to live; the F-12 suggestion of a short time to live for other API replicas is not implemented. Stage 2
  must decide it with the purge (ADR-015).
- **Debug logging (F-16).** The parse child's stderr is never logged. The DEBUG line logs its byte count.
- **HTTP cache header (F-20).** `api/response_headers.py` adds `Cache-Control: private, no-store` to every JSON
  response under `/v1`, through one ASGI middleware. `_problem_response` sets the same value, because a 500 is
  written by the outermost error middleware. The original download keeps its own header. Non-`/v1` routes are
  not changed.
- **Gateway proof changes.** Denial probes carry a lower-case `gwmark-denied-` marker in the path, not a query
  parameter. The upload-route probes cannot carry one (their path regex has no room) and keep the upload path. An
  allowed request whose path carries `gwmark-allowed-` proves the capture. A query marker sent to the dead-auth
  gateway is checked against its error log. `scripts/ci-gateway.sh` adds exit 6 (query in the API access log, or no
  access line), exit 7 (identity field in the gateway access log, or no gateway line) and exit 8 (query marker in
  the dead-auth error log).
- **Probes before and after the fix.** Evidence files are in `.ci-logs/s11-016c/` (gitignored). F-05: the access
  line carried `?reference_id=MARKER-REF-PERSON-123` (`f05-before-uvicorn.log`). F-11: the server log carried
  `DETAIL: Key (k)=(MARKER-KEY-...)` (`f11-before-postgres.log`) and zero such lines after (`f11-after-postgres.log`).
  F-18: the `[error]` line carried `request: "GET /v1/collections?reference_id=MARKER-F18-QUERY HTTP/1.1"`
  (`f18-before-gateway.log`).
- **Not in this addendum.** Log and backup retention windows, the `log_min_error_statement` decision, the purge's
  cache invalidation call and time to live, and the owner and creator pseudonymisation (ADR-015, S11-016e); the
  per-document purge plan (S11-016d); the derived-object key builder (F-08, S11-016d).

## Addendum (S11-016d): `dkms purge-plan`, a read-only plan per document (no migration, no API change)

Context: design 5.5 step 3 and DKMS-016 ask for a dry-run command that lists every artifact a purge would delete,
for one document, without deleting anything. The data inventory (`docs/data-inventory.md`) is the list of places
and verdicts. Contract: `docs/contracts.md`, "Purge plan (S11-016d)". Runbook: `docs/runbooks/purge-plan.md`.

Decisions.

1. **Read only, no apply.** `python -m dkms.cli purge-plan --tenant-id T --document-id UUID`. There is no `--apply`
   flag. The database facts are read in one `REPEATABLE READ, READ ONLY` transaction, the first statement of which is
   `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY`. Every statement is a `SELECT` and selects key columns
   only (the list is in the contract). The transaction ends before the bucket is listed (AGENTS.md: no transaction
   across object IO). The runtime DSN only.
2. **Tenant required, document never trusted alone.** Every statement filters by `tenant_id` and the document ID. A
   document that is not in the tenant gives exit 1 with one generic message and no plan, the same whether it exists in
   another tenant or nowhere.
3. **Verdicts copied from the inventory, checked by a test.** One mapping in `application/purge_plan.py`
   (`DATABASE_RULES`, `OBJECT_ROOT_RULES`, `EXTERNAL_RULES`). Each rule names the inventory row it is copied from.
   `tests/unit/test_purge_plan_s11_016d.py` requires equal sets for the tables (section 2.1) and an equal first word of
   the verdict cell for every rule. The secondary verdict `UNLOCATABLE` for the search and unattributed audit rows is
   checked to occur in the audit row's verdict cell.
4. **Listing under two roots, and the port extended additively.** `ObjectStore` gains `list_objects` (current objects,
   no HEAD, no age filter) and `list_object_versions` (every version and delete marker, all pages). The existing
   `iter_objects` filters by age and HEADs each object, so it would hide an object without DKMS metadata; it is not
   changed. `StorageVersionsNotListable(reason)` carries `unsupported` (NotImplemented, MethodNotAllowed, HTTP 501) and
   `access_denied` (AccessDenied, HTTP 403). The plan reports `versions.status: not enumerated` with the reason. It
   never reads a refusal as "no versions".
5. **`derived_document_prefix` (F-08).** Added to `keys.py`: `derived/<sha256(tenant)>/<document_id>/`. The plan lists
   both roots, so a derived object written before its generation row (the crash window) is reported as an orphan.
   The keys block of the inventory declares the symbol.
6. **Keys printed only when they are builder output.** A key is printed in full only when it equals
   `original_object_key` or `derived_artifact_key` for the tenant and document. These keys hold the tenant SHA-256 and
   UUIDs only (`keys.py` docstring). Any other key is withheld (`key: null`, `canonical: false`). Decision beyond the
   packet: a short hash of a withheld key is not printed either, because a short hash of a guessable string is
   guessable.
7. **Identifiers only, and the places that cannot be listed by key.** `document_references` lists no keys (the primary
   key holds the external reference ID, EXTREF); its count is reported. `chunk_identifiers` lists the chunk IDs and
   the identifier kinds (the primary key holds the identifier text, CONTENT). `audit_events` rows with
   `document_id` NULL are counted tenant-wide as UNLOCATABLE with the reason (F-13); they are never attributed.
8. **The tenant ID is printed.** The report is scoped to one tenant, and the tenant ID is an opaque identifier (the
   inventory class TENANT, not personal data). It is the only place the tenant appears in the output. The object keys
   carry only its hash.
9. **Legal hold does not stop the plan.** A held document, or one in `PURGE_REQUESTED`/`PURGED`, gets a full plan. The
   report puts `blocked_by_legal_hold` at the top. The 409 `LEGAL_HOLD` refusal is the Stage 2 purge's, not the plan's.
10. **Not in the plan (named, not hidden).** The `not_enumerable` array names the categories the plan cannot read:
    application, uvicorn and gateway logs; the PostgreSQL server log; the CI logs; the API artifact cache (process
    memory, F-12); HTTP caches outside DKMS (F-20); backups, WAL and replicas (F-17); object-store replicas (F-10); the
    audit retention (F-13); local temporary files (F-07); the dev volume.
11. **Consistency is stated, not solved.** The database read and the bucket listing are not atomic. The report says so
    (`consistency`), and the runbook asks for two runs in a quiet period before a purge list is used.
12. **Exit codes follow the siblings.** 0 plan produced; 1 not found in the tenant or an operational failure (no plan
    printed); 2 usage or configuration. No `--json-only` flag: no sibling has one.

What the plan does not prove (open, recorded).

- The production bucket's versioning, lifecycle and object-lock state is not in the repository (F-10). Until it is
  recorded in `docs/environment.md`, a `not enumerated` result or an empty `noncurrent` list cannot be relied on for
  that bucket.
- The plan is not the independent verification scan. That comparison (plan against a full database and bucket scan,
  100% coverage) is S11-016f. The integration test counts and lists through the owner connection and a raw boto3
  listing, with the tenant hash computed in the test, for the fixture document only.
- The audit retention and the pseudonymisation of user identifiers are ADR-015 (S11-016e, F-13, F-14). The plan
  reports `actor_user_id` nowhere; it reports the audit row IDs and the action names.
- No purge is executed. DELETE of READY generations (F-02), the title and filename tombstone (F-03), the
  `upload_operations` deletion (F-04) and the backup residue (F-17) remain Stage 2 obstacles, as recorded in the
  inventory. The plan lists those places; it does not make them deletable.

Changes to the data inventory (`docs/data-inventory.md`): an update paragraph at the top; the keys block gains
`derived_document_prefix`; section 3.1 names it; status lines (`S11-016d status`) for F-08 (FIXED), F-10 (PARTLY
FIXED), F-13 (LOCATABLE COUNT ONLY), F-15 (LISTED) and F-19 (JOIN USED). No verdict, finding severity or schema row
changed. The schema block is unchanged.

Changes outside this addendum: `src/dkms/cli/main.py` (parser and dispatch), `README.md` and `docs/runbooks/README.md`
(index), `docs/environment.md` ("Purge plan (S11-016d)"), `docs/contracts.md` (the section above). No migration,
API route, DTO, OpenAPI snapshot or worker behaviour changed.

## Addendum (S11-016f): completeness check against an independent scan, F-30 plan widening, and log hygiene of the E2E run

Context: DKMS-016 asks two things. (1) `purge-plan` lists 100% of the artifacts that an independent DB and bucket
scan finds, for a fixture document with versions, collections, relations and an idempotent upload. (2) A log and audit
scan of the E2E run finds no chunk text and no document title. The addendum adds tests and CI steps, and one purge-plan
place for audit rows that name a document in their metadata (F-30, driver decision). The production change is
limited to `src/dkms/application/purge_plan.py` and `src/dkms/adapters/db/repositories/purge_plan.py`. No migration,
route, DTO, OpenAPI document or worker behaviour changed. Evidence:
`docs/evidence/s11-016-acceptance.md`.

Decisions.

1. **The expected set is computed without the plan.** `tests/integration/test_purge_plan_complete_s11_016f.py` does
   not import the plan's module, SQL or report code. The database side walks `information_schema` (foreign keys paired
   by position, primary keys, column types). It finds rows by four rules: the foreign-key walk from owned rows, a uuid
   column equal to a found id, a case-insensitive text search of every text, json, jsonb and uuid column for the found
   ids, and one hop to shared parents. Owned tables are the tables with a column named `document_id`,
   `document_version_id`, `source_document_id`, `target_document_id` or `*generation_id`, and their FK children. The
   bucket side is a raw boto3 `ListObjectVersions` over the whole bucket. Tenant columns are never locators.
2. **Two-sided, per place.** The plan must list every row the scan finds and nothing the scan does not find, per
   table. The counts of the count-only places (`document_references`, `chunk_identifiers`, the tenant-wide unattributed
   audit count) are checked against the scan. The shared places (`collections`, `embedding_profiles`) are checked as
   the one-hop parents. The embedding profile is shown to be shared (other documents of the tenant reference it).
3. **The finding is resolved by widening the plan (F-30, driver decision).** The scan found one audit row that the plan
   did not list: a `DOCUMENT_RELATION_ADDED` row written on the other end of a relation, with `document_id` the
   incoming document and `metadata.target_document_id` the purged document. The plan lists audit rows by
   `document_id` only. The driver decided to widen the plan, not to xfail the test and not to drop it. The plan now
   reads a second audit place, `audit_events (other document_id, names this document)` (verdict KEEP, verdict cell
   of the `audit_events` row), with the audit row's ID, action and other-end `document_id`. Its reason: identifiers
   and action codes only, the accountability record of the other document's change. Keys: `id`, `action`,
   `document_id`. Locator keys (`application`/`repositories/purge_plan.py`, `METADATA_LOCATOR_KEYS`):
   `target_document_id` (document), `version_id` (document versions), `job_id` (processing jobs) and `generation_id`
   (index generations), plus the `document_version_id` column. The writers' key set is pinned by
   `tests/unit/test_purge_plan_s11_016f.py` (an AST walk over `src/dkms` must find exactly the identifier keys of the
   mapping), so a new writer key fails the build until it is classified. The statement selects three columns and
   filters on the rest; the 016d pin checks the SELECT list (before, it checked the whole statement, which named
   `metadata` in the filter). The strict test `test_plan_lists_every_database_row_the_independent_scan_finds` now
   passes with its expectation unchanged; its helper compares the non-document audit rows with the new place.
4. **A comparator control.** `test_the_comparators_fail_on_a_planted_difference` drops a relation key, invents a chunk
   key, removes an orphan and removes a delete marker from copies of the real output, and requires each comparator to
   report it. The control compares against the real baseline, so the known finding in item 3 does not hide it.
5. **E2E streams, in the container.** `tests/e2e/test_log_hygiene_s11_016f.py` runs the real API and worker processes
   through upload, a neighbour upload, a relation, a PATCH, a reindex, two searches, four forced error paths (a
   rejected MIME type, a non-UTF-8 body, a NUL byte in the title, a worker SIGKILL with lease expiry and recovery) and
   a failing SQL statement. It scans every log file of every process start (`tmp_path/logs`), every column of
   `audit_events`, `processing_jobs` and `upload_operations`, and the error columns of `document_versions`.
   Titles, chunk text, the query and the reference are legitimately stored in the database and are not scanned there.
6. **E2E streams, on the host.** The PostgreSQL server log and the other Compose logs exist only in `compose.log`, and
   the pytest output in `run-N.log`. `scripts/ci-e2e.sh` scans them after the logs are saved
   (`tests/e2e/log_hygiene.py scan --require pg=...`). The PostgreSQL control must occur in `compose.log`, or the
   scan exits 2. A leak with a passing suite exits 6. The result is `log_hygiene.txt` in the run's log directory.
7. **Gateway streams.** `tests/gateway/test_gateway.py::test_upload_and_search_content_is_in_no_gateway_or_api_log`
   uploads and searches through nginx with the fixture values, and requests the path control. `scripts/ci-gateway.sh`
   scans `api-gw-after.log`, `gateway-after.log` and `gateway-deadauth-after.log`, requires the control in the API and
   gateway access logs, and exits 9 on a leak or a missing control.
8. **Values that a filter cannot hide.** The DKMS filter masks mixed-case runs of 40 characters or more and hex runs of
   32 or more (`telemetry/logging.py`). A forbidden value of that shape would be masked in the DKMS JSON streams, so a
   leak would never show. The forbidden values are therefore lower-case, shorter than 32 characters and not hex. A test
   proves the filter keeps such a value and masks the mixed-case token. The mixed-case token is still scanned, because
   PostgreSQL and nginx have no filter. Every value is searched lower-cased, upper-cased and URL-encoded.
9. **Controls before absences.** Every scan has a control that must be present in its stream: the path control in the
   API access log, the gateway access logs and `compose.log` (through `log_hygiene.py`), and the planted values in every
   searched form in a unit-level test. An absent forbidden value therefore has a positive capture behind it.

Not in this addendum (named, not hidden).

- No mutation probe of the production fixes (for example a removed `hide_parameters`) was run. Changing production code
  was out of scope, so the F-01 path is exercised only as the NUL-title request.
- The scan does not cover OCR, the real models, production log sinks, the S3 emulator's own logs, Docker and host logs,
  backups or replicas (F-17), object-store versions outside the test bucket (F-10), or base64 and JSON-escaped forms.
- The gateway topology has no worker, so the gateway test checks logs only, not the database state of its uploads.
- The findings register: F-21 gets a status line (log hygiene); the relation audit gap is F-30 (Low, fixed in the
  plan, verdict KEEP), with a status line on F-13 that points to it.
- Retention of logs and audit rows (ADR-015) and the `log_min_error_statement` decision are unchanged.
