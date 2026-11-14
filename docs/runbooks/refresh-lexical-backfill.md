# Runbook: REFRESH_LEXICAL backfill

Stage 1.1, S11-014e4. Decision record: `docs/adr/014-stage11-as-built-mapping.md` (addenda S11-014a to
S11-014e4). Contract: `docs/contracts.md`, sections "REFRESH_LEXICAL copy path" and "REFRESH_LEXICAL
backfill". Operator command: `python -m dkms.cli refresh-lexical` (`src/dkms/cli/refresh_lexical.py`).

## What the backfill does and does not do

- It enqueues one `REFRESH_LEXICAL` job for each ACTIVE READY generation whose lexical identity is
  stale. Stale means `index_generations.lexical_fingerprint` is NULL or differs from the current
  identity of the running settings.
- The worker runs the copy (S11-014e3). The copy reads one canonical artifact from object storage,
  writes one rebound artifact for the new generation, copies chunks by ordinal, rebuilds the lexical
  vectors and identifier rows, and copies the embedding vectors in SQL. It parses nothing, chunks
  nothing and calls no embedding model.
- The enqueue (`--apply`) writes only `processing_jobs` rows and `REFRESH_LEXICAL_ENQUEUED` audit rows.
  It never changes a document, a version, a generation, an extraction, a chunk or an original.
- The worker's refresh then publishes the copy as the version's active generation, the same way a
  reindex does. The active pointer moves to the copy. The previous generation stays READY and is no
  longer active. The version's `index_status` keeps its value, the original is not changed, and no row
  is deleted.
- Search keeps serving the active generation while a version is stale and while its job is pending.
  Until the refresh is published, a stale version keeps the Stage 1 lexical behaviour: no accent
  folding across languages and no `chunk_identifiers` rows for exact identifier lookup.

## When to run

Run the backfill after any of these:

1. The database was upgraded to migration 0008 and 0009 while READY generations existed. Those
   generations have a NULL lexical fingerprint, so they are stale.
2. `DKMS_IDENTIFIER_PATTERNS` changed on the API, the worker or the operator (see the consistency
   check below).
3. A release changed the lexical identity (`LEXICAL_VERSION`, the configuration names, the enabled
   identifier kinds or the pattern set in `application/pipeline.py`).

You do not need the backfill for ordinary uploads or user reindexes. Those already write the current
identity. A model or parser change is a reindex, not a refresh.

## Preconditions

- Run the CLI with `DKMS_DATABASE_URL` (the `dkms_runtime` role). The migrator DSN is never read. The
  CLI refuses to start without the runtime DSN.
- Run it with the same `DKMS_IDENTIFIER_PATTERNS` and `DKMS_ENVIRONMENT` as the worker.
- At least one worker is running, and `DKMS_REFRESH_LEXICAL_MAX_LEASED` is 1 or more.
- The worker can reach object storage. Each version costs one object read and one object write.
- Take a database backup before a large apply. Section "Rollback" explains why.

## Steps

1. Read the current state (read only, no lock, no write):

   ```sh
   python -m dkms.cli refresh-lexical status
   ```

   The JSON report holds `active_generations` (`current`, `stale`, `total`) and `refresh_jobs`
   (`pending`, `leased`, `retry_wait`, `dead`). It carries counts only.

2. Dry run. Nothing is written. The command runs in a read-only transaction:

   ```sh
   python -m dkms.cli refresh-lexical enqueue --limit 500
   ```

   Add `--tenant-id <tenant>` to limit the run to one tenant. Read `counts.eligible`,
   `counts.would_enqueue` and `counts.skipped`. A dry run reports the same eligible count as the
   apply that follows it, unless the state changes in between.

3. Apply in waves. Each wave is one short transaction:

   ```sh
   python -m dkms.cli refresh-lexical enqueue --apply --limit 500 --page-size 100
   ```

   `--limit` bounds the versions enqueued by this run (1 to 10000, default 100). `--page-size` bounds
   each wave (1 to 1000, default 100). Repeat the command while the report shows
   `"limit_reached": true`. A run that reports `"limit_reached": false` has seen every candidate.
   When no version is stale, the report shows `scanned` 0 and `enqueued` 0.

4. Let the queue drain before the next wave. Watch `status` until `pending` and `leased` fall back to
   the level you expect and `retry_wait` is 0. Check `dead` (see "Dead jobs").

5. Verify. `status` must show `stale` 0. A dry run must show `eligible` 0.

Use waves (see the next section) for large backlogs. Do not enqueue the whole backlog in one run.

## Why waves matter for users

While a version has a PENDING, LEASED or RETRY_WAIT job of any kind, a user reindex of that version
returns `409 REINDEX_ALREADY_RUNNING` (`POST /v1/documents/{document_id}/versions/{version_id}/reindex`).
One active job per version is the database rule (`uq_processing_jobs_one_active_per_version`). A large
backlog therefore blocks more user reindexes at a time. Keep the pending backlog small with waves of a
few hundred versions, and drain each wave before the next one.

## Reading the report

