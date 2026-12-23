# DKMS HTTP API (Stage 1 MVP)

This page describes endpoints as they are implemented. The full matrix and rules are in
`docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md` section 7. Shared contracts are in
`docs/contracts.md`.

## Conventions

- Base path `/v1`. JSON is snake_case. Timestamps are ISO-8601 UTC. IDs are UUID strings.
- Identity comes from trusted headers set by the gateway: `X-User-Id` and `X-Tenant-Id` (required),
  `X-User-Roles` (optional). Missing or invalid identity is 401 `UNAUTHENTICATED`.
- Errors are `application/problem+json` with `type, title, status, detail, code, request_id`. The
  `X-Request-ID` response header carries the same `request_id`. Details never include tracebacks,
  SQL, object keys or submitted values.
- Every JSON response under `/v1` (success or error) carries `Cache-Control: private, no-store`
  (S11-016c). Clients should not cache these bodies. The original download has the same header.

## POST /v1/documents

Accepts the original file and its metadata. Stores the original and writes the document, version 1,
memberships and the indexing job in one transaction. No parsing or embedding happens in the request;
the worker picks up the job later.

Request: `multipart/form-data` with exactly two parts.

| Part | Content |
|---|---|
| `file` | The document. The part needs a `filename`. Types: `.txt`, `.md`, `.pdf`, `.docx`. |
| `metadata` | JSON object (form field) with `title`, `language` (`en`, `es`, `und`) and optional `description`, `doc_type`, `visibility` (`PRIVATE` by default, or `TENANT`), `valid_from` and `valid_to` (ISO dates `YYYY-MM-DD`, S11-015c), `metadata`, `references`, `collection_ids` (up to 20), `source_client`. |

Required header: `Idempotency-Key` (1 to 128 printable ASCII characters, no spaces). Use one key per
logical upload. A retry with the same key and the same request returns the original result.

Optional header: `Content-Digest` (RFC 9530, `sha-256` member only; other algorithms are ignored) is the
digest of the whole request body. A fresh request whose body does not match it gets `422 VALIDATION_ERROR`
and nothing is stored. A replay whose digest differs from the stored body digest gets
`409 IDEMPOTENCY_KEY_REUSED`. A malformed `sha-256` value is `422 VALIDATION_ERROR`. A rebuilt multipart
body (another boundary) has another digest: resend the same bytes or omit the header (`docs/contracts.md`,
S11-013c). The replay window is `DKMS_IDEMPOTENCY_TTL_HOURS` (default 48). After it, the same key starts a
new upload and does not replay the first result.

Responses:

- `202 Accepted`: body `{document_id, version_id, version_number: 1, job_id, index_status: "QUEUED",
  links: {document, processing}}`, header `Location: /v1/documents/{document_id}`. A replay also
  sends `Idempotent-Replayed: true`.
- `401`: identity missing or invalid.
- `404 COLLECTION_NOT_FOUND`: a listed collection is missing, belongs to someone else, or is not
  manageable. The response is the same in all these cases, and nothing is written.
- `409 IDEMPOTENCY_KEY_REUSED`: the key was used with a different request.
- `409 UPLOAD_IN_PROGRESS`: another request with the same key is still running. Retry after the
  `Retry-After` seconds.
- `409 UPLOAD_KEY_ABANDONED`: the key belongs to an upload that was abandoned by reconciliation.
  No `Retry-After`: retrying with the same key never succeeds. Use a new `Idempotency-Key`. Nothing is
  written for the abandoned key, and no document or version IDs from it are reused.
- `403 HTTP_ERROR`: `metadata.visibility` is `TENANT` and the sharing gate refuses it
  (`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`). Refused before anything is reserved: nothing is written.
- `409 COLLECTION_ARCHIVED`: a listed collection is archived.
- `413 UPLOAD_LIMIT_EXCEEDED`: file, metadata or body is over its limit.
- `415 UNSUPPORTED_FILE_TYPE`: body is not multipart, or the file type is not supported.
- `422 VALIDATION_ERROR`: missing or invalid key, malformed multipart or metadata, or a client-set
  server-owned field (`tenant_id`, `owner_user_id`, `current_version_id`, `parent_id`,
  `object_key`, ...).
- `422 INVALID_DOCUMENT`: the file content is not a valid document of its type.
- `503 STORAGE_UNAVAILABLE`: the original could not be stored. Nothing was written. Retry with the
  same key.

