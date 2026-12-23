# DKMS Stage 1.1 Implementation Issues

Status: IMPLEMENTED (S11-000 to S11-017); see docs/progress.md for per-ticket acceptance, open items and what is NOT claimed

Baseline: docs/design/DKMS_Technical_Design_v0.3.0.md

Stage 1 backlog: docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md

## Context

Stage 1.1 adds the packages DKMS-011..017 defined in the baseline design docs/design/DKMS_Technical_Design_v0.3.0.md §11 ("Stage 1.1"). The design's "as-built first" rule applies: map existing Stage 1 structures and extend them rather than duplicating them. Stage 1 backlog and shared contracts remain in docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md.

Decisions (user): TENANT sharing allowed for any owner (role gate implemented, off by default). No carry-over ticket for Stage 1 deferrals except items that block a 1.1 gate (listed in S11-014f and S11-017).

## As-built audit (drives scope)
| Design item | State in code |
|---|---|
| `documents.visibility` (PRIVATE/TENANT) | Present (0001). Single SQL predicate `adapters/db/scope.py:document_read_predicate`. Python copies remain in `domain/authorization.py`, `repositories/documents.py:is_readable`, `repositories/reads.py`, `repositories/collections.py`. |
| `collections.visibility` | `CHECK = 'PRIVATE'` and an immutability trigger (0002). Needs change. |
| Generations | `index_generations` exists (states BUILDING/READY/FAILED, pointer `document_versions.active_index_generation_id`). No ACTIVE/RETIRED, no partial unique index, **no `generation_embedding_status`** (embeddings are in `chunk_embeddings`). |
| Fencing, `next_attempt_at`, claim query with `attempts < max_attempts`, reaper | Present. Dead code is `LEASE_EXPIRED`, not `WORKER_CRASH_LOOP`. No `parser_timeout < lease` validation. |
| Idempotency | Present as `upload_operations` (insert-first, takeover, sweeper in `reconcile_service`). Missing `Content-Digest`, `content_sha256`. Error codes differ (`UPLOAD_IN_PROGRESS`). |
| FTS | `unaccent`, `pg_trgm`, `dkms_*` configs, `chunk_identifiers`, `REFRESH_LEXICAL` all missing. Has `search_vector` (built-in configs), `identifier_vector`, an exact-identifier branch, `pipeline_fingerprint` (no lexical part). |
| Currency, validity, relations | All missing. |
| `purge_state`, `legal_hold` | Missing. CLI scaffold `src/dkms/cli/` (argparse, dry-run default) exists. |

Conventions to respect: next migration is `0005`; each migration needs `migrations/versions/000N_*.py`, `migrations/sql/000N_*.sql`, a `checksums.json` entry (`scripts/migration_checksums.py --write`), and `tests/integration/test_migration_000N.py`. OpenAPI snapshot `docs/openapi.json` via `make repo-checks`. **ADR numbers 011-013 are already used in the repo**, so design ADR-011..014 are renumbered to repo ADR-014 onward. Tests: `tests/{unit,contract,integration,security,e2e}`, golden corpus in `eval/`.

## Operating model
Keep the Stage 1 loop: Sonnet 5.5 driver reviews every diff, writes the progress entry, commits. One code writer at a time, no self-acceptance. Three workers (agent definitions created in S11-000):

| Worker | Model / effort | Use for |
|---|---|---|
| `dkms-implementer` (exists) | Haiku 5.5 medium | Only trivial, mechanical work: docs, config validation, metrics, copy-a-pattern wiring |
| `dkms-implementer-hi` | Haiku 5.5 high | **Default coder** for everything else, including migrations, SQL, concurrency and security code (driver reviews those directly) |
| `dkms-implementer-sonnet` | Sonnet 5.5 medium | **Fallback only**: used when a Haiku-high worker has failed twice on the same invariant or reports itself blocked |
| `dkms-advisor` (read-only: Read/Grep/Glob/Bash-readonly) | Opus 5.5 medium | Design decisions and algorithm review; returns a written recommendation, never edits |

