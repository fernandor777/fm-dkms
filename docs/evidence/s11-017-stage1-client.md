# S11-017c evidence: Stage 1 client behavioural check (partial)

Ticket: S11-017c, part 2. The schema-level diff is in `docs/evidence/s11-017-openapi-diff.md`. This file
records what the Stage 1 test suite does against the current server code. It is evidence, not acceptance.
Nothing in the repository's test files was edited. No production code, migration or API changed.

Result: **the Stage 1 `tests/contract` and `tests/unit` suites were run unmodified against the current
`src`: 1726 passed, 96 failed, 31 errors (1853 testcases). Every one of the 127 non-passing testcases is
classified below; none is classified as a real incompatibility.** The rest of the Stage 1 suite
(integration, e2e, security, gateway, S3 provider, ML) was NOT run. Section 5 gives the reasons.

## 1. Method

- **Source of the Stage 1 tests.** `git archive f05e781 | tar -x` into a scratch directory outside the
  repository (the last commit at head 0004). The archive includes the Stage 1 `pyproject.toml` (pytest
  configuration) and `tests/`, `scripts/`, `docs/`, `eval/`, `migrations/`. Its `src/` directory was removed
  from the scratch copy, so the only importable `dkms` package is the current one.
- **Which `dkms` ran.** The repository `.venv` has `dkms` installed editable from the repository's `src/`. Checked
  with `.venv/bin/python -I -c "import dkms; print(dkms.__file__)"`: it prints the repository path.
- **Interpreter and isolation.** `.venv/bin/python -I -m pytest tests/contract tests/unit`, run from the scratch
  root so that the Stage 1 `pyproject.toml` applies. `-I` ignores the environment and the working directory
  on the import path.
- **Control.** The same command with the Stage 1 `src` put first on the import path
  (`-o "pythonpath=. <scratch>/stage1src/src"`, where `stage1src` is `git archive f05e781 src`). It verifies
  that the harness is sound: the Stage 1 suite must pass on the Stage 1 code.
- **Reading the results.** `pytest --junitxml` gives one failure message per testcase. The classifier
  assigns each message to one cause by its text (the patterns are the `A*`, `B*`, `C*` and `D*` rows of section 3).
  The classifier was a one-off script outside the repository. Every testcase matched a cause; the count of
  unclassified testcases is 0.

## 2. Results

| Run | Command | Result | Log |
|---|---|---|---|
| Control (Stage 1 `src`) | `pytest tests/contract tests/unit` with the Stage 1 `src` first | **1852 passed**, 0 failed, 0 errors, 28.5 s | not kept in the repository |
| Current `src` | `pytest tests/contract tests/unit` (Stage 1 tests, current `src`) | 1726 passed, **96 failed, 31 errors**, 329 s | not kept in the repository |

Testcase count reconciliation: the current run collects 1853 testcases; the control collects 1852. The one
extra testcase is `tests/unit/test_upload_protocol_codes.py::test_each_code_constant_is_an_error_code_member[CODE_VALIDATION_ERROR]`,
parametrized over a constant that the Stage 1 source does not have. One parametrized ID also contains a
random UUID, so IDs differ between runs. Neither is a failure.

The Stage 1 suite is therefore internally consistent with the Stage 1 code: it passes entirely there.

## 3. Classification of the 127 non-passing testcases

Each testcase has one cause. Counts are testcases.