Example:

```bash
curl -sS -X POST http://localhost:8000/v1/documents \
  -H 'X-User-Id: user-alice' -H 'X-Tenant-Id: tenant-a' \
  -H 'Idempotency-Key: permit-guide-2026-11-05-01' \
  -F 'file=@guide.txt;type=text/plain' \
  -F 'metadata={"title":"Building permit procedure","language":"es"};type=application/json'
```

## POST /v1/documents/{document_id}/versions

Appends one immutable version to a document. The original is stored, a new version is created and
made the current upload pointer, and an indexing job is queued. Existing versions, their files,
memberships and the document's search version are not changed, so the document keeps serving its
previous searchable version until the new one is indexed.

Request: `multipart/form-data` with exactly two parts.

| Part | Content |
|---|---|
| `file` | The new document. Types: `.txt`, `.md`, `.pdf`, `.docx`. |
| `metadata` | JSON object (form field) with `expected_current_version_id` (required UUID: the version that must be current) and optional `source_client`. Any other field is rejected. |

Required header: `Idempotency-Key` (1 to 128 printable ASCII characters, no spaces). A retry with the
same key, document and body returns the original result, even if the expected version is no longer
current.

Responses:

- `202 Accepted`: body `{document_id, version_id, version_number, job_id, index_status: "QUEUED",
  links: {document, processing}}`, header `Location: /v1/documents/{document_id}`. A replay also sends
  `Idempotent-Replayed: true`.
- `401`: identity missing or invalid.
- `404 DOCUMENT_NOT_FOUND`: the document is missing, belongs to another tenant, is not writable by the
  caller (owner or same-tenant admin only), or is archived. The response is the same in all these
  cases, and nothing is written.
- `409 VERSION_CONFLICT`: `expected_current_version_id` is not the current version. Nothing is
  written. Reload the document and retry with its current version and a new key.
- `409 IDEMPOTENCY_KEY_REUSED`: the key was used with a different document, file or metadata.
- `409 UPLOAD_IN_PROGRESS`: another request with the same key is still running. Retry after the
  `Retry-After` seconds.
- `409 UPLOAD_KEY_ABANDONED`: the key belongs to an upload that was abandoned by reconciliation.
  No `Retry-After`: retrying with the same key never succeeds. Use a new `Idempotency-Key`. Nothing is
  written for the abandoned key, and no document or version IDs from it are reused.
- `413 UPLOAD_LIMIT_EXCEEDED`: file, metadata or body is over its limit.
- `415 UNSUPPORTED_FILE_TYPE`: body is not multipart, or the file type is not supported.
- `422 VALIDATION_ERROR`: malformed document ID, missing or invalid key, malformed multipart or
  metadata, a missing or malformed `expected_current_version_id`, or a client-set server-owned field.
- `422 INVALID_DOCUMENT`: the file content is not a valid document of its type.
- `503 STORAGE_UNAVAILABLE`: the original could not be stored. Nothing was written. Retry with the
  same key.

Example:

```bash
curl -sS -X POST http://localhost:8000/v1/documents/$DOC_ID/versions \
  -H 'X-User-Id: user-alice' -H 'X-Tenant-Id: tenant-a' \
  -H 'Idempotency-Key: permit-guide-2026-11-05-02' \
  -F 'file=@guide-v2.txt;type=text/plain' \
  -F 'metadata={"expected_current_version_id":"'$VERSION_ID'"};type=application/json'
```

## GET /v1/documents

Cursor list of documents the caller may read (same tenant and owner, a TENANT document, or a
same-tenant admin). ACTIVE documents only. Newest first, with ties ordered by ID descending.

Query: `limit` (1..100, default 20), `cursor` (opaque, from `next_cursor`), `doc_type`,
`reference_type` and `reference_id` (both or neither), `collection_id` (repeat up to 20 times; a
document matches when it is in any of them), and `valid_on` (S11-015e, ISO `YYYY-MM-DD`, optional): keep the
documents whose legal validity is IN_FORCE or UNKNOWN on that date. Undated documents are kept; EXPIRED and
NOT_YET_IN_FORCE documents are dropped. `valid_on` is off when omitted.

Response: `{"items": [DocumentDetailView], "next_cursor": string | null}`. There are no totals or
counts. `next_cursor` is null on the last page. Each item has the document fields, `references` and
`processing` (`current_version_index_status`, `active_job_status`). List items carry no `currency` block.

