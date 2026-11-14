# Runbook: purge plan (dry run)

Stage 1.1, S11-016d. Decision records: `docs/adr/014-stage11-as-built-mapping.md` (addendum S11-016d)
and, for the purge itself, ADR-015 (S11-016e, Stage 2). Contract: `docs/contracts.md`, section
"Purge plan (S11-016d)". Verdicts: `docs/data-inventory.md` (section 0 legend, sections 2 to 9). Command:
`python -m dkms.cli purge-plan` (`src/dkms/cli/purge_plan.py`, `src/dkms/application/purge_plan.py`).

## What it is, and what it is not

- It is a **read-only dry run** that lists every place that holds data of one document and the verdict a
  purge must apply to each: `DELETE`, `REDACT`, `KEEP` or `UNLOCATABLE`. It deletes nothing, redacts
  nothing, changes no row and writes no object. There is no `--apply` flag.
- It is **not the purge**. The purge (design 5.5, Stage 2) is not built. The purge needs decisions that
  are still open: DELETE of READY generations is refused by triggers (F-02), titles cannot be
  overwritten (F-03), and `upload_operations` cannot be deleted (F-04). ADR-015 (S11-016e) records them.
- It cannot see everything. Section "What the plan cannot list" below names the categories it does not
  read. A plan with an empty `not_enumerable` array would be wrong.

## Preconditions

- Run it with the **runtime** role: `DKMS_DATABASE_URL` (`postgresql+psycopg://`, `dkms_runtime`). The
  migrator DSN (`DKMS_MIGRATION_DATABASE_URL`) is never read. Without the runtime DSN the command exits 2.
- Run it with the object-store settings of the worker (`DKMS_STORAGE_BACKEND=s3`, `DKMS_S3_*`). The same
  bucket must hold the document's objects.
- Know the bucket's versioning state (see "Versions" below). The repository does not record it.
- Run it in the API image or from the repository root, for example:

  ```sh
  docker compose -p dkms-dev -f compose.yaml run --rm --no-deps api \
    python -m dkms.cli purge-plan --tenant-id <tenant> --document-id <document-uuid> > plan.json
  ```

  Keep `plan.json` under the records office's control. It holds identifiers, state codes, counts and
  object keys (the tenant appears only as its SHA-256 inside a key). It holds no title, filename,
  metadata, content or identifier text.

## Command and exit codes

```sh
python -m dkms.cli purge-plan --tenant-id <tenant> --document-id <uuid>
```

Both options are required. `--tenant-id` is 1 to 128 characters with no control characters. `--document-id`
is a UUID. A document ID alone is never trusted: the document must exist **in that tenant**.

| Exit | Meaning | stdout |
|---|---|---|
| 0 | The plan was produced. A document under legal hold also exits 0; the hold is reported. | the JSON report |
| 1 | The document is not found in the tenant (stderr: `error: document not found in this tenant`), or an operational failure (database or bucket unavailable, a query failed; stderr names the exception class only). | empty |
| 2 | Usage or configuration error (argparse, missing `DKMS_DATABASE_URL`, non-psycopg driver, invalid settings, no object store). | empty |

The not-found message is the same whether the document is in another tenant or nowhere, so the command
is not an existence oracle across tenants. A failed run prints no partial plan.

## Reading the report

The stdout JSON has sorted keys and `schema_version` 1 (the field list is in `docs/contracts.md`). Read it
in this order.

1. **`blocked_by_legal_hold`** (top level). `true` means a Stage 2 purge would be refused with `409
   LEGAL_HOLD`. Do not plan a purge of that document. `legal_hold` repeats the column.
2. **`purge_state`** and **`tenant_purge_states`**. `purge_state` is this document's state (`null`,
   `PURGE_REQUESTED` or `PURGED`). `tenant_purge_states` lists the documents of this tenant in those
   states, by ID only. Nothing in Stage 1.1 sets them.
