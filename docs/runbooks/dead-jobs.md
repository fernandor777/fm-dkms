# Runbook: DEAD jobs and FAILED versions

Stage 1.1, S11-017c. Decision record: `docs/adr/014-stage11-as-built-mapping.md` (decision 4: the
reaper writes `WORKER_CRASH_LOOP`). Contract: `docs/contracts.md`, section "Worker job queue" (status
mapping, reaper, handler codes). The REFRESH_LEXICAL codes are covered in
[refresh-lexical-backfill.md](refresh-lexical-backfill.md); this runbook gives the general procedure.

Read this runbook as an operator with read access to the database. Every command and column below
was checked against the code in this repository. Nothing here edits a row by hand.

## 1. What DEAD means

A job goes to `DEAD` when it can no longer run, and `DEAD` is terminal:

- a terminal handler failure (for example a corrupt original or a missing object) goes to `DEAD` at
  once, whatever its attempt count;
- a retryable failure goes to `DEAD` when `attempts` reaches `max_attempts`
  (`DKMS_WORKER_MAX_ATTEMPTS`, default 5). At the default, the waits between attempts add up to
  about 13 to 26 minutes, so a shorter outage does not by itself kill a job (ADR-016);
- a lease that expired while the job was at its attempt cap is reaped to `DEAD`
  (`WORKER_CRASH_LOOP`). A claim never returns a DEAD job, and no setting revives one.

A DEAD job never deletes or changes a published version. The version's `index_status` and `error_code`
change only while the version has no READY active generation:

| Version state when the job dies | Version `index_status` | Version `error_code` | Searchable? |
|---|---|---|---|
| The version was never published | `FAILED` | the job's code | No (no published version) |
| The version has a READY active generation (a reindex failed) | unchanged (`READY`) | unchanged | Yes, the old generation keeps serving |

The job row itself keeps its code in `last_error_code`. Stage 1.1 never writes a value to
`last_error_detail`; it stays NULL.

`processing_jobs` rows are never deleted: database triggers block DELETE and TRUNCATE on that table
(migration 0003). DEAD rows therefore accumulate until a retention decision is made (ADR-015).

## 2. Find DEAD jobs

### 2.1 Metrics (worker only)

Stage 1.1 has no HTTP metrics endpoint. The worker samples the queue every 30 seconds and writes the
values to the log. The API does not sample.

| Name | Type | Meaning |
|---|---|---|
| `dkms_jobs{state="dead"}` (flat key `dkms_jobs_dead`) | gauge | Count of `DEAD` rows. Cumulative, because rows are never deleted. Alert on its growth, not its level |
| `dkms_jobs{state="queued"}` (flat key `dkms_jobs_queued`) | gauge | `PENDING` plus `RETRY_WAIT`. `LEASED` jobs are not counted |
| `dkms_dead_jobs_total{error_code}` (flat key `dkms_dead_jobs_total_<CODE>`) | counter | DEAD transitions since the worker process started. Codes outside the closed set are counted as `OTHER` |
| `dkms_lease_lost_total` | counter | Worker leases lost before publication |

These appear in the `metrics` field of the `metrics_snapshot` log record, logger `dkms.metrics`, written
every 30 seconds by each worker process. Read them from the worker's log sink. Because the counters
restart with the process, use the database (section 2.2) for totals.

### 2.2 Database (read only)

Replace `<tenant>` with the tenant identifier when you investigate one tenant. Omit the filter to see
all tenants.

DEAD jobs grouped by code and kind:

```sql
SELECT coalesce(last_error_code, '(none)') AS error_code, kind, count(*) AS dead_jobs
FROM processing_jobs
WHERE status = 'DEAD'
GROUP BY 1, 2
ORDER BY dead_jobs DESC;
```

The newest DEAD jobs with their version state:

```sql
SELECT j.updated_at, j.tenant_id, j.document_id, j.document_version_id, j.kind,
       j.attempts, j.max_attempts, j.last_error_code,
       v.index_status, v.error_code AS version_error_code, v.active_index_generation_id
FROM processing_jobs j
JOIN document_versions v ON v.tenant_id = j.tenant_id AND v.id = j.document_version_id
WHERE j.status = 'DEAD'
  AND j.tenant_id = '<tenant>'
ORDER BY j.updated_at DESC
LIMIT 50;
```