- `404 COLLECTION_NOT_FOUND`: a requested collection is missing or not readable by the caller.
- `409 COLLECTION_ARCHIVED`: a requested collection is archived.
- `422 VALIDATION_ERROR`: bad limit, unpaired reference, bad filter, or a malformed or wrong-kind cursor.

## GET /v1/documents/{document_id}

One readable document, archived documents included. Response: `DocumentCurrencyDetailView` (S11-015b): the
`DocumentDetailView` fields plus `currency`, the currency block of the document's current version (see
"Currency block" under `POST /v1/knowledge/search`). The list endpoints do not carry `currency`.
`DocumentDetailView` carries `valid_from` and `valid_to` (ISO dates or `null`, S11-015c).
Query: `as_of` (S11-015e, ISO `YYYY-MM-DD`, optional) is the date the `currency.validity_status` is judged on.
Omitted means today in the tenant time zone (`DKMS_TENANT_TIMEZONE`). An impossible date is `422 VALIDATION_ERROR`.
`404 DOCUMENT_NOT_FOUND` when the document is missing, belongs to another tenant or is not readable.
This response carries no `ETag` header; use the body's `row_revision` for `If-Match` (see below).

## PATCH /v1/documents/{document_id} (S11-011c, validity S11-015c)

Body: any non-empty subset of `visibility` (`"PRIVATE"` | `"TENANT"`), `valid_from` and `valid_to`
(ISO dates `YYYY-MM-DD`, or `null` to clear the date). An empty body is 422; `visibility: null` is 422 (not
clearable); a date that is not `YYYY-MM-DD` is 422; unknown fields are 422. Omitted fields are unchanged.
`If-Match` is required and is the document's strong ETag `"<row_revision>"` (take `row_revision` from the
GET body).

- 422 `VALIDATION_ERROR` when the range is invalid after applying the patch to the stored values: `valid_to`
  before `valid_from` (a body with both dates reversed is refused before the stored values are read). Nothing
  changes and no revision is taken.

- 428 `PRECONDITION_REQUIRED` when `If-Match` is absent. 412 `PRECONDITION_FAILED` when it is malformed
  (`W/`, `*`, unquoted, list, zero) or stale.
- 404 `DOCUMENT_NOT_FOUND` when the document is missing, archived, in another tenant, or not writable by
  you. Only the owner or a same-tenant admin may change visibility; a TENANT reader is refused with 404.
- 403 `HTTP_ERROR` when setting `TENANT` is refused by the sharing gate (`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`).
- 200 with the `DocumentDetailView` and the new `ETag`. A request for the value the document already has
  is a no-op: 200, same `ETag`, no revision bump, no audit row.

The change is visible to other users from the moment it commits. Each real change writes one
`DOCUMENT_VISIBILITY_CHANGED` audit row with `{"old", "new"}` only. A patch that changes the validity dates
writes one `DOCUMENT_VALIDITY_CHANGED` row with `{"old": {"valid_from", "valid_to"}, "new": {...}}` (ISO dates
or null). A patch that changes both writes both rows, in one transaction, with one `row_revision` increment.

## GET /v1/documents/{document_id}/versions

Version history, newest version first (`version_number` DESC, then ID DESC). Same `limit` and
`cursor` rules. Items carry `id`, `document_id`, `version_number`, `sha256`, `size_bytes`,
`mime_type`, `original_filename`, `index_status`, `active_index_generation_id`, `error_code`,
`error_summary`, `created_at`, `source_client`, `created_by`, `is_current` and `is_search`. No object
key is ever returned. A cursor from another list is `422`. `404 DOCUMENT_NOT_FOUND` when the document is not readable.

## GET /v1/documents/{document_id}/versions/{version_id}/content

Streams the original bytes as an attachment. The version must belong to the path document, the
tenant, and the document must be readable. Anything else returns the same
`404 DOCUMENT_NOT_FOUND` body, and a `ACCESS_DENIED` audit row is written.

Headers: `Content-Type` (stored MIME), `Content-Length`, `Content-Disposition: attachment` (ASCII
fallback plus RFC 5987 `filename*`), `ETag: "<sha256>"`, `X-Content-Type-Options: nosniff`,
`Cache-Control: private, no-store`. Downloads do not depend on indexing; an accepted but unindexed
version is served.