3. **`places`**: one entry per inventory place, in the order of the data inventory.
   - `place` and `inventory` (the inventory section), `locator` (the column that carries `document_id`, or
     the join), `verdict`, `count` and `keys` (the key columns only, for example `id`, or `chunk_id` and
     `embedding_profile_id`).
   - `count: null` means the place has no document locator (`alembic_version`, `embedding_profiles`).
   - `keys_withheld` is set where the key would print content or an external identifier. For
     `document_references` the count is reported and no key is. For `chunk_identifiers` the primary key holds
     the identifier text, so the chunk IDs and the kinds are listed and the text is not.
   - `details` holds counts by status, action or identifier kind (telemetry codes only).
   - `reason` says why a place is `UNLOCATABLE`, or what its count means.
   - `audit_events (document_id IS NULL)` is the search, upload-rejection and some denial telemetry. Its
     count is **tenant-wide**, not this document's, and it can never be attributed (F-13).
   - `audit_events (other document_id, names this document)` (F-30) is the audit rows of another document, or with
     no document, that name this document: in `metadata` (`target_document_id` on a relation row, `version_id`,
     `job_id`, `generation_id`) or in `document_version_id`. Each is listed by its ID, its action and the other
     end's `document_id` (or the text `NULL`). Verdict `KEEP`: the row holds identifiers and action codes only, and
     it is the accountability record of the other document's change. A purge does not delete it.
4. **`objects`**: the bucket side, under the two roots of the document (`prefixes`: `originals/` and
   `derived/`, both with the tenant hash and the document ID in the path).
   - `found`: keys the database stores for this document that exist in the bucket. `referenced_by` names the
     column (`document_versions.object_key`, `upload_operations.object_key`,
     `extractions.structured_json_object_key`, `extractions.extracted_text_object_key`).
   - `missing`: keys the database stores that are **not** in the bucket. See "Missing keys".
   - `orphans`: objects under the document's roots that **no row references**. See "Orphans".
   - `versions`: `status` is `enumerated` or `not enumerated`. When enumerated, `noncurrent` lists object
     versions that are not the current one (their bytes still exist), and `delete_markers` lists the
     deletion markers. When `not enumerated`, `reason` says why (for example `access_denied`); the bucket may
     hold more versions than the plan shows. Do not read an empty list as "no versions" in that case.
   - A key is printed in full only when it equals a builder output of `keys.py`. Any other key is withheld
     (`key: null`, `canonical: false`, `key_withheld`).
5. **`not_enumerable`**: the external categories the plan cannot read (see the next section), each with its
   inventory row and verdict.
6. **`summary`**: the counts for a quick check. `versions_status` repeats `objects.versions.status`.
7. **`consistency`**: the note on the race described below. Read it once; it applies to every plan.

Stderr carries one progress line, one summary line with counts, and a warning when the document is under
legal hold. It carries no identifier and no content.

## Verdicts

Copied from the data inventory by the one mapping in `src/dkms/application/purge_plan.py`. A unit test
checks the mapping against the inventory, so the two cannot drift.

| Verdict | Meaning for the purge |
|---|---|
| `DELETE` | Remove the rows or objects. Blocked today for some places (F-02, F-19); the plan still lists them. |
| `REDACT` | Keep a tombstone and overwrite the named columns (`documents`, `document_versions`; logs by configuration). |
| `KEEP` | No document content, or only identifiers, or configuration. The reason is in the inventory row. |
| `UNLOCATABLE` | No column, key segment or field ties the place to a `document_id`. The plan can only count it. |

`processing_jobs`, `audit_events`, `collections`, `embedding_profiles` and `alembic_version` are `KEEP`. The
audit rows stay (append-only, indefinite; the retention decision is ADR-015, F-13). `collections` are kept:
the purge removes the membership row (`collection_documents`), not the collection.

## Missing keys

A `missing` key is referenced by a row and absent from the bucket. Usual causes:

- **An abandoned upload.** `reconcile uploads --apply` deletes the orphan original of an `ABANDONED` upload.
  Its `upload_operations` row still holds the key, so the key is `missing` and `referenced_by` names
  `upload_operations.object_key`. Expected. The row is part of the purge (`DELETE`).
- **A failed generation.** `reconcile generations --apply` deletes the output of a `FAILED` generation. The
  `extractions` row keeps the key, so the key is `missing`. Expected.
