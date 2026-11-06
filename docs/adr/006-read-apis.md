# ADR 006: Authorized read APIs and original download (MVP-014)

Status: accepted for MVP-014. Date: 2026-11-05.

## Context

Plan 7.1 requires `GET /v1/documents`, `GET /v1/documents/{id}`, `GET /v1/documents/{id}/versions`
and `GET /v1/documents/{id}/versions/{vid}/content`. Plan 7.2 fixes cursor lists (limit 1..100,
default 20, opaque cursor, no global counts). Plan 8.4 and MVP-009 require the read policy in SQL.

## Decision

- **Policy in SQL only.** Every read uses `dkms.adapters.db.scope` predicates (tenant AND (owner OR
  TENANT OR same-tenant admin)). The history and download queries join the document under the same
  predicate, and a version must belong to the path document and tenant. Nothing is filtered in Python.
- **Uniform 404.** Missing, other-tenant, unreadable and forged document/version pairs all return
  `DOCUMENT_NOT_FOUND` with one detail string (`Document not found.`, the same text as `require_found`).
- **Archived documents.** The list shows ACTIVE documents only. `GET /{id}`, history and content
  still serve an ARCHIVED document to a caller who can read it. The MVP-009 default
  (`get_readable_document_stmt` without a status filter) is kept.
- **Collection filter.** Up to 20 IDs, OR semantics through `EXISTS` on `collection_documents`.
  Every ID must be manageable by the caller (`collection_owner_predicate`) before any document is
  read: missing or unmanageable IDs give `404 COLLECTION_NOT_FOUND`; an archived one gives
  `409 COLLECTION_ARCHIVED`. Collection membership does not grant document access.
- **Keyset cursors.** Documents: `(created_at DESC, id DESC)`. Versions: `(version_number DESC,
  id DESC)`. Keyset conditions are OR-expanded so equal timestamps are never skipped. The route
  decodes and validates the cursor kind on every call. A cursor of the other kind, or a tampered
  one, is `422 VALIDATION_ERROR`.
- **List items.** `DocumentDetailView` (DocumentView plus `references`) carries the processing
  summary of the current version (`current_version_index_status`, `active_job_status`).
  `VersionHistoryView` adds `source_client`, `created_by`, `is_current` and `is_search`. Neither
  exposes object keys, storage fields or error internals beyond the existing `error_summary`.
- **Download sequence.** (1) Authorize in one READ ONLY transaction; a denial writes an
  `ACCESS_DENIED` audit row (requested IDs only, metadata `{action: download}`) and returns the
  404. (2) HEAD the object (no handle) and compare its size and SHA-256 metadata with the version
  row. This is the authoritative pre-header gate. (3) Write `VERSION_DOWNLOADED`/`SUCCESS` in its
  own transaction, before the response is returned. If that write fails, nothing is streamed (fail
  closed). (4) The body generator opens the object lazily on first iteration and streams 64 KiB
  chunks. A response that is never iterated never opens an object handle.
- **Integrity is detection after headers, not prevention.** The gates are the HEAD check before
  headers, and the byte count while streaming: fewer bytes than the recorded size cut the response.
  A SHA-256 mismatch found only at the end of the body is detected, audited and logged, but the
  bytes are already sent, so it cannot be signalled to the client. The response is not cut in that
  case. Same-length corruption that appears after the HEAD check is therefore detected, not prevented.
- **Streaming errors.** Any `Exception` raised while reading or opening the object (OSError, SDK and
  transport errors, `StorageError`, anything else) writes `DOWNLOAD_FAILED`, logs at ERROR, and is
  re-raised so the response is cut. `GeneratorExit` and `CancelledError` are BaseExceptions and
  propagate after the handle is closed. A failure to open the object after the response has started
  also cuts the response: it cannot become a 500.
- **Failure audit.** `DOWNLOAD_FAILED`/`FAILURE` with metadata `{action, reason}`. Reason is one of
  `object_missing`, `object_invalid`, `storage_unavailable`, `truncated`, `stream_error`. The audit
  write never raises into the response path. Logs carry the version ID and the reason only, never a
  key or URL.
- **Headers.** `Content-Type` from the stored MIME type, `Content-Length` = stored size,
  `Content-Disposition` from `content_disposition_attachment` (fallback `attachment; filename="download"`),
  `ETag: "<sha256>"`, `X-Content-Type-Options: nosniff`, `Cache-Control: private, no-store`.
- **Client disconnect.** The body is read through an async adapter that reads each chunk in a thread
  under a shield, then closes the sync generator in `finally`, which closes the object handle.
  Starlette does not call `aclose` on disconnect, so the final close happens when the adapter is
  finalized. In CPython that is prompt once the response is dropped.

## Consequences

- A download costs two object-store requests (HEAD, then GET). The HEAD is the pre-header
  check, so a corrupt or missing object never produces a 200 with an empty body.
- `GET /v1/documents/{id}/versions` shares its path with the MVP-013 POST route. The existing
  OpenAPI assertion `test_append_route_accepts_post_only` (tests/unit/test_version_service_units.py)
  expects only `post` on that path and now fails. Its update needs driver approval, because MVP-013
  tests are out of scope for this issue.
- NOTE: probing denied downloads writes one `ACCESS_DENIED` row per request. Audit write
  amplification is accepted for MVP. Rate limiting of such probes belongs to the gateway (MVP-032).
- No ETag or conditional GET for lists. Content ETags are the SHA-256 of the immutable original.