- `500 INTERNAL_ERROR`: the stored object is missing or does not match its record. A `DOWNLOAD_FAILED`
  audit row is written. The body has no key or URL.
- `503 STORAGE_UNAVAILABLE`: object storage is unavailable. Retry later.
- If the object fails while the body is streaming, the connection is cut. A client must never accept a
  short body as complete. A content mismatch found only after the last byte is audited but cannot be
  signalled once the bytes have been sent.

## Collections (MVP-015)

Collections are flat, and `PRIVATE` unless set to `TENANT`. Changing one requires the owner or a
same-tenant admin; a `TENANT` collection can be read by the whole tenant. A collection you may not
read or manage returns the same `404 COLLECTION_NOT_FOUND` body as a missing one. Client JSON cannot
set `owner_user_id`, `tenant_id` or `parent_id` (422). Decision record:
`docs/adr/007-collections.md`.

**ETag and preconditions.** A collection's ETag is `"<row_revision>"` (strong). `PATCH` and `DELETE`
require `If-Match` with that value. Absent: `428 PRECONDITION_REQUIRED`. Malformed (weak `W/`, `*`,
unquoted, a list, zero): `412 PRECONDITION_FAILED`. Stale: `412 PRECONDITION_FAILED`.

| Method and path | Behavior |
|---|---|
| `POST /v1/collections` | Body `{name, description?, visibility?, context_type?, context_id?, context_system?}`. `visibility` is `PRIVATE` (default) or `TENANT` (S11-011c). 201 with `Location`, `ETag: "1"`, and the collection. 403 `HTTP_ERROR` when `TENANT` is refused by the sharing gate (`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`). |
| `GET /v1/collections` | Cursor list of ACTIVE collections you can read, newest first. `scope`: `all` (default: yours plus TENANT collections of the tenant), `mine` (yours), or `shared` (TENANT collections owned by others; never their PRIVATE ones). Optional `context_type` and `context_id` (paired), plus `context_system` (needs the pair). `limit` 1..100, default 20. No counts. Archived collections are not listed; fetch them by ID. |
| `GET /v1/collections/{id}` | 200 with the collection (any status) and its `ETag`. |
| `PATCH /v1/collections/{id}` | Body fields `name`, `description`, `visibility`, `context_type`, `context_id`, `context_system`. Omitted means unchanged; `null` clears a nullable field; `name: null` and `visibility: null` are 422. The owner or an admin may change `visibility` (`PRIVATE` or `TENANT`); other users get 404 `COLLECTION_NOT_FOUND`. The merged context pair is validated. 200 with the new `ETag`. A body with no effective change (empty, or values equal to the stored ones) is a no-op: 200, same `ETag`, no revision bump. 403 `HTTP_ERROR` when setting `visibility` to `TENANT` is refused by the sharing gate. 409 `COLLECTION_ARCHIVED` if archived. |
| `DELETE /v1/collections/{id}` | Archive. 204 with the new `ETag`. Already archived at the current revision is 204 with no change. Memberships and documents are kept. A stale `If-Match` is 412 even when archived. |
| `POST /v1/collections/{id}/documents` | Body `{document_id}`. 201 with `{collection_id, document_id, added_at, created: true}` when new, 200 with `created: false` on replay. The collection must be manageable and ACTIVE (409 if archived). The document must be readable by you (owner, admin, or `TENANT` visibility) and ACTIVE, otherwise 404 `DOCUMENT_NOT_FOUND`. |
| `DELETE /v1/collections/{id}/documents/{document_id}` | Idempotent 204. The collection must be manageable (even if archived). An existing membership is always removed, even if the document is no longer readable by you. Only when no membership exists is the document required to be readable (else 404 `DOCUMENT_NOT_FOUND`). |
| `GET /v1/collections/{id}/documents` | Cursor list of member documents you may read (`DocumentDetailView`, with `current_version_id`, `search_version_id` and `processing`), newest first. Hidden members are omitted without a count. Works on archived collections. |

Attach precedence: collection 404, then collection ARCHIVED (409), then document 404.
Patch precedence: collection 404, then `If-Match` (412), then ARCHIVED (409), then context validation (422).

Archived collections refuse new uploads with `collection_ids` (409) and filtering with
`GET /v1/documents?collection_id=` (409). Their membership rows are kept.

## GET /v1/documents/{document_id}/processing (MVP-023a)

Processing status. Response: `ProcessingView`:

- `current_version_id` (upload pointer) and `search_version_id` (searchable pointer), both nullable.
- `versions`: a cursor page of `{version_id, version_number, index_status, active_index_generation_id}`,
  newest version first. Same `limit` (1..100, default 20) and cursor rules as the version history.
- `jobs`: the document's 20 newest jobs, newest first, with `id`, `document_version_id`, `kind`
  (`INDEX_VERSION`, `REINDEX_VERSION`, or `REFRESH_LEXICAL`, queued only by the operator CLI (see `docs/runbooks/refresh-lexical-backfill.md`)),
  `status`, `step`, `attempts`, `max_attempts`,
  `last_error_code`, `last_error_detail` (always `null`), `next_attempt_at` and `updated_at`.

A reindex in flight shows its `LEASED` job next to the `READY` version and its active generation.
A version's `active_index_generation_id` is set only while its generation is READY. Staging and failed
generation IDs never appear. Authorization: the document read predicate. Missing, other-tenant or
unreadable documents return `404 DOCUMENT_NOT_FOUND`, and the denial is audited (`ACCESS_DENIED`).

## POST /v1/documents/{document_id}/versions/{version_id}/reindex (MVP-023b)

Queues one reindex of an existing version with the current pipeline. No new version is created.
Body: JSON `{}` only (any field is `422 VALIDATION_ERROR`). No `Idempotency-Key`. Response
`202 Accepted`, `Location: /v1/documents/{document_id}/processing`, body `ReindexAccepted`:
`{job_id, document_id, version_id, kind: "REINDEX_VERSION", status: "PENDING", links: {processing}}`.

- Authorization: write predicate (owner, or same-tenant `DKMS_ADMIN`). Read-only users (for example a
  `TENANT`-visible document you do not own), other tenants, missing or archived documents, and a
  version that does not belong to the document all return the uniform `404 DOCUMENT_NOT_FOUND`.
- Only one active job (`PENDING`, `LEASED` or `RETRY_WAIT`) may exist per version. A request while one
  is active returns `409 REINDEX_ALREADY_RUNNING`. After a `SUCCEEDED` or `DEAD` job a new request is
  accepted. Two concurrent requests give one `202` and one `409`.
- The version keeps its `index_status`, its active generation and the search pointer while the job
  runs. A failed reindex leaves a READY version READY and searchable (the job is `DEAD` in
  `processing`). A reindex of a historical version never moves the search pointer.
- The response never contains object keys, generation IDs or run keys. Success is audited as
  `REINDEX_REQUESTED`; denied requests are not audited.

## GET /v1/documents/{document_id}/versions/{version_id}/extraction (MVP-023a)

The active READY generation's extraction of one version. Response: `ExtractionView` with
`version_id`, `generation_id`, `extraction_id`, `parser_id`, `parser_version`, `page_count`,
`language_detected`, `created_at` and `blocks`, a cursor page of
`{ordinal, text, section_path, page_start, page_end, source_locator}` in artifact order.

- `limit` is 1..200 (default 50). The cursor is bound to the generation it was issued for. A cursor
  from another generation or from another list is `422 VALIDATION_ERROR`.
- Historical (SUPERSEDED) versions with an active generation are readable.
- `409 INDEX_NOT_READY`: the version has no READY active generation.
- `404 DOCUMENT_NOT_FOUND`: the version is missing, belongs to another document, or is not readable
  (audited as `ACCESS_DENIED`).
- `503 STORAGE_UNAVAILABLE` or `500 INTERNAL_ERROR` when the stored evidence cannot be read. Bodies
  carry no key, bucket or path.

## GET /v1/documents/{document_id}/versions/{version_id}/chunks (MVP-023a)

Cursor page of the active READY generation's chunks, ordered by `ordinal` ascending. `limit` is 1..100
(default 20). Items: `id`, `generation_id`, `ordinal`, `content`, `content_hash`, `page_start`,
`page_end`, `section_path`, `char_start`, `char_end`, `token_count` and `source_locator`. Embeddings
are never returned. The cursor is bound to the generation (see extraction). Errors as for extraction
(`409 INDEX_NOT_READY`, `404 DOCUMENT_NOT_FOUND`, `422 VALIDATION_ERROR`).


## POST /v1/knowledge/search (MVP-027)

Ranked, authorized search over the published index. Keyword, semantic and hybrid share one response
schema. Results reflect the currently published index at query time. The response is a bounded top-k
list: it is not exhaustive and has no total count. `next_cursor` is always `null`.