- **A deleted object on a versioned bucket.** The bytes are still there as a noncurrent version. The plan
  lists that version under `versions.noncurrent`. The purge must delete it too (design 5.5 step 3a).

A `missing` key of a current `document_versions.object_key` is not expected. Investigate it before any
purge: an original should never be missing.

## Orphans

An orphan is an object under the document's roots that no row references. Usual causes:

- **A crash between the object write and the row** (F-08). A derived object written before its generation row,
  with no row. The plan lists it under `derived/`, with its size.
- **A stray original** with no `document_versions` or `upload_operations` row.
- **A concurrent write.** An upload or a refresh that wrote its object and has not committed its row yet. The
  plan is not a snapshot of the bucket (see "Consistency"). Run it again in a quiet period before you rely on
  an orphan.

## Versions

Stage 1.1 never overwrites an object, and no code path sets or reads a version ID. A delete on a versioned
bucket creates a deletion marker and keeps the previous bytes as a noncurrent version. So on a versioned
bucket the purge must list and delete every noncurrent version and every deletion marker. The plan lists
them when the store allows `ListObjectVersions`.

Check the bucket's versioning before you read `versions`:

- `enumerated` with an empty `noncurrent` on a bucket that was never deleted from: expected.
- `not enumerated`: the store or the credential does not allow `ListObjectVersions`. The plan is incomplete
  for the bucket's versions. Fix the credential or the store, then rerun. Do not proceed on this report alone.

The production bucket's versioning, lifecycle and object-lock state is not in the repository (F-10). Record it
in `docs/environment.md` before any purge relies on this plan.

## What the plan cannot list

The `not_enumerable` array names these categories. Each one holds document data or personal data and is outside
the database and the bucket:

- **Application and gateway logs** (L1 to L9): IDs only; the access logs carry `document_id` in the path. The
  plan cannot read stdout streams. Redaction and retention status: `docs/data-inventory.md` section 4.
- **The API process cache** (`_ArtifactCache`): process memory of each replica. The plan does not call the
  invalidation hook (F-12).
- **HTTP caches** of browsers, proxies and consumers (F-20).
- **Backups, WAL archives and streaming or logical replicas** (F-17). They hold every table until they expire.
  The retention window is ADR-015 (S11-016e). A purge record must state it as the residual-copy period.
- **Object-store replicas** (F-10). Not listable through the store API.
- **Local temporary files** of the worker and the API (F-07). Removed on normal exit; crash residue is swept
  at start.

## Consistency

The database facts are read in one `REPEATABLE READ, READ ONLY` transaction, which ends before the bucket is
listed. The bucket listing is not atomic with that read. An object written or deleted in between can appear
as an orphan or as missing. Run the plan twice, with a quiet period between the runs, and compare
`objects` and `places`. Use it as a purge list only when both runs agree. The command does not hold a lock
and does not prevent concurrent uploads.

## Read-only guarantee and how to check it

- The database work is one transaction that starts with `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ,
  READ ONLY`. PostgreSQL refuses any write in it. The report states `database_transaction`.
- Every statement is a `SELECT` (or the `SET`). A test checks the statements the plan sends, and that a write
  inside the same transaction fails with `read_only_sql_transaction` (`tests/integration/test_purge_plan_s11_016d.py`).
- The bucket is only listed (ListObjectsV2, ListObjectVersions) and checked with HEAD for keys outside the
  roots. Nothing is written or deleted.
- To check on your own system: take `psql` counts and an object listing before and after a run. They must
  be equal.

## Legal hold

The plan does not set or clear `legal_hold`. A held document gets a full plan, marked
`blocked_by_legal_hold: true`. In Stage 1.1 a legal hold has no read effect (ADR-014, S11-016b). The 409
`LEGAL_HOLD` refusal belongs to the Stage 2 purge endpoint.

## What is not in this runbook

- Executing a purge, the tombstone and `document.purged.v1`: Stage 2 (design 5.5).
- The independent verification scan that compares the plan with a full DB and bucket scan: S11-016f.
- The backup-retention window and crypto-shredding: ADR-015 (S11-016e).
