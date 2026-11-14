# DKMS-016 acceptance coverage (S11-016f)

Maps the two DKMS-016 acceptance bullets (design v0.3.0, section "DKMS-016 — Erasure readiness", and
`docs/plan/DKMS_Stage1.1_Implementation_Issues.md`) to the tests that cover them, and states what the evidence does
NOT show. Paths are relative to the repository root. This file records evidence. It does not accept the issue: the
driver decides.

## Status

| Bullet | Status | Why |
|---|---|---|
| 1. `purge-plan` lists 100% of the artifacts an independent DB and bucket scan finds | MET for the fixture document, after the F-30 fix | The completeness scan found one audit row the plan did not list (section 2). The driver decided to widen the plan (F-30, verdict KEEP). The plan now lists it, and the strict test passes with its expectation unchanged. |
| 2. A log and audit scan of the E2E test run finds no chunk text and no document titles | MET for the streams listed in section 3, with positive controls | The API and worker logs, every audit, job and upload row, the PostgreSQL server log, the Compose logs, the gateway access and error logs, and the run output contain none of the fixture values. |

Bullet 1 is evidenced for one fixture document and its negative controls. It is not a claim about every document in
a production database (section 4).

## 1. Bullet 1: completeness against an independent scan

Fixture: `tests/integration/test_purge_plan_complete_s11_016f.py` (module fixture, built once).
One document of the tenant has three versions (the second refreshed by REFRESH_LEXICAL, the third with a FAILED
generation that was retried), two collections (one TENANT-visible), relations in both directions with two other
documents, one external reference, a completed idempotent upload with its replay, a version append, a PATCH, a reindex
and two keyword searches. Two negative controls: a second document of the same tenant in the PRIVATE collection, and a
document of another tenant. The objects: an orphan derived object, an orphan original and a deleted artifact (a
noncurrent version and a delete marker in the versioned bucket).

The expected set is computed without the plan's code or SQL:

- Database (owner connection): `information_schema` foreign keys (paired by position), primary keys and column types;
  the FK walk; a uuid column equal to a found id; a case-insensitive text search of every text, json, jsonb and uuid
  column for the found ids; one hop to shared parents.
- Bucket (raw boto3 `ListObjectVersions` over the whole bucket): every key containing the document, version or
  generation id, plus every key stored in a found row.

| Check (test) | What it asserts | Result |
|---|---|---|
| `test_the_scan_covers_the_seventeen_tables_and_the_owned_set` | 17 tables; the owned set is the 14 document-scoped tables | PASSED |
| `test_the_fixture_has_the_shapes_the_plan_must_cover` | 3 versions; 1 FAILED generation; READY generations; 2 memberships; 2 collections (PRIVATE and TENANT); both relation directions; 1 reference; 3 COMMITTED operations (upload and two appends); the audit actions and job kinds; both negative controls exist | PASSED |
| `test_plan_lists_every_database_row_the_independent_scan_finds` | every row of every place equals the scan, in both directions, including the audit rows of other documents | PASSED (failed before F-30; expectation unchanged) |
| `test_plan_counts_match_the_scan_for_every_place_except_audit` | per-place counts equal the scan; the embedding profile is shared; `alembic_version` and `embedding_profiles` have no document rows | PASSED |
| `test_every_independent_database_hit_has_a_verdict_in_the_plan` | every table with a scan hit has a plan place with a verdict from the closed set | PASSED |
| `test_the_unattributed_audit_count_is_the_tenant_wide_null_count` | the `audit_events (document_id IS NULL)` count equals the tenant-wide count and is UNLOCATABLE | PASSED |
| `test_plan_objects_equal_the_independent_bucket_scan` | found, missing and orphan keys, noncurrent versions and delete markers equal the bucket scan; the stray and deleted keys are listed | PASSED |
| `test_the_comparators_fail_on_a_planted_difference` | positive control: a dropped relation key, an invented chunk key, a removed orphan and a removed delete marker are each reported | PASSED |
| `test_negative_controls_are_absent_from_the_plan` | no id or object key of the negative controls appears in the plan | PASSED |
| `test_plan_output_contains_no_fixture_content` | no title, description, filename, metadata, reference, chunk or identifier value in stdout or stderr | PASSED |

Unit pins for the plan's mapping: `tests/unit/test_purge_plan_s11_016f.py` (6 tests) and
`tests/unit/test_purge_plan_s11_016d.py` (79 tests, one refined, see section 2).

## 2. The finding and its resolution (F-30)

The relation `incoming -> document` (AMENDS) writes an audit row whose `document_id` is the incoming document and whose
`metadata.target_document_id` is the fixture document. Before F-30, `purge-plan` listed audit rows by `document_id`
only, so this row was missing. The scan found it through the metadata text. The row holds identifiers only (no title,
no content).