Request (`application/json`, unknown fields are 422):

| Field | Default | Rule |
|---|---|---|
| `query` | required | 1 to 2000 characters. Never logged. |
| `mode` | `hybrid` | `keyword`, `semantic` or `hybrid` |
| `filters.collection_ids` | omitted | Omitted means no collection filter. An empty array is 422. Up to 20, no repeats. OR across IDs. Each must be an active collection you can read (yours, `TENANT`, or any for an admin), or the whole request is 404. |
| `filters.document_types` | `[]` | Up to 20 exact values |
| `filters.reference_type` / `reference_id` | omitted | Must be given together |
| `filters.version_ids` | `[]` | Only with `version_scope=explicit`, 1 to 20, no repeats |
| `version_scope` | `published` | `published` or `explicit`. Explicit requires `version_ids`. |
| `limit` | `10` | 1 to 50 |
| `as_of` | omitted | S11-015e. ISO `YYYY-MM-DD`. The date every `validity_status` is judged on. Omitted: `filters.valid_on` if given, else today in the tenant time zone (`DKMS_TENANT_TIMEZONE`). Not a filter: results are not hidden by it. |
| `filters.valid_on` | omitted | S11-015e. ISO `YYYY-MM-DD`. Keeps documents IN_FORCE or UNKNOWN on that date; drops EXPIRED and NOT_YET_IN_FORCE before ranking. A filter, so it changes the result set. |

`as_of` and `filters.valid_on` may both be given only when equal. A different pair is `422 VALIDATION_ERROR`. An
impossible date (for example `2026-02-30`) or a timestamp instead of a date is `422`.

Responses:

- `200`: `{query, mode, results, next_cursor: null, stale_result_count, index_note, as_of}`. An empty match is
  `results: []` and `stale_result_count: 0`. `as_of` (S11-015e) is the effective date the statuses were judged on,
  always present (`YYYY-MM-DD`): the request `as_of`, else `filters.valid_on`, else today in the tenant zone.
  Each result has `document_id`, `version_id`, `version_number`, `extraction_id`, `chunk_id`,
  `title`, `snippet` (plain text, at most 600 Unicode characters taken from the chunk),
  `page_start`, `page_end` (PDF pages, 1-based; `null` for TXT, MD and DOCX), `section_path`,
  `source_locator` (block ordinals, plus bounding boxes/OCR/window details when the parser provides them; character offsets are exposed only by the chunks endpoint as `char_start`/`char_end`), `score`,
  `score_type`, `source` and `currency` (S11-015b, below).
- **Currency block (S11-015b).** Every result carries `currency`: `is_latest_version` (true when the hit's version
  is the document's current version), `current_version_number`, `newer_version_status` (present only when the
  hit is not the latest; `QUEUED`, `PROCESSING`, `RETRY_WAIT` or `FAILED`, the processing state of the current
  revision; `FAILED` means the newer revision may never become searchable; the key is absent otherwise),
  `valid_from` and `valid_to` (`YYYY-MM-DD` or `null`).
- **`validity_status` (S11-015e).** Always present, one of `IN_FORCE`, `NOT_YET_IN_FORCE`, `EXPIRED` or `UNKNOWN`,
  judged on the response's `as_of` date. `UNKNOWN` means neither date is recorded (not judged, so it is never
  excluded by `valid_on`). `valid_from` is inclusive and `valid_to` is inclusive: a date equal to `valid_to` is
  still `IN_FORCE`. The status is per document, so every revision of a document carries the same status for one
  date. Results are not re-ranked or hidden by it unless `filters.valid_on` is given.
- **`legally_superseded` (S11-015d).** `true` when a `SUPERSEDES` or `REPEALS` relation targets the hit's document
  and its SOURCE document is readable by you (the same read rule as every document). The key is OMITTED when the
  value would be false: a superseding document you cannot read is indistinguishable from no relation, so the key is
  never sent as `false` or `null`. `AMENDS` and `RELATED` never set it. The flag is a fact of the document, so an
  older hit of a superseded document carries it too.
- `stale_result_count` is the number of results whose `is_latest_version` is false OR whose `legally_superseded` is
  true. A result counts once. Results are not re-ranked or hidden because of these fields.
- `score_type` is `keyword_rank` (keyword), `cosine_similarity` (semantic) or `rrf` (hybrid). Scores are
  not probabilities and are only comparable within one response.
