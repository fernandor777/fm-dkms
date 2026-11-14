# S11-017e evidence: real-model Stage 1 baseline on the golden corpus

Ticket: S11-017e. It closes the two NOT EVALUABLE real-model gates of S11-014f
(`recall_at_10_not_below_stage_1` and `english_regression`, `eval/stage_1_1.py`) by measuring the
Stage 1 code on the current golden corpus with the real models. Scope of this record: one measured
Stage 1 run and one `make test-ml` evaluation of the current code on the same corpus. It is not a
release decision and does not replace the S11-017 release gate.

## 1. Result

- Stage 1 code (commit `f05e781`), same 35-document corpus (`eval/corpus`, sha256
  `8368ff68be88017237c0aa808918c1c539cc75110dd4be89388b60372178cadf`), same 74 scored queries
  (`eval/queries.json`, `queries_version` `mvp-031a-2`), real BAAI/bge-m3 at the pinned revision
  `5617a9f61b028005a4858fdac845db406aefb181`, real Docling and Tesseract (eng, spa):
  **Recall@10 = 0.783784 (58 of 74 scored queries hit at top 10)**. Recorded in
  `eval/baseline_stage1.json` under `measurements.real_model_full`, with the per-query `hit_at_10`.
- Current code, same corpus, queries and models (`scripts/ci-ml-eval.sh`, the evaluation half of
  `make test-ml`): **both Stage 1 gates are evaluated and pass.**
  `recall_at_10_not_below_stage_1` = 1.000000 >= 0.783784; `english_regression` = 6 of 6 hit, 0
  violations. The other gates pass too (`exact_id_accuracy` 1.00, `accent_recall_at_10` 1.00,
  `identifier_negative_clean` no violations). Runner exit 0.
- Stage 1 hit set against the current hit set on the 74 scored queries: 16 queries that Stage 1
  missed now hit, 0 queries that Stage 1 hit are lost. The 29 MVP-031 queries hit at top 5 in both
  runs with no rank change.
- The Stage 1 code does not meet the MVP-031 Recall@5 acceptance threshold (0.80) on these 74
  queries: 0.783784. The threshold was defined on the 29 MVP-031 queries and is not a Stage 1.1 gate.
  This is recorded as an observation, not as a regression of the current code.
- `make test-ml`: attempt 1 exit **2** (ml pytest step: 53 passed, 1 failed; the evaluation was not
  reached in that invocation). Attempt 2 exit **0** (54 ml tests passed, evaluation passed). The
  failing test passed when run alone, 2 of 2 times. The flake is not explained (section 6).

## 2. Method

### 2.1 Stage 1 source

`git archive f05e781` was extracted with `tar` into a scratch directory outside the repository. No
checkout was made over the working tree. The Stage 1 `pyproject.toml` and `uv.lock` are identical to
HEAD, so the locked dependencies of the `dkms/test-ml:dev` and `dkms/worker:dev` images are the Stage
1 locked dependencies. The Stage 1 tree was added to those containers only through a scratch Compose
override that mounts it read-only at `/stage1` and puts `/stage1/src` first on `PYTHONPATH`.

### 2.2 Runtime wiring (no change to repository files)

The Compose file `compose.test.yaml` was used unchanged, under a scratch project name, with the
scratch override. The override adds the Stage 1 mount and `PYTHONPATH` to `migrate`, `worker-real`
and `eval-ml` and nothing else. Import checks inside the containers resolved `dkms` to
`/stage1/src/dkms` for the migration, the worker and the evaluation process, and `eval.runner` to
`/app/eval/runner.py` (the unchanged runner of the image).

### 2.3 Commands and exit codes (Stage 1 measurement)

| Step | Command (abbreviated) | Exit |
|---|---|---|
| Extract Stage 1 | `git archive f05e781 \| tar -x -C <scratch>/stage1-src` | 0 |
| Dependency identity | `git diff --quiet f05e781 HEAD -- pyproject.toml uv.lock` | 0 (identical) |
| Start PostgreSQL and S3 emulator | `docker compose -p <P> -f compose.test.yaml up -d --wait postgres s3dev` | 0 |
| Bucket | `... run --rm --no-deps storage-init` | 0 (`dkms-test`) |
| Migrate to Stage 1 head | `... -f override.yml run --rm --no-deps migrate sh -c 'import check && alembic -c /stage1/alembic.ini upgrade 0004_publication_lock && alembic ... current'` | 0 (`0004_publication_lock (head)`) |
| Seed profiles | `... migrate python -m dkms.cli seed-profile --tenant-id tenant-a` (and tenant-b) | 0, 0 (2 active profiles, revision as above) |
| Start worker | `... --profile ml-eval up -d --no-deps --wait worker-real` | 0 (BGE-M3 loaded from `/models/cache`) |
| Measure | `... --profile ml-eval run --rm --no-deps eval-ml python -m eval.runner --out <scratch>/reports` | 1 (see below) |
| Database check | `psql`: `alembic_version` = `0004_publication_lock`; no `chunk_identifiers` or `document_relations` table; 41 chunks with 1024-dim embeddings; report: 34 versions READY and `fee-schedule-en-md` v1 SUPERSEDED (35 versions, all with 1024-dim vectors) | 0 |
| Teardown | `... --profile ml-eval down -v --remove-orphans --timeout 20` | 0 (no containers, volumes or networks left) |