Versions that failed and have no published generation:

```sql
SELECT tenant_id, document_id, id AS version_id, version_number, error_code, created_at
FROM document_versions
WHERE index_status = 'FAILED'
  AND active_index_generation_id IS NULL
ORDER BY created_at DESC
LIMIT 50;
```

Documents whose newest revision is FAILED while an older one is still searchable (the Stage 1.1 alert
in design section 14.3, Observability):

```sql
SELECT d.tenant_id, d.id AS document_id, d.current_version_id, d.search_version_id
FROM documents d
JOIN document_versions c ON c.tenant_id = d.tenant_id AND c.id = d.current_version_id
WHERE c.index_status = 'FAILED'
  AND d.search_version_id IS NOT NULL
  AND d.search_version_id <> d.current_version_id;
```

Live jobs and expired leases (a crash-looping job shows up here until the reaper runs):

```sql
SELECT id, kind, status, attempts, max_attempts, lease_owner, lease_until, next_attempt_at
FROM processing_jobs
WHERE status IN ('LEASED', 'RETRY_WAIT', 'PENDING')
ORDER BY coalesce(lease_until, next_attempt_at);
```

### 2.3 Audit trail

Each DEAD transition writes one `JOB_DEAD` audit event in the same transaction. Its actor is
`system:worker`, its request ID is `job-<job id>`, and its metadata holds only the code and the attempt
count:

```sql
SELECT occurred_at, tenant_id, document_id, document_version_id, request_id,
       metadata ->> 'code' AS code, metadata ->> 'attempts' AS attempts
FROM audit_events
WHERE action = 'JOB_DEAD'
ORDER BY occurred_at DESC
LIMIT 50;
```

### 2.4 Processing API (one document)

`GET /v1/documents/{document_id}/processing` returns the document's pointers, its version page and its
newest 20 jobs (`status`, `kind`, `attempts`, `max_attempts`, `last_error_code`, `next_attempt_at`).
The caller needs read access to the document. The version entries carry `index_status` but not
`error_code`: read `error_code` and `error_summary` from `GET /v1/documents/{document_id}/versions`.

## 3. Interpret the code

The code on the job is the first fact to read. The table lists every code the worker records and what
to do. The full closed set is `DEAD_JOB_ERROR_CODES` in `src/dkms/telemetry/metrics.py`.

