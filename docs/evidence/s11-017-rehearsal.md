# S11-017a evidence: migration rehearsal on a copy of a Stage 1 database

Ticket: S11-017a (Stage 1.1 release gate). Design v0.3.0 section 15.3.1, row "Migration safety":
upgrade a copy of the Stage 1 DB, compare searchable chunk sets and results, downgrade, identical
results, reversible. Decision records: ADR-014 decision 6 and the 0008 to 0011 addenda.

Scope of this record: the automated rehearsal on SYNTHETIC data in the Compose test stack, plus the
operator procedure for a real Stage 1 copy (`docs/runbooks/migration-rehearsal.md`). It is not a
release decision. Nothing here claims real data, real models, performance or production readiness.

## 1. Method

Baseline. The last Stage 1 commit at alembic head `0004_publication_lock` is `f05e781`. That commit
holds the Stage 1 search code (`postgres_search.py`, `postgres_vector.py`, `scope.py`,
`search_service.py`), so it is the reference for "the Stage 1 search SQL as it behaves at 0004".

Template. A database is migrated to `0004_publication_lock` with the real Alembic CLI and populated by
raw SQL in the Stage 1 row shapes (the 0001 to 0003 DDL and `f05e781` repositories/indexing.py):

- 17 documents in 2 tenants, owned by alice, bob and carol; identities alice, bob, carol and the admin
  `ops-admin` read them, with PRIVATE and TENANT
  visibility, an ARCHIVED document, document references, 2 collections and 6 memberships;
- 18 versions: one document with 2 versions (v2 published), a FAILED version, a version whose
  generation is BUILDING, and READY versions with their extraction, generation and embedding rows;
- chunk text is golden corpus text (`eval/corpus/build.py`, text kinds `txt` and `md`, the
  `zonificacion`, `fee-schedule`, `id-gp`, `acc-`, `en-` and `inspection-checklist` documents);
- embeddings are deterministic 1024-dim unit vectors built from SHA-256 seeds; nothing calls a model;
- the structured artifact of every READY generation is parsed by the real text parser and written by
  `serialize_artifact` to the real S3 emulator under the key the extraction row names;
- 21 processing jobs in states SUCCEEDED (16), RETRY_WAIT (2), PENDING (1) and DEAD (2), 2 upload
  rows (one COMMITTED, one IN_PROGRESS with an expired lease), 4 audit rows.

BEFORE. Measured at 0004 with RAW SQL that repeats the Stage 1 predicates: the scope (owner, TENANT,
admin, ACTIVE document, READY generation, published version, optional collection), the keyword
candidates (own-config FTS, identifier vector, exact title/filename/reference, identifier phrase,
anchor branch, `exact DESC, score DESC, chunk_id ASC`, limit 50) and the vector candidates (cosine
distance under the active profile, `distance ASC, chunk_id ASC`, limit 50). No application code runs
for BEFORE.

BEFORE was validated once against the Stage 1 code itself (outside CI): the Stage 1 `SearchService`
from `f05e781` (extracted with `git archive`, no change to the repository) was run against a 0004
copy of the same data. Result: searchable sets equal for all four identities; ids and exact float
scores equal for all 89 cases; 50 of the 89 cases return at least one hit.

Copies. Two copies are made from the template with `CREATE DATABASE ... TEMPLATE`:

- copy A has no `REFRESH_LEXICAL` job: upgrade to head, compare, add post-0004 values, downgrade all
  the way to 0004, compare, upgrade again;
- copy B runs `REFRESH_LEXICAL` on a subset, then checks the 0008 refusal and the atomicity of the
  refusal, then downgrades to 0008, checks the refusal to 0007, and upgrades again.

AFTER. At head, the current application: `SearchService.search_cited` for the keyword, identifier
(keyword mode) and semantic paths; `resolve_scope` plus `eligible_chunks_stmt` for the searchable set;
the currency block of every hit. Below head the application cannot run (its purge gate reads
`documents.purge_state`), so the searchable set is then measured with the raw Stage 1 scope SQL and
chunk-level rows by digest.

