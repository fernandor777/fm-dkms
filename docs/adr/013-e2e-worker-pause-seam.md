# ADR 013: Test-only worker pause seam and test tokenizer (MVP-030a)

Status: proposed (MVP-030a). Date: 2026-11-08. Adds two test-only seams to the worker. No change to
production behaviour, to the schema, to the API or to any model artifact.

## Context

MVP-030 needs deterministic process-level recovery tests: kill a worker during extraction, expire
its lease, and check that a new worker reclaims the job without duplicate generations or versions.
Sleep-based races would be flaky. Worker-internal state is not visible from outside the process.
Both problems need a way to stop the pipeline at a named point and to know that it got there.

Two further facts shape the design:

- The test image carries neither the `tokenizers` package (it comes with the `ml` extra) nor the
  pinned BGE-M3 `tokenizer.json`. A worker started as a subprocess cannot receive a fake tokenizer
  by injection, as the in-process pipeline tests do with `WordTokenizer`.
- The existing seams (`DKMS_WORKER_TEST_HANDLER=block`, `DKMS_WORKER_TEST_SHUTDOWN_SECONDS`) are
  honored only when `DKMS_ENVIRONMENT=test` and are ignored with a warning elsewhere. The new seams
  follow the same rule.

## Decision

1. **Pause points.** The pipeline calls a `PauseHook` at three named points, all inside the
   existing handler call path:
   - `before_parse`: after `JobStep.PARSE` is recorded, before the isolated parser runs. The
     original has been downloaded and its SHA-256 verified by then.
   - `after_extraction`: after the parser returns, before `JobStep.CHUNK` and before any generation
     row is created. A kill here leaves no BUILDING generation.
   - `before_publish`: after `JobStep.PUBLISH` is recorded, before the fenced publication call.
2. **Configuration.** `DKMS_WORKER_TEST_PAUSE_STEP` (one of the three names) and
   `DKMS_WORKER_TEST_PAUSE_FILE` (an absolute path), which must be set together. The seam is
   armed only when `Settings.environment == "test"` (`Settings.test_pause_seam()`). Otherwise
   `pause_hook_from_settings` returns `NoPause`, which returns at once and touches no file. A
   variable set outside `test` is ignored with a warning that names the variable, never its value.
3. **Protocol.** When the named point is reached and the gate file does not exist, `FilePause`
   writes `<gate>.reached` (temporary file, then `os.replace`), then polls for `<gate>` every 50 ms.
   It raises `RetryableJobError("JOB_INTERRUPTED")` if `should_stop()` turns True, like a real step.
   A test waits for the `.reached` file and never sleeps.
4. **Heartbeats are not paused.** The scheduler's heartbeat runs in its own thread, so a paused job
   keeps its lease alive, as a slow real step would. Tests that need the lease to lapse expire it in
   the database (`UPDATE processing_jobs SET lease_until = clock_timestamp() - interval '1 second'`).
5. **Test tokenizer.** `wiring.build_tokenizer` returns `FakeWordTokenizer` (identity
   `fake-word-tokenizer-v1`, the same word-level offsets as the in-process test fixture) only when
   `environment == "test"` and `embedding_backend == "fake"`. Every other configuration loads the
   pinned tokenizer as before. The fake never reaches the production path (`production` rejects the
   fake embedding backend in `Settings`).

Hook points are `PauseHook` objects injected into `IndexingService` and `IndexingPipelineHandler`
(default `NoPause`). The worker entry point receives the hook from `build_pipeline`, which reads
`Settings`. No global state is used.

## Consequences

- Process tests can pause a real worker at a known step and kill it deterministically. The only
  time-based element is the 50 ms seam poll, which runs inside the test seam and not in test
  synchronisation.
- The seam adds one branch per pipeline point in production code. Each branch is a call to
  `NoPause.reached`, which returns at once.
- `DKMS_WORKER_TEST_PAUSE_*` and the fake tokenizer exist in the code of every image, including the
  production worker image, but are inert there. Production readiness depends on the `environment`
  value, as it already does for the other seams. Operators must not set `DKMS_ENVIRONMENT=test`.
- The `before_parse` point is after the download. The download cannot be paused by this seam;
  add a point only with a new ADR.

## Alternatives considered

- Sleeps to hit a race window: rejected (flaky, slow, and not evidence of the intended state).
- Polling the database for `step == 'PARSE'` alone: rejected as the only signal, because the step is
  written before the parse starts. The seam writes a marker after the point is reached.
- Injecting faults through the storage or database adapters: rejected because the kill must land in
  the real process at a real step.
- Installing the `ml` extra and the BGE-M3 tokenizer in the test image: rejected for MVP-030a, since
  it adds a large model artifact dependency to the process suite. The real tokenizer is exercised by
  the ML gates (MVP-020/031).

## Verification

`tests/unit/test_worker_pause_seam.py` proves that the hook is inert outside `environment=test`
even when both variables are set, that only the named point blocks, that the marker is written
before the block, that a shutdown request interrupts the block, and that the fake tokenizer is
chosen only in the test environment. `tests/e2e/test_smoke.py` uses the seam at `after_extraction`
for the SIGKILL recovery scenario.