| Code | How it is recorded | Meaning | First action |
|---|---|---|---|
| `WORKER_CRASH_LOOP` | Reaper, at the attempt cap | A lease expired on every attempt: the worker was killed (out of memory, SIGKILL, host restart) while it held the job. Each crash costs one lease, `DKMS_WORKER_LEASE_SECONDS` (default 300 s) | Check the worker's memory and restarts and the document's size and type. Fix the cause before any reindex |
| `LEASE_EXPIRED` | Stage 1 reaper (legacy) | Same meaning as `WORKER_CRASH_LOOP`, written before Stage 1.1. No new row carries it | Treat as `WORKER_CRASH_LOOP` |
| `JOB_INTERRUPTED`, `PARSE_INTERRUPTED` | Retryable; DEAD at the cap | Interruptions that counted: a clean shutdown does not count (ADR-017) | Check the worker restarts and shutdown deadline |
| `LEASE_LOST` | Retryable; DEAD at the cap | Another claim took the lease (a fenced write was refused) | Check for two workers on one job and lease timing |
| `STORAGE_UNAVAILABLE` | Retryable; DEAD at the cap | Object storage was unreachable on every attempt | Restore storage, then reindex each affected version |
| `DATABASE_ERROR` | Retryable (refresh path) | A database error in a copy transaction | Check database health |
| `EMBEDDING_UNAVAILABLE`, `OCR_UNAVAILABLE`, `PARSE_CHILD_FAILED`, `PUBLICATION_PENDING` | Retryable; DEAD at the cap | The embedding service, OCR or the parser child was unavailable or failed on every attempt | Restore the dependency; reindex |
| `INTERNAL_ERROR`, `HANDLER_RETURNED` | Retryable; DEAD at the cap | An unexpected exception, or a handler that returned without publishing. The stack trace goes only to the private `dkms.worker` log | Read the `dkms.worker` log for the job's time; this is a code defect until proven otherwise |
| `SOURCE_UNAVAILABLE`, `SOURCE_HASH_MISMATCH` | Terminal | The original is missing or its bytes differ from the recorded SHA-256 | Do not retry blindly. Check the object and its version. A missing object needs storage repair from backup |
| `UNSUPPORTED_MIME_TYPE`, `INVALID_UTF8`, `NUL_BYTE`, `CONTROL_CHARACTER`, `EMPTY_TEXT`, `TEXT_TOO_LARGE`, `ENCRYPTED_DOCUMENT`, `CORRUPT_DOCUMENT`, `TOO_MANY_PAGES`, `DOCX_LIMIT_EXCEEDED`, `NO_EXTRACTABLE_TEXT` | Terminal (parser) | The original cannot be parsed under the limits | A reindex fails the same way. Upload a corrected file as a new version (section 4, step 4) |
| `PARSE_TIMEOUT`, `PARSE_RESOURCE_LIMIT` | Terminal (parser) | The parse exceeded its time or memory limit | Same as above; check the limits and the file size before raising them |
| `MODEL_ARTIFACT_UNAVAILABLE` | Terminal (parser) | A pinned model artifact is missing on the worker | Restore the artifact (`python -m dkms.cli models verify`); reindex |
| `EMBEDDING_PROFILE_MISSING`, `EMBEDDING_PROFILE_MISMATCH` | Terminal | The tenant has no embedding profile, or it differs from the configured model | Seed or align the profile (`python -m dkms.cli seed-profile --tenant-id <tenant>`); reindex |
| `EMBEDDING_INPUT_INVALID`, `EMBEDDING_OUTPUT_INVALID` | Terminal | The model rejected the input or returned a vector of the wrong shape | Investigate the version; a reindex may pass once the cause is fixed |
| `TOO_MANY_CHUNKS`, `ARTIFACT_WRITE_FAILED`, `STAGING_COUNT_MISMATCH` | Terminal | A chunk limit, an artifact conflict or a count mismatch | Investigate the version and its generation; do not retry blindly |
| `PIPELINE_NOT_IMPLEMENTED`, `UNSUPPORTED_JOB_KIND`, `REFRESH_LEXICAL_NOT_IMPLEMENTED` | Terminal | An old worker build without the handler | Deploy the current worker, then re-enqueue |
| `REFRESH_SOURCE_INVALID`, `REFRESH_SOURCE_CHANGED`, `REFRESH_LEXICAL_*` | Terminal | REFRESH_LEXICAL copy failures | See [refresh-lexical-backfill.md](refresh-lexical-backfill.md), "Dead jobs" |
| `PUBLICATION_<denial>` | Terminal | Publication refused (for example a fingerprint, count or hash mismatch, or a purged document) | Read the denial in the table; a retry is not safe until the version state is understood |

## 4. Recover

Work one document at a time. Start with the highest count in section 2.2 and the newest jobs.

1. **Record the facts.** Note the tenant, document, version, job ID, kind, code and the attempt count.
   Do not copy document titles, file names or text into tickets.
2. **Decide whether the cause is fixed.** A reindex of a document that still crashes or fails will fail
   again, and each crash-looping attempt holds a worker for `max_attempts` leases (up to 25 minutes of
   leases at the defaults, plus the retry waits). Do not reindex in a loop.
3. **Fix the cause.** Restore the object or the storage service, the embedding profile, the worker
   memory, or the model artifact. For a corrupt or unsupported original, the original is immutable:
   append a corrected file as a new version (`POST /v1/documents/{document_id}/versions`).
4. **Reindex the version that died.** A user with write access (the document owner or a same-tenant
   admin) calls `POST /v1/documents/{document_id}/versions/{version_id}/reindex` with the body `{}`.
   The response is `202` with the new job ID. A previous DEAD job does not block the request. A PENDING,
   LEASED or RETRY_WAIT job for the same version returns `409 REINDEX_ALREADY_RUNNING`: wait for it.
