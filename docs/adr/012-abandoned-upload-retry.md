# ADR 012: ABANDONED upload keys are terminal (MVP-029a)

Status: proposed (MVP-029a). Date: 2026-11-08. Amends ADR 004 (reservation decisions) and ADR 005
(step 1). Contract change: new `ErrorCode` `UPLOAD_KEY_ABANDONED`.

## Context

ADR 004 let a request take over an `ABANDONED` reservation, reusing its allocated IDs and object
key, the same way it takes over an expired `IN_PROGRESS` lease. ADR 005 repeats that for version
append. The backlog (MVP-029, section 8.1 step 2) changes this. The reconciliation sweep (MVP-029b)
will atomically mark an expired, unreferenced `IN_PROGRESS` reservation `ABANDONED`, so the final
commit of a late uploader cannot race it. Once that status exists, a silent takeover would revive
the key on the sweep's terms: the sweep may already have deleted the object at the reserved key,
and a takeover would then publish a version that points at a missing original.

A typed conflict is required. A client that retries after an abandonment must learn that the key
is spent, not that it should wait.

## Decision

1. **Terminal for the key.** A row with `status = ABANDONED` for the tuple `(tenant_id,
   actor_user_id, endpoint_scope, idempotency_key)` is never taken over and never committed.
   `UploadProtocol.reserve()` raises `UPLOAD_KEY_ABANDONED` 409. The late uploader's `fence()` raises
   the same code (as `FenceLost`, so it never releases the row).
2. **Shape.** `ErrorCode.UPLOAD_KEY_ABANDONED`, `application/problem+json`, status 409, detail
   "This Idempotency-Key belongs to an abandoned upload and cannot be reused. Use a new
   Idempotency-Key." **No `Retry-After` header**, because retrying the same key cannot succeed. The
   shape is otherwise the same as `UPLOAD_IN_PROGRESS`.
3. **The client uses a new key.** The server does not re-allocate for an abandoned key. A new key
   runs the normal path with its own document or version IDs and object key. For a create, that is
   a new document. For an append, it is the next version under the document row lock, which still
   requires the expected current version.
4. **No silent re-allocation.** The abandoned row keeps its allocated document ID, version ID and
   object key (required by the table's uniqueness and by the sweep's proof that a key is unreferenced).
   Those IDs are never given to another request, so an abandoned original is never written again.
5. **Reconciliation writes ABANDONED.** Only MVP-029b writes this status: from `IN_PROGRESS` with a
   lease expired beyond the grace period, under `SELECT ... FOR UPDATE` on the operation row, in the
   same transaction as its `UPLOAD_ABANDONED` audit row. Committed rows are never abandoned, and the
   row is retained (no DELETE). The schema already allows the value (migration 0001 check), so no
   migration is needed.
6. **Unchanged.** Expired `IN_PROGRESS` takeover (same IDs, same key, same object) and the `COMMITTED`
   replay keep their ADR 004 and 005 behaviour. A live lease is still `UPLOAD_IN_PROGRESS` with
   `Retry-After`.

### Ordering against other errors

For a request whose key already has a row, the checks run in this order (also in
`docs/contracts.md`, "Upload error codes and abandoned keys"):

1. **Request hash differs: `IDEMPOTENCY_KEY_REUSED` wins.** The hash check runs first in both
   pre-checks, and again in `reserve()` before any status branch. A different request under an
   abandoned key is therefore reported as reused, not abandoned. This keeps ADR 004's rule that the
   key is decided before any collection or version precondition is evaluated.
2. **`COMMITTED` replay.** It is not affected by abandonment, because a row is in one status only.
3. **Pre-checks for non-replays.** Collections (create) and document writability and
   `expected_current_version_id` (append) run before reservation, as in ADR 004 and 005. They can
   return `COLLECTION_NOT_FOUND`, `COLLECTION_ARCHIVED`, `DOCUMENT_NOT_FOUND` or `VERSION_CONFLICT`
   for a retry of an abandoned key. These errors write nothing, and the key remains ABANDONED.
4. **`UPLOAD_KEY_ABANDONED`** from `reserve()`, or from the fence of a late request.
5. **Live `IN_PROGRESS` lease:** `UPLOAD_IN_PROGRESS` with `Retry-After`.
6. **Expired `IN_PROGRESS` lease or no row:** takeover or new reservation.

The check runs before the lease check. An ABANDONED row has no meaningful lease, so the two orders
cannot both apply to one row.

## Consequences

- A client whose original request never committed and whose key is abandoned must upload again with
  a new key. Nothing duplicates: the abandoned request committed no document, version or job.
- The abandoned object stays in storage until the sweep removes it (MVP-029b). It is never returned
  to a client, because no version points to it.
- Clients that send a fresh key on a 409 `UPLOAD_KEY_ABANDONED` must reload the document for an
  append. Step 3 can already have changed the expected version.
- The sweep's `--limit` applies per phase (ABANDONED, then IN_PROGRESS), so settled ABANDONED rows
  cannot starve expired IN_PROGRESS rows; they still cost one object check per run until a retirement
  marker exists (not part of this change).
- The contract snapshot (`problem_details.json`) and `tests/contract/test_error_codes_contract.py`
  change, as they did for ADR 004 `STORAGE_UNAVAILABLE`.

## Alternatives rejected

- **Silent takeover with the same IDs after abandonment.** Rejected: the sweep may have deleted the
  object, so the takeover would publish a version whose original is gone.
- **Silent re-allocation of document and version IDs under the same key.** Rejected: one key would
  then map to several allocations over time, and audit rows and object keys could no longer be
  correlated with one request.
- **`UPLOAD_IN_PROGRESS` with a short `Retry-After`.** Rejected: it tells the client to wait for a
  state that cannot change, so retries never converge.

## Tests

- Integration (`tests/integration/test_upload_abandoned_key.py`): both POST routes return 409
  `UPLOAD_KEY_ABANDONED` with no `Retry-After`, write nothing and put no object. The row is kept. A
  different request under the key is `IDEMPOTENCY_KEY_REUSED`. A new key still succeeds.
- Contract: `ErrorCode` set, status 409, and the `problem_details` snapshot.
- Sweep behaviour (MVP-029b) is tested with that issue.