## 2. What was compared (counts and sets, not only "passed")

Query set: 23 queries. Keyword, English (6): `plan review fee`, `reinspection fee`, `public hearing`,
`inspection`, `permit guide draft` (title equality, the anchor branch), `appeal board`. Keyword,
Spanish (7): `superficie útil`, `superficie util` (unaccented), `edificación principal`,
`plan de revisión licencias`, `audiencia pública`, `expediente trámite municipal`, `edificacion`
(unaccented). Identifier (7): `GP-2026-0142`, `GP-2026-0143`, `FEE-2026-0007`, `BOE-A-2015-10565`,
`1234567VK3413E0001JH`, `PR-ES-2026-0042`, `CHK-2025-00582`. Semantic (2): two natural-language
questions. Collection-filtered keyword (1, alice only).
Identities: alice, bob (owner of a TENANT document and a PRIVATE one), ops (admin, same tenant),
carol (other tenant). Cases: 89 (23 for alice, 22 for each other identity).

Searchable chunk sets at 0004 (BEFORE, raw SQL, identical to the Stage 1 code):
alice 28 chunks, bob 4, ops 30, carol 2.

Copy A, results:

| Check | Result |
|---|---|
| Row content of every table over its 0004 columns, after upgrade to head | identical digests (every table) |
| Searchable sets, AFTER upgrade (current app) vs BEFORE | identical for 4 identities |
| Ranked lists, AFTER upgrade vs BEFORE | identical for 89 of 89 cases (ids, order, exact scores) |
| Currency block on every hit | present, latest version, contiguous ranks |
| Post-0004 values set (validity, relation, legal hold, purge on a non-searchable document) | results identical to BEFORE |
| `downgrade 0004_publication_lock` | exit 0; digests of the 0004 columns identical |
| BEFORE again (raw Stage 1 SQL, at 0004) | identical to the first BEFORE, 89 of 89 |
| Re-upgrade to head | identical to BEFORE; relations and validity empty |

Copy B, results:

| Check | Result |
|---|---|
| Refresh subset | 2 generations enqueued (the accented `Anexo de superficies` v1 and `Expediente GP-2026-0142` v1); 2 runs; both SUCCEEDED |
| Object storage calls per refresh | exactly 4: `open_stream` 2 and `put_stream` 2 (ADR-014 S11-014e3 allows one read and one write per refresh) |
| New generations | 2 READY generations carry the current lexical fingerprint; the old ones stay READY and are no longer active |
| `chunk_identifiers` rows of the new generations | 5 |
| Searchable keys after refresh vs BEFORE (keyed by document, version, ordinal) | identical for 4 identities |
| Keyword and identifier cases: BEFORE hits still returned | superset holds for every case (no hit lost) |
| Hits of documents NOT refreshed (order and score) | identical for every keyword and identifier case |
| Chunk rows of documents NOT refreshed (full JSON row) | identical |
| Semantic cases (key order and cosine score) | identical for every case |
| Gains (keys returned after refresh and not before) | exactly `alice/es-07` and `ops/es-07`: `[accent v1 ordinal 1]` |
| `downgrade 0004_publication_lock` with the refresh job present | refused (exit != 0), message `cannot downgrade 0008 while REFRESH_LEXICAL jobs exist`; full state fingerprint identical, so the 0011..0009 steps were rolled back as well |
| `downgrade 0008_lexical_search` | exit 0; purge, validity, relations and fingerprint columns removed; chunk-level tables (chunks, chunk_embeddings, chunk_identifiers, extractions) byte-identical |
| Application search at 0008 | fails with `column documents.purge_state does not exist` (expected, see section 4) |
| Raw Stage 1 searchable sets at 0008 | identical to the sets after refresh |
| `downgrade 0007_collection_visibility` from 0008 | refused, same message; full state fingerprint identical |
| Re-upgrade to head | 0 non-NULL lexical fingerprints; relations and validity empty; results identical to after refresh |

Data-loss facts, asserted from the database (present before the downgrade, absent after it):

