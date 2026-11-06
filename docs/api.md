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

## POST /v1/documents

Accepts the original file and its metadata. Stores the original and writes the document, version 1,
memberships and the indexing job in one transaction. No parsing or embedding happens in the request;
the worker picks up the job later.

Request: `multipart/form-data` with exactly two parts.

| Part | Content |
|---|---|
| `file` | The document. The part needs a `filename`. Types: `.txt`, `.md`, `.pdf`, `.docx`. |
| `metadata` | JSON object (form field) with `title`, `language` (`en`, `es`, `und`) and optional `description`, `doc_type`, `visibility` (`PRIVATE` by default, or `TENANT`), `metadata`, `references`, `collection_ids` (up to 20), `source_client`. |

Required header: `Idempotency-Key` (1 to 128 printable ASCII characters, no spaces). Use one key per
logical upload. A retry with the same key and the same request returns the original result.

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