The measurement run (`eval.runner`) uploaded all 35 documents through the Stage 1 HTTP API, the
Stage 1 worker published 35 of 35 jobs, and all 80 queries returned HTTP 200. Its report status is
`FAILED_THRESHOLDS` with runner exit 1 for two reasons: the MVP-031 Recall@5 threshold (0.784 against
0.80) and the two Stage 1.1 gates that had no baseline at that moment. The exit code is recorded
as measured; the report values are the measurement.

The baseline entry was then written from that report by a scratch script. The script asserts that the
report's scored query ids equal the scored ids of `eval/queries.json` (74), that the report's corpus
sha256 equals `eval/corpus/manifest.json`, that every scored query has exactly one labelled version,
and that the mean of the per-query `hit_at_10` equals the runner's Recall@10 gate value (0.783784).
A second scratch script inserted the entry into `eval/baseline_stage1.json`. Only three things in
that file changed: the new `measurements.real_model_full` entry, a new `provenance.measurements`
text for it, and an appended sentence in the note of `provenance.recorded_real_model`. A
round-trip check showed that the file was otherwise byte-identical.

### 2.4 Harness adaptations

None. The runner, the corpus, the queries, the thresholds, `eval/metrics.py`,
`eval/stage_1_1.py` and the image's `/app/eval` are unchanged. The runner sends only fields of the
Stage 1 request and upload schema: `query`, `mode` (`keyword`, `semantic`, `hybrid`), `limit` 50 (the
Stage 1 maximum is 50), `filters.collection_ids`, `version_scope` `explicit` with
`filters.version_ids` (10 ids; the Stage 1 maximum is 20) for the four history queries, and the
upload metadata `title` and `language`. No Stage 1.1 request field is sent, so no request was
adapted.

## 3. Stage 1 measured values

Source: `measurements.real_model_full` in `eval/baseline_stage1.json`. Hits are per scored query,
counted as in the gate: a labelled version in the top 10 documents.

| Category | Stage 1 hits at top 10 | Current hits at top 10 |
|---|---|---|
| `exact_id` (MVP-031) | 8 of 8 | 8 of 8 |
| `semantic_en` / `semantic_es` | 5 of 5 / 5 of 5 | 5 of 5 / 5 of 5 |
| `cross_language` / `folder_scope` / `history` | 4 of 4 / 3 of 3 / 4 of 4 | same |
| `english_regression` | 6 of 6 | 6 of 6 |
| `identifier_negative` | 3 of 3 | 3 of 3 |
| `accent` | 7 of 12 | 12 of 12 |
| `identifier_exact` | 13 of 20 | 20 of 20 |
| `identifier_partial` (information) | 0 of 4 | 4 of 4 |
| Total | **58 of 74** (Recall@10 0.783784) | **74 of 74** (1.000000) |

The 16 Stage 1 misses are `acc-01`, `acc-05`, `acc-06`, `acc-07`, `acc-09`, `id-exact-gp-04`,
`id-exact-boe-02`, `id-exact-boe-04`, `id-exact-cad-03`, `id-exact-gen-03`, `id-exact-gen-04`,
`id-partial-01` to `id-partial-04`, and `id-exact-gp-02`. Fifteen of them returned no document. The
exception is `id-exact-gp-02`: Stage 1 returned `id-gp-spaced-es-txt`, a member of the query's
equivalent tie group, and not the labelled `id-gp-canonical-es-md`. The Recall@10 definition counts
the labelled version only, for both sides, so this is a miss for the baseline.

Stage 1 measurement, one run (report started 2026-11-14T20:11:40Z, finished 20:13:04Z): latency
p50 23.8 ms and p95 207.7 ms over 80 queries (semantic and hybrid include query embedding),
BGE-M3 cold load 7.9 s, warm query embedding 141 ms, runner peak RSS 2.04 GiB, service time per
document 12.0 s maximum (mean 1.9 s). Worker memory was not captured (section 6).

## 4. Current code, same corpus and queries

Source: `.ci-logs/dkms-eval-1794687751-3804019/eval-reports/report.json` (the second `make test-ml`
attempt, git-ignored). Status `PASSED`, runner exit 0.

| Gate | Value | Rule | Result |
|---|---|---|---|
| `recall_at_10_not_below_stage_1` | 1.000000 (74 scored) | >= Stage 1 value 0.783784 | passed |
| `english_regression` | 6 checked, 0 violations | no Stage 1 hit may miss | passed |
| `exact_id_accuracy` | 1.00 (20 queries) | >= 0.95 | passed |
| `accent_recall_at_10` | 1.00 (12 queries) | >= 0.95 | passed |
| `identifier_negative_clean` | 3 queries, 0 violations | 0 | passed |
| `identifier_partial` Recall@10 | 1.00 (4 queries) | information only | not gated |
| MVP-031 acceptance | Recall@5 1.00 (74 scored), exact-ID 8 of 8, unauthorized 0, isolation zero results 4 of 4, 1024-dim vectors, OCR EN 2 of 2 and ES 1 of 1 | unchanged | passed |

