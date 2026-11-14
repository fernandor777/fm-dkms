# S11-017b flake record: two known flaky tests

Ticket: S11-017b (Stage 1.1 release gate, backlog section S11-017 item b: "including the known flaky
`make test-unit` failure"). The two tests were recorded as flaky in the S11-014d and S11-014e entries of
`docs/progress.md`. This file records the measured failure rates, the root cause of each, and the
test-side fix. It does not accept the ticket; the driver decides.

Environment of the measurements: Linux 6.8, 8 CPUs, 15 GB RAM, Python 3.12.14 in the locked uv
environment (host runs), and the Compose test stack for the reconcile test (PostgreSQL 16 with pgvector
0.8.7, the S3 emulator `dkms/s3dev`, the `dkms/test:dev` image). Stress means 16 busy-loop shell processes
on the 8 cores (two per core), started for the duration of the 30 runs and then stopped.

Nothing was skipped, deleted or marked xfail. No assertion was weakened. Both fixes are in the test
modules named below and nowhere else.

## 1. `tests/unit/test_subprocess_parser.py::test_child_is_killed_when_its_parent_is_sigkilled`

Failure message (pre-fix, stress run 5 of 30):

```
tests/unit/test_subprocess_parser.py:791: in <lambda>
    _wait_for(lambda: not _alive(child_pid))
tests/unit/test_subprocess_parser.py:142: in _alive
    stat = Path(f"/proc/{pid}/stat").read_text()
E   ProcessLookupError: [Errno 3] No such process
```

Measured rates (pre-fix):

| Run | Result |
|---|---|
| Isolated, plain, 30 runs | 0 of 30 failed |
| Full unit and contract suite (`tests/unit tests/contract`), 5 runs of 2889 tests | 0 of 5 failed |
| Isolated under stress, 30 runs | 1 of 30 failed (3.3%) |

Root cause (timing). The test SIGKILLs an intermediary process. The child it spawned has armed
`PR_SET_PDEATHSIG`, so the kernel kills it at once. The test then polls `_alive(child)` every 10 ms
until the child is gone. `_alive` reads `/proc/<pid>/stat`. When the child exits between the open and the
read of that file, the kernel returns ESRCH, and Python raises `ProcessLookupError`. `_alive` handled only
`FileNotFoundError` (ENOENT), so the poll raised instead of returning False. The window is the child's exit
during one poll, which the stress load makes more likely. This is the failure the S11-014d entry recorded
as `ProcessLookupError`.

Fix (test side, `tests/unit/test_subprocess_parser.py`, helper `_alive`): ESRCH and ENOENT both mean the
process is gone, so `_alive` now returns False for either. The assertion and the wait bound are unchanged.
The fix removes the failing interleaving: a vanished process can no longer raise out of the poll.

Post-fix rates (same commands):

| Run | Result |
|---|---|
| Isolated, plain, 30 runs | 0 of 30 failed |
| Isolated under stress, 30 runs | 0 of 30 failed |
| Full unit and contract suite, 5 runs | 0 of 5 failed (2889 passed each) |

Caveat. Zero failures in 30 stressed runs is not a measured rate of zero. The post-fix claim rests on the
code change: an ESRCH during the poll now returns False, and the test cannot raise from that path.

## 2. `tests/integration/test_reconcile_uploads.py::test_uploader_that_finalizes_before_the_sweep_locks_is_left_intact`

Failure message (pre-fix, stress runs 5 and 11 of 30):

```
E   AssertionError: assert {} == {'renewed_or_changed': 1}
E     Right contains 1 more item: {'renewed_or_changed': 1}
```

The failing assertion is `assert report.counts.skipped_by_reason == {"renewed_or_changed": 1}`.

Measured rates (pre-fix, Compose test service):

| Run | Result |
|---|---|
| Isolated, plain, 30 runs | 0 of 30 failed |
| Isolated under stress, 30 runs | 2 of 30 failed (6.7%) |
| Full module `test_reconcile_uploads.py` (15 tests) | not run before the fix |

Root cause (thread ordering). The uploader thread calls `after_put`, which sets the lease to two hours in
the past and sets `expired`. Before the fix, the uploader then went on at once (refresh of the lease, commit).
The main thread waits for `expired` and then runs `sweep_uploads`. The sweep reads the candidates first
(`_candidates`, a generator; `scan_page` is a plain SELECT) and calls `before_lock` only for a candidate it
read. If the uploader had already committed or renewed the lease before that read, the row was no longer a
candidate: no `before_lock` call, no `renewed_or_changed` skip, and `skipped_by_reason` stayed `{}`. The
expected outcome depended on which thread won that race.

Fix (test side, `tests/integration/test_reconcile_uploads.py`). The uploader now waits on an event
`scanned` after `expired.set()`. The sweep's `before_lock` hook sets `scanned` (which happens only after
the candidate was read) and then waits for `uploader_done`, as before. The order is therefore fixed by
construction: scan, then commit, then lock. The asserted outcome (`renewed_or_changed`, one COMMITTED row,
one version, the object present) is unchanged, and no sleep was added. The new wait keeps the existing 60 s
bound, so a sweep that never scans fails the assertion instead of hanging.

Deadlock check. `after_put` runs outside every database transaction (`upload_protocol.py`, the
`put_original` then `after_put` sequence after `reserve` has committed), so the uploader holds no row lock
while it waits. The candidate scan is a plain SELECT that takes no lock. The hooks cannot wait on each other
in a cycle: the sweep sets `scanned` before it waits for `uploader_done`.

Post-fix rates (Compose test service, same command):

| Run | Result |
|---|---|
| Isolated, plain, 30 runs | 0 of 30 failed |
| Isolated under stress, 30 runs | 0 of 30 failed |
| Full module `test_reconcile_uploads.py`, 5 runs of 15 tests | 0 of 5 failed (15 passed each) |

The full integration suite runs once in `make verify` (see the gate record in
`docs/evidence/s11-017-matrix.md`). The module repeat is the suite-level check for this file, because the
reconcile race test lives in the integration suite, not in the unit suite.

## 3. Summary

| Test | Pre-fix failures | Post-fix failures | Fix |
|---|---|---|---|
| `test_child_is_killed_when_its_parent_is_sigkilled` | 1 of 30 under stress; 0 of 30 plain; 0 of 5 suite | 0 of 30 stress; 0 of 30 plain; 0 of 5 suite | `_alive` treats ESRCH as not alive |
| `test_uploader_that_finalizes_before_the_sweep_locks_is_left_intact` | 2 of 30 under stress; 0 of 30 plain | 0 of 30 stress; 0 of 30 plain; 0 of 5 module runs | uploader waits for the sweep's candidate scan |

Limits. The stress load is a local method (busy loops), not a model of the CI load. Two failures in 30 is a
small sample (95% interval roughly 1% to 22%). The post-fix results show that the reproduced failing
interleavings no longer occur in these runs; they do not prove the absence of other interleavings. No other
test failed in any run of this record. Flake records for other tests were not produced because none failed.
