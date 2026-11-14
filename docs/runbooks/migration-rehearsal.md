# Runbook: migration rehearsal on a copy of a Stage 1 database

Stage 1.1, S11-017a. Design v0.3.0 section 15.3.1 ("Migration safety": upgrade a copy of the Stage 1
database, compare searchable chunk sets and results, downgrade, identical results, reversible).
Decision records: `docs/adr/014-stage11-as-built-mapping.md`, decision 6 and the addenda for 0008
through 0011. Evidence of the synthetic rehearsal: `docs/evidence/s11-017-rehearsal.md`. Automated
form of the same rehearsal: `tests/integration/test_migration_rehearsal_s11_017a.py`.

This procedure runs against a COPY. Never run it against the production database, the production
bucket, or any database an API or worker writes to. The copy must have no running API or worker.

## What you are proving

For one real Stage 1 database (alembic head `0004_publication_lock`):

1. The upgrade to head keeps every row value that existed at 0004, adds nothing to search results, and
   keeps the searchable chunk set and the ranked results of your saved queries identical.
2. A downgrade to `0004_publication_lock` works when no `REFRESH_LEXICAL` job exists, and gives back
   the 0004 results.
3. With a `REFRESH_LEXICAL` job present, the downgrade to 0008 is refused, and a multi-step downgrade
   is refused as a whole (nothing changes).

If any check in "Stop conditions" fires, stop, keep the copy, and do not touch production.

## What the downgrade loses (read before step 6)

Downgrades keep originals, document versions, chunks (except the derived 0008 columns and table),
generations, extractions, jobs and audit rows. They DROP the values in the table below. Only the
derived values (0009 fingerprints, 0008 lexical data, the 0005 table) are rebuilt; the user-entered
values of 0010 and 0011 are lost for good.

| Revision (downgrade step) | Dropped | Rebuilt by the system? | Refused while |
|---|---|---|---|
| 0011 `purge_readiness` | `documents.purge_state`, `documents.legal_hold` | No. A purge request or legal hold is lost. | never |
| 0010 `validity_relations` | `documents.valid_from`, `documents.valid_to`, table `document_relations` | No. Validity dates and relations are user-entered. | never |
| 0009 `generation_lexical_fp` | `index_generations.lexical_fingerprint` | Yes, by re-running the REFRESH_LEXICAL backfill (every active generation becomes stale). | never |
| 0008 `lexical_search` | `chunks.search_vector_simple`, table `chunk_identifiers`, configurations `dkms_es`, `dkms_en`, `dkms_simple`, the REFRESH_LEXICAL job kind | Derived data. Re-created by a refresh or reindex. | any `REFRESH_LEXICAL` job row exists: message `cannot downgrade 0008 while REFRESH_LEXICAL jobs exist` |
| 0007 `collection_visibility` | nothing (CHECK is restored) | not needed | any collection with visibility TENANT: `cannot downgrade 0007 while collections with visibility TENANT exist` |
| 0006 `upload_idempotency` | `upload_operations.content_sha256`, `request_body_sha256`, `expires_at`, `key_epoch` | No. Digests of new rows are lost. | any superseded key epoch: `cannot downgrade 0006 while superseded key epochs exist` |
| 0005 `generation_embedding_status` | table `generation_embedding_status` | Yes, the 0005 backfill recreates it on the next upgrade | never |

Revisions 0001 to 0004 are forward-only (ADR-003). The 0004 target is the furthest back the rehearsal
goes.

## Preconditions

- A scratch PostgreSQL 16 server with the pgvector extension available, reachable only from the
  operator host. The `dkms` owner role and the `dkms_runtime` role must exist before the restore:
  apply `infra/postgres-init/01-roles.sql` first. The restore keeps owners and grants.
- The repo at the release you will deploy, with `uv sync --frozen` done, so the alembic version in
  the copy matches the code you rehearse.
- The copy's object storage: a bucket that holds the copied `originals/` and `derived/` objects under
  the SAME keys. Refresh reads each source artifact by the key the extraction row names. See step 2.
- A saved query set (at least five keyword, three identifier and two semantic queries, with the
  identity and tenant of each). Keep it in the rehearsal log, not in the repo.

## Steps

### 1. Take the backup

```sh
pg_dump --format=custom --file=stage1-$(date +%Y%m%d).dump "$SOURCE_PG_URL"
```

Keep the dump. It is the rollback for the copy, and the restore point if you rehearse again.

### 2. Restore the copy

```sh
createdb "$COPY_PG_DB"            # on the scratch server
pg_restore --no-owner --exit-on-error --dbname "$COPY_PG_URL" stage1-YYYYMMDD.dump
```

Copy the artifact objects into the copy bucket with the same keys, never to the production bucket.
Use the bucket tool you already run for backups and check the count: the number of objects under
`derived/` must equal the number of READY generations of the source.

Check the state before any change (expected: one row, `0004_publication_lock`):

```sql
SELECT version_num FROM alembic_version;
```

If the value is anything else, stop. The copy is not Stage 1 and this rehearsal does not apply.

### 3. Capture BEFORE (at 0004, before any migration)

