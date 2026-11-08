# ADR 005: Immutable version append protocol (MVP-013)

Status: accepted for MVP-013 (service and HTTP route). Date: 2026-11-05.

## Context

Plan section 7.1 defines `POST /v1/documents/{id}/versions`: multipart `file` plus `metadata` JSON
`{expected_current_version_id, source_client?}`, a required `Idempotency-Key`, 202 on success and
409 `VERSION_CONFLICT` when the expected version is no longer current. Plan section 8.1 requires the
same idempotent storage protocol as the initial upload (ADR 004): no transaction across object IO,
replay before stale-precondition evaluation, and exactly one winner for two appends with the same
expected pointer. Section 5.3 fixes the pointer rules: an append moves the upload pointer only and
never the search pointer.

## Decision

### Shared machinery

The reservation, object write, lease refresh, fence and release code moved from `DocumentService`
into `dkms.application.upload_protocol.UploadProtocol`. `DocumentService` (initial upload) and
`VersionService` (append) both call `UploadProtocol.run(...)`, which supplies:

- the endpoint scope (`POST /v1/documents` or `POST /v1/documents/{document_id}/versions`);
- the allocated document and version IDs (for an append, the document ID is the target);
- `ReplayAccess.READ` or `ReplayAccess.WRITE`, which decides the access re-checked on a COMMITTED
  replay;
- `finalize`, the caller's final transaction, which begins with `UploadProtocol.fence`.

Error names, the 202 body builder and the `UploadError` type are unchanged and still importable
from `dkms.application.document_service`.

### Sequence and transactions

| Step | Transaction | Work |
|---|---|---|
| 0a | read-only tx (`VersionService.authorize_target`, route, before the body is read) | If the key is COMMITTED for this document, let it through (replay re-checks). Otherwise the document must be writable (owner or same-tenant admin, ACTIVE), else the uniform `DOCUMENT_NOT_FOUND` 404. A huge body to a forbidden target therefore gets 404, not 413, and no temp file is written. |
| 0 | read-only tx (`VersionService._precheck`) | Key reuse first: a different hash is `IDEMPOTENCY_KEY_REUSED` 409. If the key is COMMITTED, return (the replay in step 1 handles access). Otherwise the document must be writable, else 404, and its current pointer must equal the expected version, else `VERSION_CONFLICT` 409. Both fail before any reservation or object write. The final transaction still re-checks under the lock. |
| 1 | reservation tx (`UploadProtocol.reserve`) | `INSERT .. ON CONFLICT DO NOTHING` on the key, then `SELECT .. FOR UPDATE`. COMMITTED replays after a WRITE access check. A live lease is 409 `UPLOAD_IN_PROGRESS`. An expired lease is taken over with the same IDs. An ABANDONED row is `UPLOAD_KEY_ABANDONED` 409 (ADR 012). |
| 2 | **no transaction** (`put_original`) | `put_stream` to the reserved key (`original_object_key(tenant, document_id, version_id)`). |
| 3 | optional tiny tx (`refresh_lease_if_due`) | Refresh the lease when close to its deadline. Fenced. |
| 4 | final tx (`VersionService._finalize`), committed once | See the lock order below. |

Lock order inside step 4, fixed and tested:

1. `upload_operations` row `FOR UPDATE` (fence, and replay if another request committed);
2. `documents` row `FOR UPDATE` with the write predicate and `lifecycle_status = 'ACTIVE'`
   (re-authorized inside the lock; missing or denied is the uniform 404);
3. check `documents.current_version_id = expected_current_version_id`, else `VERSION_CONFLICT`
   409. The lease is released like any pre-commit failure;
4. next number `max(version_number) + 1` for the document, computed under the document lock. The
   unique `(document_id, version_number)` constraint is a backstop;
5. insert `document_versions` (`QUEUED`, `created_by` = caller, `source_client`);
6. `UPDATE documents SET current_version_id = new, row_revision = row_revision + 1,
   updated_at = clock_timestamp()`. `search_version_id` is not written;
7. insert `processing_jobs` (`INDEX_VERSION`, `PENDING`, `run_key` = operation ID, fingerprint from
   the shared pipeline fingerprint, attempts 0);
8. audit `VERSION_APPENDED` with `{version_id, version_number, job_id}`;
9. mark the operation COMMITTED with `result_status` 202 and the accepted body.

No job lock is taken. The previous versions, the previous objects, collection memberships and the
search pointer are never written.

### Request hash and key scope

`request_hash` is SHA-256 of canonical JSON (`sort_keys`, compact separators, `ensure_ascii=False`)
over `{scope, expected_current_version_id, source_client, file{sha256, size_bytes, mime_type,
filename}}`. `scope` is `POST /v1/documents/{document_id}/versions`, so the target document is part
of the idempotency binding: the same key on two documents is two operations. Identity is not hashed.

### Concurrency outcomes

- Two appends with the same expected pointer and different keys: both reserve and both write
  objects. The first to take the document lock commits version N+1. The second reads the new
  current pointer under the lock and receives `VERSION_CONFLICT` 409. Its reservation is released.
  **Its object remains** in storage for reconciliation (MVP-029). No metadata refers to it.
- A stale expected pointer alone: same as above, 409, the object remains, no rows are written.
- A retry of a committed request: returns the stored 202 with the same IDs. The store is not called.
  Access is re-checked, so a document that is no longer writable or is archived returns 404.
- Duplicate content (same SHA-256) with a new key: a new version with a new object key, as allowed.

### Fencing and failures

A failure after reservation releases it (compare-and-set on the token), as in ADR 004. A fence loss
never releases the new owner's lease. A failure inside step 4 rolls back the whole transaction and
leaves the operation `IN_PROGRESS` with its object, so a retry with the same key reuses the same
version ID and object key.

## Deviations and settled ambiguities

1. **`VERSION_CONFLICT` detail is generic.** It does not name the current or expected version.
2. **ARCHIVED documents are not writable.** A committed replay on an archived document returns 404
   (not 202), because the replay re-checks write access and archived rows are not writable.
3. **Uniform 404.** A missing document, another tenant's document, a document the caller cannot
   write and an archived document all return the same `DOCUMENT_NOT_FOUND` body.
4. **The expected version is not evaluated in the pre-check.** A stale precondition never blocks an
   idempotent replay and never makes a missing or foreign document reveal itself differently.
5. **Lease margin and hooks** are injectable, as in ADR 004, for deterministic tests.
6. **`UploadProtocol` is a refactor of 012 code.** Public names, error codes, the 202 body, and the
   fence and release semantics are unchanged. The 012 tests run unmodified. The only edit to an
   existing test is the route-move in `tests/unit/test_upload_receiver.py` (see deviation 7).
7. **Test-route ordering.** `create_app` now registers the real append route. The MVP-011 receiver
   test app registers its own versions route at the end, so it must be moved to the front, as its
   documents route already is.
8. **One engine per container.** `ServiceContainer` owns one backend (engine, sessionmaker, S3
   store), built once on first use and shared by `documents()` and `versions()`. A failed service
   construction disposes the engine only if no service was built from it. `close()` disposes it, and
   the app's lifespan shutdown calls `close()`. Two containers never share a pool.

## Consequences

- The initial upload and the append share one reservation and fence implementation, so a future
  fix (for example reconciliation) applies to both.
- An append never changes an existing version, its object, a membership or the search pointer.
  The index job for the new version is queued like the initial one. Until it publishes, the
  document keeps serving its previous searchable version.
- Losers of a race leave one unreferenced object per conflict. This is bounded by the number of
  concurrent conflicting requests and is reconciled later.