Escalation rule: Haiku high (medium for trivial tickets) → one narrow fix packet → second fix packet → if still failing or blocked, the driver diagnoses, splits the task, and only then hands it to the Sonnet worker. Tasks marked **[ADV]**, or any case the driver is unsure it can solve, go to the Opus advisor first, and the advisor's written decision goes into the packet for the Haiku worker. Every ticket's worker line below is the *starting* worker; no ticket starts on Sonnet. The driver still reviews security/SQL/migration tickets directly (S11-011b, 012b/c, 013c, 014d/e, 015d, 016d), since Haiku self-reports are not acceptance.

Ticket header (task packet) fields: ID, depends-on, worker, allowed files, contracts, acceptance, evidence path, validation commands. Reuse the Stage 1 packet template (backlog §11.6).

## Order
S11-000 → S11-001 → 012 → 013 → 011 → 014 → 015 → 016 → 017.
(Design lets 011 run parallel with 012; with one writer at a time we serialize. Migrations 0005 gen, 0006 visibility, 0007 collection visibility, 0008 lexical, 0009 generation lexical fingerprint, 0010 validity/relations, 0011 purge columns.)

## Tickets

### S11-000 Setup (Haiku medium, driver reviews)

Status: DONE (S11-000b live smoke moved to backlog)
- a. Copy v0.3.0 to `docs/design/`; create `docs/plan/DKMS_Stage1.1_Implementation_Issues.md` (this plan's tickets in Stage 1 style); add Stage 1.1 section to `docs/progress.md`; point CLAUDE.md/AGENTS.md at v0.3.0 and the new backlog.
- b. Create the three new agent definitions under `.claude/agents/` and run a read-only smoke task per agent (verify model/effort; record in progress ledger; mark blocked if unverifiable, as in Stage 1).
Acceptance: files present, smoke recorded, `make check` green.

### S11-001 As-built mapping ADR **[ADV]** (Opus advisor, Sonnet driver writes)

Status: DONE (see docs/progress.md)
Decide and record (ADR-014 "Stage 1.1 as-built mapping"):
1. Generation lifecycle: extend status check to add ACTIVE/RETIRED (keeping the pointer as source of truth) versus keep BUILDING/READY/FAILED plus a derived "active". Choose the one that keeps search results identical and migration reversible.
2. `generation_embedding_status`: add table and backfill from `chunk_embeddings`, or derive. Design requires the table.
3. Keep `upload_operations` and existing error codes (alias, document mapping to `idempotency_keys`/§8.1 names) vs rename. Preference: keep names, add columns, document in `docs/contracts.md`; no breaking API change.
4. Keep `LEASE_EXPIRED` and add `WORKER_CRASH_LOOP` as the error_code on the version, or rename.
5. Lexical: reuse `identifier_vector` as `search_vector_simple` or add new column.
Output: ADR-014 plus short per-ticket "deltas vs design" notes appended to the backlog.

### S11-012 Generations schema (first: foundation)

Status: DONE (see docs/progress.md)
- a. [ADV review of S11-001 decisions] — covered by 001.
- b. Migration `0005`: states, partial unique ACTIVE-per-version index, `generation_embedding_status`, backfill, downgrade; verification query "searchable chunk set before == after". **Haiku high**, driver reviews all SQL.
- c. Publication service and search joins switched to the published-generation join (§7.5); retire previous generation on publish; semantic branch requires `COMPLETE` status for the active profile. **Haiku high**; driver writes the exact fencing and transaction invariant into the packet first (`publication_service.py`, `postgres_search.py`, `postgres_vector.py`).
- d. Tests (**Haiku high**): migration test with populated DB, "BUILDING never searchable", DB rejects second ACTIVE, claim increments `claim_generation`, golden-corpus result equality before/after.
Acceptance: design DKMS-012 acceptance list.

### S11-013 Poison jobs and idempotency

Status: DONE (see docs/progress.md)
- a. Poison-job fixture (worker killed on every attempt) → DEAD after exactly `max_attempts`, version FAILED with `WORKER_CRASH_LOOP`, old version stays searchable; stale-worker publish rejected. **Haiku high** (tests + small error-code change).
- b. Config validation `parser_timeout_seconds < worker_lease_seconds` + test. **Haiku medium**.
- c. `Content-Digest` (RFC 9530) support in `api/upload/receiver.py`, `content_sha256` and `expires_at` columns in migration `0005b` (or fold into 0005), mismatch → `IDEMPOTENCY_KEY_REUSED`. **Haiku high**, driver reviews.
- d. N-parallel same-key test (one object, one version), same-key-different-payload 409, API-kill takeover after lock seconds. **Haiku high**.
- e. Metrics: dead jobs by `error_code`, idempotency conflicts. **Haiku medium**.

### S11-011 Tenant visibility

Status: DONE (see docs/progress.md)
- a. Migration `0006`: `collections.visibility IN ('PRIVATE','TENANT')`, drop/relax immutability trigger for owner/admin changes, `(tenant_id, visibility, lifecycle_status)` indexes, tested downgrade. **Haiku high**.
- b. Consolidate predicates: make `scope.py` the only authority; remove or delegate the Python copies (`domain/authorization.py`, `documents.py:is_readable`, `reads.py`, `collections.py`); extend collection predicate with `c.visibility = 'TENANT'`; extend `tests/security/test_authorization_sql.py` to fail on new inline predicates. **Haiku high**, driver reviews.
- c. API (**Haiku high**, pattern copy from existing PATCH endpoints): `PATCH /v1/documents/{id}` visibility with `If-Match`, `visibility` on upload metadata and collection POST/PATCH, `scope` filter on `GET /v1/collections`, `TENANT_VISIBILITY_REQUIRES_ROLE` option (off by default), audit `DOCUMENT_VISIBILITY_CHANGED`. OpenAPI snapshot update.
- d. Security/e2e tests (**Haiku high**): B reads/searches/attaches A's TENANT doc; hidden doc count not revealed in shared collection; PRIVATE flip effective at commit; cross-tenant zero results.

### S11-014 Spanish/English FTS and identifiers

Status: DONE (see docs/progress.md)
- a. Migration `0007`: `unaccent`, `pg_trgm` (check role privileges in `infra/postgres-init`), configs `dkms_es/en/simple`, `search_vector_simple` (per S11-001), `chunk_identifiers` with indexes, `JobKind.REFRESH_LEXICAL`. **Haiku high**.
- b. `domain/identifiers.py`: patterns (permit case, article ref, BOE ID, cadastral ref, generic code), normalization rules, `IDENTIFIER_PATTERNS` config, unit tests with alternate formats (`GP 2026/0142`, `gp-2026-0142`, `GP20260142`). Pure code. **Haiku high**.
- c. Index-time write path in `application/indexing.py` (vectors using new configs, identifiers rows) and add lexical/pattern versions to `pipeline_fingerprint` (`application/pipeline.py`). **Haiku high**, driver reviews fingerprint change.
- d. Query side in `postgres_search.py`: both language configs + simple vector, identifier branch exact then trigram ≥ 0.6, three-branch RRF with `w_id=2.0`. **Haiku high**, driver reviews SQL.
- e. `REFRESH_LEXICAL` job handler and backfill enqueue for ACTIVE generations; search stays on the old vector until refreshed; no re-embedding. **[ADV]** one design review (job dedup key vs fingerprint, swap atomicity), then Haiku high implements.
- f. Golden corpus: extend `eval/` (corpus is 10 documents; Stage 1 recall of 1.0 is a weak signal) with accented/unaccented and identifier queries; gates: Recall@10 not below Stage 1, exact-ID accuracy ≥ 0.95. **Haiku high**; fix `eval` mypy errors noted in MVP-031.

### S11-015 Currency and legal validity

Status: DONE (see docs/progress.md)
- a. Migration `0010`: `documents.valid_from/valid_to` + check, `document_relations` (+composite FKs, no self-relation). **Haiku high**.
- b. Currency block + `stale_result_count` in search and document GET (join on `current_version_id` status; schema DTOs in `api/schemas`). **Haiku high**; driver reviews join cost.
- c. Endpoints: PATCH validity (`If-Match`, 422 on bad range), relations create/list/delete (read on both, write on source), audit events. **Haiku high**.
- d. `legally_superseded` computed only through documents the caller can read (never leaks). **Haiku high**, **[ADV]** on predicate shape if the first attempt fails review.
- e. `validity_status` vs `as_of` (tenant time zone) and optional `filters.valid_on`. **Haiku medium**.
- f. Tests: v2 PROCESSING/FAILED/published flag states, REPEALS with unreadable superseding doc, ~~p95 overhead < 10% on the pilot corpus~~ (MOVED TO BACKLOG by the user on 2026-11-14: performance tests are user-led; not measured). **Haiku high**.

### S11-016 Erasure readiness

Status: DONE (see docs/progress.md)
- a. Data inventory `docs/data-inventory.md`: every table, object prefix (originals and derived use different roots, `originals/…` and `derived/…`), log stream, cache, metric; each with its `document_id` locator. **Haiku high** (driver reviews completeness against a DB and bucket scan).
- b. Migration `0011`: `purge_state`, `legal_hold`; add `purge_state IS NULL` to `document_read_predicate` and every direct reader. **Haiku high**; driver reviews predicate.
- c. Fix findings from (a): audit/log content leaks, `upload_operations.result_body` titles, cache keying. Scope set after (a). Worker per finding size.
- d. `dkms purge-plan <document_id>` CLI beside `cli/reconcile.py` (read-only, lists DB rows and objects). **Haiku high**; independent verification scan in tests.
- e. Backup-retention window doc, ADR-015 (crypto-shredding decision point, proposal) — **[ADV]** Opus drafts, driver finalizes.
- f. Tests: purge-plan 100% vs independent DB+bucket scan; log/audit scan of an E2E run finds no chunk text or titles. **Haiku high**.

### S11-017 Regression, rehearsal, release gate (Haiku high workers, driver runs and judges the gate)

Status: DONE (see docs/progress.md)
- a. Migration rehearsal on a copy of a Stage 1 DB (upgrade, verification queries, downgrade).
- b. Full Stage 1 matrix (§15.3) unchanged and Stage 1.1 matrix (§15.3.1), including the known flaky `make test-unit` failure and the e2e order dependencies recorded in MVP-030/031.
- c. OpenAPI diff evidence (no breaking change), README flows, runbooks (dead jobs, `REFRESH_LEXICAL` backfill, visibility changes, `purge-plan`).
- d. Progress ledger entry. Do not claim "real data ready": TLS, real auth provider, upload scanning and S3 provider smoke remain open Stage 1/2 items (§15.4).

## Verification (end to end)
Per ticket: `make check`, `make test-unit`, `make test-integration`, and `make test-e2e` where the ticket says so. Migrations: `scripts/migration_checksums.py --check`, populated-DB migration test, downgrade test. API tickets: `make repo-checks` (OpenAPI snapshot, additive only). Search tickets: golden-corpus report in `docs/evaluation-report.json` before/after. Final: S11-017 runs `make verify`, and nothing is marked passed if skipped or blocked.



## Backlog (user-led, not scheduled)

- S11-000b live smoke of the three agent definitions: run only when the user commands it.
- Performance tests: DKMS-015 p95 overhead of the currency fields (< 10% on hybrid search), including the tenant-wide `legally_superseded` EXISTS plan (see ADR-014 S11-015d addendum) and the Stage 1.1 latency checks. The user leads these; nothing in the ledger may claim them as passed.

## Backlog (open Stage 1.1 evidence, not scheduled)

Evidence gaps recorded in the S11-017d ledger entry. Each runs only when the user commands it; none may be claimed as passed until it is run.

- S11-018a `make test-ml-integration`: real BGE-M3 worker killed and reindexed through PostgreSQL and S3 publication. Never run for Stage 1.1.
- S11-018b Stage 1 integration, e2e and security suites against a database at migration 0004 that was then upgraded to 0011 (the rehearsal in `docs/evidence/s11-017-rehearsal.md` ran the Stage 1 oracle on synthetic data only).
- S11-018c Real `pg_dump`/restore rehearsal of a Stage 1 database upgraded to 0011, following `docs/runbooks/migration-rehearsal.md` (the procedure is written, not run). Real embeddings, not fake ones.

## Backlog (decisions needed from the user, not scheduled)

Nothing here is decided. Each item needs the user (or the DPO or records owner) before work starts. See ADR-015 (PROPOSED) and `docs/runbooks/backup-retention.md`.

ADR-015 policy decisions:
- S11-019a Retention windows: `AUDIT_RETENTION`, `SEARCH_TELEMETRY_RETENTION`, `GATEWAY_LOG_RETENTION`, `APP_LOG_RETENTION`, `PG_LOG_RETENTION`, `BACKUP_RETENTION`, `OBJECT_NONCURRENT_EXPIRY` (recommended defaults are in the runbook; confirm that `BACKUP_RETENTION` is not longer than the legal erasure deadline).
- S11-019b F-14: keep `owner_user_id` and `created_by` in the tombstone (recommended) or replace them with a keyed pseudonym.
- S11-019c Crypto-shredding: recommended not in Stage 1.1; revisit conditions are in ADR-015 section 4.
- S11-019d `log_min_error_statement` (proposal: PANIC in both compose files and production).
- S11-019e Artifact cache TTL before a purge deletes objects (proposal: 300 s).
- S11-019f Purge-execution options for Stage 2: F-02 (A: `dkms_purge` role, recommended), F-03 (A: placeholder values, recommended), F-04 (A: delete rows after `expires_at`, or keep a marker row). No purge runs until these are decided.
- S11-019g Legal-hold behaviour: whether a hold must also suspend backup and object expiry for the affected copies (needs a separate restorable archive).

Other decisions:
- S11-019h OpenAPI diff tooling: compare oasdiff, openapi-diff and Schemathesis with `scripts/openapi_compat.py`, and decide whether to add the script to the lint in `make check`.
- S11-019i Accepted residuals to confirm or schedule: R4 `DKMS_IDENTIFIER_PATTERNS` drift between API and worker (no runtime guard); a pending refresh blocks a user reindex (409); no ETag on document GET; two OpenAPI summaries still say "private"; PATCH visibility schema allows null while the server returns 422; `Content-Digest` not declared in OpenAPI; table-level INSERT on `documents` (ADR-015 section 3.1).
- S11-019j Stage 1 search-quality threshold: the 0.80 Recall acceptance threshold was set for the original 29 queries; the extended 74 queries scored 0.784 on Stage 1 code (current code 1.000). Decide the threshold for the extended set.
- S11-019k Real-data readiness (Stage 1 and design 15.4, not Stage 1.1 scope): TLS and encrypted object storage, a real auth provider, upload scanning and quarantine, a production S3 provider check, a backup/restore demonstration, MVP-033. Decide order and owner.

## Backlog (documentation and tooling follow-ups, not scheduled)

Found while writing the README (2026-11-14). Not started.

- S11-020a ADR statuses are stale: ADRs 001, 003, 004, 007, 012 and 013 still say "proposed" although the work they describe was accepted and shipped (ADR 003 is the binding migration policy). Check each against the ledger and set the status, with the date and ticket. Only ADR 008 records an explicit user decision; do not mark anything as a user decision that was not.
- S11-020b `make help` omits `test-e2e` and `test-s3-provider`: the regex `^[a-zA-Z_-]+:` in the Makefile (help target, line 23) drops target names with digits. Fix the regex and check the README make-target table still matches.
- S11-020c Standard project files are missing: `CHANGELOG`, `CONTRIBUTING` and `SECURITY`. (`LICENSE` is done: Apache-2.0.) A changelog would give a release history that the ledger (a work log) does not. Decide the security reporting contact before writing `SECURITY`.
- S11-020d Add an operator "going to production" checklist that collects the open real-data items (TLS and encrypted storage, real auth provider, upload scanning, production S3 check, backup/restore demo, MVP-033) in one place with owners. Depends on S11-019k.
- S11-020e `docs/ci.md` has no Stage 1.1 content: document the log-hygiene exits 6 and 9 in `scripts/ci-e2e.sh` and `scripts/ci-gateway.sh` and the other Stage 1.1 gates. Re-check `docs/evaluation.md` against the final 80-query corpus and the Stage 1.1 gates.
- S11-020f `docs/progress.md` open item 6 and `docs/evaluation.md` label the Stage 1 extended-corpus figure differently ("0.784 Recall@5/10" versus Recall@10 0.783784). Align the wording.
- S11-020g The README dev-stack path (`make infra-up`, `make seed-profiles`, the worker steps) and the curl tour were written from the Makefile, `compose.yaml` and the docs, not run. Run them once against a live dev stack and fix any difference. `docs/environment.md` says `make infra-up` starts the one-shot `migrate` service, while `scripts/ci.sh` comments say `--wait` reports an exited one-shot container as an error: confirm which is true.
- S11-020h `docs/api.md` examples use `http://localhost:8000`, but the dev compose maps the API to `127.0.0.1:18000` (`DEV_API_HOST_PORT`). Align them.
- S11-020i Review the long worker-written documents for readability (`docs/contracts.md`, `docs/data-inventory.md`, `docs/environment.md`) and give each an owner and a review date.
- S11-020j `docs/reviews/` holds a single review file (MVP-021 to MVP-024); decide whether to keep it, move it under `docs/evidence/`, or add the missing reviews.
- S11-020k OpenAPI `If-Match` follow-ups from the document PATCH fix: (1) collection PATCH and DELETE in `src/dkms/api/v1/collections.py` still show `If-Match` as `required: false` in `docs/openapi.json` while the runtime returns 428 when it is absent; apply the same `include_in_schema=False` plus `openapi_extra` mechanism used in `src/dkms/api/v1/documents.py`. Collection routes exist in Stage 1, so run `scripts/openapi_compat.py` against the Stage 1 snapshot, because a required-flag change on an existing operation may be reported as BREAKING and then needs an ADR. (2) The documented header schema is still `anyOf string|null`; it should be `type: string` once the first item is done. (3) `tests/gateway/test_gateway.py` mentions `/openapi.json`; it was not run for the document PATCH fix.

## Backlog (embedding model changes, not scheduled)

Recorded 2026-12-23 (ADR 019, "Switching models"). Not started; deferred by the user.

- S11-021a Switch a tenant's embedding profile and reindex in bulk. `seed-profile` refuses a tenant that has an active profile, no command switches it, and reindexing is one version per request. This also applies to a new BGE-M3 revision or a preprocessing change. Documents not yet reindexed are left out of semantic search. Do this before loading a lot of real data.
- S11-021b Other models and external embedding APIs. Only the backend registry exists. Open: per-model preprocessing description and profile identity (`domain/embedding_spec.py`, `application/pipeline.py`, `cli/models.py`), the chunker tokenizer, the 1024-dimension column, one model per deployment, and an evaluation run. A candidate is one `openai_compatible` backend over `httpx`, with no new dependency. External APIs also need a data-protection decision, an ADR, secrets handling, rate limits, their own batching and priority rule, and readiness that reflects later failures. Depends on S11-021a.