Driver decision (F-30, Low): widen the plan, do not xfail, do not drop the test. Resolution, as built:

- **A second audit place.** `audit_events (other document_id, names this document)`, verdict KEEP, with the verdict
  cell of the `audit_events` row of `docs/data-inventory.md` section 2.1. It lists the audit rows whose `document_id`
  is another document or NULL and that name this document in `metadata` or in `document_version_id`. Keys: `id`,
  `action`, `document_id` (the other end, or the text `NULL`). Reason: identifiers and action codes only, the
  accountability record of the other document's change; a purge does not delete it.
- **The locator keys in code.** `METADATA_LOCATOR_KEYS` in `src/dkms/adapters/db/repositories/purge_plan.py`:
  `target_document_id` (document), `version_id` (document versions), `job_id` (processing jobs), `generation_id`
  (index generations). The writers of these keys are in `document_relation_service.py`, `document_service.py`,
  `version_service.py`, `reindex_service.py` and `publication_service.py`.
- **Pinned against the writers.** `tests/unit/test_purge_plan_s11_016f.py::test_locator_keys_are_exactly_the_identifier_keys_the_writers_write`
  walks the AST of every dict literal written as audit metadata under `src/dkms` and requires the identifier keys to
  equal the mapping. A new writer key fails until it is classified.
- **The SQL pin, refined.** `tests/unit/test_purge_plan_s11_016d.py::test_the_plan_sql_selects_no_content_or_personal_column`
  checked the whole statement for content column names, and the new statement names `metadata` in its filter. The
  check now covers the SELECT list (what a statement returns) and asserts that every statement starts with SELECT.
  The new statement selects `id, action, document_id` only.
- **The strict test.** `test_plan_lists_every_database_row_the_independent_scan_finds` is unchanged in its expectation
  (`diffs == {}`). Its helper previously treated every non-document audit row as unlisted; it now compares those rows
  with the new place (both directions). The expectation did not change; the place it reads did.

Not changed by F-30: the audit retention (F-13), the audit rows themselves, and the purged document's ID inside the other
document's audit row (it stays; the plan reports it).

## 3. Bullet 2: log and audit scan of the E2E run

Shared scanner: `tests/e2e/log_hygiene.py` (stdlib only). The forbidden values are lower-case, shorter than 32
characters and not hexadecimal, so the DKMS filter (`telemetry/logging.py`) cannot mask them; a leak of such a value
would show. The one mixed-case token is scanned too, because PostgreSQL and nginx have no filter. Every value is
searched lower-cased, upper-cased and URL-encoded. The values: title, filename, description, metadata, reference,
chunk text, query, and one 41-character mixed-case token.

| Stream | How it is captured | Scanned by | Result |
|---|---|---|---|
| API log, every start (`api-1.log`) | `tmp_path/logs` of the E2E test | `test_run_leaves_no_fixture_content_in_logs_audit_or_job_rows` (in container) | no value; the path control is present |
| Worker logs, every start (shared worker, paused worker, recovered worker) | same | same | no value |
| `audit_events`, every column | owner `SELECT *` | same | no value |
| `processing_jobs`, every column (includes `last_error_code`, `last_error_detail`) | owner `SELECT *` | same | no value |
| `upload_operations`, every column | owner `SELECT *` | same | no value |
| `document_versions` error columns (`error_code`, `error_summary`) | owner `SELECT` | same | no value |
| PostgreSQL server log and Compose service logs (`compose.log`) | `docker compose logs` in `scripts/ci-e2e.sh` | `log_hygiene.py scan --require pg=compose.log` on the host | no value; the planted PostgreSQL control appears in 6 lines (one ERROR and one STATEMENT line per run) |
| Pytest output of each run (`run-N.log`) | `scripts/ci-e2e.sh` | same host scan | no value |
| Gateway access and error logs (`api-gw`, `gateway`, `gateway-deadauth`) | `docker compose logs` in `scripts/ci-gateway.sh` | `tests/gateway/test_gateway.py::test_upload_and_search_content_is_in_no_gateway_or_api_log` plus `log_hygiene.py scan --require path=...` | no value; the path control is present in the API and gateway access logs |

Positive controls (each stream has one): the path control in the API access log; the path control in the gateway
access logs; the PostgreSQL control in `compose.log`; the scanner finds each value in every searched form
(`test_the_scanner_finds_each_value_in_every_searched_form`); the DKMS filter keeps lower-case values and masks the
mixed-case token (`test_the_dkms_filter_keeps_lower_case_values_and_masks_the_mixed_case_token`). The E2E run also
drives a worker SIGKILL with lease expiry and recovery, so that the logs of three worker starts are scanned.