- Keyword and hybrid results rank exact identifier matches (for example `GP 2026/0142`, `gp-2026-0142` and
  `GP20260142` for the same permit number) first (S11-014d). In `keyword` mode the score stays the lexical
  `keyword_rank`, which is 0.0 for a chunk matched only by its identifier, so the scores of such a response
  are not in descending order. Use the order, not the score, to rank results in that mode.
- Accent folding (S11-014c, S11-014d): in keyword and hybrid mode an unaccented query term matches accented
  text in chunks indexed by Stage 1.1 (for example `edificacion` finds `edificación`, and `camion` finds `camión`
  in an `und` chunk). Chunks indexed before S11-014c keep the Stage 1 matching until their version is refreshed
  (`REFRESH_LEXICAL`, see `docs/runbooks/refresh-lexical-backfill.md`).
- Partial identifiers (S11-014d): in keyword and hybrid mode, when a query identifier has no exact match in the
  caller's scope, a stored identifier that starts with it also matches, provided the normalized query identifier
  has at least 5 characters. At most 4 such identifiers are used per query. An exact match is never repeated
  as a partial match.
- `source.document_url` is `/v1/documents/{document_id}`. `source.version_content_url` is
  `/v1/documents/{document_id}/versions/{version_id}/content`. That URL streams the exact original
  bytes (authorized, attachment). It is never a storage URL.
- `401`: identity missing or invalid.
- `404 NOT_FOUND`: a collection or explicit version filter is missing, archived, not readable by you,
  or mixed with a valid one. The body is the same in every case, carries no IDs, and reports
  `detail: "Search scope not found."`.
- `422 VALIDATION_ERROR`: the body or its filters are invalid, or the query text cannot be embedded
  (empty after normalization). The detail is fixed and never echoes the query.
- `503 EMBEDDING_UNAVAILABLE`: `semantic` or `hybrid` could not obtain a valid query embedding (model
  not configured or not loadable, query timeout, profile mismatch, or a provider failure). There is no fallback to another
  mode and no fake vector. `keyword` is unaffected.
- The query embedding runs under a bounded in-flight limit (`DKMS_EMBEDDING_QUERY_MAX_INFLIGHT`, default
  2). When every slot is busy, including slots held by calls that already timed out and are still running,
  a semantic or hybrid request returns this 503 immediately instead of waiting. Retry later. Keyword is not
  affected. A query waits up to `DKMS_EMBEDDING_QUERY_TIMEOUT_SECONDS` (default 10) for the model plus a
  1-second margin before the 503.

Profile change: after the tenant changes its active embedding profile, a READY version built under the
previous profile stays keyword-searchable but is left out of `semantic` results. In `hybrid` mode it is
ranked by its keyword rank only and still reports `rrf`. The response schema is unchanged. Reindex that
version (see `POST /v1/documents/{document_id}/versions/{version_id}/reindex`) to restore its vector results.

Authorization is applied before any candidate is selected: the caller's tenant, document read policy
(owner, `TENANT` visibility or tenant admin), active documents, the searchable version and the
collection membership. Candidates, ranking and hydration of the cited chunks run in one REPEATABLE READ
read transaction. A chunk appears once even when its document is in several selected collections.

Example:

```bash
curl -sS -X POST http://localhost:8000/v1/knowledge/search \
  -H 'X-User-Id: user-alice' -H 'X-Tenant-Id: tenant-a' -H 'Content-Type: application/json' \
  -d '{"query":"requisitos para cercas","mode":"keyword","limit":5}'
```

Query embedding: `semantic` and `hybrid` need the query-side provider. It is built from settings:
`DKMS_EMBEDDING_BACKEND=bge_m3` (the pinned BGE-M3 manifest, loaded on the first semantic query), or
`fake` for local, non-production contract checks only (the labelled deterministic fake). If the manifest
or model is missing, semantic and hybrid return 503 and keyword still works. The model is not loaded
at application start.

## GET /health/live and GET /health/ready (MVP-028c)

Both probes are unauthenticated and outside `/v1`. They take no identity headers. Responses are
`application/json`. Each response carries `X-Request-ID`.

- **`GET /health/live`** always returns `200 {"status":"ok"}` while the process serves HTTP. It does not
  touch the database, object storage or models.