| ID | Cause | Kind | Count | Where | Verdict |
|---|---|---|---|---|---|
| A1 | `JobLease.kind` is a required constructor argument (S11-014e2) | Internal Python API | 69 | `test_worker_scheduler` 20, `test_indexing_service` 31 (setup errors), `test_contract_regressions` 6, `test_indexing_repository_units` 4, `test_worker_telemetry_028b2` 5, `test_publication_mapping` 2, `test_parsing_step` 1 | Expected pin. The test helper (`tests/factories.py`) builds `JobLease` without `kind`. Not an HTTP change |
| A2 | `CollectionFacts.visibility` is a required constructor argument (S11-011b/c) | Internal Python API | 7 | `test_authorization_policy` | Expected pin. The authorization assertions were not reached in this run, so this run gives no evidence for or against them. The Stage 1.1 authorization tests cover them |
| A3 | `DocumentRecord.currency` and `CitedChunk.currency` are required (S11-015b) | Internal Python API | 4 | `test_api_reads_wiring` 2, `test_api_search_wiring` 2 | Expected pin |
| A4 | `ReadService._load_artifact` takes `document_id` (S11-016c F-12) | Internal | 1 | `test_artifact_cache` | Expected pin |
| A5 | `dkms.worker.main` no longer has `sweep_stale_parse_dirs` (moved, S11-016c F-07) | Internal | 5 | `test_worker_main` | Expected pin (the function is in `adapters/temp_dirs.py`) |
| A6 | The worker handler is `KindDispatchHandler` (S11-014e2) | Internal | 1 | `test_worker_wiring` | Expected pin |
| A7 | Stage 1 test fakes do not accept an argument the route now passes: `claimed_sha256` (Content-Digest, S11-013c) on `accept_initial_upload`, and `as_of` (S11-015e) on `get_document`. The fake raises `TypeError`; the API answers HTTP 500 | Test fake | 15 | `test_api_documents_wiring` 13 (HTTP 500 asserts), 1 timeout (`test_cancelled_request_keeps_temp_file_until_the_worker_finishes`, the exception inside a task group hangs until the 300 s timeout); `test_api_reads_wiring` 1 | Expected pin. The production services accept the arguments (`api/v1/documents.py`, `application/document_service.py`, `application/read_service.py`), and the Stage 1.1 wiring tests use matching fakes |
| B1 | OpenAPI snapshot differs from the Stage 1 committed document (additive) | Snapshot | 13 | `test_schema_snapshots` 11 (`key_schema` 9, `collection_list_page`, `search_operation`), `test_repo_checks` 2 | Expected pin on an additive change. The `test_repo_checks` message is the same diff the compatibility tool classifies: 0 BREAKING |
| B2 | `JobKind` gained `REFRESH_LEXICAL` (S11-014e) | Vocabulary | 1 | `test_domain_contracts` | Expected pin, additive enum value |
| B3 | A Stage 1 test expects a `visibility` field to be rejected as unknown (422). It is now accepted (S11-011c) | Request validation | 4 | `test_api_collections_wiring` 2, `test_api_schemas` 2 | Intended. A request that Stage 1 refused with 422 is now accepted. A valid Stage 1 request keeps its outcome. Listed for the driver |
| B4 | Response and result models require the new fields (`as_of`, `stale_result_count`, `currency`). The Stage 1 test builds the Stage 1 shape | Response model | 2 | `test_api_schemas`, `test_contract_regressions` | Expected pin, additive fields |
| B5 | Metric names added: `dkms_dead_jobs_total`, `dkms_idempotency_conflicts_total` (S11-013e, S11-016) | Telemetry | 1 | `test_telemetry_metrics` | Expected pin. Only additions: the Stage 1 names are all still present |
| C1 | `DKMS_PARSER_TIMEOUT_SECONDS` default 300 becomes 240 (ADR-014 addendum, deliberate) | Operational default | 2 | `test_subprocess_parser` | Intended behaviour change, not an HTTP change. Parses that run longer than 240 s are now `PARSE_TIMEOUT`. Listed for the driver |
| C2 | Pipeline fingerprint identity schema 2 becomes 3 (lexical identity, ADR-014 addendum S11-014c) | Stored identity | 1 | `test_pipeline_fingerprint` | Intended. READY generations keep their old fingerprint until refreshed (`docs/runbooks/refresh-lexical-backfill.md`) |
| D3 | `flat_snapshot` test depends on `dkms_lease_lost_total` having been incremented by an earlier test in the same module | Order dependency | 1 | `test_worker_telemetry_028b2` | Cascade of A1: the earlier tests fail before they increment. It passes in the control run |
| | **Total** | | **127** | | |

Totals by verdict: expected pin on internal Python API (A1 to A6) 87; expected pin on a test fake (A7) 15;
expected pin on an additive API or telemetry surface (B1 to B5) 21; intended operational or stored-identity
change, documented (C1, C2) 3; cascade (D3) 1. **Real incompatibility identified: 0.**

Per-file summary (testcases, with cause IDs; the sum is 127):

| File | Count | Causes |
|---|---|---|
| `tests/unit/test_indexing_service.py` | 31 | A1 (setup errors) |
| `tests/unit/test_worker_scheduler.py` | 20 | A1 |
| `tests/unit/test_api_documents_wiring.py` | 14 | A7 (13 HTTP 500, 1 timeout) |
| `tests/contract/test_schema_snapshots.py` | 11 | B1 |
| `tests/unit/test_authorization_policy.py` | 7 | A2 |
| `tests/contract/test_contract_regressions.py` | 7 | A1 6, B4 1 |
| `tests/unit/test_worker_telemetry_028b2.py` | 6 | A1 5, D3 1 |
| `tests/unit/test_worker_main.py` | 5 | A5 |
| `tests/unit/test_indexing_repository_units.py` | 4 | A1 |
| `tests/contract/test_api_schemas.py` | 3 | B3 2, B4 1 |
| `tests/unit/test_api_reads_wiring.py` | 3 | A3 2, A7 1 |
| `tests/unit/test_api_collections_wiring.py` | 2 | B3 |
| `tests/unit/test_api_search_wiring.py` | 2 | A3 |
| `tests/unit/test_publication_mapping.py` | 2 | A1 |
| `tests/unit/test_repo_checks.py` | 2 | B1 |
| `tests/unit/test_subprocess_parser.py` | 2 | C1 |
| `tests/contract/test_domain_contracts.py` | 1 | B2 |
| `tests/unit/test_artifact_cache.py` | 1 | A4 |
| `tests/unit/test_parsing_step.py` | 1 | A1 |
| `tests/unit/test_pipeline_fingerprint.py` | 1 | C2 |
| `tests/unit/test_telemetry_metrics.py` | 1 | B5 |
| `tests/unit/test_worker_wiring.py` | 1 | A6 |

