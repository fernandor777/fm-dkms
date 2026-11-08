# ADR 004: Initial upload acceptance protocol (MVP-012a)

Status: proposed (MVP-012a, service layer; no HTTP route yet). Date: 2026-11-05.

## Context

Plan section 8.1 requires idempotent, object-before-metadata acceptance of an original upload:
no database transaction may span object IO, a replay must return the original IDs, and a
concurrent or stale request must never publish a second version. Section 6 fixes the
`DocumentService` entry point and the repository rule (repositories never commit). This ADR
records the protocol as implemented by `dkms.application.document_service`, including the places
where the implementation settles an open point.

## Decision

### Sequence and transactions

| Step | Transaction | Work |
|---|---|---|
| 0 | read-only tx | Read the key's (status, request_hash). A different hash is `IDEMPOTENCY_KEY_REUSED` 409, decided before any collection is evaluated. Otherwise, unless the key is COMMITTED, read the requested collections manageable by the caller (owner or same-tenant admin) and require each to be ACTIVE. |
| 1 | reservation tx | `INSERT ... ON CONFLICT (tenant_id, actor_user_id, endpoint_scope, idempotency_key) DO NOTHING RETURNING id`, then `SELECT ... FOR UPDATE` of the winning row. Decide per the rules below. Commit once. |
| 2 | **no transaction** | `put_stream` to the reserved key. |
| 3 | optional tiny tx | When `now > lease_until - margin` (default margin 60 s), lock the row, fence, and extend the lease with a new token. |
| 4 | final tx | Lock the row (fence), `SELECT ... ORDER BY id FOR UPDATE` on the requested collections and re-check them, then insert the document, version 1, references, memberships, PENDING job, audit event, move the current pointer, and store the 202 body on the operation row. Commit once. |

Failure handling: any exception raised after a successful reservation (object write, lease
refresh, final transaction, or a database error during commit) runs `_release_reservation`. It is
one compare-and-set transaction, `UPDATE upload_operations SET lease_until = clock_timestamp(),
updated_at = clock_timestamp() WHERE id = :id AND status = 'IN_PROGRESS' AND updated_at = :token`.
The row keeps its IDs and key, and an immediate same-key retry takes over the expired lease with the
same IDs. A release error is logged by exception type only and never replaces the original error.
A **fence loss** (`_FenceLost`, another request owns the row now) never releases.

The only lock order is `upload_operations` row, then `collections` rows in ascending UUID order,
then new rows. Upload takes no `processing_jobs` lock.

### Reservation decisions (step 1)

- Hash mismatch on the same key (tenant, actor, scope, key): `IDEMPOTENCY_KEY_REUSED` 409.
- `COMMITTED`: replay. Re-check that the stored document is readable by the caller
  (`document_read_predicate`); otherwise `DOCUMENT_NOT_FOUND` 404. Return the stored body with
  `replayed=True`. Nothing else is evaluated and the object store is not called.
- `IN_PROGRESS` with `lease_until > clock_timestamp()`: `UPLOAD_IN_PROGRESS` 409 with
  `Retry-After = max(1, ceil(remaining seconds))`.
- New row, or `IN_PROGRESS` with an expired lease: the request owns the reservation. Takeover sets
  a new 15-minute lease and a new token. The stored IDs and object key are reused.
- `ABANDONED` (amended by ADR 012, MVP-029a): `UPLOAD_KEY_ABANDONED` 409 with no `Retry-After`. The
  key is terminal and is never taken over.

### Fencing token

The token is the operation row's `updated_at` as written by the database clock at the last
insert, takeover or refresh. Every takeover and refresh changes it. The final transaction, under
the row lock, proceeds only when `status = IN_PROGRESS` and `updated_at` equals this request's
token. Otherwise it returns the stored replay (if COMMITTED) or `UPLOAD_IN_PROGRESS` 409. A stale
request therefore cannot publish after another request has taken over. The database clock is the
only time source for lease decisions.

### Object write and errors (step 2)

- The key is `original_object_key(tenant, document_id, version_id)`: a SHA-256 of the tenant plus
  generated UUIDs. It is fixed for the reservation, so a retry writes the same key with the same
  bytes and the adapter's conditional-PUT path treats it as idempotent.