- **`GET /health/ready`** runs three checks concurrently, each bounded by `DKMS_READINESS_TIMEOUT_SECONDS`:

| Check | What it does | Values |
|---|---|---|
| `db` | `SELECT 1` through the API engine | `ok`, `timeout`, `unavailable` |
| `storage` | bucket HEAD through the object-store port | `ok`, `timeout`, `unavailable` |
| `models` | pinned embedding files present with pinned sizes (no hashing, no load, no network); with the embedder service, its identity call | `ok`, `missing`, `unavailable`, `timeout`, `disabled` |

`disabled` appears for `models` only, when `DKMS_SEARCH_SEMANTIC_ENABLED=false` or the fake embedding backend
is used. It does not fail readiness.

Responses:

- With `DKMS_EMBEDDING_BACKEND=http` (ADR 019) the `models` result is reported but never fails readiness:
  only `semantic` and `hybrid` search need the service.
- `200` when every required check is `ok` or `disabled`: `{"status":"ok","checks":{"db":"ok","storage":"ok","models":"ok"}}`
- `503` otherwise: `{"status":"unavailable","checks":{"db":"unavailable","storage":"ok","models":"ok"}}`

Bodies contain only the status and the check values. They never include exception text, DSNs, endpoints,
bucket names, object keys or filesystem paths. The OpenAPI snapshot is
`tests/contract/snapshots/health_ready_operation.json`.

Keyword-only mode: with `DKMS_SEARCH_SEMANTIC_ENABLED=false`, `POST /v1/knowledge/search` answers
`keyword` with 200, and `semantic` and `hybrid` with 503 `EMBEDDING_UNAVAILABLE`. There is no fallback to
keyword results.

## Validity dates and document relations (S11-015c, ADR-014 addendum)

**Validity dates.** `valid_from` and `valid_to` describe the instrument the document represents (entry into
force, repeal), not its file revision. They are optional and mutable. On upload they are optional metadata
fields (see `metadata` above), and a range with `valid_to` before `valid_from` is 422 `VALIDATION_ERROR` with
nothing created. On `PATCH /v1/documents/{id}` they follow the rules above. `GET` returns them on
`DocumentDetailView` and in the `currency` block.

**Relations.** `GET`, `POST` and `DELETE` on `/v1/documents/{document_id}/relations`. A relation is directed
and typed: `relation_type` is `SUPERSEDES`, `AMENDS`, `REPEALS` or `RELATED`. Relations never grant access.

- `GET /v1/documents/{document_id}/relations`: `200` with `{"items": [...]}`. Each item is
  `{document_id, direction, relation_type, effective_date, created_at}`. `document_id` is the OTHER end.
  `direction` is `OUTGOING` (the path document is the source) or `INCOMING`. The list returns a relation only
  when its other end is readable by the caller, in both directions, so a hidden end adds no item and no count.
  It needs read on the path document; otherwise `404 DOCUMENT_NOT_FOUND`. No pagination: the list holds every
  visible relation of the document.
- `POST /v1/documents/{document_id}/relations`: body `{target_document_id, relation_type, effective_date?}`
  (`effective_date` is `YYYY-MM-DD` or null). No `If-Match`. `201` with the new relation as `OUTGOING`.
  The path document must be writable by you (owner or same-tenant admin, ACTIVE) AND the target readable by you.
  Any failure is `404 DOCUMENT_NOT_FOUND` (the same body whether the target is missing, in another tenant,
  or unreadable). `422 VALIDATION_ERROR` for a self relation (`target_document_id` equal to the path document) or
  a malformed body. `409` with code `HTTP_ERROR` when the same `(source, target, relation_type)` exists (no new
  error code is added, as with the S11-011c 403).
- `DELETE /v1/documents/{document_id}/relations?target_document_id=...&relation_type=...`: the identifiers are
  query parameters (no existing DELETE carries a body, and the path is fixed by the design). `204` when removed.
  The same write-on-source and read-on-target rule applies (`404 DOCUMENT_NOT_FOUND`). `404 NOT_FOUND` when the
  source and target are accessible but no such relation exists. Both query parameters are required (422 otherwise).
- Relation writes do not change the document's `row_revision` or ETag.
- Audit: `DOCUMENT_RELATION_ADDED` and `DOCUMENT_RELATION_REMOVED` (`document_id` is the source), metadata
  `{"target_document_id": "<uuid>", "relation_type": "<type>"}` only. No read of a relation list is audited.