| Revision | Dropped | Value before (asserted) | After (asserted) |
|---|---|---|---|
| 0011 | `documents.purge_state`, `documents.legal_hold` | 1 PURGE_REQUESTED, 1 legal hold | columns absent |
| 0010 | `documents.valid_from`, `valid_to`, table `document_relations` | 1 validity range, 1 AMENDS relation | columns and table absent; re-created empty |
| 0009 | `index_generations.lexical_fingerprint` | 2 non-NULL (refreshed generations) | column absent; NULL for every generation after re-upgrade |
| 0008 | `chunks.search_vector_simple`, `chunk_identifiers`, `dkms_*` configurations | derived rows present (copy B) | absent; the extensions `unaccent` and `pg_trgm` are kept |
| 0006 | `upload_operations.key_epoch`, `expires_at`, the two digest columns | `expires_at` backfilled on upgrade to created_at + 48 hours for both rows | columns absent |
| 0005 | table `generation_embedding_status` | one COMPLETE row per READY generation | absent; the 0005 backfill recreates it on the first upgrade (COMPLETE rows equal READY generations, checked); the second upgrade was not checked separately |
| 0007 | nothing (the CHECK on `collections.visibility` is restored) | PRIVATE only | `CHECK (visibility = 'PRIVATE')` |

Also asserted on copy A: the upload and audit rows are unchanged by the upgrade (their digests over
the 0004 columns, search audit rows excluded, are identical), the purge gate and validity values are
NULL after the upgrade, visibility values are unchanged (1 TENANT, 16 PRIVATE), and the job states
(SUCCEEDED, RETRY_WAIT, PENDING, DEAD) are unchanged.

## 3. Results and exit codes

| Command | Exit | Result |
|---|---|---|
| `uv run --frozen ruff format` and `ruff check` on the new test | 0 | formatted; all checks passed |
| Rehearsal test, final text, Compose PostgreSQL 16.15 with pgvector and S3 emulator (host pytest, see note) | 0, 0, 0 | `2 passed` in three runs |
| `make check` | 0 | ruff format and lint clean (373 files), mypy clean (153 source files), lock consistent, migration checksums ok (22 entries) |
| `make test-unit` | 0 | 2889 passed, 1 warning |
| `make repo-checks` | 0 | 8 of 8 passed |
| `make test-integration` (full Compose run, `scripts/ci.sh`, project `dkms-test-1794679259-3610298`) | 0 (teardown 0) | 1197 passed, 1 deselected, 1 warning in 409.67 s; both rehearsal tests PASSED inside the Compose test container |

Note on the rehearsal runs. The three passing runs used the Compose PostgreSQL and S3 services
started with the test compose file (project `dkms-test-s11017a-dev`), addressed by container IP
because the Compose file publishes no port. The final gate for the Compose stack is
`make test-integration`. Before the passing version, eight runs failed on defects of the test, not of
the product, and were fixed in the test: a statement parameter typed as both `text` and `regconfig`;
an embedding content hash that must equal the chunk content hash (the refresh copy refused a source
whose hash did not match, correctly); the presence check that included FAILED and BUILDING
generations; and a wrong assumption that the refresh makes zero object calls (ADR-014 allows exactly
two). One expected failure is part of the result, not a defect: the application cannot run at 0008.

## 4. Findings (for the driver)

1. No migration defect was found. No migration changed a row value that existed at 0004, and each
   downgrade removed exactly what its addendum documents.
2. Downgrades are atomic as one command. `alembic downgrade 0004_publication_lock` with a
   REFRESH_LEXICAL job present is refused by 0008 after 0011, 0010 and 0009 have run in the same
   transaction; the database is unchanged. The runbook says so.
3. The application cannot run below 0011. With the schema at 0008, a search fails with
   `column documents.purge_state does not exist`. An operator must stop the API and the worker before
   any downgrade below 0011. ADR-014 does not state this; it should be recorded as a driver decision.
4. A database-only copy is not enough for REFRESH_LEXICAL. The refresh reads the source artifact from
   object storage by the key in the extraction row, and writes one rebound artifact. A copy needs the
   same keys in its bucket. A missing object maps to terminal `REFRESH_SOURCE_INVALID` in the code
   (`_read_source_object`); that missing-object path was not exercised in this rehearsal.