- `StorageConflict` (same key, different bytes at the store) is an invariant violation, not a
  client replay. It maps to `INTERNAL_ERROR` 500, logged at ERROR with the operation ID only, and
  the reservation is released.
- An unreadable source file (`OSError` opening `local_path`) maps to `INTERNAL_ERROR` 500 and
  releases the reservation.
- `StorageUnavailable` maps to `STORAGE_UNAVAILABLE` 503 (new code, see below). The operation stays
  `IN_PROGRESS` and no metadata is written.
- Other `StorageError` maps to `INTERNAL_ERROR` 500 with a fixed detail.

### Document shape committed by step 4

- Document: `ACTIVE`, `row_revision` starts at 1 on insert, then the current pointer moves in the
  same transaction and the revision becomes **2**. This applies the plan 5.3 rule that the
  revision increments on pointer changes. `search_version_id` stays NULL.
- Version 1: `QUEUED`, `sha256`, `size_bytes`, `mime_type` and `original_filename` from the
  validated upload, `source_client` descriptive only.
- Job: `INDEX_VERSION`, `PENDING`, `attempts 0`, `claim_generation 0`, `max_attempts =
  DKMS_WORKER_MAX_ATTEMPTS`, `run_key` = the upload operation UUID, `pipeline_fingerprint` from
  `dkms.application.pipeline.compute_pipeline_fingerprint(settings)`.
- Audit: `DOCUMENT_CREATED`, `SUCCESS`, with `{version_id, job_id, collection_count}`.
- Operation: `COMMITTED`, `result_status 202`, `result_body` exactly as plan 7.3, including
  `links`.

### Isolation and lock order

- The reservation and fence rules assume **READ COMMITTED**: each statement sees a fresh snapshot,
  so the `ON CONFLICT` winner is visible to the following `SELECT ... FOR UPDATE`. The integration
  suite asserts `SHOW transaction_isolation` = `read committed` for sessions from the service's
  factory. The server default is used; the engine does not override it.
- If the locked row is missing after an insert, the insert and lock are retried once in the same
  transaction (a new statement, hence a new snapshot). A second miss is `INTERNAL_ERROR` 500.
- Collections are locked in ascending UUID **value** order (`lock_order`: sorted on `UUID`
  objects, de-duplicated). PostgreSQL `uuid` ordering compares the 16 bytes big-endian, which is the
  same order as the integer value, so `ORDER BY id FOR UPDATE` locks in that sequence. An
  integration test compares the two orders for mixed-case and leading-zero IDs.
- `documents.set_current_version` uses `synchronize_session="fetch"`, so objects already loaded in
  the same session see the new pointer and revision.

### Pipeline fingerprint

SHA-256 of canonical JSON (`sort_keys`, compact separators, `ensure_ascii=False`) over:
`schema 2`, `parser_backend`, the `parsers` block (text and Docling identity, see ADR 010), the six
parser and extraction limits, chunking 512/64, and the embedding block (`model_id`, `revision`, `dimensions 1024`, `preprocessing_hash` of
`PREPROCESSING_SPEC`). It changes whenever one of these changes. The spec and its hash live in
`dkms/domain/embedding_spec.py` (standard library only, import-isolated). The current digest is
`905f26d4d2c43c4a915ad8a52f03eb68938e9c32944f722752084b60beb1bbd9`, pinned by a test.

### Request hash

SHA-256 of canonical JSON over the scope, all body fields, sorted unique references and sorted
unique collection IDs, and `file {sha256, size_bytes, mime_type, filename}`. Identity is not
hashed. Identity is part of the key binding.

## Deviations and settled ambiguities

1. **Application errors are not `ProblemError`.** `dkms.api.errors` imports FastAPI, so the service
   raises `UploadError(code, status, detail, headers)`. The codes are plain strings equal to
   `ErrorCode` values, and tests check that they are members of `ErrorCode`. MVP-012b maps
   `UploadError` to `ProblemError`.
2. **New error code `STORAGE_UNAVAILABLE` (503).** It is added to `ErrorCode`, `DEFAULT_STATUS`, the
   contract test and `problem_details.json`. It is the only API-surface change in this issue.