The report is JSON on stdout. Progress and errors go to stderr. Neither carries a tenant, document,
version, generation or job identifier, nor a title, content or identifier value.

| Field | Meaning |
|---|---|
| `mode` | `dry-run` (default) or `apply` |
| `limit`, `limit_reached` | The per-run bound, and whether the run stopped because the bound was reached. More eligible versions may remain |
| `counts.scanned` | Candidate rows examined (skipped and eligible) |
| `counts.eligible` | Versions that passed every check, up to `--limit` |
| `counts.enqueued` | Jobs inserted (apply) |
| `counts.would_enqueue` | Versions a real apply would enqueue (dry run) |
| `counts.waves` | Waves (transactions) run |
| `counts.skipped` | Skip reasons that occurred, with counts (table below) |

Skip reasons, in the order they are checked:

| Reason | Meaning | Action |
|---|---|---|
| `no_complete_embedding` | The source generation has no COMPLETE embedding status | Not expected for a published generation. Investigate the version before any reindex |
| `extraction_not_ready` | The source extraction is not READY | Not expected for a published generation. Investigate the version |
| `active_job_exists` | A PENDING, LEASED or RETRY_WAIT job of any kind exists for the version (a reindex, an index job or a refresh) | Wait. The version is picked up by a later run after its job finishes |
| `dead_refresh_exists` | The newest REFRESH_LEXICAL job of the version is DEAD | Fix the cause (see "Dead jobs"), then rerun with `--retry-dead` |
| `insert_conflict` | (apply only) The guarded insert wrote no row: another run or job took the version, or a job with the same run key exists | Harmless once. If it repeats for the same version, read that version's jobs |

## Dead jobs

A DEAD refresh job leaves its version stale. The backfill skips it unless you pass `--retry-dead`.
That flag re-enqueues each such version with a fresh run key. Do not pass `--retry-dead` until the
cause is fixed.

Dead codes and what to do:

| `last_error_code` | Kind | Meaning and action |
|---|---|---|
| `REFRESH_SOURCE_INVALID` | Terminal | The source cannot be copied: the canonical artifact is missing, corrupt or over the read limit; the source is not READY, has no COMPLETE embedding or an unready extraction; the pipeline fingerprint differs; the chunks mix language configurations; or the counts disagree. Do not retry blindly. Check that the object exists. The usual remedy is a user reindex of that version, which builds a fresh current generation from the original file. If many versions fail this way, stop and escalate: the cause is probably systemic (for example a storage restore that lost objects) |
| `REFRESH_SOURCE_CHANGED` | Terminal | The active generation changed between the copy and the publication (for example a reindex published first). The copy was discarded and nothing was published. If the version is still stale, rerun with `--retry-dead` |
| `STORAGE_UNAVAILABLE` | Retryable | Object storage was unreachable. The job waits in RETRY_WAIT and goes DEAD only after `DKMS_WORKER_MAX_ATTEMPTS` attempts. Restore storage, then rerun with `--retry-dead` for the versions that died |
| `DATABASE_ERROR` | Retryable | A database error inside a copy transaction. Same handling as `STORAGE_UNAVAILABLE` |
| `WORKER_CRASH_LOOP` | Reaper | A lease expired at the attempt cap, typically a worker killed by the OS or out of memory. Check the worker's health |
| `ARTIFACT_WRITE_FAILED` | Terminal | The write of the rebound artifact conflicted with an existing object. Investigate the derived key; do not retry blindly |
| `STAGING_COUNT_MISMATCH` | Terminal | The copied chunk or vector count differs from the source. Investigate the source generation |
| `PUBLICATION_<code>` | Terminal | Another publication denial. Read the code and the version's state before any retry |
| `REFRESH_LEXICAL_NOT_IMPLEMENTED`, `UNSUPPORTED_JOB_KIND` | Terminal | An old worker build without the refresh handler. Deploy a worker with S11-014e3 or later before enqueuing |

Count the dead refresh jobs by code (read only, runtime DSN):

```sql
SELECT last_error_code, count(*)
FROM processing_jobs
WHERE kind = 'REFRESH_LEXICAL' AND status = 'DEAD'
GROUP BY last_error_code
ORDER BY count(*) DESC;
```

The counter `dkms_dead_jobs_total{error_code}` is an in-process metric of the worker.
Stage 1.1 has no exposition endpoint. The worker writes its values into the `metrics_snapshot` log line.
Each value is keyed `dkms_dead_jobs_total_<error_code>`. Read the latest line in the worker log:

```sh
grep metrics_snapshot <worker-log> | tail -n 1
```

Each dead job also writes a `JOB_DEAD` audit row (actor `system:worker`) with its code in the metadata.

## How long it takes

No measured figure exists in this repository. The cost of one version is: one object read and one
object write of its canonical artifact (proportional to the extraction size), then one batch per 100
chunks, each batch one transaction with the chunk rows, their identifier rows and a SQL copy of the
vectors. No model call is made, so the GPU is not needed. The cost grows with the chunk count.

Measure on a staging copy before the production run:

```sh
python -m dkms.cli refresh-lexical enqueue --apply --limit 50
```

Wait for those jobs to succeed, then read the durations:

```sql
SELECT count(*) AS succeeded,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM updated_at - created_at))
         AS p50_seconds,
       max(extract(epoch FROM updated_at - created_at)) AS max_seconds
FROM processing_jobs
WHERE kind = 'REFRESH_LEXICAL' AND status = 'SUCCEEDED';
```

The figure includes queue wait. A rough total is `eligible * p50_seconds / DKMS_REFRESH_LEXICAL_MAX_LEASED`.
Use it to choose the wave size.

## Tuning

- `DKMS_REFRESH_LEXICAL_MAX_LEASED` (default `1`, integer, 0 or more). The database-wide cap on live
  refresh leases across all workers. Raise it to refresh in parallel. Index jobs (`INDEX_VERSION`,
  `REINDEX_VERSION`) are never capped and are always claimed first. An expired lease does not count.
- `DKMS_WORKER_MAX_ATTEMPTS` (default `5`). Attempts before a retryable failure becomes DEAD.
- `--limit` and `--page-size` on the CLI (see Steps).

## Pausing and resuming

- Pause: set `DKMS_REFRESH_LEXICAL_MAX_LEASED=0` on the workers and restart them. Refresh claims stop.
  Pending refresh jobs stay PENDING, and user reindexes of those versions keep returning 409 until the
  jobs finish. Index jobs are unaffected.
- Resume: set the value back to 1 or more and restart the workers.
- Stage 1.1 has no cancel command. Refresh jobs cannot be deleted (the table has no DELETE grant and a
  trigger refuses deletes). A job finishes, or it becomes DEAD.

## Consistency of the identifier patterns (ADR-014 risk R4)

The API, the worker and the operator must use the same `DKMS_IDENTIFIER_PATTERNS`. The lexical identity
is a hash of the enabled kinds and the pattern set, and every generation records it. A worker builds
generations with its own identity, and the CLI measures staleness against its own. If the values differ,
the status never converges. After a worker run, `status` must show `stale` falling to 0. If it does not,
compare the setting of the CLI process with the worker's before anything else.

## Troubleshooting

- `stale` does not fall after a worker run: no worker is running, the cap is 0, a refresh job is
  DEAD, or the CLI and the worker use different `DKMS_IDENTIFIER_PATTERNS`. Check in that order.
- `insert_conflict` repeats for one version: a job with the same run key exists for the same source
  generation. That is a DEAD or SUCCEEDED refresh of the source. Read the version's refresh jobs
  before using `--retry-dead`.
- A run exits with code 1 and prints `operational error (<class>)` on stderr: the database was
  unreachable or a query failed. Earlier waves are committed. Rerun the same command. Re-running is
  safe: an already enqueued version is an active job and is skipped.
- Two operators running `enqueue --apply` at the same time: safe. The one-active index and the run key
  prevent a duplicate job. Their limits may overlap, so the totals can differ from one run to the next.

## Rollback

The migrations are reversible (ADR-014 decision 6). The downgrade facts:

- Migration 0009 (`0009_generation_lexical_fp`). Its downgrade drops the `lexical_fingerprint` column,
  its trigger, its function and its CHECK. It is never refused. Every generation loses its lexical
  identity. The backfill and the refresh preflight read that column, so they cannot run after the
  downgrade. Run the matching worker build. Originals, documents, versions, extractions, chunks and
  embeddings are not changed.
- Migration 0008 (`0008_lexical_search`). Its downgrade refuses while any `processing_jobs` row has
  kind `REFRESH_LEXICAL`, and it changes nothing when it refuses. Jobs cannot be deleted. So once the
  backfill has enqueued one job on a database, migration 0008 cannot be downgraded in place. To go back
  to the schema before 0008, restore a backup taken before the first enqueue, or roll forward. Before
  the first enqueue, the downgrade drops `chunk_identifiers`, `chunks.search_vector_simple`, the three
  `dkms_*` search configurations and the REFRESH_LEXICAL value. It keeps the `unaccent` and `pg_trgm`
  extensions.

Downgrade commands use the migrator DSN only, never the runtime DSN:

```sh
# Removes 0009 (lexical fingerprint column):
DKMS_MIGRATION_DATABASE_URL=<migrator DSN> python -m alembic -c alembic.ini downgrade 0008_lexical_search
# Removes 0008 (and 0009 first, if it is still applied):
DKMS_MIGRATION_DATABASE_URL=<migrator DSN> python -m alembic -c alembic.ini downgrade 0007_collection_visibility
```

## Related

- ADR-014, addenda S11-014e1 (fingerprint column), S11-014e2 (claim and cap), S11-014e3 (copy path) and
  S11-014e4 (this backfill).
- `docs/environment.md`: `DKMS_IDENTIFIER_PATTERNS`, `DKMS_REFRESH_LEXICAL_MAX_LEASED`.
- `docs/contracts.md`: the backfill report schema and the audit action `REFRESH_LEXICAL_ENQUEUED`.