Forced error paths in the E2E run: a MIME type the API rejects (UPLOAD_REJECTED); a body that is not UTF-8 (the API's
validation refuses it, HTTP 422); a title with a NUL byte (asserted to be refused with HTTP 422 or 500); a worker
SIGKILL after extraction, the lease expired, and a second worker finishing the job (attempts = 2); a failing SQL
statement with the control literal. The parser's own failure path is not reachable through the upload API, which
applies the same checks, so the worker failure in the run is the crash and recovery path.

## 4. Not captured or not run (never claimed as scanned)

- Real OCR (Docling, Tesseract) and real BGE-M3 embedding: not run. The E2E run uses the text parser and the fake
  embedder, so model-side logs were not produced and not scanned.
- Production log sinks, log shippers and retention stores: not in the repository and not scanned.
- Docker daemon and host logs, the S3 emulator's own logs (only what `compose.log` holds), any journald output.
- Backups, WAL archives, replicas (F-17) and object-store versions outside the test bucket (F-10).
- The gateway topology has no worker: the gateway test checks logs and HTTP responses, not the database rows of its uploads.
- Scan forms: base64, JSON-escaped Unicode and split values are not searched. The title, chunk text and reference are
  stored in the database by design (`documents`, `chunks`, `chunk_identifiers`) and are not scanned there.
- Bullet 1 is one fixture document with controls. Other shapes (a document with a PURGE_REQUESTED state, a legal hold,
  an unversioned bucket, more than one other-document locator per row) are covered by the existing unit and
  integration tests of S11-016b and S11-016d, not by this completeness scan.
- The scan's table and column rules are the same author's definitions (the owned-table rule and the text-search rule).
  They are stated in the test's docstring, and the mapping of the plan is pinned by unit tests, not by the scan.
- `make test-ml`, `make test-ml-integration`, `make test-s3-provider`, `make verify`, `make supply-chain` and `make build`
  were not run for this issue.
- No mutation probe of the production fixes (for example, a removed `hide_parameters`): changing production code was
  out of scope for this issue.

## 5. Validation (this issue, final state of the working tree)

Commands are run from the repository root. Exit codes are the make exit codes (make reports 2 for a failing recipe).

| Command | Exit | Result |
|---|---|---|
| `make check` | 0 | lock, ruff, mypy (153 files), migration checksums (22) |
| `make repo-checks` | 0 | 8 of 8 passed |
| `make test-unit` | 0 | 2889 passed (the 2883 of S11-016d, plus 6 new in `test_purge_plan_s11_016f.py`) |
| `make test-integration` | 0 | 1195 passed, 1 deselected (`test_real_worker_process.py`, marker ml, pre-existing); the completeness module passes all 10 tests, including the previously failing strict test; teardown 0 |
| `make test-e2e` | 0 | 3 of 3 runs green, 706 passed in each run; host log hygiene exit 0 (`log_hygiene.txt`: no forbidden name; PostgreSQL control in 6 lines) |

Not re-run for this change: `make test-gateway` (81 passed in S11-016f; no gateway or purge-plan code changed since).


Logs: `.ci-logs/dev16f/` (make and iteration logs, git-ignored) and the per-project directories under `.ci-logs/`.

## 6. Changed files

- New: `tests/integration/test_purge_plan_complete_s11_016f.py`, `tests/e2e/log_hygiene.py`,
  `tests/e2e/test_log_hygiene_s11_016f.py`, `tests/unit/test_purge_plan_s11_016f.py`,
  `docs/evidence/s11-016-acceptance.md`.
- Production (F-30, driver decision): `src/dkms/application/purge_plan.py` (the place rule),
  `src/dkms/adapters/db/repositories/purge_plan.py` (the place, `METADATA_LOCATOR_KEYS`, the statement and its facts).
- Changed: `tests/unit/test_purge_plan_s11_016d.py` (the SQL pin checks the SELECT list), `tests/gateway/test_gateway.py`
  (one test), `scripts/ci-e2e.sh` (host log hygiene, exit 6), `scripts/ci-gateway.sh` (host log hygiene, exit 9),
  `docs/data-inventory.md` (update paragraph, section 1 count, section 2.1 audit row, section 2.3 locators, F-13 and
  F-21 status lines, F-30), `docs/adr/014-stage11-as-built-mapping.md` (S11-016f addendum), `docs/runbooks/purge-plan.md`
  (the other-document place), `docs/contracts.md` (the purge-plan report's places).
- Not changed: migrations, `uv.lock`, the API and its DTOs, the OpenAPI document, shared contracts other than the purge
  plan's report description, `docs/progress.md`.