3. **`ON CONFLICT` detection uses `RETURNING`, not `rowcount`.** An ORM-enabled `insert` with
   `on_conflict_do_nothing` did not report a reliable `rowcount` for the inserted row. The row
   returned by `RETURNING` is the authoritative signal.
4. **Committed replay skips the collection pre-check.** Step 0 reads the operation status first.
   If COMMITTED, collections are not re-evaluated, so a later archive does not turn a replay into
   409. Step 4 still re-checks, but a replay never reaches step 4.
5. **Pipeline `model_id` comes from settings.** It defaults to `BAAI/bge-m3`. Using the setting
   means a configured model change also changes the fingerprint.
6. **Row revision 2 after creation** (see Document shape above).
7. **Lease margin is injectable.** `lease_refresh_margin` defaults to 60 s; tests inject a larger
   margin to force the refresh branch deterministically.

## Consequences

- A failed request releases its reservation at once, so an immediate retry succeeds with the same
  IDs. A crash that prevents the release leaves the lease to expire after 15 minutes.

- A crash after step 2 leaves a reconcilable object and an `IN_PROGRESS` row. A retry with the
  same key reuses the same IDs. MVP-029 handles the abandoned cases.
- A request that loses its lease cannot publish. It receives 409 and the winner commits alone.
- Replay requires the same actor and the same tenant. Changing any hashed field with the same key
  returns 409 before any object write.
- Collections are checked twice (pre-check and final lock). A collection archived in between
  yields 409 and commits nothing.

## Amendment 2026-11-06: structural PDF checks at upload

Status: accepted. Scope: `dkms.api.upload.validation._validate_pdf` only. No new error code, status
or response shape; the change adds 422 `INVALID_DOCUMENT` rejections.

### Context

MVP-011 accepted a PDF on its `%PDF-` header and a `%%EOF` marker in the last 4 KiB. The bytes
`%PDF-1.7\n%%EOF` passed, which contradicts the MVP-011 rule that fake PDFs are rejected at upload.

### Decision

Before 202, `_validate_pdf` also requires (each failure is 422 `INVALID_DOCUMENT`):

1. `%%EOF` is the final token: only NUL, TAB, LF, FF, CR or SPACE follows it, within the last 4 KiB.
2. A `startxref` in the last 4 KiB with an integer offset where `0 < offset < file size`. The last
   occurrence in that window is used.
3. An indirect `/Root N G R` reference in the first 4 KiB or the last 64 KiB.
4. A `trailer <<` dictionary or a `/Type /XRef` marker in the first 4 KiB or the last 64 KiB.

The existing best-effort `/Encrypt N G R` check is unchanged. The checks are byte-pattern and window
tests only. No object, xref table or xref stream is parsed, and no offset is followed.

### Rationale

Mainstream PDF writers always emit these markers, and the tokens are cheap to find. Their absence
catches truncated, concatenated or hand-made files that the header and `%%EOF` tests let through,
without adding a parser to the request path (ADR 004 keeps parsing out of the upload route).

### Explicit limits

- **Not a structure check.** A file can carry the right tokens in the right places and still be a
  broken PDF. The following are not checked at upload: whether xref offsets point at real objects,
  xref table or stream consistency, whether `/Root` resolves, object numbering, page count,
  linearization hints, and encryption referenced only from object streams. The worker (MVP-018) is
  authoritative for these and reports failures as typed FAILED jobs.
- **Marker matching is textual.** The patterns can match inside string or stream content. A marker
  that falls outside the scanned windows, or is written in a different form (for example a comment
  between `trailer` and `<<`), is not seen, so a valid file can be rejected. This is accepted as the
  cost of not parsing.
- **Trailing bytes are rejected.** Bytes after `%%EOF` other than PDF whitespace are now a 422, even
  when the file is otherwise valid. Some producers append such bytes; they are rejected by design.
- **Windows are fixed.** Head and tail scans stay at 4 KiB and 64 KiB. A file whose trailer or
  `/Root` lies outside those windows is rejected, not accepted on a later scan.