### What the classification does not establish

- The HTTP behaviour that Stage 1 clients rely on is exercised by these suites through fakes and
  in-process `TestClient` calls. No real PostgreSQL, no real object storage and no real worker process were
  involved. Behaviour against the real stack is covered only by the integration and e2e suites, which were not
  run here (section 5).
- A1, A2 and A3 hide the assertions of the tests they break (for example the authorization matrix). Those
  assertions were not evaluated here. The Stage 1.1 suite at HEAD runs equivalent checks against the current
  constructors, and S11-017b records its results.
- The verdict "expected pin" means the test encodes a Stage 1 detail that Stage 1.1 changed on purpose. It
  is a judgement made from the cause of each failure, not a rerun of the test with an updated pin. No test was
  updated in this ticket (the ticket forbids it).

## 4. Findings for the driver

1. **Intended behaviour changes a Stage 1 operator would notice** (C1, C2): the parser timeout default, and
   the fingerprint schema (a refresh is needed after the lexical upgrade). Both are recorded in ADR-014.
2. **ADR-014 names the timeout code `PARSER_TIMEOUT`.** The code and `docs/contracts.md` use `PARSE_TIMEOUT`.
   The ADR text should be corrected by the driver.
3. **Stage 1 request validation is looser for `visibility`** (B3). A Stage 1 client that sent `visibility` got 422
   and now gets 201 or 200 with the value applied. That is the intended S11-011c change; it is a relaxation.
4. **The Stage 1 test fakes are not maintained for Stage 1.1 arguments** (A7, A2 to A5). Expected, but the
   driver should know that the 15 HTTP 500 results in the Stage 1 suite are fake-signature errors, not server
   errors. The server returns the documented codes (the Stage 1.1 wiring tests and integration tests check them).

## 5. Not run (and why)

| Suite (f05e781) | Files | Status | Reason |
|---|---|---|---|
| `tests/integration` | 32 | **NOT RUN** | Needs the disposable Compose stack with real PostgreSQL/pgvector and the S3 emulator (`make test-integration`, `scripts/ci.sh`). Its migration tests expect the Stage 1 schema at head 0004, which a current database does not provide. Running it cleanly needs an isolated PostgreSQL at 0004 and was not set up in this ticket |
| `tests/e2e` (`test_authz_matrix`, `test_smoke`, `test_recovery_concurrency`, `test_acceptance_1_1`, plus `authz_matrix.py`, `runner.py`) | 4 test files | **NOT RUN (NOT DONE)** | The process E2E starts the API and the worker as OS processes against the Compose test stack (`make test-e2e`, `scripts/ci-e2e.sh`). Running the Stage 1 e2e tree needs the Stage 1 schema, the Stage 1 test runner and the Stage 1 services, none of which the current images provide. It would be a mixed run, not a Stage 1 client check. Docker is available on this host, but the stack was not started. The current e2e authz matrix (S11-011d, S11-017b) ran at HEAD and is the Stage 1.1 evidence |
| `tests/security/test_authorization_sql.py` | 1 | **NOT RUN** | Marked `integration`; needs PostgreSQL |
| `tests/gateway` | - | NOT RUN | Needs the nginx gateway (`make test-gateway`); not part of the client check |
| `tests/s3_provider` | - | NOT RUN | Needs SeaweedFS (`make test-s3-provider`); not part of the client check |
| `tests/ml` | - | NOT RUN | Needs the pinned model artifacts; not part of the client check |

The `make test-integration` and `make test-e2e` targets were not run for this ticket. The ticket does not
change anything they run.

## 6. Limits

- Only the Stage 1 `tests/contract` and `tests/unit` were run, against code paths reached through fakes.
  That is a behavioural check of the Stage 1 API contract as the Stage 1 tests describe it, not of the running
  service.
- A "Stage 1 client" here means the Stage 1 test suite. No real client was run.
- The scratch tree and the logs are not part of the repository. The commands in section 1 reproduce them.