5. The accent-folding premise is narrower than the design sentence. The Stage 1 `spanish`
   configuration already folds accents through the Snowball stemmer: `superficie util` matches
   `superficie útil` and `tramite` matches `trámite` before any refresh. The `simple` configuration
   does not fold. Measured gain in this corpus: `edificacion` (unaccented) misses the accented chunk
   in the Stage 1 configuration and matches after the refresh. Some unaccented forms still miss the
   Stage 1 configuration (`zonificacion publica` against `Zonificación pública`, checked in SQL; that
   document was not in the subset). This is a design observation for the driver; no result was
   masked.
6. A refresh copies embeddings only where `chunk_embeddings.content_hash` equals the chunk's content
   hash. The real Stage 1 writer satisfies this. The rehearsal seed first violated it and the refresh
   refused the source with `REFRESH_SOURCE_INVALID`, which is the intended behaviour.
7. After a downgrade to 0009 and an upgrade again, every active generation is stale (NULL
   fingerprint). The REFRESH_LEXICAL backfill must run again (runbook step 8).

## 5. Full gate and remaining work

- `make test-integration`: exit 0 (1197 passed, 1 deselected, 1 warning). The two rehearsal tests
  passed inside the Compose run: `test_copy_without_refresh_round_trip_to_stage1_and_back` and
  `test_copy_with_refresh_refusals_and_partial_downgrade`. The CI log directory is
  `.ci-logs/dkms-test-1794679259-3610298/` (git-ignored; holds `exit_code.txt` 0 and
  `teardown_exit_code.txt` 0). The one deselected test is
  `tests/integration/test_real_worker_process.py` (marked `ml`, so `-m integration` skips it); it is not
  part of this change and runs in `make test-ml-integration`, which this ticket did not run.
- Not run: `make test-e2e`, `make test-ml`, `make test-s3-provider` and the real-model gate. The
  Stage 1.1 release gate (S11-017 b to d, `make verify`) is not part of this ticket.

## 6. Limits (exact)

- Synthetic data: 17 documents, 18 versions and 42 chunks built from golden corpus text. It is not a
  copy of a real Stage 1 database. No volume, no p95, no EXPLAIN, no real user data.
- Fake embeddings: deterministic unit vectors from SHA-256 seeds. The results prove identity and
  ordering, not retrieval quality. BGE-M3 was not run and `make test-ml` was not run.
- Copies were made with `CREATE DATABASE ... TEMPLATE`, not `pg_dump` and restore. The restore
  procedure in the runbook was not executed.
- Object storage is the S3 emulator of the Compose stack, not production S3 or SeaweedFS. Bucket
  versioning was not exercised.
- Single node: one PostgreSQL 16.15 instance with pgvector 0.8.7. No replicas, no WAL or
  point-in-time recovery, no backup restore. The refresh ran on one thread through the real scheduler.
  No API or worker process ran during the rehearsal.
- The BEFORE raw SQL was validated against the Stage 1 code for these 89 cases (section 1). That
  validation is a one-time scratch check outside the repository, not part of CI.
- Paths covered: keyword, identifier (keyword mode, as the current code routes it) and semantic.
  Hybrid mode, an explicit version scope and a reference filter are not compared.
- Below 0011 the comparison uses raw SQL, not the application.
- Not claimed: performance (S11-015f p95 remains in the backlog), real OCR, TLS, the real auth
  provider, upload scanning, and log scanning of this rehearsal (S11-016f covered an E2E run only).

## 7. Files

- `tests/integration/test_migration_rehearsal_s11_017a.py` (new, two tests, real PostgreSQL and S3).
- `docs/runbooks/migration-rehearsal.md` (new operator procedure for a real Stage 1 copy).
- `docs/runbooks/README.md` (index row).
- `docs/evidence/s11-017-rehearsal.md` (this record).

No change to `src/`, `migrations/`, `checksums.json`, `uv.lock`, `docs/progress.md` or the git history.