Latency p50 36.1 ms, p95 213.2 ms over 80 queries. BGE-M3 cold load 8.7 s, warm query embedding
161 ms. Runner peak RSS 2.04 GiB. Worker cgroup peak 2.11 GiB (`worker-memory.json`).

## 5. Unit test

`tests/unit/test_eval_stage_1_1.py::test_real_model_full_entry_is_pinned_to_the_committed_corpus_and_scored_queries`
pins the entry's shape: the corpus sha256 equals `eval/corpus/manifest.json`, the query ids equal the
74 scored ids of `eval/queries.json`, `hit_at_10` has one boolean per scored id, Recall@10 equals the
mean of those hits (each scored query has one labelled version), the provenance names commit
`f05e781`, the model revision and id from `models/manifest.json`, the scored count, an empty
`harness_adaptations` list and a valid `measured_on` date. The MVP-031 provenance test no longer asserts
that the real-model scope is absent. `pytest tests/unit/test_eval_stage_1_1.py`: 39 passed.

## 6. make test-ml

- Attempt 1 (`make test-ml`, log in the scratch directory): exit 2. The ml pytest step ran 54 tests:
  53 passed and 1 failed, `tests/ml/test_subprocess_parser.py::test_memory_cap_below_the_working_set_is_a_typed_resource_limit`.
  It expected `PARSE_RESOURCE_LIMIT` under a 3 GiB address-space cap and got `PARSE_CHILD_FAILED`.
  `make` stopped at that step, so the evaluation did not run.
- Isolated reruns of that test in the same image: `pytest -m ml -k memory_cap` exit 0, `1 passed,
  10 deselected` (7.3 s), and again exit 0 (6.7 s).
- `scripts/ci-ml-eval.sh` run on its own after attempt 1: exit 0, runner exit 0, all gates passed
  (section 4).
- Attempt 2 (`make test-ml`, same tree): exit 0. The ml pytest step passed 54 of 54, including the
  memory-cap test, then `scripts/ci-ml-eval.sh` exited 0 (section 4).
- Unit tests after the change: `pytest tests/unit/test_eval_stage_1_1.py` 39 passed (section 5).

What the failure does and does not show. The child maps a `MemoryError` to `PARSE_RESOURCE_LIMIT`
(`src/dkms/worker/parse_child.py`) and any other non-zero exit to `PARSE_CHILD_FAILED`. The child's
stderr is no longer logged (S11-016c, `bccbd64`), so the exception behind attempt 1 is not visible
in any log. The test runs after other real parses in the same pytest process, and it passed alone
twice and in attempt 2. The compose change in `bccbd64` does not touch the test-ml container's
memory or `/tmp` size. The cause is not identified; the flake is open.

## 7. Limits

- One Stage 1 run and one current run (attempt 2) on one host. Chunk ids are random per write, so
  the order among equal scores can differ between runs. The Stage 1 run does not show how much its
  Recall@10 would move between runs.
- The baseline counts the labelled version only (the gate's definition). A tie-group member returned
  in its place is a miss (`id-exact-gp-02`).
- The Stage 1 baseline is valid for this corpus and this query set only. A corpus or query change makes
  the gates not evaluable until the measurement is repeated (the unit test and the runner's checks
  enforce this).
- The Stage 1 worker memory was not recorded. The runner's `worker_memory_reason` says so in its report.
  The memory baseline step of `scripts/ci-ml-eval.sh` was not run for the Stage 1 measurement; the
  evaluation process RSS was recorded.
- Synthetic, clean corpus and queries written by the same authors, as in `docs/evaluation.md`
  (Limits). The results say nothing about real documents or real users.
- The hardware is an Intel Core i5-1135G7 (8 threads), 15 GiB RAM, CPU-only torch. Latency and memory
  figures are one run each and are not SLAs.
- No change to `src/`, `migrations/`, `uv.lock`, `docs/progress.md`, `eval/` code, the corpus, the
  queries or the thresholds. Nothing committed.

## 8. Files

- `eval/baseline_stage1.json`: `measurements.real_model_full` (new), provenance text (new), note of
  `recorded_real_model` (appended sentence).
- `tests/unit/test_eval_stage_1_1.py`: the new entry-shape test; the MVP-031 provenance test no longer
  asserts the scope is absent.
- `docs/evaluation.md`: Stage 1 reference, the real-model run, the limits.
- `docs/evidence/s11-017-real-baseline.md` (this record).
- Scratch only, not committed: the extracted Stage 1 tree, the scratch Compose override, the
  measurement report, the scripts that build and insert the entry, the `make test-ml` logs.