5. **Follow the job.** Read `GET /v1/documents/{document_id}/processing`. The new job should reach
   `SUCCEEDED`, and the version should read `READY` with no error code. If it dies again, the new code
   replaces the old one; go back to section 3.
6. **Clean the failed generation output.** The reaper marks the job's BUILDING generations FAILED. Run
   the sweep in dry-run mode first, then apply it. It deletes only the derived output of FAILED
   generations and fails stale BUILDING rows, after a grace period (default 24 hours):

   ```sh
   python -m dkms.cli reconcile generations
   python -m dkms.cli reconcile generations --apply
   ```

   Originals are never deleted by this command.
7. **REFRESH_LEXICAL jobs.** Use the refresh runbook. Re-enqueue with `--retry-dead` only after the cause
   is fixed: `python -m dkms.cli refresh-lexical enqueue --retry-dead` (dry run first; add `--apply`).
8. **Verify.** `dkms_jobs_queued` returns to its normal level, no new DEAD row with the same code appears
   in section 2.2, and the document's search results show the version you expect (`documents.search_version_id`).

Batch recovery across many documents with one code is a systemic problem, not a set of single
documents. Stop and escalate (section 6) before reindexing them.

## 5. What a reindex does and does not do

- It inserts one PENDING `REINDEX_VERSION` job with the current pipeline fingerprint and writes the
  `REINDEX_REQUESTED` audit event with the job ID. It does not parse, call a model or touch object storage.
- It never changes `index_status`, `error_code`, the active generation, the search pointer or the original.
  The version changes only when a worker claims the job (`PROCESSING`, only while no READY generation is
  active) and when the job finishes (`READY` with `error_code` cleared on publication, or `FAILED` with the
  new code).
- A failed reindex never demotes a published version: the old generation keeps serving search.
- It requires write access. A reader who is not the owner or a same-tenant admin gets the uniform 404.

## 6. Never do these

- **No manual edits.** Do not `UPDATE` or `INSERT` into `processing_jobs`, `document_versions`,
  `index_generations`, `extractions`, `chunks` or `documents` to clear a DEAD state, to re-queue a job, to
  change `status`, `attempts`, `max_attempts`, `lease_owner`, `lease_until`, `claim_generation`,
  `last_error_code`, `index_status`, `error_code` or `active_index_generation_id`. The fence, the lock order
  and the one-active-job index depend on those values. A hand edit can publish a generation without its
  chunks, revive a fenced lease or hide a failure. Use the API or the CLI above.
- **Do not delete rows** from `processing_jobs` or `audit_events`. The triggers refuse it, and the audit
  trail is evidence. Do not try to bypass the triggers.
- **Do not raise `max_attempts` on a DEAD row** or change its code to make it retry. A DEAD job is never
  claimed again.
- **Do not delete or overwrite objects** under the originals or generation prefixes to "fix" a failure.
  Use `reconcile generations` (dry run first) or the purge procedure, never ad hoc deletes.
- **Do not run DDL or migrations** from a worker or as the runtime role (`dkms_runtime`). Schema changes
  go through the migration runbook.
- **Do not restart workers in a loop** to clear leases. The reaper handles expiry; a restart loop adds
  attempts without progress.
- **Do not reindex a crash-looping document in a loop** (section 4, step 2).

## 7. Escalate

Stop and escalate to the platform owner when any of these holds:

- the same code appears on many documents within one hour, or `dkms_dead_jobs_total` grows on every
  worker;
- `WORKER_CRASH_LOOP` appears on documents of one type or size (a parser or memory limit problem);
- `SOURCE_HASH_MISMATCH` or a missing object appears on more than one version (storage integrity);
- `STAGING_COUNT_MISMATCH` or a `PUBLICATION_*` denial appears repeatedly (a publication invariant);
- a backlog of `REFRESH_LEXICAL` dead jobs follows a configuration change.

Keep the evidence: the job IDs, codes, counts from section 2.2, and the `JOB_DEAD` audit rows. Keep them
free of titles, file names, text and identifiers beyond the job, document and version IDs.