Record each item in the rehearsal log. Keep the results, not only a pass or fail.

a. Row counts (expected: the values you read here must be the values you read after the upgrade):

```sql
SELECT 'documents' AS t, count(*) FROM documents
UNION ALL SELECT 'document_versions', count(*) FROM document_versions
UNION ALL SELECT 'chunks', count(*) FROM chunks
UNION ALL SELECT 'chunk_embeddings', count(*) FROM chunk_embeddings
UNION ALL SELECT 'index_generations_ready', count(*) FROM index_generations WHERE status = 'READY'
UNION ALL SELECT 'processing_jobs', count(*) FROM processing_jobs
UNION ALL SELECT 'upload_operations', count(*) FROM upload_operations
UNION ALL SELECT 'audit_events', count(*) FROM audit_events
ORDER BY 1;
```

b. Searchable chunks per tenant (admin view: published version, READY generation, ACTIVE
document). The full per-identity set uses the Stage 1 owner/TENANT predicate; this admin count is
the cheapest comparison and must match after the upgrade:

```sql
SELECT c.tenant_id, count(*)
FROM chunks c
JOIN index_generations g
  ON g.tenant_id = c.tenant_id AND g.document_id = c.document_id
 AND g.document_version_id = c.document_version_id AND g.id = c.index_generation_id
JOIN document_versions v
  ON v.tenant_id = c.tenant_id AND v.document_id = c.document_id AND v.id = c.document_version_id
 AND v.active_index_generation_id = c.index_generation_id
JOIN documents d ON d.tenant_id = c.tenant_id AND d.id = c.document_id
WHERE d.lifecycle_status = 'ACTIVE' AND g.status = 'READY' AND d.search_version_id = v.id
GROUP BY c.tenant_id
ORDER BY 1;
```

c. Saved query results: run the saved query set through the Stage 1 API image against the copy
(the Stage 1 code at commit f05e781, the last commit at alembic head 0004) and keep the response of each query (chunk ids, order, scores). If
you cannot run the Stage 1 image, stop: the BEFORE capture is required for the comparison.

d. Table digests over the 0004 columns. List the columns of each table at 0004 from
`information_schema.columns` and keep them with the digests:

```sql
SELECT count(*),
       encode(sha256(convert_to(string_agg(j, chr(10) ORDER BY j), 'UTF8')), 'hex')
FROM (SELECT row_to_json(x)::text AS j FROM (SELECT <0004 columns> FROM <table>) x) s;
```

Use `audit_events WHERE action <> 'SEARCH_EXECUTED'` for the audit table if the API ran searches on
the copy. Run this for every base table.

### 4. Upgrade to head

```sh
export DKMS_MIGRATION_DATABASE_URL='postgresql+psycopg://<owner>:<password>@<copy-host>:5432/<copy-db>'
alembic -c alembic.ini upgrade head
echo "exit=$?"
```

Expected: `exit=0`. Then `alembic -c alembic.ini current` shows `0011_purge_readiness (head)`.

Verify, expected results:

- The row counts of step 3a are unchanged.
- The admin searchable counts of step 3b are unchanged.
- Every digest of step 3d is unchanged (the 0004 columns hold the same values).
- `documents.visibility` values are unchanged. Every `purge_state` and `valid_from` is NULL and
  every `legal_hold` is false, because no value was set in Stage 1.
- `SELECT count(*) FROM generation_embedding_status WHERE state = 'COMPLETE'` equals the number of
  READY generations (the 0005 backfill).
- The saved query set, through the CURRENT API against the copy: the same chunk ids, the same order
  and the same scores as step 3c, for every query and identity. Every hit carries a currency block.

### 5. Refresh rehearsal (only if the copy has no REFRESH_LEXICAL job yet)

This step writes jobs in the copy. Skip it if you want the no-refresh path only.

```sh
DKMS_DATABASE_URL='postgresql://dkms_runtime:<password>@<copy-host>:5432/<copy-db>' \
  python -m dkms.cli refresh-lexical enqueue --limit 2 --tenant-id <tenant>
```

Without `--apply` the command is a dry run and writes nothing. Expected: a JSON report with
`would_enqueue` equal to the number you asked for (or fewer, with the skip reasons listed). Then run
the same command with `--apply` and let one worker drain the copy's queue. Check the jobs:

```sql
SELECT kind, status, count(*) FROM processing_jobs
WHERE kind = 'REFRESH_LEXICAL' GROUP BY 1, 2;
```

Expected: the enqueued count in `SUCCEEDED`. A job in `DEAD` with `REFRESH_SOURCE_INVALID` means
the source is not copyable: the object is missing from the copy bucket, the artifact does not match
its IDs, or a chunk embedding has no matching content hash. Stop and fix the copy (not production).

After the refresh, the keyed comparison of the saved query set must show: every BEFORE hit is still
returned (the keyword superset), and the hits of documents that were NOT refreshed are unchanged.

### 6. Set post-0004 values (optional, to rehearse the data loss)

Set one validity range, one relation, one legal hold and one purge request on a copy only. Expected:
the saved query results do not change (a purge request on a document that search never returns is
the cleanest check). Record the values, because the downgrade must lose them:

```sql
SELECT count(*) FROM documents WHERE purge_state = 'PURGE_REQUESTED';   -- expected 1 if you set one
SELECT count(*) FROM documents WHERE valid_from IS NOT NULL;            -- expected 1 if you set one
SELECT count(*) FROM document_relations;                                -- expected 1 if you set one
```

### 7. Downgrade rehearsal

Run the case that matches the copy. Do not mix them on one copy without restoring the dump first.

Case A, no REFRESH_LEXICAL job (`SELECT count(*) FROM processing_jobs WHERE kind = 'REFRESH_LEXICAL';`
returns 0):

```sh
alembic -c alembic.ini downgrade 0004_publication_lock; echo "exit=$?"
```

Expected: `exit=0`. Then repeat the step 3 captures: counts, admin searchable counts, digests and
saved query results must equal the BEFORE values. `information_schema.columns` must no longer list
`documents.purge_state`, `documents.valid_from` or `index_generations.lexical_fingerprint`.

Case B, a REFRESH_LEXICAL job exists:

```sh
alembic -c alembic.ini downgrade 0004_publication_lock; echo "exit=$?"
```

Expected: `exit != 0`, with `cannot downgrade 0008 while REFRESH_LEXICAL jobs exist` in the output.
The downgrade is one transaction, so the 0011..0009 steps are rolled back too. Check that
`alembic current` still shows `0011_purge_readiness (head)` and that the purge and validity values of
step 6 are still there.

To reach a lower state in case B, downgrade to 0008 (expected `exit=0`). Below 0011 the CURRENT
application cannot serve search, because its purge gate reads `documents.purge_state`. Expected: a
search request fails with `column documents.purge_state does not exist`. Stop the API and the worker
(for the copy, simply do not start them) before you downgrade below 0011. Compare the admin
searchable counts of step 3b and the table digests of the 0004 columns. The full per-identity
searchable set uses the raw Stage 1 scope SQL (`_SEARCHABLE_SQL` in the rehearsal test).

Then `alembic -c alembic.ini downgrade 0007_collection_visibility` is expected to exit non-zero with
`cannot downgrade 0008 while REFRESH_LEXICAL jobs exist`, and `alembic current` still reads 0008.

### 8. Upgrade again

```sh
alembic -c alembic.ini upgrade head; echo "exit=$?"
```

Expected: `exit=0`. The values of step 6 are gone and every `lexical_fingerprint` is NULL. The
relations table exists and is empty. Run the verification of step 4 again: counts, admin searchable
counts, saved query results (the results equal the ones before this downgrade in case B, and the
BEFORE capture in case A).

## Expected output summary

| Step | Command or query | Expected |
|---|---|---|
| 2 | `SELECT version_num FROM alembic_version` | `0004_publication_lock` |
| 4 | `alembic upgrade head` | exit 0; `current` = `0011_purge_readiness` |
| 4 | row counts, admin searchable counts, 0004 digests | equal to step 3 |
| 4 | saved query results through the current API | equal to step 3c, every hit has a currency block |
| 5 | `refresh-lexical` jobs | SUCCEEDED; no DEAD with REFRESH_SOURCE_INVALID |
| 7 case A | `downgrade 0004_publication_lock` | exit 0; results equal BEFORE |
| 7 case B | `downgrade 0004_publication_lock` | exit non-zero; `cannot downgrade 0008 while REFRESH_LEXICAL jobs exist`; head unchanged |
| 7 case B | `downgrade 0007_collection_visibility` after 0008 | exit non-zero; same message; head 0008 unchanged |
| 8 | `upgrade head` after a downgrade | exit 0; lexical fingerprints NULL; relations empty |

## Stop conditions

Stop, keep the copy and the log, and escalate. Do not continue on production.

1. Any `alembic` command exits non-zero with a message other than the expected refusals above.
   Examples you may see on a real Stage 1 copy: `generation_embedding_status backfill aborted:
   READY index generation ... lacks one chunk embedding per chunk` (0005 abort, nothing changed),
   `cannot create extension unaccent` (the extension must be pre-created by a privileged bootstrap
   before 0008), `role dkms_runtime does not exist`.
2. A row count, a digest over the 0004 columns, or an admin searchable count changes during the
   upgrade, or after a downgrade to 0004 in case A.
3. A saved query returns a different chunk id, a different order or a different score than step 3c,
   for legacy chunks, with the current API.
4. A REFRESH_LEXICAL job ends in DEAD with `REFRESH_SOURCE_INVALID` for a document you did not expect.
5. An object the copy needs is missing from the copy bucket.
6. The downgrade case B changes anything (a refused downgrade must leave the head unchanged).

## Rollback facts

- The copy is disposable. Restore the dump into a new copy to rehearse again.
- Production is never downgraded as a rehearsal result. A production downgrade after data entry is a
  restore from backup, not an alembic step, because the 0010 and 0011 values cannot be rebuilt.
- After any downgrade to 0009 and an upgrade again, every active generation is stale. Run the
  REFRESH_LEXICAL backfill (`refresh-lexical-backfill.md`) before the lexical behaviour of the
  refreshed documents is current again.
