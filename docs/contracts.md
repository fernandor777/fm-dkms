# DKMS shared contracts (MVP-005)

Index of the typed contracts that implement backlog sections 5-8
(`docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md`). The plan remains the
authority; this file records where each contract lives and every narrow deviation or
ambiguity found while freezing it. Enforced by `tests/contract/`.

Rules that apply to all layers: `dkms.domain` and `dkms.ports` import neither FastAPI,
Pydantic, SQLAlchemy, boto3 nor adapter/API modules (`test_import_isolation.py`). Protocol
bodies are `...` only. Error codes are the existing `ErrorCode` in `dkms/api/errors.py`
and are not duplicated.

## Domain (`src/dkms/domain/`)

| Type / helper | Module | Plan |
|---|---|---|
| `JsonScalar`, `JsonValue`, `ValidationError` (plain exception) | `domain/__init__.py` | 6 (JsonValue), 7.2 |
| `IdentityContext`, `Role` (`DKMS_ADMIN`), `parse_roles`, `HEADER_USER_ID`, `HEADER_TENANT_ID`, `HEADER_USER_ROLES` | `domain/identity.py` | 2, 5.1, 6 |
| `DocumentVisibility`, `DocumentLifecycleStatus`, `Language`, `UploadOperationStatus` | `domain/documents.py` | 5.1, 5.3 |
| `ExternalReference`, `CreateDocumentCommand`, `NewVersionCommand`, `ValidatedUpload`, `UploadAccepted` | `domain/documents.py` | 6, 8.1 |
| `ProcessingSummary`, `DocumentView`, `VersionView`, `JobView` | `domain/documents.py` | 5.1, 7.1 |
| `DocumentPatchCommand` (`present` names the fields a PATCH carried), `PATCHABLE_DOCUMENT_FIELDS` (S11-015c) | `domain/documents.py` | 6.3 |
| `validate_validity_range(valid_from, valid_to)` (S11-015c) | `domain/validity.py` | 5.2 |
| `RelationType`, `RelationDirection`, `validate_relation_ends` (S11-015c) | `domain/relations.py` | 5.2, 6.2 |
| `validate_create_document`, `validate_new_version`, `validate_metadata`, `validate_external_reference` | `domain/documents.py` | 5.1, 7.2 |
| `CollectionStatus`, `CollectionVisibility`, `CreateCollectionCommand`, `PatchCollectionCommand`, `CollectionView`, `MembershipResult` | `domain/collections.py` | 5.1, 6, 7.1 |
| `validate_context`, `validate_create_collection`, `validate_patch_collection` | `domain/collections.py` | 5.1, 6 |
| `JobStatus`, `JobKind`, `JobLease` | `domain/jobs.py` | 5.1, 5.3, 6, 8.2 |
| `VersionIndexStatus`, `GenerationStatus` (shared by extractions), `PARSER_ARTIFACT_SCHEMA_VERSION = 1` | `domain/indexing.py` | 5.1-5.3, 8.3 |
| `ExtractedBlock`, `ParsedDocument`, `IndexedChunk`, `GenerationReceipt`, `PublicationResult` | `domain/indexing.py` | 6, 8.3 |
| `SearchMode`, `VersionScope`, `ScoreType`, `SearchFilters`, `SearchCommand`, `Candidate`, `validate_search_command` | `domain/search.py` | 6, 7.3, 8.4 |

## Ports (`src/dkms/ports/`)

| Protocol / type | Module | Plan |
|---|---|---|
| `StoredObject`, `ObjectStore` | `ports/object_store.py` | 6, 8.1 |
| `DocumentParser` | `ports/parser.py` | 6, 8.3 |
| `Chunker` | `ports/chunker.py` | 6, 8.3 |
| `EmbeddingProvider` | `ports/embeddings.py` | 2, 6, 8.3 |
| `SearchRepository` | `ports/repositories.py` | 6, 8.4 |

## API DTOs (`src/dkms/api/schemas/`)

All request/response models derive from `StrictModel` (`extra="forbid"`).

| DTO | Module | Plan |
|---|---|---|
| `ProblemDetails`, `FieldError`, `ErrorCode` (re-exported, not duplicated) | `schemas/common.py` (from `api/errors.py`) | 7.3 |
| `ListQuery` (limit 1..100, default 20; opaque cursor), `Page[T]` (`items`, `next_cursor`) | `schemas/common.py` | 7.2 |
| Cursor codec: `encode_created_cursor`/`decode_created_cursor`, `encode_version_cursor`/`decode_version_cursor` | `schemas/common.py` | 7.2 |
| `CreateDocumentMetadata` (multipart `metadata` JSON), `NewVersionMetadata`, `UploadAccepted`, `UploadLinks`, `DocumentView`, `VersionView`, `DocumentListQuery` | `schemas/documents.py` | 7.1, 7.3 |
| `DocumentVisibilityPatch` (the `PATCH /v1/documents/{id}` body: visibility, valid_from, valid_to; the class name is kept for the OpenAPI component, S11-015c) | `schemas/documents.py` | 6.3 |
| `IsoDate` (ISO `YYYY-MM-DD` text only), `validity_end_not_before_start` (S11-015c) | `schemas/common.py` | 7 |
| `RelationCreate`, `RelationView`, `RelationListView` (S11-015c) | `schemas/relations.py` | 6.2 |
| `CollectionCreate`, `CollectionPatch`, `CollectionView`, `CollectionListQuery`, `AttachDocument` | `schemas/collections.py` | 7.1 |
| `SearchRequest` (API form of `SearchCommand`), `SearchFiltersRequest`, `SearchResult`, `SearchSource`, `SearchResponse` | `schemas/search.py` | 7.3, 8.4 |
| `ProcessingView`, `ProcessingVersionEntry`, `JobView`, `ReindexRequest` (`{}` only) | `schemas/processing.py` | 7.1 |

Snapshots of the key schemas are in `tests/contract/snapshots/*.json`. Regenerate only with
`UPDATE_SNAPSHOTS=1 uv run --frozen pytest tests/contract/test_schema_snapshots.py` and
review the diff.

## Test builders

`tests/factories.py` holds fixed IDs and builders (commands, parsed document, chunk, job
lease, search command). Fixtures `tenant_a_alice`, `tenant_a_bob`, `tenant_b_alice`,
`tenant_a_admin` are in `tests/conftest.py`.

## Deliberate representation choices and deviations

These are narrow and recorded here; none changes a plan decision.

1. **Literal vs enum.** Section 6 signatures use `Literal[...]` for `language`, `visibility`,
   `mode`, `version_scope` and `UploadAccepted.index_status`; they are kept verbatim so
   the signatures match the plan. The StrEnum types are the single runtime vocabulary,
   and `test_domain_contracts.py` asserts the Literal values equal the enum values. API
   DTOs use the enum types (for OpenAPI enums). The Literal-typed fields receive
   `enum.value` in `to_domain()`, which mypy accepts without a cast.
2. **`ExtractionStatus` reuses `GenerationStatus`.** Plan 5.1 gives the identical state set
   (`BUILDING/READY/FAILED`) for both tables.
3. **Job `step` is an opaque label.** The plan does not enumerate step values; the design
   example in section 6.6 uses `"EMBEDDING"` while the pipeline names differ. `JobView.step`
   is nullable text of 1..64 characters. Needs a decision in MVP-008/011.
4. **Create-document defaults.** `language` is required (plan 5.1 gives no default).
   `visibility` defaults to `PRIVATE`; `metadata`, `references`, `collection_ids` default
   to empty.
5. **Length and count bounds not stated per field in the plan** (chosen to match the
   nearest rule): `doc_type` 1..64; `ref_type` 1..64; `ref_id` 1..256 (plan 5.1);
   `relation_kind` 1..64; `source_client` 1..128 (opaque-ID rule); `original_filename`
   1..255 with no path separators; `mime_type` 1..255; `document_types` at most 20 items;
   `version_ids` at most 20. Metadata is limited to 50 top-level keys (plan 5.1) and
   16 KiB of canonical JSON.
6. **Duplicates are rejected**, not deduplicated: `collection_ids` (plan 5.1 membership
   key), `version_ids`, and duplicate `(ref_type, ref_id, relation_kind)` references (PK).
7. **Explicit `null` for `collection_ids` in search** is treated the same as omitted (no
   filter). Only a supplied empty list is 422, as the plan requires.
8. **PATCH semantics.** Omitted leaves the field unchanged. Explicit `null` clears
   `description` and the context fields. `name: null` is 422 (NOT NULL). An empty PATCH
   body is an accepted no-op. A PATCH that changes only one of `context_type`/`context_id`
   is checked against the merged row by the service (not in the DTO), because the DTO
   cannot see stored values. `parent_id`, `visibility`, identity and pointer fields are
   rejected by `extra="forbid"` even when null.
9. **`CollectionView` omits `parent_id`** (always null in Stage 1) and includes
   `owner_user_id` and the constant `visibility`. `DocumentView`/`VersionView` include
   `owner_user_id` and never include `tenant_id`, `object_key` or other storage fields.
   `VersionView.error_summary` must be written sanitized by the service.
10. **`ProcessingView` follows plan 7.1** (both pointers, paginated `versions`, `jobs`) and
    not the shape of the design example in section 6.6.
11. **Cursor format.** `base64url(JSON [tag, ...])`, unpadded, with tag `c` for
    `(created_at, id)` (UTC microseconds) and `v` for `(version_number, id)`. Decoding is
    strict: the value is re-encoded and must match the input byte for byte, so padding,
    alternate encodings, naive timestamps, wrong tags and malformed UUIDs are rejected with
    `ValidationError`. Version numbers are bounded to 1..2147483647 and created-at
    timestamps must be UTC within 2000..2100. Cursors are not signed. A forged canonical cursor only selects a
    position; authorization is applied by the query, not by the cursor.
12. **Pydantic `ValidationError` vs domain `ValidationError`.** Domain validators raise
    `dkms.domain.ValidationError`. Pydantic validators convert it to `ValueError` so the
    request is rejected with 422.
13. **Identity validation on construction.** `IdentityContext` rejects blank, overlong or
    control-character IDs when created, so an invalid trusted header cannot create an
    identity object.
14. **Not created here (later issues).** Service classes (`DocumentService`,
    `VersionService`, `CollectionService`, `JobQueue`, `IndexingService`, `SearchService`),
    concrete repositories, the ORM models and the `EmbeddingProvider`/`Chunker`/parser
    adapters. Only their value types and Protocol shapes are frozen. No stub success
    methods are provided.
15. **Value types placed in the domain.** `ParsedDocument`, `ExtractedBlock`, `IndexedChunk`,
    `GenerationReceipt`, `PublicationResult`, `ValidatedUpload` and `UploadAccepted` are
    domain value types. Plan 6 does not assign them a module; `ports/` imports them.
16. **Parser/artifact `schema_version = 1`** is `PARSER_ARTIFACT_SCHEMA_VERSION`. The plan
    does not give a pipeline schema version, so none is defined here.

## Identity and authorization (MVP-009)

Implemented in `adapters/identity/trusted_headers.py`, `domain/authorization.py`,
`adapters/db/scope.py` and `api/dependencies.py`. Plan sections 2, 7, 8.4.

**Header identity is not an authentication boundary.** `X-User-Id`, `X-Tenant-Id` and
`X-User-Roles` are trusted only because the gateway or reverse proxy in front of the API
authenticates the caller, removes every client-supplied `X-User-*` and `X-Tenant-*` header,
and sets them from the authenticated session. Direct API ingress must be blocked in pilot
deployments. The spoofed-header proxy test is MVP-032.

- `DKMS_AUTH_MODE` has one value, `trusted_headers`. Any other value fails settings
  validation (`Settings` is typed `Literal`), so there is no runtime mode branch.
  If application settings are missing from `app.state`, `get_identity` returns a 500
  `INTERNAL_ERROR` problem.
- `X-User-Id` and `X-Tenant-Id` are required and must each occur exactly once. Names are
  compared case-insensitively on the raw ASGI headers. Duplicates are rejected, including
  differing-case duplicates. Duplicate `X-User-Roles` is also rejected.
- Values are UTF-8, not trimmed. Surrounding whitespace, blank values, control and bidi
  characters, and values over 128 characters are rejected by `validate_opaque_id`.
- `X-User-Roles` is an optional comma-separated list (`A,B` format). The value is split on
  `,` and each token is compared exactly: case-sensitive, with no trimming. Only `DKMS_ADMIN`
  is recognized. Unknown roles grant nothing. A token with surrounding whitespace is an
  unknown role, so `DKMS_ADMIN,foo` is admin, while `foo, DKMS_ADMIN`, `DKMS_ADMIN ` and
  ` DKMS_ADMIN` are not.
- User IDs whose NFKC-casefolded form starts with `system:` (the reserved namespace of
  `SYSTEM_WORKER_USER_ID = "system:worker"`) are never accepted from headers. This also
  catches fullwidth-colon and long-s lookalikes. `system_worker_identity()` is the only way to construct
  the worker identity, and it grants no admin role.
- Any rejection is a generic 401 `UNAUTHENTICATED`. The response never echoes header values.
  The internal reason is logged at WARNING on logger `dkms.api.identity` with the request ID.
  Header values are never logged. The request ID comes from `RequestIdMiddleware`
  (generated when absent or unsafe).

**Policy (pure, `domain/authorization.py`).** Tenant equality is evaluated first, as an outer
AND. Admin means `DKMS_ADMIN` in roles and the same tenant.

| Function | Rule |
|---|---|
| `can_read_document(identity, DocumentFacts)` | same tenant AND (owner OR visibility TENANT OR admin) |
| `can_write_document(identity, DocumentFacts)` | same tenant AND (owner OR admin); TENANT visibility grants no write or append (association needs READ, S11-011b) |
| `can_manage_collection(identity, CollectionFacts)` | same tenant AND (owner OR admin); collections may be PRIVATE or TENANT (TENANT grants read, never manage) |

Collection membership grants no document permission.

**SQL scope (`adapters/db/scope.py`).** The predicates are SQLAlchemy 2.0 expressions with the
structure `tenant_id = :tenant AND (owner = :user OR visibility = 'TENANT' OR <admin>)`.
`<admin>` is `true()` or `false()` from `identity.is_admin`. It is never a SQL column. When
an OR group collapses to one term, SQLAlchemy drops the parentheses, but the tenant comparison
stays a top-level AND term. Helpers take an `IdentityContext` only:
`readable_documents_stmt`, `get_readable_document_stmt`, `get_writable_document_stmt`,
`get_owned_collection_stmt` and `readable_version_stmt`.
Lifecycle options: `readable_documents_stmt` lists ACTIVE documents by default.
`get_readable_document_stmt` returns archived documents unless
`lifecycle_status=ACTIVE` is passed. `get_writable_document_stmt` excludes ARCHIVED
documents unless `include_archived=True` is passed. Lifecycle is a state gate, not part of
the pure policy. The version helper joins the version
to its path document, so a forged document/version pair matches no row.

**Uniform denial (`api/dependencies.py`).** `require_found(row_or_none, code)` accepts
`DOCUMENT_NOT_FOUND` or `COLLECTION_NOT_FOUND`. Missing and inaccessible resources produce
the same 404 status, code and detail, and the detail carries no resource data.

## Object storage (MVP-010)

Implementation: `src/dkms/adapters/storage/` (`s3.py`, `keys.py`, `errors.py`). Port exceptions
`StorageError`, `StorageNotFound`, `StorageUnavailable`, `StorageConflict` are in
`ports/object_store.py`; `StorageIntegrityError` and `StorageObjectError` (subclasses of
`StorageError`) are in `adapters/storage/errors.py`.

- **Keys:** `originals/<sha256(tenant_id)>/<document_id>/<version_id>`, built only by
  `original_object_key`. No raw tenant, filename, subject or collection value appears in a key.
  `object_key_prefix_for_cleanup(tenant_id, document_id=None)` returns a listing prefix.
- **Write (`put_stream`):** the stream is read in 1 MiB chunks into a private spool (8 MiB in
  memory, then disk). Byte count and SHA-256 are verified before any network call; a short, long
  or corrupt stream raises `StorageIntegrityError` and nothing is sent. Upload is one
  `put_object` with `IfNoneMatch="*"`, `ChecksumSHA256`, `Metadata={sha256, size}` and the
  explicit content type. A S3 PUT is atomic, so an interrupted client never leaves a partial object.
  On 412 the existing object is compared by metadata SHA-256 and size: equal is an idempotent
  success, otherwise `StorageConflict` (never overwritten). ETag is never compared with SHA-256.
- **Read (`open_stream`):** context manager yielding a minimal `read(n)`/`close()` object (not a
  full `BinaryIO`); the HTTP body is closed on normal exit, early exit and exception. Reads must be
  bounded (n > 0). Transport failures during reads become `StorageUnavailable`. If the body ends
  before the recorded size, `StorageObjectError` is raised (truncation). Bytes are not hashed on read.
- **`stat`:** size and SHA-256 come from object metadata. Missing object: `StorageNotFound`.
  Object without DKMS metadata or with a size that disagrees: `StorageObjectError`. Size metadata
  must be ASCII digits (Unicode digits count as missing metadata).
- **`iter_objects(prefix, *, older_than)`:** paginated `list_objects_v2` (`list_page_size`,
  default 1000, continuation tokens followed); yields objects with `LastModified < older_than`
  (timezone-aware required). Each yielded object costs one `head_object` (the metadata is needed
  for a complete `StoredObject`); objects deleted between list and head are skipped. Foreign or
  corrupt objects (no valid sha256/size metadata, or size mismatch) are skipped with a WARNING that
  carries only the 12-hex key hash, so one bad object does not abort a sweep. `stat` still raises.
- **`delete`:** idempotent for missing objects; internal cleanup only.
- **Errors:** SDK errors are mapped and sanitized (fixed messages, no endpoint, bucket, key or
  credential text; logs carry only the error code and a 12-hex-character key hash). `NoSuchBucket`,
  throttling, 5xx, 409 `ConditionalRequestConflict`/`OperationAborted` (a retry reaches the 412
  compare path), connect/read timeouts, connection, SSL and socket failures map to retryable
  `StorageUnavailable`. Local botocore errors (`ParamValidationError`, invalid headers, bad DNS
  names, checksum errors) and other client errors (e.g. `AccessDenied`) map to a non-retryable
  `StorageError`.
- **Content type:** `put_stream` accepts 1-255 printable ASCII characters (0x20-0x7E) and raises
  `ValueError` before any network call otherwise (same validation style as the other arguments).
- **Client:** boto3 client created lazily under a lock. `connect_timeout` 5 s, `read_timeout`
  30 s, `retries={"max_attempts": 3, "mode": "standard"}` (botocore counts these as retries:
  4 total attempts). Path-style addressing when `DKMS_S3_ENDPOINT_URL` is set. Static keys are used
  only when both `DKMS_S3_ACCESS_KEY_ID` and `DKMS_S3_SECRET_ACCESS_KEY` are set; otherwise the
  boto3 provider chain applies.
- **Emulator findings (moto 5.2.5, `s3dev`):** `If-None-Match: *` is enforced (412 on second
  put). Metadata round-trips. Moto does NOT validate `ChecksumSHA256`, so the adapter verifies
  the digest itself before upload. Real providers must be checked by the 032 provider smoke test;
  a provider that rejects `If-None-Match` will surface as a non-retryable `StorageError`. There
  is no head-then-put fallback, so the create race window does not exist on the emulator.
- **Limits:** one `put_object` per original (no multipart). The 25 MiB upload cap is enforced by
  the API layer (MVP-011), not here.

## Upload validation (MVP-011)

Scope: `dkms.api.upload` (intake and format checks only; no routes until MVP-012). Nothing here
parses pages, runs OCR or computes embeddings, and nothing touches the database or object storage.

### Limits and body budget

- Body budget per upload route (`POST /v1/documents` and `POST /v1/documents/{document_id}/versions`,
  where `document_id` is a UUID; a trailing slash is the same route; look-alike paths such as
  `/v1/documents/x/versions` or `.../versions/extra` are not upload routes):
  `DKMS_MAX_UPLOAD_BYTES + DKMS_METADATA_MAX_BYTES + DKMS_UPLOAD_MULTIPART_OVERHEAD_BYTES`
  (default 25 MiB + 16 KiB + 64 KiB). The overhead allowance covers multipart boundaries and part
  headers and is configurable.
- `BodyLimitMiddleware` (pure ASGI, installed by `create_app` on the upload routes only) counts bytes
  actually received, so chunked requests without `Content-Length` are bounded too. A declared
  `Content-Length` above the budget is answered 413 before the application runs. Otherwise the first
  chunk that would exceed the budget is not forwarded; the application sees `http.disconnect`, and any
  response it produces afterwards is replaced by the 413 problem response. The body is never buffered.
  Each trip logs one WARNING on logger `dkms.api.upload` with request ID, budget and reason
  (`declared` or `received`) only: no path, headers, filename or body content.
- The receiver enforces the same budget and the per-part caps independently.

### Multipart rules (before 202)

- Content type must be `multipart/form-data` with a boundary (otherwise 415 `UNSUPPORTED_FILE_TYPE`).
- Exactly two parts: `file` (one file part with a `filename`) and `metadata` (a form field). Missing,
  duplicate, unknown or extra parts, nested multipart, a filename on `metadata`, a metadata content type
  other than `application/json` or `text/plain`, disallowed part headers (only `Content-Disposition`
  and `Content-Type`, once each), control characters in header values, non-UTF-8 header values, and
  malformed or truncated bodies are 422 `VALIDATION_ERROR`.
- A body that ends before the closing boundary (or mid-part) is 422 `VALIDATION_ERROR` with detail
  "incomplete multipart body". Completion is tracked through python-multipart's `on_end` callback.
- The file streams into a private `mkdtemp` directory (mode 0700) with a server-generated file name,
  is hashed with SHA-256 while streaming (64 KiB reads), and is removed when the `receive_upload` block
  exits (success, error, client disconnect or cancellation). Client filenames never reach disk.
- File larger than `DKMS_MAX_UPLOAD_BYTES`: 413 `UPLOAD_LIMIT_EXCEEDED`.
- Metadata larger than `DKMS_METADATA_MAX_BYTES`: 413 `UPLOAD_LIMIT_EXCEEDED` (size limit).

### Metadata (before 202)

`parse_metadata_json(raw, model)` accepts a UTF-8 (optional BOM) JSON object with no duplicate keys and
no NaN/Infinity, then validates it through `CreateDocumentMetadata` or `NewVersionMetadata`. Invalid JSON
or non-object input, and schema failures, are 422 `VALIDATION_ERROR`. Server-owned fields (`tenant_id`,
`owner_user_id`, `current_version_id`, `parent_id`, `object_key`, `version_number`, ...) and any unknown key
are rejected because the models forbid extra fields. The detail names only known or reserved field names
and never echoes submitted values.

### Filename

`sanitize_display_filename`: NFC; only the last path component is kept (both `/` and `\` separators, and a
drive prefix is removed); control, format, bidi, surrogate and unassigned characters are removed;
whitespace is collapsed; empty, `.` and `..` results are rejected; names are capped at 255 characters while
keeping a short extension. `content_disposition_attachment` (for MVP-014) emits ASCII-only
`attachment; filename="<fallback>"; filename*=UTF-8''<percent-encoded>` with no CR, LF or unescaped quote.

### Format validation (before 202)

The type is decided from the sanitized extension (allowlist `.txt`, `.md`, `.pdf`, `.docx`) and the content
signature. The declared part Content-Type must be generic (`application/octet-stream` or absent) or match
the extension.

| Input | Outcome |
|---|---|
| Unknown extension; declared type conflicts with extension | 415 `UNSUPPORTED_FILE_TYPE` |
| `.pdf` with a ZIP signature, or `.docx` with a PDF header (real file of another supported type) | 415 `UNSUPPORTED_FILE_TYPE` |
| Empty file; `.pdf` without `%PDF-` header; `.docx` without ZIP signature | 422 `INVALID_DOCUMENT` |
| Text with NUL, invalid UTF-8 (strict; BOM allowed), C0 controls other than TAB/LF/FF/CR, DEL, or C1 controls other than U+0085 (NEL, allowed), or no non-whitespace content | 422 `INVALID_DOCUMENT` |
| Text longer than `DKMS_MAX_EXTRACTED_CHARS` characters | 413 `UPLOAD_LIMIT_EXCEEDED` |
| PDF where `%%EOF` is not the final token (only NUL, TAB, LF, FF, CR or SPACE may follow it, within the last 4 KiB); no `startxref` with an integer offset where 0 < offset < file size in the last 4 KiB; no indirect `/Root N G R` in the first 4 KiB or the last 64 KiB; no `trailer <<` or `/Type /XRef` marker in those windows; an indirect `/Encrypt N G R` reference in the first 4 KiB or the last 64 KiB (best effort; a literal `/Encrypt` in content is not flagged). Structural markers only; xref consistency is not checked here (worker, MVP-018). | 422 `INVALID_DOCUMENT` |
| DOCX: not a ZIP; missing `[Content_Types].xml` or `word/document.xml`; no WordprocessingML content type; more than `DKMS_MAX_DOCX_ENTRIES` entries; absolute, backslash, drive-letter, `..` or control-character entry names; duplicate entries; encrypted entries; declared uncompressed total above `DKMS_MAX_DOCX_UNCOMPRESSED_BYTES`; the whole package above `DKMS_MAX_COMPRESSION_RATIO`; any entry of at least 64 KiB above `DKMS_MAX_COMPRESSION_RATIO`; `vbaProject.bin` or `macroEnabled` content types or a vbaProject relationship; package XML that is not UTF-8 (UTF-16/32 BOMs, NUL, undecodable bytes), contains `<!DOCTYPE` or `<!ENTITY` (case-insensitive), or is not well-formed; `TargetMode="External"` relationships except hyperlinks (any prefix, attribute order or quote style); UNC or drive-absolute internal relationship targets | 422 `INVALID_DOCUMENT` |

Only the small package parts (`[Content_Types].xml` and `.rels`, capped at 1 MiB each) are read. They are
parsed with `xml.etree.ElementTree` after the UTF-8 and DTD/entity checks; relationships are matched by local
name, so namespace prefixes do not matter. Entries are never extracted to disk. The per-entry ratio rule
exempts entries under 64 KiB, so tiny repetitive parts pass; the whole-archive ratio and the total
uncompressed cap still apply to them.

### Success result

`validate_received_upload` returns the domain `ValidatedUpload(local_path, original_filename, mime_type,
size_bytes, sha256)`. `mime_type` is canonical (`text/plain`, `text/markdown`, `application/pdf`,
`application/vnd.openxmlformats-officedocument.wordprocessingml.document`). `local_path` is valid only inside
the `receive_upload` block, so the caller must hand it off (storage, MVP-012) before the block exits.

### Deferred to the worker (after 202; failures become typed FAILED jobs)

- PDF page count (`DKMS_MAX_PDF_PAGES`), PDF parsing, encryption detection without the best-effort marker
  scan, and any password handling. Encrypted PDFs have no password support in Stage 1.
- DOCX document XML well-formedness, body parsing, nested archive contents and embedded object contents.
- OCR, extraction and the extracted-text/chunk limits (`DKMS_MAX_CHUNKS`) that depend on parser output.
- Real format detection by parser (for example a DOCX that passes these API checks but fails parsing).

### Ambiguities resolved here (documented decisions)

- Metadata size and text-length caps are 413 `UPLOAD_LIMIT_EXCEEDED`. Malformed or invalid metadata is 422
  `VALIDATION_ERROR`. Format and structure failures are 422 `INVALID_DOCUMENT`. A non-multipart request body is 415.
- Hyperlink relationships marked `TargetMode="External"` are accepted because they are not fetched; other
  external relationships are rejected.
- Relative relationship targets such as `../customXml/item1.xml` are accepted because they are normal in DOCX.
- A trailing slash on an upload route is treated as the upload route, so it cannot bypass the body cap.
- U+0085 (NEL) is allowed in text content; other C1 controls are rejected.

### Performance note (MVP-012 requirement)

The receiver performs bounded synchronous disk writes and SHA-256 hashing per 64 KiB chunk inside
`receive_upload`. The route handler must stay `async` only for streaming the body. Format validation
(`validate_received_upload`, which reads and parses the ZIP/XML package parts) must run through
`run_in_threadpool`. Do not call it directly on the event loop.

## Initial upload acceptance service (MVP-012a)

Protocol and rationale: `docs/adr/004-upload-acceptance.md`. No HTTP route yet (MVP-012b).

- **Error code added:** `STORAGE_UNAVAILABLE` (503) is in `ErrorCode` and `DEFAULT_STATUS`, the
  error-code contract test and `tests/contract/snapshots/problem_details.json`. This is the only
  API-surface change in this issue.
- **Application errors:** `dkms.application.document_service.UploadError(code, status, detail,
  headers)`. `code` is a plain string equal to an `ErrorCode` value (`IDEMPOTENCY_KEY_REUSED`,
  `UPLOAD_IN_PROGRESS`, `UPLOAD_KEY_ABANDONED`, `COLLECTION_NOT_FOUND`, `COLLECTION_ARCHIVED`,
  `DOCUMENT_NOT_FOUND`, `STORAGE_UNAVAILABLE`, `INTERNAL_ERROR`). The service does not import `dkms.api`, so it imports no
  FastAPI. The route maps `UploadError` to `ProblemError`. Domain `ValidationError` is raised for an
  invalid `Idempotency-Key` (1..128 printable ASCII, no spaces) and invalid commands, and maps to 422.
- **Entry point:** `DocumentService(session_factory, store, settings, *, hooks=None,
  lease_refresh_margin=60s).accept_initial_upload(identity, command, upload, idempotency_key)`
  returns `AcceptedUpload(document_id, version_id, version_number, job_id, index_status,
  replayed, status_code=202)`. The endpoint scope constant is `POST /v1/documents`.
- **Request hash:** SHA-256 of canonical JSON (`sort_keys`, compact separators,
  `ensure_ascii=False`). Covers the body fields, sorted unique references and collection IDs, and the
  file `{sha256, size_bytes, mime_type, filename}`. Identity is not hashed.
- **Pipeline fingerprint:** `dkms.application.pipeline.compute_pipeline_fingerprint(settings)`
  (64 lowercase hex, `schema` 3). Covers the parser backend, the `parsers` block (text
  `id`/`version`; Docling `id`/`version`/`options_hash`), six limits, chunking 512/64, embedding
  model ID, revision, dimension 1024, `preprocessing_hash` and the `lexical` block (S11-014c:
  `version`, `configs` `dkms_es`/`dkms_en`/`dkms_simple`, sorted `identifier_kinds` from
  `DKMS_IDENTIFIER_PATTERNS`, and `pattern_set_fingerprint()`). Parser identity comes from static pins
  only (ADR 010). Model ID comes from `settings.embedding_model_id`.
- **Repositories** (`dkms.adapters.db.repositories`): `UploadOperationRepository`,
  `DocumentRepository`, `CollectionRepository`, `JobRepository`, `AuditRepository`. They take an
  injected `Session`, never commit, and use no f-string SQL. `database_now(session)` reads
  `clock_timestamp()`.
- **Lock order:** `upload_operations` row (`FOR UPDATE`), then `collections` rows
  (`ORDER BY id FOR UPDATE`, IDs sorted by UUID value via `lock_order`), then inserts. No
  `processing_jobs` lock.
- **Preprocessing spec:** `dkms.domain.embedding_spec` (`PREPROCESSING_SPEC`,
  `preprocessing_hash()`), standard library only. `dkms.cli.models` re-exports both with the same
  digest.
- **Document shape:** version 1 `QUEUED`; `row_revision` 2 after the current pointer is set;
  `search_version_id` NULL; job `PENDING` with `run_key` = the upload operation ID.
- **Operation result body:** `result_status` 202 and `result_body` exactly as plan 7.3.

## POST /v1/documents (MVP-012b)

HTTP route for the initial upload (`src/dkms/api/v1/documents.py`). Request and error shapes follow
plan 7.1-7.3 and the 012a service contract above. Endpoint documentation: `docs/api.md`.

- **Request:** `multipart/form-data` with exactly the `file` and `metadata` parts described in the
  Upload section. `Idempotency-Key` header is required (1..128 printable ASCII, no spaces). Missing
  key is 422 `VALIDATION_ERROR`; an invalid key is 422 `VALIDATION_ERROR` before the body is read.
- **Identity:** trusted `X-User-Id` and `X-Tenant-Id` headers (`get_identity`). Missing or invalid is
  401 `UNAUTHENTICATED` before the body is read.
- **Flow:** `receive_upload` streams the body; `validate_received_upload` and
  `DocumentService.accept_initial_upload` run through `run_in_threadpool`, and the receive block stays
  open across the service call so the temp file exists. `parse_metadata_json` validates
  `CreateDocumentMetadata`, so `tenant_id`, `owner_user_id`, version pointers, `parent_id` and
  `object_key` are 422. `visibility` defaults to `PRIVATE`.
- **202 Accepted:** body is exactly `UploadAccepted` (plan 7.3): `document_id`, `version_id`,
  `version_number` (1), `job_id`, `index_status` (`QUEUED`), `links.document`, `links.processing`.
  Header `Location: /v1/documents/{document_id}`. A replay (same tenant, actor, key and request)
  returns the same body and IDs with header `Idempotent-Replayed: true`. The first accepted response
  has no such header.
- **Errors:** `application/problem+json` (`type, title, status, detail, code, request_id`). Service
  errors map from `UploadError` to the same `code` and `status`, with its `headers` (for example
  `Retry-After` on `UPLOAD_IN_PROGRESS`). An `UploadError.code` that is not an `ErrorCode` value
  becomes `INTERNAL_ERROR` 500. Notable cases: `IDEMPOTENCY_KEY_REUSED` 409, `UPLOAD_IN_PROGRESS`
  409 with `Retry-After`, `UPLOAD_KEY_ABANDONED` 409 without `Retry-After` (MVP-029a, ADR 012), `COLLECTION_NOT_FOUND` 404 (same body for missing and not-manageable
  collections), `COLLECTION_ARCHIVED` 409, `STORAGE_UNAVAILABLE` 503 (retry with the same key),
  `UNSUPPORTED_FILE_TYPE` 415, `UPLOAD_LIMIT_EXCEEDED` 413, `INVALID_DOCUMENT` 422.
- **Client disconnect:** the handler returns an empty 499 (no body). Temp files are removed by the
  `receive_upload` block on every path.
- **Application wiring:** `create_app(settings, *, services=None)` stores a `ServiceContainer`
  (`dkms.api.services`) on `app.state.services`. It builds the lazy SQLAlchemy engine (from
  `DKMS_DATABASE_URL`, the runtime role DSN), the `S3ObjectStore` and the `DocumentService` on first
  use only. Missing database or S3 configuration gives a sanitized 500 `INTERNAL_ERROR`. Tests inject
  a ready `DocumentService` through `ServiceContainer(settings, document_service=...)`.
- **OpenAPI:** the route documents 202 (with the `Location` and `Idempotent-Replayed` headers) and
  the 401, 404, 409, 413, 415, 422, 500 and 503 problem responses. Error responses list
  `application/problem+json` and also `application/json` (FastAPI adds the model's default media type).

## Version append service and shared upload protocol (MVP-013)

Protocol and rationale: `docs/adr/005-version-append.md`. Endpoint documentation: `docs/api.md`.

- **Shared protocol:** `dkms.application.upload_protocol` holds `UploadProtocol` (reserve, put,
  refresh, fence, replay, release, and the `run` template), `ReplayAccess` (`READ` or `WRITE`),
  `Reservation`, `FenceLost`, `ServiceHooks`, `AcceptedUpload`, `UploadError`, the `CODE_*` strings,
  `accepted_body(document_id, version_id, version_number, job_id)` and
  `validate_idempotency_key`. `dkms.application.document_service` re-exports the names it used
  before (`UploadError`, `AcceptedUpload`, `ServiceHooks`, `ENDPOINT_SCOPE`, `compute_request_hash`,
  and the `CODE_*` strings), so existing imports keep working.
- **Service entry point:** `dkms.application.version_service.VersionService(session_factory, store,
  settings, *, hooks=None, lease_refresh_margin=60s).append_version(identity, document_id,
  command: NewVersionCommand, upload: ValidatedUpload, idempotency_key) -> AcceptedUpload`.
  `version_number` is the new number. `replayed` and `status_code` (202) follow the initial service.
- **Scope and hash:** `version_endpoint_scope(document_id)` is `POST /v1/documents/{document_id}/versions`.
  `compute_version_request_hash(document_id, command, upload)` hashes `{scope,
  expected_current_version_id, source_client, file{sha256, size_bytes, mime_type, filename}}`.
- **Repository additions (additive):** `DocumentRepository.is_writable` (no lock),
  `lock_writable` (`FOR UPDATE`, write predicate and ACTIVE), `next_version_number` (max + 1).
  No repository commits.
- **Audit action:** `VERSION_APPENDED`, outcome `SUCCESS`, `document_version_id` = the new version,
  metadata `{version_id, version_number, job_id}`, no collection.
- **Error codes:** `VERSION_CONFLICT` (409) is in `ErrorCode` and `DEFAULT_STATUS` since MVP-005.
  No new code is added. The service's `CODE_VERSION_CONFLICT` string equals it.
- **Route:** `POST /v1/documents/{document_id}/versions` in `dkms.api.v1.versions`. Path
  `document_id` must be a UUID (422). `metadata` is parsed as `NewVersionMetadata` before the file is
  validated (`extra='forbid'`, so `owner_user_id`, `tenant_id`, `object_key`, `version_number`,
  `current_version_id`, `document_id` are 422). The body limit middleware covers
  `/v1/documents/{uuid}/versions` (`api.upload.limits.UPLOAD_ROUTE_PATTERNS`).

## Authorized read APIs and original download (MVP-014)

Decision record: `docs/adr/006-read-apis.md`. Endpoint documentation: `docs/api.md`.

- **Service:** `dkms.application.read_service.ReadService(session_factory, store, settings)`.
  Methods: `list_documents(identity, DocumentFilters, after=(created_at, id), limit)`,
  `get_document`, `list_versions(identity, document_id, after=(version_number, id), limit)`
  (None when the document is not readable), `resolve_download`, `verify_original`, `open_original`,
  `record_download_started`, `record_download_failed`, `classify_storage_error`. Results are
  `PageResult[T]` (`items`, `has_more`), `DocumentRecord`, `VersionRecord` and `DownloadTarget`.
  `ReadError(code, status, detail)` carries `COLLECTION_NOT_FOUND` or `COLLECTION_ARCHIVED`. The
  route maps it to problem+json.
- **Container:** `ServiceContainer.reads()` builds the service lazily and shares the backend.
  `read_service=` injects a fake in tests.
- **Repository:** `dkms.adapters.db.repositories.reads.ReadRepository` (no commits). It returns
  `DocumentPageRow`, `VersionPageRow`, and `DocumentVersionRow` for the download. The current-version
  processing summary comes from correlated scalar subqueries.
- **Read transactions:** `SET TRANSACTION READ ONLY` at the start of every metadata read. Audit writes
  are separate short write transactions.
- **Route module:** `dkms.api.v1.reads` (router included by `dkms.api.v1`). Services are called
  through `run_in_threadpool`.
- **Schemas (additive):** `ExternalReferenceView`, `DocumentDetailView(DocumentView)` with
  `references`, `VersionHistoryView(VersionView)` with `source_client`, `created_by`, `is_current`,
  `is_search`. `DocumentListQuery.collection_id` is replaced by `collection_ids` (max 20). That DTO
  was not used before. `DocumentView` and `VersionView` are unchanged, so their snapshots are unchanged.
- **Audit actions:** `ACCESS_DENIED` (outcome `DENIED`, requested document/version IDs, metadata
  `{action: download}`), `VERSION_DOWNLOADED` (outcome `SUCCESS`, metadata `{action: download}`),
  `DOWNLOAD_FAILED` (outcome `FAILURE`, metadata `{action: download, reason}`). `reason` is one of
  `object_missing`, `object_invalid`, `storage_unavailable`, `truncated`, `stream_error`. No collection IDs, titles or keys.
- **Errors:** no new `ErrorCode`. Uses `DOCUMENT_NOT_FOUND`, `COLLECTION_NOT_FOUND`,
  `COLLECTION_ARCHIVED`, `VALIDATION_ERROR`, `UNAUTHENTICATED`, `INTERNAL_ERROR` and `STORAGE_UNAVAILABLE`.
- **Cursor and filter validation:** done in the route on every call (`decode_created_cursor` or
  `decode_version_cursor`, `DocumentListQuery`). Domain validation failures become 422 with the
  codec's fixed message (for example `cursor is invalid`). No input value is echoed.
- **Download guard:** `dkms.api.v1.reads._iter_original(open_stream, target=, on_failure=, classify=)`
  opens the object lazily, hashes and counts while streaming, cuts the response on truncation
  (`DownloadAbortedError`), audits and re-raises on any stream exception, and closes the handle in its
  `with` block. A SHA mismatch found at the end is audited and logged only (detection, not prevention).
  `ReadService.verify_original` (HEAD) is the authoritative pre-header gate.
- **Ambiguities resolved here:** archived documents are readable by ID and history and content, but
  hidden from the list. A failed success-audit write aborts the download (fail closed). A denied-audit
  write failure is logged and does not change the 404.

## Collection lifecycle and membership (MVP-015)

Decision record: `docs/adr/007-collections.md`. Endpoint documentation: `docs/api.md`.

- **Service:** `dkms.application.collection_service.CollectionService(session_factory, hooks=)`.
  Methods: `create`, `update(identity, id, expected_revision=, command=)`,
  `archive(identity, id, expected_revision=)` (returns the revision to use as the ETag),
  `attach` (returns `MembershipRecord`), `detach` (returns whether a row was deleted), `get`,
  `list_collections(identity, status=, context=, after=, limit=)` and
  `list_members(identity, id, after=, limit=)` (returns `PageResult[DocumentRecord]`).
  Failures raise `CollectionError(code, status, detail)`; the route maps it to problem+json.
- **Helpers:** `merged_context(current_triple, PatchCollectionCommand)` validates the merged
  context pair and returns the new triple. Route helpers `format_etag(revision)` and
  `parse_if_match(header)` live in `dkms.api.v1.collections`. `parse_if_match` raises
  `ProblemError` with `PRECONDITION_REQUIRED` (absent) or `PRECONDITION_FAILED` (malformed).
- **Repository:** `dkms.adapters.db.repositories.collections.CollectionLifecycleRepository`:
  `get_managed(lock=)`, `add`, `page`, `lock_document_for_attach` (`FOR SHARE`),
  `insert_membership` (`ON CONFLICT DO NOTHING RETURNING`), `membership_added_at`,
  `delete_membership`. The earlier `CollectionRepository` (upload attachment) is unchanged.
- **Container:** `ServiceContainer.collections()` shares the single backend. `collection_service=`
  injects a fake.
- **Hooks:** `CollectionHooks.on_collection_locked(operation)` is a deliberately inert seam. It is
  called inside the collection row lock in `update`, `archive`, `attach` and `detach`, and only
  tests set it, to hold a transaction at a known point. Production never sets it.
- **Schemas (additive):** `CollectionListQuery.context_system` (requires the pair) and
  `MembershipView(collection_id, document_id, added_at, created)`. The `CollectionCreate`,
  `CollectionPatch` and `CollectionView` snapshots are unchanged.
- **Audit:** `COLLECTION_CREATED`, `COLLECTION_UPDATED`, `COLLECTION_ARCHIVED`,
  `COLLECTION_DOCUMENT_ATTACHED`, `COLLECTION_DOCUMENT_DETACHED` (outcome `SUCCESS`, `collection_id`
  set, `document_id` set for membership actions). Only real transitions are audited.
- **Transactions:** one `Session.begin()` per public method, SQL only, no object IO. Repositories do
  not commit. Reads use the same `SET TRANSACTION READ ONLY` pattern as the read service.
- **Ambiguities resolved here:** archived documents cannot be attached and return 404
  `DOCUMENT_NOT_FOUND`. Member listing works on archived collections. Detach deletes first and
  requires the document to be readable only when no membership row existed (any lifecycle status).
  PATCH changes only fields whose effective value differs from the locked row.

## Worker job queue (MVP-016a)

Service: `dkms.application.job_queue.JobQueue(unit_of_work, *, uniform=random.uniform, refresh_lexical_max_leased=1)` with
`claim(worker_id, *, lease_seconds) -> JobLease | None`, `heartbeat(lease, *, lease_seconds) -> bool`,
`fail(lease, *, code, retryable) -> None` and `reap(*, limit=10) -> int` (MVP-016b). `LeaseLost` is
raised by `fail` for a stale fence.
SQL lives in `dkms.adapters.db.repositories.jobs.JobRepository` (the claim is plan 8.2 verbatim).

- **Transaction ownership (exception to plan 6):** each `JobQueue` method owns exactly one short
  transaction through `UnitOfWork.transaction()`. The repository still never commits or rolls back.
  No object IO, parsing or model call runs inside these transactions.
- **Lock order:** job row first (`FOR UPDATE` in `fail`; the claim locks the candidate row with
  `SKIP LOCKED`), then the version row. The document row is never locked by the queue.
- **Clock:** every lease and retry time uses the PostgreSQL `clock_timestamp()`. Only the jitter
  source is injected. Tests move database time with explicit UPDATEs of `lease_until` and
  `next_attempt_at`, never by sleeping.
- **Fence:** heartbeat and fail match `id`, `tenant_id`, `lease_owner`, `claim_generation`,
  `status = 'LEASED'` and `lease_until > clock_timestamp()`. A stale heartbeat returns `False`.
  A stale fail raises `LeaseLost` and changes nothing.
- **Retry:** `retryable` and `attempts < max_attempts` gives `RETRY_WAIT` with
  `next_attempt_at = clock_timestamp() + uniform(u/2, u)`, `u = min(900, 30 * 4**(attempts-1))`
  seconds (ADR-016). Otherwise the job is
  `DEAD`. The lease fields are cleared in both cases. `last_error_code` is an upper-snake typed code
  (`[A-Z][A-Z0-9_]{0,127}`). `last_error_detail` stays NULL in this issue.
- **Job and version status mapping:**

  | Event | `processing_jobs.status` | `document_versions.index_status` |
  |---|---|---|
  | Upload accepted | `PENDING` | `QUEUED` (MVP-012) |
  | Claim | `LEASED` | `PROCESSING`, only while no READY generation is active |
  | Retryable failure with attempts left | `RETRY_WAIT` | `RETRY_WAIT`, only while no READY generation is active |
  | Terminal failure, or retryable at the cap | `DEAD` | `FAILED`, only while no READY generation is active |
  | Lease expired at the attempt cap (reaper) | `DEAD` | `FAILED`, only while no READY generation is active |

  Stage 1.1 (ADR-014 decision 4): the reaper's dead-letter code is `WORKER_CRASH_LOOP` (constant
  `WORKER_CRASH_LOOP_CODE`). It is written on the job (`last_error_code`), on the `JOB_DEAD` audit
  event (`metadata.code`) and on the version (`error_code`). `LEASE_EXPIRED` is the legacy code of the
  Stage 1 reaper: it stays a recognised value (constant `LEASE_EXPIRED_CODE`) for rows already
  written, and no migration rewrites those rows. New reaper writes never use it.

  `error_code` is set with the version state on retry and terminal failure, and only while no READY
  generation is active. Once a version has an active READY generation, a claim or failure of a
  reindex never changes that version's `index_status` or `error_code`. The job state is then
  authoritative for the reindex, as plan 5.3 requires. This is a deliberate refinement of the
  issue text: claim sets `PROCESSING` unconditionally there, which would leave a READY version
  stuck in `PROCESSING` after a failed reindex.
- **Claim order and kinds (S11-014e2, ADR-014):** `JobLease.kind` is the job kind, required and
  validated as a `JobKind`. A claim runs in one transaction in two phases. Phase 1 is the claim above,
  unchanged, for `INDEX_VERSION` and `REINDEX_VERSION` only. Phase 2 runs only when phase 1 returns
  nothing and `refresh_lexical_max_leased` is positive (`DKMS_REFRESH_LEXICAL_MAX_LEASED`, default 1).
  It takes the transaction-scoped advisory lock `REFRESH_CLAIM_LOCK_KEY` (a fixed 64-bit constant), then
  claims one due `REFRESH_LEXICAL` job in a second statement. The statement counts live refresh leases
  (`lease_until > clock_timestamp()`) and claims only while that count is below the cap. A refresh job is
  refused while any index job is due, including one that another claim holds locked. The refresh claim
  uses the same fence, lease, `claim_generation + 1`, `attempts + 1`, `attempts < max_attempts` and
  `next_attempt_at` rules as phase 1. `mark_version_processing` leaves a version with an active generation
  unchanged. The reaper, `fail`, and the rules for versions with an active generation apply to refresh
  jobs exactly as to index jobs.
- **Step is opaque:** `processing_jobs.step` is not written by this issue. MVP-021 defines the
  pipeline step vocabulary.
- **Reaper (MVP-016b):** `reap(*, limit=10)` terminalizes expired LEASED jobs with
  `attempts >= max_attempts`, which claim never returns. `limit` must be positive and bounds the
  number of jobs. Each job is one short transaction: `SELECT ... FOR UPDATE SKIP LOCKED` on the
  job (`status = 'LEASED'`, `lease_until < clock_timestamp()`, `attempts >= max_attempts`, ordered by
  `lease_until, id`), then the version row, then an UPDATE that repeats those predicates under the
  lock. The result is `DEAD` with `lease_owner` and `lease_until` NULL, `last_error_code =
  'WORKER_CRASH_LOOP'` (constant `WORKER_CRASH_LOOP_CODE`; legacy rows may carry `'LEASE_EXPIRED'`),
  `last_error_detail` NULL. The version becomes `FAILED` with `error_code = 'WORKER_CRASH_LOOP'` only
  while no READY generation is active. The audit event `JOB_DEAD` carries the same code. The job's
  `BUILDING` generations become `FAILED`, and their `BUILDING` extractions become `FAILED`. READY and
  FAILED generations, the active pointer and the document row are never touched. A live lease is
  never reaped. A fenced heartbeat that holds the job row makes the reaper skip it. Jobs below the cap
  are left to claim. `reap` returns the number of jobs terminalized.
- **Not in this issue:** the worker loop (016c) and publication (022). The reaper is the only path
  that terminalizes an expired lease at the attempt cap.
- **Worker process shell (MVP-016c):** `python -m dkms.worker [--once]` (`dkms.worker.main`, module
  `__main__`). It builds `Settings`, the lazy engine (`DKMS_DATABASE_URL`, the `dkms_runtime` DSN
  only) and `UnitOfWork` exactly as the API does, then runs `Scheduler` (`dkms.worker.scheduler`).
  `worker_id` is `<host>-<pid>-<8 hex>` (at most 128 characters, opaque). Exit codes: `0` clean exit
  (including `--once` with no job, and a shutdown that abandons a job at the deadline), `1` runtime
  failure (logged with a stack trace), `2` configuration error (no DSN, wrong driver, invalid
  settings; the message names fields only, never values).
- **Defaults** (from `Settings` unless noted): lease `DKMS_WORKER_LEASE_SECONDS`=300; max attempts `DKMS_WORKER_MAX_ATTEMPTS`=5 (the `processing_jobs` column default is also 5); heartbeat
  `DKMS_WORKER_HEARTBEAT_SECONDS`=30 (the parent process heartbeats on its own thread, independent of
  the handler); idle poll 1 s (constant `IDLE_POLL_SECONDS`, `Event.wait` so shutdown is prompt);
  shutdown deadline 30 s (constant `SHUTDOWN_DEADLINE_SECONDS`, not a setting); reap limit 10 per
  cycle, run before every claim. No Settings field was added.
- **No-success rule (superseded by MVP-022):** this issue never marks a job `SUCCEEDED`. A handler
  that returns normally without a published job is recorded as a retryable failure with code
  `HANDLER_RETURNED`. Success is written only by the publication transaction (see "Fenced
  publication (MVP-022)").
- **Handler contract** (`dkms.worker.handlers`): `JobHandler.handle(lease, should_stop) -> None`.
  Raise `RetryableJobError(code)` (retry with attempts left, otherwise `DEAD`) or `TerminalJobError(code)`
  (`DEAD` now). Any other exception is recorded as retryable `INTERNAL_ERROR`, and its stack trace goes
  only to the private log `dkms.worker`. Codes match `[A-Z][A-Z0-9_]{0,127}`. The handler holds no DB
  transaction and never touches `processing_jobs`. The placeholder `UnimplementedHandler` raises
  `TerminalJobError('PIPELINE_NOT_IMPLEMENTED')`, so jobs fail visibly until MVP-021.
- **Kind dispatch (S11-014e2):** the worker handler is `dkms.worker.dispatch.KindDispatchHandler`, built by
  `wiring.build_pipeline`. It runs the handler registered for `lease.kind` with the same `should_stop`,
  and forwards `cancel()` to the running handler. `INDEX_VERSION` and `REINDEX_VERSION` go to
  `IndexingPipelineHandler`. `REFRESH_LEXICAL` goes to `dkms.worker.refresh_lexical.RefreshLexicalHandler`
  (S11-014e3, copy-generation path; see the S11-014e3 section below). A kind with no handler raises
  `TerminalJobError('UNSUPPORTED_JOB_KIND')`. Both codes are in the closed dead-job label set
  (`dkms_dead_jobs_total`).
- **Lease and shutdown rules:** a fenced heartbeat that returns `False` sets `should_stop()` to true,
  stops heartbeating and suppresses any `fail` (a `LeaseLost` from `fail` is logged and ignored).
  A heartbeat that raises (for example a DB outage) is retried at the next interval. The scheduler
  keeps a local timer from the claim (or the last successful heartbeat, timed from just before its
  call). When a failing heartbeat finds `lease_seconds` elapsed on that timer, the lease counts as
  expired: the scheduler sets `lost` exactly as for a fence mismatch, logs one warning and stops
  heartbeating. A successful heartbeat resets the timer. A stop request, or a lost lease, starts the
  shutdown deadline. A handler still running at the deadline
  gets `cancel()` if it implements the optional `AbandonableJobHandler` protocol (the MVP-018 hook to
  kill the OCR child process). The job is then abandoned: the fenced lease is left as it is for
  recovery, with no failure and no success. After any abandon (shutdown deadline or lost lease) the
  worker exits: the scheduler sets the stop event, `run_forever` returns without claiming another job,
  and `main` exits with code 0 (the orchestrator restarts the process). `cancel()` is permanent for
  the process, so a cancelled parser never serves another job. Idle shutdown returns at once. A stop
  request before a cycle claims nothing.
- **Orchestrator requirements:** restart the worker after any exit, including code 0 (an abandoned
  job), and allow more than the 30 s shutdown deadline before killing it. `compose.yaml` sets
  `restart: unless-stopped` and `stop_grace_period: 45s`.
- **Release on clean shutdown (ADR-017):** when a stop was requested, the lease is still held and the
  handler raises `JOB_INTERRUPTED` or `PARSE_INTERRUPTED` within the deadline, the scheduler calls
  `JobQueue.release` instead of `fail`. Under the same fence the job becomes `RETRY_WAIT`, due at
  once, and `attempts` drops by one. `claim_generation` is unchanged and still grows on the next
  claim. The version follows the retryable-failure rule. Every other outcome counts the attempt.
- **Test seams** (honored only when `DKMS_ENVIRONMENT=test`; in `development` and `production` they are
  ignored and a warning naming the variable and environment is logged, never the value):
  `DKMS_WORKER_TEST_HANDLER=block` selects `BlockingTestHandler`, which ignores `should_stop` and
  blocks until killed. `DKMS_WORKER_TEST_SHUTDOWN_SECONDS=<float>` replaces the 30 s deadline. Neither
  is read by the API. An unknown handler value or a non-positive or non-numeric deadline is a
  configuration error (exit 2) only when the seam is honored.
- **Compose:** the `worker` service in `compose.yaml` remains the placeholder entrypoint until MVP-021
  wires the real pipeline. This issue changes neither `compose.yaml` nor the Dockerfile.

## Canonical text artifacts (MVP-017)

Implemented in `adapters/parsing/text.py` (parser) and `adapters/parsing/artifact.py` (schema,
serializer, loader). Plan sections 6, 8.3 and 7.2. Storage is MVP-021; the parser is not wired
into the worker here. Stdlib only.

- **Scope.** `TextDocumentParser` implements `DocumentParser` for `text/plain` and `text/markdown`
  only (other MIME types raise `ParseError` `UNSUPPORTED_MIME_TYPE`). `timeout_seconds` is accepted
  for the port signature and not used: the work is bounded by `max_chars`. `page_count` is always
  `null` and every block has `page_start`/`page_end` `null`. The language is `language_hint` when it
  is `en` or `es`, otherwise `und`; there is no language detection.
- **Decoding and rejection.** Read at most `4 * max_chars + 3` bytes (larger files are
  `TEXT_TOO_LARGE`; every character needs at most 4 bytes). One leading UTF-8 BOM is stripped and
  reported as warning `bom_stripped`. Then, in order: a NUL byte is `NUL_BYTE`; strict UTF-8 failure
  is `INVALID_UTF8`; C0 controls other than TAB, LF, FF and CR, DEL and C1 controls other than NEL
  are `CONTROL_CHARACTER` (the same pattern as the upload validator `_TEXT_CONTROL`, asserted equal
  in `tests/unit/test_text_parser.py`); more than `max_chars` code points is `TEXT_TOO_LARGE`; no
  non-whitespace character is `EMPTY_TEXT`. `ParseError.code` is a `ParseErrorCode` value. Messages
  are fixed strings and never include content or offsets. `max_chars` defaults to 1,000,000 (the
  `DKMS_MAX_EXTRACTED_CHARS` default).
- **Normalization (plan 8.3), in this order.** NFC; then CRLF and lone CR become LF. Lines are split
  on `\n` only (not `str.splitlines`, which would also split on NEL, FF, VT and U+2028/9). The length
  limit is checked again after NFC because NFC can lengthen text (for example U+0344). A
  `line_endings_normalized` warning is recorded when the input contained CR.
- **Blocks and canonical text.** `canonical_text` is the block texts joined by exactly `\n\n`. Block
  text is never empty, has no leading or trailing whitespace, and keeps internal line breaks.
- **Offset rule.** Offsets are half-open Unicode code point indices into the normalized
  `canonical_text`. For every block, `canonical_text[char_start:char_end] == text`. Offsets are
  computed after normalization. `line_start`/`line_end` are 1-based line numbers in the normalized
  source (CRLF and CR already converted). They are emitted for both formats.
- **TXT blocks.** A paragraph is a maximal run of non-blank lines, where a blank line is empty or
  whitespace-only. `section_path` is `()`.
- **Markdown blocks.** Headings are ATX (`#` to `######`, up to 3 leading spaces, optional closing
  `#` run) and setext (`===` for level 1, `---` for level 2, when a paragraph is open). A heading
  block's `text` is its source line (or the paragraph lines plus the underline for setext), so the
  `#` markers and underline are literal. Heading path rule: a heading at level `n` pops every open
  heading at level `>= n` and then pushes itself. The heading block's `section_path` includes its own
  title. A body block (paragraph or fenced code) carries the path of the nearest preceding heading,
  including that heading. An empty heading title is `""`. Fenced code (``` or ~~~, closed by a
  matching fence of at least the same length, or running to end of document if unclosed) is one
  block, including its fence lines and internal blank lines; `#` lines inside a fence are not
  headings. Indented code, lists, tables, block quotes, HTML, links and images are ordinary paragraph
  text, kept literal. There is no front-matter handling, no fetching and no includes.
- **Options hash and parser identity.** `parser_id` is `dkms-text`, `parser_version` is `1`, and
  `options_hash` is the SHA-256 hex of canonical JSON (sorted keys, compact separators) of
  `{"markdown", "max_chars", "normalization": "NFC", "parser_version": "1"}`.
- **Artifact JSON (`schema_version` 1).** Canonical JSON: sorted keys, compact separators, UTF-8,
  `ensure_ascii=False`, `allow_nan=False`. Top-level keys, exactly: `schema_version` (1),
  `version_id`, `source_sha256`, `generation_id`, `extraction_id` (UUID strings and SHA-256 hex; the
  IDs and hash are supplied by the caller), `parser` (`id`, `version`, `options_hash`), `language`,
  `page_count` (null), `canonical_text`, `blocks`, `warnings`. Each block: `ordinal` (0-based index),
  `text`, `section_path` (list of strings), `page_start`, `page_end` (null for text), and
  `source_locator` (`char_start`, `char_end`, `line_start`, `line_end`). Unknown keys are rejected.
- **Loader.** `load_artifact(bytes)` rejects with `ArtifactError` (`code`):
  `ARTIFACT_JSON_INVALID` (not UTF-8 JSON, or NaN/Infinity), `ARTIFACT_SCHEMA_VERSION` (not the
  integer 1), `ARTIFACT_SCHEMA_INVALID` (wrong keys, types, UUIDs, hashes, languages, ordinals, line
  ranges, or domain validation), and `ARTIFACT_OFFSET_MISMATCH` (`canonical_text` not NFC, or
  not equal to the blocks joined by `\n\n`, or any block offset mismatch). Messages name fields only.

## Model artifacts (MVP-020a)

- **Manifest.** `models/manifest.json` (committed, canonical: sorted keys, two-space indent, trailing
  newline). `schema_version` 1. `model` holds `id` (`BAAI/bge-m3`), `revision` (a 40-hex commit;
  `main` is refused), `license` (`MIT`), `license_source`, `source_host` (`huggingface.co`). `files`
  lists each required dense-model file with `path`, `size_bytes` and `sha256`, sorted by path with
  no duplicates. Paths are relative POSIX paths without `..`, `.`, empty segments or backslashes.
  `docling` lists the Docling layout and table artifacts (MVP-018a; see the Docling section) and
  `docling_sources` pins the Hugging Face repositories they come from.
- **Required files.** `pytorch_model.bin`, `config.json`, `config_sentence_transformers.json`,
  `modules.json`, `sentence_bert_config.json`, `1_Pooling/config.json`, `tokenizer.json`,
  `tokenizer_config.json`, `special_tokens_map.json`, `sentencepiece.bpe.model`. Other files in the
  repository are not listed.
- **Layout.** `<DKMS_MODELS_DIR>/<model id with "/" replaced by "--">/<revision>/<path>`, default
  `models/cache/BAAI--bge-m3/<revision>/` (gitignored, mounted read-only at `/models` by compose).
- **Python API.** `dkms.model_artifacts.manifest`: `load_manifest(path)`, `parse_manifest`,
  `dump_manifest`, `default_model_dir(models_dir, manifest)`, and the pure function
  `verify_model_dir(manifest, dest) -> VerificationResult` (`ok`, `files_checked`, `problems`, each
  problem a `FileProblem(path, kind, detail)` with kind `missing`, `not_a_file`, `size_mismatch` or
  `sha256_mismatch`). Verification checks presence, size, then SHA-256, never downloads, and ignores
  unlisted files. Providers and readiness checks (MVP-020b) import it.
- **Fetch (network, explicit only).** `dkms.model_artifacts.fetch.fetch_model`, reached only through
  `make models-fetch`. URLs must equal `https://huggingface.co/<id>/resolve/<revision>/<path>`.
  Redirects are followed only to `https` hosts in the allowlist `huggingface.co` and
  `us.aws.cdn.hf.co` (the hosts observed in a real fetch of the pinned revision; add another host
  only after observing it; up to 5 hops). Connect and read timeout 60 s. Data streams in 1 MiB
  chunks to `<path>.part`; the part file is renamed onto the final name only after size and SHA-256
  match, and a failed part is deleted. Verified files are skipped; no credentials are read or sent.
  Exit codes: `models fetch` and `models verify` exit 0 on success, 1 on verification or download
  failure, and 2 on usage, configuration or manifest errors.
- **Commands.** `make models-fetch` (the only target that may use the network) and
  `make models-verify` (offline). Both call `python -m dkms.cli models {fetch,verify}
  [--manifest PATH] [--dest DIR] [--docling-dest DIR]`. The Docling directory defaults to
  `<DKMS_MODELS_DIR>/docling`.
- **Loading.** MVP-020b loads `pytorch_model.bin` only after
  `verify_model_dir` passes, with `weights_only=True` and `trust_remote_code=False` (ADR 008).

## Embedding provider (MVP-020b)

- **Module.** `dkms.adapters.embeddings.bge_m3`: `BgeM3EmbeddingProvider` (satisfies the
  `EmbeddingProvider` port), `provider_from_settings(settings)`, `readiness(...)` and
  `prepare_texts`/`validate_vectors`. Import is ML-free; torch and sentence_transformers load only in
  `default_loader`.
- **Load.** `load()` (idempotent, implied by the first embed call) runs `require_verified` on the
  manifest first; a failure raises `ModelArtifactError` and the loader is never called. The loader uses
  the local directory with `local_files_only=True`, `trust_remote_code=False`, CPU, and
  `weights_only=True`, and sets `max_seq_length` 512. No download is ever attempted.
- **Threads.** `DKMS_EMBEDDING_TORCH_THREADS` (1-64) or `min(os.cpu_count(), 4)`; process-wide, applied at load.
- **Preprocessing.** One path for documents and queries: `normalize_embedding_text` (NFC, whitespace runs to
  one space, trimmed; `domain/embedding_spec.py`), then `encode` with batch 4, `normalize_embeddings=True`,
  float32, sentence embedding (CLS pooling from the model). No prefixes. Tokenizer truncation at 512 tokens
  including special tokens (the spec's stated behavior); longer inputs are truncated, not rejected.
- **Errors.** `EmbeddingInputError` (non-string, or empty after normalization; nothing is dropped),
  `EmbeddingError` (count, dimension, finite, or unit-norm within 1e-3 violated; no repair),
  `EmbeddingUnavailable` (query lock not acquired within `DKMS_EMBEDDING_QUERY_TIMEOUT_SECONDS`, default 10,
  or artifacts unusable on the query path). API maps the last to 503 EMBEDDING_UNAVAILABLE (MVP-027).
  `ProfileMismatchError` for `check_profile_matches(provider, profile)`, which compares model id,
  revision, dimensions and preprocessing_hash; messages name fields, not values.
- **Concurrency.** One process-wide lock serializes all model calls. A running forward pass is not
  interrupted, so the query timeout bounds waiting, not compute.
- **Readiness.** `readiness(manifest=, model_dir=, profile=)` verifies files and optional profile values and
  returns `ReadinessReport(ok, problems)`. It never imports torch or loads weights. Hashing the 2.27 GB
  weights is not free, so call it at startup or on a slow probe cadence.
- **Settings.** `DKMS_EMBEDDING_MANIFEST_PATH` (default `models/manifest.json`); the production guard already
  rejects `DKMS_EMBEDDING_BACKEND=fake`.

## Embedder service (ADR 019)

- **Transport.** HTTP and JSON on port 8100, internal only. `/v1` needs `Authorization: Bearer
  <DKMS_EMBEDDING_SERVICE_TOKEN>` when a token is configured (required in production). `POST` needs
  `Content-Length`, at most 8 MiB, and no `Transfer-Encoding`.
- `GET /health/live` is 200 while the process runs. `GET /health/ready` is 200 once the backend has
  loaded, else 503.
- `GET /v1/identity` returns `{backend, model_id, model_revision, dimensions, preprocessing_hash}`.
- `POST /v1/embeddings/query` takes `{"text": str}`. `POST /v1/embeddings/documents` takes
  `{"texts": [str, ...]}`, 1 to 64 entries. A text is at most 1000000 characters. At most 8 document
  requests are admitted at once; more get 503. Clients send normalized text. Both return
  `{"identity": {...}, "vectors": [[float, ...]]}` in input order.
- **Errors** are `{"code": ...}` and never echo input: 401 `UNAUTHENTICATED`, 411, 413, 422
  `EMBEDDING_INPUT_INVALID`, 502 `EMBEDDING_OUTPUT_INVALID`, 503 `EMBEDDING_UNAVAILABLE`.
- **Client** (`adapters/embeddings/http.py`). 422 is `EmbeddingInputError`; 502 with that code is
  `EmbeddingError`; every other failure, including timeouts, is `EmbeddingUnavailable` (search 503,
  job retried). The client does not retry; the indexing service retries a batch
  (ADR 019). A `fake` backend is refused outside test.

## Docling native parsing (MVP-018a)

Implemented in `adapters/parsing/docling.py` (`DoclingDocumentParser`, an in-process class that
MVP-018c will run in a child process) with the pure conversion helpers in the same module. Scope:
native-text PDF and DOCX only. OCR was off here and is enabled by MVP-018b (see below). Decisions: ADR 009.

- **Pins.** `docling==2.147.0` (lock). Parser identity: `parser_id` `docling`, `parser_version` is
  the installed Docling version. `options_hash` is the SHA-256 of canonical JSON (sorted keys,
  compact separators) of `adapter` `dkms-docling-native`, `artifacts_manifest_sha256` (SHA-256 of the
  canonical manifest text), the caps (`max_pdf_pages`, `max_extracted_chars`,
  `max_docx_uncompressed_bytes`, `max_docx_entries`, `max_compression_ratio`), `do_ocr` (false),
  `enable_remote_services` (false), the enrichment switches (all false), `docling_version`,
  `normalization` (`NFC`), `table_structure` (`tableformer-accurate`) and `linearization`.
  MVP-018b changed `do_ocr` to true and added the `ocr` object (see the MVP-018b section); the
  MVP-018a fingerprint is no longer produced.
- **Artifacts.** `models/manifest.json` lists five files in `docling` (`docling-project--docling-layout-heron`:
  `config.json`, `model.safetensors`, `preprocessor_config.json`; `docling-project--docling-models`:
  `model_artifacts/tableformer/accurate/tableformer_accurate.safetensors` and `tm_config.json`). Each
  `docling` path starts with its repository folder (`<id with "/" replaced by "--">`). `docling_sources`
  pins each repository's `id`, `revision` (a 40-hex commit), `license`, `license_source` and
  `source_host`:
  - `docling-project/docling-layout-heron` at `8f39ad3c0b4c58e9c2d2c84a38465abf757272d8`, license
    `Apache-2.0` (repository license tag).
  - `docling-project/docling-models` at `fc0f2d45e2218ea24bce5045f58a389aed16dc23` (tag `v2.3.0`),
    license `CDLA-Permissive-2.0` (repository license tag).
  Sizes total 384,428,156 bytes (about 384 MB). Files live under `<DKMS_MODELS_DIR>/docling/` (`models/cache/docling`
  locally). `make models-fetch` downloads them only from the pinned repository URLs
  (`<origin>/<repo id>/resolve/<revision>/<path in repo>`), with the same atomic write and SHA-256
  check as the BGE files. `require_docling_verified` checks them before every parse and never
  downloads. A manifest without `docling` entries makes the parser fail with `ModelArtifactError`.
- **Offline conversion.** Each parse first verifies the artifacts (`ModelArtifactError` on missing or
  corrupt files). Docling receives the explicit local `artifacts_path` for both formats (the
  `DOCLING_ARTIFACTS_PATH` environment variable is not relied on). OCR, remote services, picture
  description and code, formula and picture-classification enrichment are off. `HF_HUB_OFFLINE=1` and
  `TRANSFORMERS_OFFLINE=1` are set during the call and restored afterwards.
- **Caps before conversion.** For DOCX, the ZIP central directory is checked first: entry count
  (`max_docx_entries`), encrypted members, declared uncompressed total (`max_docx_uncompressed_bytes`),
  per-entry and total compression ratio (`max_compression_ratio`). Then every member is streamed and
  the real decompressed total is held to the same byte cap. Docling never sees a rejected file.
  For PDF, `max_num_pages` is passed to Docling and the page count is checked after conversion.
- **Error codes.** Public `ParseErrorCode` values, fixed messages, no content in messages:
  `ENCRYPTED_DOCUMENT` (Docling reports a password requirement or the ZIP is encrypted),
  `CORRUPT_DOCUMENT` (unreadable, truncated, not a ZIP, any non-success conversion status, or an
  unexpected Docling exception), `TOO_MANY_PAGES` (more than `max_pdf_pages` pages),
  `DOCX_LIMIT_EXCEEDED` (DOCX expansion limits), `TEXT_TOO_LARGE` (canonical text over
  `max_extracted_chars`), `NO_EXTRACTABLE_TEXT` (no non-empty block; never an empty success) and
  `UNSUPPORTED_MIME_TYPE`. `timeout_seconds` is accepted for the port and enforced by the child
  process in MVP-018c.
- **Blocks.** Headings (Docling section headers, titles), paragraphs, list items and tables become
  blocks in reading order. Headings use the MVP-017 path rule: a heading at level `n` pops open
  headings at level `>= n`, then pushes itself, and a heading's `section_path` includes its own title.
  Body blocks carry the path of the nearest preceding heading. Pictures and groups produce no block.
- **Table linearization.** Cells are placed by their start row and column (a merged cell appears once,
  at its start). Each row is its cells in column order joined by `" | "`. Rows are joined by `"\n"`.
  Empty cells stay empty, a missing grid position is not padded, a newline inside a cell becomes a
  space, and rows that are entirely empty are dropped. No value is invented.
- **Normalization and offsets.** Block text goes through the MVP-017 normalization (NFC, CRLF and CR
  to LF) and is stripped. Any NUL or other control character becomes a space and the warning
  `control_characters_replaced` is recorded. `canonical_text` is the block texts joined by exactly
  `\n\n`, and every block has `char_start`/`char_end` with
  `canonical_text[char_start:char_end] == text`. The offset and assembly code is the shared
  `assemble_blocks` in `adapters/parsing/text.py`.
- **Pages.** PDF `page_start` is the first provenance page and `page_end` the largest page
  (1-based). DOCX pages are `null` (Docling provides no pages for DOCX). `page_count` is the PDF page
  count and `null` for DOCX. `language` is `language_hint` when it is `en` or `es`, otherwise `und`.
- **Source locator (schema_version 1, extended).** `char_start` and `char_end` are required.
  `line_start` and `line_end` (a pair) are present for TXT and Markdown only. PDF blocks also carry
  `page`, `bbox` and `origin`:
  - `page` is the first provenance page, and it always equals `page_start`.
  - `bbox` is `[l, t, r, b]` exactly as Docling reports it, for the first provenance entry.
  - `origin` is Docling's coordinate origin string, `TOPLEFT` or `BOTTOMLEFT`. Values are not
    converted, so a consumer must read `origin` to interpret `t` and `b`.
  The artifact loader (`load_artifact`) accepts these keys, requires `line_start`/`line_end` together
  or not at all, and requires `page`, `bbox` and `origin` together or not at all. A locator whose
  `page` differs from `page_start` is `ARTIFACT_SCHEMA_INVALID`. Existing TXT and Markdown artifacts
  are unchanged.
- **Artifact round trip.** `build_artifact`/`serialize_artifact` and `load_artifact` reproduce the
  `ParsedDocument` exactly for PDF and DOCX output (covered by unit and ML tests).
- **Performance (ML, see the test output).** The 2-page native PDF fixture converts in about 8.6 s wall
  time on the first call, including the model load, with a peak RSS of about 1.46 GiB for the process.
  The DOCX fixture converts in about 0.3 s after the model is loaded. Warm timings are printed by the
  ML test run (`pytest -s`).
- **Testing.** Pure logic (`tests/unit/test_docling_conversion.py`, `tests/unit/test_docling_caps.py`)
  runs without Docling. The real conversion, error and artifact tests are in
  `tests/ml/test_docling_native.py` (marker `ml`, network none). The fixtures are generated by
  `tests/fixtures/documents/builders.py`: a hand-written two-page native PDF with a heading, two
  paragraphs (English and Spanish with accents) and a ruled table on page 2; an encrypted-looking PDF
  (a standard security dictionary with no password); a truncated PDF; a garbage PDF with a PDF header;
  a blank PDF; a structured DOCX (two heading levels, two paragraphs, one table); and a DOCX zip bomb.

## Bilingual OCR (MVP-018b)

Implemented in `adapters/parsing/docling.py` (OCR options, error mapping, provenance) and
`adapters/parsing/tesseract.py` (pins and pure checks, no Docling import). Decisions: ADR 009
addendum. Scope: PDF only. DOCX is unchanged.

- **Engine and languages.** Docling's Tesseract CLI engine (`TesseractCliOcrOptions`, `tesseract_cmd`
  `tesseract`). Languages are always `eng` then `spa` (`OCR_LANGUAGES`). The document's
  `language_hint` does not change OCR; it only sets `ParsedDocument.language`. Tessdata comes from the
  explicit system directory `/usr/share/tesseract-ocr/5/tessdata` (`--tessdata-dir`). Nothing is
  downloaded and no remote service is used.
- **OCR mode (minimal setting).** Docling `OcrMode.DEFAULT`, `force_full_page_ocr` false,
  `replace_broken_text_layer` false, `scale` 3.0 (216 DPI, Docling's default, pinned). Docling then
  OCRs only regions it selects: layout clusters that overlap a bitmap, and clusters without visible
  text. A native-text page with no image region is not OCR'd. Full-page forcing was rejected because
  it would re-OCR native text pages (more time, lower accuracy). `replace_broken_text_layer` was not
  needed by the fixtures.
- **Pins.** `TESSERACT_VERSION_LINE` `tesseract 5.3.0` (first line of `tesseract --version`).
  `TRAINEDDATA_SHA256`: `eng` `7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2`,
  `spa` `6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464`. `osd.traineddata` must
  be present (Docling's orientation probe) and is not hashed. The pins live in code, not in
  `models/manifest.json`, because the Tesseract data comes from Debian packages in a dated snapshot
  (Dockerfile `ocr` stage) and not from a Hugging Face revision; changing the manifest schema for
  this was not done.
- **Verification before each PDF conversion (once per parser instance).** `verify_traineddata` checks
  the files exist (missing: `OCR_UNAVAILABLE`, not retryable) and match the pins (mismatch:
  `ModelArtifactError`). `probe_tesseract` runs `tesseract --version` without a shell and compares the
  first line with the pin (missing binary: `OCR_UNAVAILABLE`, not retryable; non-zero exit or
  timeout: `OCR_UNAVAILABLE`, retryable; other version: `ModelArtifactError`). No path, stderr or
  file content is put in a public message.
- **Options hash.** The payload gains `do_ocr: true` and `ocr`: `engine` (`tesseract-cli`),
  `languages` (`["eng","spa"]`), `mode` (`default`), `force_full_page_ocr` (false),
  `replace_broken_text_layer` (false), `scale` (3.0), `psm` (null), `tesseract_version` (the pin
  line) and `traineddata_sha256` (the two pins, keys sorted). It is built from the pins, so it is
  computable without reading files, and a successful parse always matches the pins. Any change to
  these values changes `options_hash` and therefore the pipeline fingerprint.
- **Errors.** New `ParseErrorCode.OCR_UNAVAILABLE` (message `Optical character recognition is
  unavailable.`). `ParseError` has a `retryable` attribute (default false). Retryable is true only when
  a Tesseract run fails during a conversion (Docling logs `tesseract OCR failed` for each region it
  skips; the adapter counts those records through a private logging handler and fails the whole
  document, so an incomplete OCR is never indexed). A converter that cannot be built (Docling refuses
  to start the Tesseract engine) is `OCR_UNAVAILABLE`, not retryable, with the detail logged
  privately. An empty OCR result is `NO_EXTRACTABLE_TEXT` (terminal), as for any empty document.
- **Provenance.** An OCR block is a PDF block with `page`, `bbox` and `origin` plus `"ocr": true` in
  `source_locator`. The marker is written only as `true`, never `false`, and requires `page`.
  Docling reports OCR per page (its `ocr_score` is set only for pages where OCR produced text), so
  a block is marked when its first provenance page is such a page. Limitation: if a page mixes native
  text and an OCR'd image region, all blocks on that page carry the marker. Docling does not tag
  individual text items.
- **Confidence.** No `ocr_confidence` is stored. Tesseract's per-word confidence reaches Docling only
  as a per-cell value that Docling does not keep in the document model, and Docling's per-page
  `ocr_score` is a mean over the whole page, not a value for a block. Per the MVP-018 rule, nothing is
  stored that the parser does not supply per block.
- **Warnings.** `ocr_used` is appended to `ParsedDocument.warnings` (after any
  `control_characters_replaced`) when at least one block carries `"ocr": true`.
- **Artifact (schema_version 1, extended).** `source_locator` accepts the optional key `ocr` (only
  `true`, only with `page`). `warnings` may contain `ocr_used`. Existing artifacts still load.
- **Fixtures (generated in code, no binaries committed).** `builders.py` renders text with Pillow in
  DejaVu Sans (`fonts-dejavu-core`, from the pinned Debian snapshot) at 300 DPI on US Letter (2550 by
  3300 pixels, 84 px font) into an 8-bit grayscale image XObject (Flate, deterministic bytes). Pillow's
  bundled default font was rejected because it has no glyphs for `ó` and `ñ`. Fixtures:
  `build_scanned_pdf(OCR_ENGLISH_PHRASE)`, `build_scanned_pdf(OCR_SPANISH_PHRASE)`,
  `build_blank_scan_pdf()`, `build_mixed_pdf()` (page 1 native, page 2 scanned).
- **Testing.** Pure logic (`tests/unit/test_docling_ocr.py`) runs without Docling or Tesseract. The
  real OCR tests are in `tests/ml/test_docling_ocr.py` (marker `ml`, network none): English and Spanish
  recovery with provenance, blank scan, mixed document, artifact round trip, offsets, determinism,
  options hash, tessdata mismatch, missing binary and a failing run (real Tesseract, pointed at an empty
  tessdata directory, with the pin check bypassed for that test only). Fake executables are not used
  because `--tmpfs` mounts in the test containers are `noexec`.
- **Measured (test-ml image, single scanned page, `pytest -s`).** Cold: about 7.4 s wall, including
  the first Docling converter build and layout model load. Warm: about 1.6 s wall. Peak RSS of the
  test process: about 1.37 GiB. The MVP-018a native PDF and DOCX tests still pass with OCR enabled.

## Isolated parsing (MVP-018c)

Implemented in `worker/subprocess_parser.py` (`SubprocessDocumentParser`), `worker/parse_child.py`
(the child, `python -m dkms.worker.parse_child`) and `worker/parsing_step.py` (`ParsingStep`, the
reusable step and error mapping for MVP-021). Decisions: ADR 009 addendum (MVP-018c).

- **Port.** `SubprocessDocumentParser.parse(input_file, mime_type, *, language_hint, timeout_seconds,
  should_stop=None) -> ParsedDocument` satisfies `DocumentParser`; `should_stop` is an optional extra
  keyword. `cancel()` is thread-safe and idempotent; it SIGKILLs the running process group and makes
  every later `parse` raise `ParseInterrupted` (cancel is sticky for the instance). Supported MIME types
  are `text/plain`, `text/markdown`, `application/pdf` and DOCX; others raise `UNSUPPORTED_MIME_TYPE`
  before any child starts.
- **Process.** `sys.executable -m dkms.worker.parse_child` with `start_new_session=True` (its own process
  group), `cwd` and `HOME` in a private directory, `stdin` closed, stdout and stderr captured by bounded
  pipe readers (16 KiB each, private debug log only, never in errors). The input is passed by absolute
  path and only read; it is never modified or deleted.
- **Environment allowlist.** Exactly: `PATH=/usr/local/bin:/usr/bin:/bin`, `HOME`, `TMPDIR`, `TMP`,
  `TEMP` (the private `home/tmp`), `MPLCONFIGDIR` (the private home), `LANG` and `LC_ALL` (`C.UTF-8`),
  `PYTHONDONTWRITEBYTECODE=1`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, and when configured
  `DKMS_MODELS_DIR` and `DKMS_EMBEDDING_MANIFEST_PATH`. Nothing is inherited from the parent.
  `DKMS_DATABASE_URL`, `DKMS_MIGRATION_*`, S3 keys and any other variable are never passed (tested).
- **Worker hardening.** The child runs as the worker's user, so the allowlist alone does not protect the
  secrets. `worker/main.py` first marks the worker non-dumpable (`prctl(PR_SET_DUMPABLE, 0)`,
  `worker/process_hardening.py`), so a child without `CAP_SYS_PTRACE` cannot read the worker's
  `/proc/<pid>/environ` or `mem`. On Linux a failure stops startup (exit 1); other platforms log a
  warning. Limits: this is not a sandbox. The child keeps the worker's user, file access (including a
  `.env` file on host runs) and network, and other processes of that user stay readable. That includes
  a parent of the worker (a shell wrapper, `init: true`, `docker run --init`) and a `docker compose
  exec` session: any of them holding the same environment leaks the secrets. Run the worker as PID 1,
  as `compose.yaml` does. Debuggers and profilers need root to attach to the worker.
- **Per-call directory.** `tempfile.mkdtemp(prefix="dkms-parse-", dir=temp_base_dir)` (mode 0700;
  `temp_base_dir` defaults to the system temp directory, a constructor argument). It holds `out/`
  (result files), `home/` and `home/tmp`. It is removed in a `finally` after the group is dead, on
  success, typed failure, crash, timeout, cancel and `should_stop`. If the worker process is killed
  mid-parse, the `finally` never runs; the worker's startup sweep (`sweep_stale_parse_dirs`) removes
  `dkms-parse-*` real directories (never symlinks, never their targets) whose mtime is over 1 hour old
  in the system temp directory. The sweep is not run from `parse()`; a sweep failure is logged and
  startup continues.
- **Child command contract.** Arguments: `--input`, `--mime`, `--language`, `--out-dir`,
  `--timeout-seconds`, `--max-chars`, `--max-pdf-pages`, `--max-docx-bytes`, `--max-docx-entries`,
  `--max-ratio`, `--cpu-seconds`, `--memory-bytes`, `--nofile`, `--fsize-bytes`, `--parent-pid` (the
  worker's pid; optional for direct runs). The child arms PDEATHSIG, applies the resource limits, then
  parses. Results:
  - exit 0 and `out/artifact.json`: the MVP-017 canonical artifact (schema 1), with placeholder IDs
    (`version_id`, `generation_id`, `extraction_id` = the nil UUID) and the SHA-256 of the bytes it read.
    The parent ignores the IDs, checks `source_sha256` against its own hash of the input, and returns
    `artifact.document` through `load_artifact`.
  - exit 3 and `out/error.json` = `{"code": <ParseErrorCode>, "retryable": <bool>}` (exactly these keys).
  - any other exit, a missing or invalid file, or a spawn failure is `PARSE_CHILD_FAILED`.
  The child writes nothing to stdout on success and reads no settings and no secrets.
- **Limits and defaults.** Wall clock: `timeout_seconds` (`DKMS_PARSER_TIMEOUT_SECONDS`, default 240,
  1..3600, must be less than `DKMS_WORKER_LEASE_SECONDS`). On expiry: SIGTERM to the group, then SIGKILL after 2 s, then `PARSE_TIMEOUT`. CPU:
  `RLIMIT_CPU` = `timeout_seconds * min(cpu_count, 4) + 30`. Memory: `RLIMIT_AS` =
  `DKMS_PARSER_MEMORY_LIMIT_MB` MiB (default 6144; measurements in ADR 009). `RLIMIT_NOFILE` 1024,
  `RLIMIT_FSIZE` 256 MiB (also bounds the artifact), `RLIMIT_CORE` 0. The parent refuses an artifact
  over 64 MiB and an error file over 4 KiB.
- **Polling.** The parent checks the child every 0.2 s: it calls `should_stop()` and checks `cancel()`.
  A stop or cancel kills the group with SIGKILL and raises `ParseInterrupted`, which `ParsingStep`
  maps to a retryable `PARSE_INTERRUPTED` job failure (a worker-side code, not a `ParseErrorCode`).
- **No orphans.** The parent does not reap the leader before the group is killed: it polls with
  `waitid(WNOWAIT)`, so the zombie keeps the process group id valid. After every outcome it SIGKILLs the
  group, reaps the leader and waits up to 1 s for the group to disappear. Grandchildren (Tesseract)
  are covered by the group kill. Tests check for live, non-zombie processes.
- **Worker death.** On Linux the child calls `prctl(PR_SET_PDEATHSIG, SIGKILL)` first thing in `main`
  (via ctypes; any failure is ignored) and exits with `EXIT_CRASH` if its parent is not the process
  named by `--parent-pid`, which the parent always passes. A SIGKILLed or OOM-killed worker therefore
  takes its parse child down, instead of leaving it running until `RLIMIT_CPU`. The signal follows the
  parent thread that spawned the child (the parse handler thread), and grandchildren are not covered.
- **Error codes added to `ParseErrorCode`** (fixed messages, no content):

  | Code | Source | Retryable |
  |---|---|---|
  | `PARSE_TIMEOUT` | parent, wall-clock expiry | no |
  | `PARSE_RESOURCE_LIMIT` | parent: child killed by a signal it did not send (OOM, SIGXCPU, SIGXFSZ, crash); child: `MemoryError` or allocator text in the cause chain; adapter: the same allocation classification | no |
  | `PARSE_CHILD_FAILED` | parent: crash exit, missing or invalid output, spawn failure | yes |
  | `MODEL_ARTIFACT_UNAVAILABLE` | child: missing model locations, manifest or artifacts (`ModelArtifactError`, `ManifestError`) | yes |

  Retryability of every other code is unchanged: child-reported errors keep the `retryable` value the
  parser set (`OCR_UNAVAILABLE` is retryable only for a Tesseract run failure, as in MVP-018b).
- **Mapping to job failures (`worker/parsing_step.py`).** `ParseError` with `retryable` true becomes
  `RetryableJobError(code)`; otherwise `TerminalJobError(code)`. `ParseInterrupted` becomes
  `RetryableJobError("PARSE_INTERRUPTED")`. The failure carries only the code. Tested per code
  (`tests/unit/test_parsing_step.py`; `EXPECTED_RETRYABLE` covers every `ParseErrorCode`).
- **Retry wording.** `PARSE_CHILD_FAILED` is retryable, and the retries are bounded by the queue's
  `max_attempts`. There is no loop inside the parser, so a crash costs one child per attempt.
- **Settings added.** `parser_timeout_seconds` (`DKMS_PARSER_TIMEOUT_SECONDS`, default 240, must be less than `DKMS_WORKER_LEASE_SECONDS`) and
  `parser_memory_limit_mb` (`DKMS_PARSER_MEMORY_LIMIT_MB`, default 6144). No existing default changed.
- **Testing.** Unit (`tests/unit/test_subprocess_parser.py`, `tests/unit/test_parsing_step.py`): fake
  children written as `python -c` scripts for timeout, SIGTERM-ignoring children, grandchildren, typed
  and malformed errors, signals, crashes, missing output, cancel from another thread, `should_stop`,
  env scrubbing, limit values and the in-child rlimit application. The real text child is compared with
  the in-process parser. A Scheduler test with a fake queue shows heartbeats arriving while a real child
  runs. ML (`tests/ml/test_subprocess_parser.py`, marker `ml`): native PDF and DOCX equal the in-process
  parser's output, scanned Spanish PDF OCR through the child, bad inputs mapped to their codes, a
  1-second timeout on a real parse and a cancel on a real parse with no leftover `parse_child` or
  `tesseract`, and a 3 GiB cap giving `PARSE_RESOURCE_LIMIT`.

## Chunking (MVP-019)

Implemented in `adapters/indexing/chunker.py` (`TokenAwareChunker`, pure, depends only on
`ports/tokenizer.py` `TokenizerPort`), `adapters/indexing/hf_tokenizer.py` (the BGE-M3
`tokenizer.json` adapter) and the fingerprint in `application/pipeline.py`. Decisions: ADR 010.

- **Interface.** `TokenAwareChunker(tokenizer, *, max_chunks=DEFAULT_MAX_CHUNKS)` (5000) satisfies
  the `Chunker` port: `chunk(document, *, extraction_id, max_tokens=512, overlap_tokens=64)`.
  `TokenizerPort`: `encode(text) -> TokenizedText` (content tokens only, `offsets` are half-open
  Python character indices into `text`), `special_token_overhead` (2) and `identity`. Budget =
  `max_tokens - special_token_overhead`. `ValueError` when `overlap_tokens < 0`, `max_tokens` does
  not exceed the overhead, or `overlap_tokens >= budget`.
- **Blocks.** Blocks are read in document order. Blocks whose text is whitespace-only are skipped.
  Each block's `source_locator` must carry integer `char_start`/`char_end` with
  `previous_end <= start < end <= len(canonical_text)` and `canonical_text[start:end] == text`,
  otherwise `OFFSET_MISMATCH`.
- **Packing.** A block whose real count (`content tokens + overhead`) is `<= max_tokens` joins the open
  pack when the pack and the block have the same `section_path` and the real count of
  `canonical_text[pack.start:block.end]` is still `<= max_tokens`. The separators between packed
  blocks are inside the chunk. Section path is metadata only; it is never prepended to the content.
- **Windows.** A block whose own count exceeds `max_tokens` closes the open pack and is split.
  Window `k` starts at content token `first`, takes up to `budget` tokens and ends at `last`; the
  next window starts at `last - overlap_tokens`. Offsets come from the block's token offsets, so no
  token is split. A window whose re-tokenized real count exceeds `max_tokens` loses one token at a
  time. A window that cannot make progress raises `NO_PROGRESS`; a single token that cannot fit raises
  `TOKEN_LIMIT_EXCEEDED`.
- **Output.** Ordinals are contiguous from 0. `id = uuid5(extraction_id, str(ordinal))` (decimal,
  0-based). `content_hash` is SHA-256 hex of the UTF-8 content. `content == canonical_text[char_start:
  char_end]`. `token_count` is the real embedding input size of the content, including the special
  tokens, and is `<= max_tokens`.
- **Pages and bboxes.** `page_start` is the minimum of the packed blocks' `page_start` values (null
  values ignored) and `page_end` the maximum of their `page_end` values; both are null when no
  packed block has pages (TXT, Markdown, DOCX). Windows of one block carry that block's page range.
- **`source_locator` schema (JSON-safe, only these keys):**
  - `block_ordinals` (always): list of ints, the 0-based indices into `ParsedDocument.blocks` of the
    packed blocks, in order. These equal the artifact block ordinals.
  - `bboxes` (only if at least one packed block has a `bbox`): list of
    `{"block_ordinal": int, "page": int, "bbox": [l, t, r, b], "origin": str}` with one entry per
    packed block that has a bbox, in block order. `page` and `origin` are present when the block
    carries them.
  - `ocr` (only if a packed block is OCR'd): `true`. It is never written as `false`.
  - `window` (only for a token window of a split block): `{"index": n, "count": m}`, 1-based `n` of
    `m` windows of that block.
- **Errors.** `ChunkingError(code)` with `ChunkingErrorCode`: `NO_EXTRACTABLE_TEXT` (no
  non-whitespace block text; compatible with the parser's terminal code), `TOO_MANY_CHUNKS` (more than
  `max_chunks`; no truncation), `TOKEN_LIMIT_EXCEEDED`, `NO_PROGRESS`, `COVERAGE_VIOLATION` (a
  non-whitespace character of `canonical_text` is inside no chunk, checked after packing) and
  `OFFSET_MISMATCH`. Messages are fixed strings. Mapping to job failures belongs to MVP-021.
- **Coverage and overlap.** Every non-whitespace character is inside at least one chunk. Consecutive
  windows of one block share exactly `overlap_tokens` content tokens (by construction; a re-count
  shrink can only reduce the window end).
- **Tokenizer adapter.** `load_bge_m3_tokenizer(manifest, model_dir)` checks `tokenizer.json` with
  `check_file` (presence, size, SHA-256; only this file is hashed) before importing `tokenizers`
  (lazy, ml extra only). It then loads with `Tokenizer.from_file`, checks that the special-token
  overhead is 2, and detects whether `Encoding.offsets` are character or UTF-8 byte offsets with a
  probe containing multi-byte characters. Byte offsets are converted to character indices. The
  adapter never downloads. `load_tokenizer_from_settings(settings)` is the production entry point.
- **Pipeline fingerprint parsers.** `pipeline_identity()["parsers"]` holds `text` (`dkms-text`,
  `PARSER_VERSION`) and `docling` (`docling`, `DOCLING_VERSION`, `options_hash` from
  `docling_parser_identity(manifest, ...)`). See ADR 010.
- **Pipeline fingerprint.** `pipeline_identity()["chunking"]` is
  `{"algorithm_version": 1, "max_tokens": 512, "overlap_tokens": 64, "special_token_overhead": 2,
  "tokenizer": {"file": "tokenizer.json", "sha256": <manifest digest>}}`. `max_chunks` stays under
  `limits`. The digest comes from `load_manifest(settings.embedding_manifest_path)`; an unreadable
  manifest or a missing entry raises `ManifestError` (fail loudly, no default).
- **Images.** The `api` and `test` stages copy `models/manifest.json` to `/app/models/manifest.json`
  (`.dockerignore`: `models/*` with `!models/manifest.json`), so the API service can compute the
  fingerprint. Weights and caches are not copied.
- **Testing.** Host (`tests/unit/test_chunker.py`, `tests/unit/test_hf_tokenizer_adapter.py`,
  `tests/unit/test_pipeline_fingerprint.py`) use `tests/fixtures/tokenizers.py`, a deterministic
  word tokenizer with exact offsets, and never import `tokenizers`. ML (`tests/ml/test_chunker_real_tokenizer.py`,
  marker `ml`) uses the pinned `tokenizer.json` from `DKMS_MODELS_DIR` with the network disabled:
  real token counts with specials, no chunk above 512, emoji, combining-mark, CJK and accent offsets,
  a 10k-token Spanish text with 64-token overlap, MVP-017 golden chunks, a Docling native PDF with
  pages, and the tokenizer SHA against the manifest.

## Generation staging (MVP-021a)

Implemented in `adapters/db/repositories/indexing.py` (`IndexingRepository(session)`, never commits)
and `JobQueue.set_step` (`application/job_queue.py`). No migration or schema change.

- **Fence on every write.** `create_generation_and_extraction`, `insert_chunks_batch`,
  `insert_embeddings_batch` and `JobQueue.set_step` first lock the job row through `lock_fenced_job`
  (owner, `claim_generation`, `status = 'LEASED'`, `lease_until > clock_timestamp()`). A mismatch raises
  `LeaseLost` and writes nothing. Chunk and embedding writes also require the target generation to
  belong to this claim (`job_id`, `claim_generation`) and to still be `BUILDING`; otherwise `LeaseLost`
  (chunks) or `ValueError` (embeddings: the chunk is not staged by this attempt). Pure argument checks
  (batch size, language, vectors, fingerprint) run before any SQL.
- **Exception: `mark_generation_failed(lease, generation_id)` takes no fence.** A worker that lost its
  lease must still record its own failure. Safety is in the WHERE clause: job, tenant, `claim_generation`
  and `status = 'BUILDING'`. It sets the generation FAILED and then its BUILDING extraction FAILED, and
  returns `False` without touching anything for a READY or FAILED generation, another claim's
  generation, or a generation of another job. The active pointer and document rows are never touched.
- **One generation per claim.** A second create for the same `(job_id, claim_generation)` raises
  `GenerationAlreadyStaged`; it never reuses the earlier generation. Each claim gets fresh generation
  and extraction UUID4s.
- **Batches.** At most 200 rows per call (`MAX_BATCH_ROWS`), each call in its own short transaction.
  Plan 8.3 suggests about 100; the cap is the hard limit.
- **Chunk rows.** Inserted with `search_vector = to_tsvector(<config>, content)` and
  `identifier_vector = to_tsvector('simple', content)` computed in SQL. Tenant comes from the lease;
  document and version come from the caller and are checked by the composite FKs.
- **Language mapping (fixed allowlist, never client text in SQL).** `en` -> `english`, `es` -> `spanish`,
  `und` -> `simple` (`language_config_for`). Any other value raises `ValueError`.
- **Embeddings.** Each vector must have exactly 1024 finite floats, be nonzero and have norm within
  1e-3 of 1 (`validate_embedding_vector`), else `ValueError`; nothing is repaired. A row's
  `content_hash` must equal the staged chunk's hash. Duplicate chunk IDs in one batch are rejected.
  The DB trigger still requires the generation's embedding profile.
- **Failed-generation rule.** A failed attempt leaves its generation FAILED (and its extraction FAILED).
  It never deletes data, and it never changes a READY generation or the version's active pointer.
  Staged rows of a FAILED generation may be cleaned up later (MVP-029).
- **Object key for the structured extraction (MVP-021a).**
  `derived/<sha256(tenant_id)>/<document_id>/<version_id>/<generation_id>/extraction.json`
  (`adapters/storage/keys.py`, `derived_artifact_key`). The generation ID is unique per claim, so an
  attempt never overwrites another attempt's artifact. Raw tenant IDs, user filenames and collection IDs
  never appear in the key.
- **Job step vocabulary.** `domain/jobs.py` `JobStep`: `DOWNLOAD`, `PARSE`, `CHUNK`, `EMBED`, `STAGE`,
  `PUBLISH`. The DB CHECK on `processing_jobs.step` only bounds the length (1..64), so the domain
  enforces the set. `JobQueue.set_step` rejects any other value before SQL, and a stale fence raises
  `LeaseLost` with no change.
- **Not in this issue.** Pipeline orchestration, the handler wiring, publication (MVP-022) and the
  structured JSON object write (the caller stores it before the extraction row is created).

## Pipeline orchestration (MVP-021b)

Implemented in `application/indexing_service.py` (`IndexingService`), `worker/pipeline.py`
(`IndexingPipelineHandler`) and the optional artifact `identity` block in `adapters/parsing/artifact.py`.
Publication is MVP-022: nothing here marks a job SUCCEEDED, sets `active_index_generation_id`, sets
the document search pointer, or marks a generation READY.

- **Entry point.** `IndexingService.stage(lease, should_stop) -> GenerationReceipt`. Collaborators are
  injected: unit of work, `ObjectStore`, a parsing runner (`ParsingStep`: `run`/`cancel`), the `Chunker`
  port, the `EmbeddingProvider` port, a progress object (`JobQueue`: `heartbeat`/`set_step`), `Settings`,
  and `tokenizer_identity` (the `TokenizerPort.identity` string, keyword-only). Keyword-only
  `embed_batch_size` (default 4) and `repository_factory` are test seams. `IndexingService.cancel()`
  forwards to `ParsingStep.cancel()`.
- **Order and transactions.** `DOWNLOAD` (one read txn: version lineage and the tenant's ACTIVE
  profile; `check_profile_matches`), then the original is streamed to a private
  `tempfile.TemporaryDirectory` with SHA-256 and size computed while reading (cleaned in `finally`).
  `PARSE` (`ParsingStep.run`), `CHUNK` (`Chunker.chunk`, `max_tokens` 512, `overlap_tokens` 64). No DB
  session is open during IO, parsing or embedding. Then one fenced txn creates the BUILDING generation
  and extraction, then the artifact is written to `derived_artifact_key(...)`, then `EMBED` and
  `STAGE` run in groups of at most 100 chunks: each group is embedded in batches of 4 with no
  transaction open, and then staged in one short fenced txn (`insert_chunks_batch` then
  `insert_embeddings_batch`). `STAGE` ends with a count check (chunks == embeddings == produced).
- **Ids.** The generation and extraction IDs are UUID4 values generated per call and passed to
  `IndexingRepository.create_generation_and_extraction(generation_id=, extraction_id=)`. These are new
  optional keyword arguments (defaults keep the MVP-021a behavior). The extraction ID is needed before
  the rows exist because chunk IDs are UUID5 over it. Each claim gets fresh IDs.
- **Artifact write order (decision).** The extraction row is created first, then the JSON is written.
  The extraction stays BUILDING and unpublished, so the order is safe. A failed write marks the
  generation FAILED.
- **Artifact identity block (additive, still schema_version 1).** `build_artifact`/`serialize_artifact`
  accept `identity=`. When given, the top-level key `identity` (a JSON object) is written. `load_artifact`
  accepts that optional key and returns it as `CanonicalArtifact.identity`. Artifacts without the key are
  unchanged. Keys written by the service: `schema_version`, `generation_id`, `extraction_id`,
  `pipeline_fingerprint`, `source` (`sha256`, `size_bytes`, `mime_type`), `parser` (`id`, `version`,
  `options_hash`), `tokenizer` (`identity`), `chunking` (`algorithm_version`, `max_tokens`,
  `overlap_tokens`, `special_token_overhead`), `embedding` (`profile_id`, `model_id`, `model_revision`,
  `dimensions`, `preprocessing_hash`). Bytes are canonical JSON (sorted keys, compact separators,
  UTF-8, `ensure_ascii=False`).
- **Failure rule.** Any exception after the generation rows are attempted calls
  `IndexingService.abandon_generation` (`mark_generation_failed` in its own short txn). Secondary errors
  are logged and swallowed, then the original exception is re-raised. Only this claim's BUILDING
  generation is touched. A lost lease (`LeaseLost`) is re-raised unchanged by the service.
- **Typed codes (public, upper-snake).** Retryable: `STORAGE_UNAVAILABLE`, `EMBEDDING_UNAVAILABLE`,
  `JOB_INTERRUPTED` (shutdown requested at a read, batch or group boundary), and any `RetryableJobError`
  from `ParsingStep` (for example `PARSE_INTERRUPTED`). Terminal: `SOURCE_UNAVAILABLE`,
  `SOURCE_HASH_MISMATCH` (size or SHA-256 differs; a longer object stops before it is fully written),
  `EMBEDDING_PROFILE_MISSING`, `EMBEDDING_PROFILE_MISMATCH`, `EMBEDDING_INPUT_INVALID`,
  `EMBEDDING_OUTPUT_INVALID` (wrong count, dimensions, norm; never repaired), `ARTIFACT_WRITE_FAILED`
  (conflict), `STAGING_COUNT_MISMATCH`, `TOO_MANY_CHUNKS` (checked against `Settings.max_chunks`; never
  truncated), `NO_EXTRACTABLE_TEXT` (also when the chunker returns nothing), and each `ChunkingError`
  code verbatim. Parse failures keep the `ParsingStep` code.
- **Lease checks.** Before every embedding batch: `should_stop()` first, then
  `JobQueue.heartbeat(lease, lease_seconds=Settings.worker_lease_seconds)`. `False` raises `LeaseLost`
  and no further batch or group is embedded. Each staging txn is fenced by the repository's own
  `lock_fenced_job`, so a stale lease writes nothing.
- **Handler (`IndexingPipelineHandler`).** `handle` calls `stage`, then `set_step(PUBLISH)`, then the
  injected `publish(lease, receipt)`. The default `publication_pending` raises
  `RetryableJobError("PUBLICATION_PENDING")`, so the job is never SUCCEEDED before MVP-022. A failed or
  interrupted publish marks the attempt's generation FAILED (`abandon_generation`) and re-raises. A
  `LeaseLost` from `stage` or `publish` becomes `RetryableJobError("LEASE_LOST")`, and the scheduler's
  fenced `fail` then ignores the stale claim. `cancel()` forwards to the parsing child.
- **Steps written.** `DOWNLOAD`, `PARSE`, `CHUNK`, `EMBED` (before the group loop), `STAGE` (before
  the count check), `PUBLISH` (before publish). Each write is fenced through `JobQueue.set_step`.
- **Deliberate limits.** The embed batch size is a constant (4, plan 8.3), not a Settings field. The
  tokenizer identity is injected because `TokenAwareChunker` does not expose it. `worker/main.py` wiring
  is MVP-021c and is not changed here. The unit and integration suites use a deterministic word
  tokenizer and a deterministic 1024-dim embedder, which prove relational behavior only, not retrieval
  quality or real BGE-M3 output.

## Worker wiring (MVP-021c)

Implemented in `worker/wiring.py` (factory), `worker/main.py` (selection, startup load, exit codes),
`adapters/embeddings/fake.py` and `adapters/embeddings/bge_m3.py`. Publication is still MVP-022: the
default publish raises `PUBLICATION_PENDING`, so no job reaches SUCCEEDED.

- **Selection.** `select_handler(settings, unit_of_work=, queue=)` returns `SelectedHandler(handler,
  model)`. Without the test seam it builds the real `IndexingPipelineHandler` through
  `build_pipeline`. `model` is the `BgeM3EmbeddingProvider` when `embedding_backend=bge_m3`, otherwise
  `None`. `DKMS_WORKER_TEST_HANDLER=block` (test environment only) still selects `BlockingTestHandler`.
  `UnimplementedHandler` is no longer selected by the worker.
- **Collaborators** (`build_pipeline`/`build_service`, keyword overrides for tests only):
  `S3ObjectStore` (`storage_backend=s3` only; any other value is a configuration error, since the worker
  has no fake store), `ParsingStep.from_settings` (isolated child), `load_tokenizer_from_settings` with
  `TokenAwareChunker(tokenizer, max_chunks=Settings.max_chunks)`, and the embedder:
  `provider_from_settings` for `bge_m3`, `FakeEmbeddingProvider` for `fake`. `tokenizer_identity` is
  `tokenizer.identity`. Building opens no DB connection and reads no weights.
- **Fake embedder.** `FakeEmbeddingProvider` has the seeded profile identity (BAAI/bge-m3 at the pinned
  revision, the current preprocessing hash, 1024 dimensions). It returns deterministic unit vectors. It
  refuses construction when `DKMS_ENVIRONMENT=production`. It proves relational contracts only.
- **Startup load (bounded).** Before the scheduler is built, `load_embedding_model` runs
  `BgeM3EmbeddingProvider.load()` in a daemon thread and joins it for
  `DKMS_EMBEDDING_LOAD_TIMEOUT_SECONDS` (default 600). A timeout, a loader exception or a verification
  failure logs the exception type or a fixed message only, and the process exits with `EXIT_RUNTIME_ERROR`
  (1) without claiming a job. Missing or unreadable manifest, tokenizer or model config, or an unusable
  store, exits with `EXIT_CONFIG_ERROR` (2), and the message names no path, DSN or secret.
- **Load failure memory (bge_m3).** The first failed load is remembered. Each later `load()`,
  `embed_documents` or `embed_query` raises `EmbeddingUnavailable` at once: no re-hash of the 2.27 GB
  weights and no second loader call, until the process restarts. Artifact (`ModelArtifactError`) and
  loader exceptions are mapped to `EmbeddingUnavailable` on the document and query paths.
- **Exit codes.** Unchanged: 0 clean, 1 runtime (including startup load failure), 2 configuration.
- **Not in this issue.** Publication (MVP-022), the compose `ml`-profile run against a real model in
  this repository, and any change to the staging or handler contracts above.

## Fenced publication (MVP-022)

Implemented in `application/publication_service.py` (`PublicationService(unit_of_work)`,
`publish(lease, receipt) -> PublicationResult`, `PublicationDenied(code)`) and
`adapters/db/repositories/publication.py` (`PublicationRepository(session)`, never commits). The
worker adapter is `worker/wiring.py` (`publish_adapter`, `publication_failure`). `PublicationResult`
is unchanged. Migrations are unchanged.

- **One transaction.** `publish` runs in one `UnitOfWork.transaction()`. No object IO, parsing or model
  call runs inside it. Any denial raises before COMMIT, so nothing is written.
- **Lock order (always):** job (`JobRepository.lock_fenced_job`, the fence) -> document `FOR UPDATE` ->
  version `FOR UPDATE` -> current search version `FOR UPDATE` (only when it is another version) ->
  generation `FOR UPDATE` -> extraction `FOR UPDATE`. Publications of one document serialize on the
  document row. The advisory locks of migration 0004 are taken by the deferred triggers at COMMIT,
  after these row locks.
- **Fence.** The job lock uses the queue fence: owner, `claim_generation`, `status = 'LEASED'` and
  `lease_until > clock_timestamp()`. The final job UPDATE repeats the fence, so an expiry during the
  transaction also rolls back.
- **Checks (all under the locks, set-based SQL).** Generation belongs to the job, claim, document,
  version and tenant, and is `BUILDING`. Fingerprint equal in the lease, the receipt and the
  generation. Generation profile equals the receipt profile. The extraction is the receipt's, belongs
  to the generation and is `BUILDING`. Chunk count equals `expected_chunk_count` and is greater than
  zero. Embeddings equal chunks, no chunk lacks an embedding for the profile, every embedding has the
  generation profile, and every `content_hash` equals its chunk's hash (violating rows counted in SQL).
- **Writes, in order:**
  1. `extractions` `BUILDING -> READY` (allowed while the generation is still BUILDING; the guard only
     blocks changes once the generation is READY).
  2. `index_generations` `BUILDING -> READY` with `chunk_count` and `ready_at = clock_timestamp()`.
  3. `document_versions`: `active_index_generation_id = generation`, `index_status = 'READY'`,
     `error_code` and `error_summary` NULL.
  4. Pointer rule (table below).
  5. `processing_jobs`: fenced `LEASED -> SUCCEEDED`, `step = 'PUBLISH'`, `lease_owner`, `lease_until`,
     `last_error_code` and `last_error_detail` NULL, `updated_at = clock_timestamp()`.
  6. `audit_events`: action `INDEX_PUBLISHED`, outcome `SUCCESS`, actor `system:worker`, request ID
     `job:<job_id>`, document and version IDs, metadata `generation_id`, `job_id`, `claim_generation`,
     `promoted`, `chunk_count`. No keys, no content.
- **Pointer rule.** `cand` is this version's `version_number`; `cur` is the search version's number
  (NULL when none). `documents.current_version_id` is never changed.

  | Case | `documents.search_version_id` / `row_revision` | Previous search version | This version | `promoted` |
  |---|---|---|---|---|
  | none, or `cand > cur` | set to this version / `+1`, `updated_at` | SUPERSEDED (its active generation kept) | READY | true |
  | `cand == cur` (reindex of the searchable version) | unchanged / unchanged | (is this version) | READY, active replaced; older generation stays READY | false |
  | `cand < cur` (historical) | unchanged / unchanged | unchanged | SUPERSEDED, active generation readable | false |

- **Idempotent replay.** When the fence query returns no row, the service reads (no lock). It returns
  the committed result, with no write, only when the job is `SUCCEEDED` with the same
  `claim_generation`, the receipt's generation is `READY` for this job, claim, document and version,
  its fingerprint and profile match, the version's active generation is that generation, and the
  count, profile and hash checks still pass. `promoted` is whether the search pointer names the
  version. Any other fence failure is `LEASE_LOST`. A `SUCCEEDED` job of the same claim with another
  generation is `GENERATION_MISMATCH`. The replay identifies the caller by `claim_generation` and
  generation ID, because `lease_owner` is cleared on success.
- **Denial codes** (`PublicationDenied.code`): `LEASE_LOST` (fence mismatch or expired, or the job
  moved to another claim); `GENERATION_MISMATCH` (wrong job, claim, document, version or tenant, not
  `BUILDING`, extraction not the receipt's or not `BUILDING`, or a generation that is not the active one
  on replay); `COUNT_MISMATCH` (chunks differ from the receipt, zero chunks, or embeddings differ from
  chunks, or a chunk lacks an embedding); `PROFILE_MISMATCH` (generation profile differs from the
  receipt, or an embedding has another profile); `HASH_MISMATCH`; `FINGERPRINT_MISMATCH`;
  `VERSION_STATE` (document or version row missing, or the search version missing); `INTEGRITY`
  (a `sqlalchemy.exc.IntegrityError` from a row write or a deferred trigger at COMMIT; the raw text is
  chained only for the private log, never placed in the code). Any other database error propagates.
- **Handler contract change (scheduler).** `IndexingPipelineHandler(service, queue, *, publish)` now
  requires `publish` (no default). `publish_adapter` maps `LEASE_LOST` to retryable `LEASE_LOST`.
  Other denials become terminal `PUBLICATION_<CODE>`, and `VERSION_STATE` becomes
  `PUBLICATION_VERSION_STATE`. A failed or interrupted publish marks the attempt's generation FAILED (as
  in MVP-021b) and re-raises. `publication_pending` is kept only as an explicit not-published seam for
  tests. The scheduler accepts a normal handler return only when `JobQueue.is_succeeded(lease)` is true
  (job `SUCCEEDED` for this `claim_generation`). Otherwise it records `HANDLER_RETURNED`. If that read
  fails, nothing is recorded and the lease expires.
- **Lock-free observation.** `JobQueue.is_succeeded` is a read-only, unlocked query. It is the only new
  queue method.
- **Limits.** Deadlock is avoided by the document lock order. Two publications of different documents
  share no version row. PostgreSQL would still abort a deadlock, and that would surface as
  `OperationalError`, not as a denial; none was observed in the concurrency tests (3 rounds of two
  publishers behind a barrier).

## Processing and evidence reads (MVP-023a)

Three read-only routes (`src/dkms/api/v1/processing.py`, `ReadService.processing|extraction|chunks`,
`adapters/db/repositories/processing.py`). Reindex is MVP-023b and is not part of this contract.

- **Authorization.** Document read predicate (same tenant AND (owner OR TENANT OR admin)). Missing,
  other-tenant, unreadable and foreign-version requests all return the identical
  `404 DOCUMENT_NOT_FOUND` and write one `ACCESS_DENIED` audit row (`metadata.action` is `processing`,
  `extraction` or `chunks`, requested IDs only).
- **Evidence source.** Only `document_versions.active_index_generation_id` joined to a `READY`
  generation and a `READY` extraction of that generation. No other generation is reachable, so
  BUILDING and FAILED rows never match. No version without an active generation is served:
  `409 INDEX_NOT_READY`. Historical SUPERSEDED versions with an active generation are served.
- **Processing DTO.** `ProcessingView` is unchanged. `JobView.last_error_detail` is always `null`: the
  queue never writes a detail string, and the service never copies it. `last_error_code` is the typed
  code. Jobs are the document's 20 newest (no cursor). Job rows are read only after authorization.
- **Extraction DTO.** `ExtractionView` (new) carries no key, bucket, parser internals or artifact
  `identity`. The artifact is read from the object store with `ObjectStore.open_stream`, outside any
  transaction, and parsed with `load_artifact`. Its `version_id`, `generation_id` and `extraction_id`
  must equal the rows, or the response is `500 INTERNAL_ERROR`. Object failures are `503
  STORAGE_UNAVAILABLE` (unavailable) or `500 INTERNAL_ERROR` (anything else), with no key in the
  message or log. Blocks are paged by ordinal with `limit` 1..200 (default 50).
- **Chunk DTO.** `ChunkView` (new) carries `generation_id` on each item, so the list stays `Page[T]`.
  The SQL joins `document_versions.active_index_generation_id = chunks.index_generation_id` and a READY
  generation, all with tenant, document and version equality. Keyset on `ordinal` ASC, `limit` 1..100
  (default 20).
- **Cursors.** Opaque base64url JSON triples `[tag, generation_id, ordinal]`: tag `b` for blocks, `h`
  for chunks, validated by the strict codec in `dkms.api.schemas.common`. The generation must equal the
  current active generation, else `422 VALIDATION_ERROR` (`cursor is invalid`). A cursor of another
  kind is `422`.
- **Errors.** `404 DOCUMENT_NOT_FOUND`, `409 INDEX_NOT_READY`, `422 VALIDATION_ERROR`,
  `503 STORAGE_UNAVAILABLE`, `500 INTERNAL_ERROR`. Bodies are sanitized.
- **Artifact cache.** After authorization and active-generation resolution on every request, the
  API process may reuse a fully validated parsed artifact keyed by tenant, version, generation and
  extraction IDs. The process-local LRU holds at most four entries and an estimated 32 MiB of
  Python object graph; larger artifacts are served but not retained. Concurrent cold reads for
  the same key are coalesced. Failed reads and validation failures are never cached. Cache eviction,
  a cold read, or a separate API process can still require a full object read and parse.
- **Known limit.** A cold extraction page still loads and validates the whole artifact (up to the
  64 MiB read safety cap). The cache reduces repeated object I/O and parsing for later pages handled
  by the same API process; it does not reduce cold-read peak memory.


## Reindex (MVP-023b)

`POST /v1/documents/{document_id}/versions/{version_id}/reindex` (`src/dkms/api/v1/reindex.py`,
`application/reindex_service.py` with `ReindexService(session_factory, settings)` and
`request_reindex(identity, document_id, version_id) -> ReindexResult`, `ReindexError(code, status,
detail)`). `JobRepository.insert_pending_reindex_job` and `is_active_job_conflict` in
`adapters/db/repositories/jobs.py`. `DocumentRepository.version_belongs_to_document`. Schema
`ReindexAccepted` and `ReindexLinks` in `api/schemas/processing.py` (snapshot `reindex_accepted.json`).
No migration. No new error code: `REINDEX_ALREADY_RUNNING` (409) and `DOCUMENT_NOT_FOUND` (404) already exist.

- **Request.** Body is exactly `{}` (`ReindexRequest`, `extra=forbid`); a missing or non-empty body is
  `422 VALIDATION_ERROR` before any service call. No `Idempotency-Key`.
- **Authorization.** Write predicate (`document_write_predicate`: same tenant AND (owner OR same-tenant
  admin)) and ACTIVE. A TENANT-visible document grants read only, so a non-owner gets `404`. Archived
  documents are `404 DOCUMENT_NOT_FOUND`, the same rule as attach (archived documents are not writable).
  Other tenant, missing document and a version of another document are the same `404` body.
- **Transaction (one, short, no IO).** (1) `documents` row `FOR UPDATE` through `lock_writable`; it is the
  only lock taken. Publication takes the same document lock first, so the two serialize. (2) The version
  is checked to belong to the document (no lock). (3) `INSERT` of one `PENDING` `REINDEX_VERSION` job:
  `attempts 0`, `max_attempts = worker_max_attempts`, `claim_generation 0`, `next_attempt_at =
  clock_timestamp()`, `pipeline_fingerprint = compute_pipeline_fingerprint(settings)` (the current
  pipeline), `run_key = uuid4()`. No existing job row is locked. (4) Audit `REINDEX_REQUESTED`, outcome
  `SUCCESS`, metadata `{job_id, version_id}`, document and version IDs.
- **One active job.** The partial unique index `uq_processing_jobs_one_active_per_version`
  (`PENDING`, `LEASED`, `RETRY_WAIT`) is the authority. Its violation at flush is
  `409 REINDEX_ALREADY_RUNNING` with a fixed detail. There is no SELECT-then-insert guard. A `SUCCEEDED`
  or `DEAD` job does not block a new request. Two concurrent requests on one document serialize on the
  document lock: one `202`, one `409`, one job row. A denial writes no audit row (the write-denial
  convention of the version and collection services).
- **Response.** `202`, `Location: /v1/documents/{document_id}/processing`, body `ReindexAccepted`
  `{job_id, document_id, version_id, kind: "REINDEX_VERSION", status: "PENDING", links: {processing}}`.
  No object key, generation ID, run key or fingerprint is returned.
- **What does not change.** No document version row, no `documents` pointer (`current_version_id`,
  `search_version_id`) and no `row_revision`, no `document_versions.index_status`/`error_code`, no
  active generation. The searchable generation keeps serving until a worker publishes. The worker side
  is unchanged: claim marks `PROCESSING` and failure marks `FAILED`/`RETRY_WAIT` only while the version
  has no active READY generation (MVP-016a). Publication (MVP-022) with `cand == cur` replaces the
  active generation and keeps the pointer; a historical version (`cand < cur`) never promotes.
- **Limits.** The job table allows only one active job per version, so a reindex cannot run beside an
  upload's indexing job for the same version (409). Each request creates a new job, so a reindex of a
  version whose active job is still running is refused, not queued.

## Shared search scope (MVP-024)

Module: `src/dkms/adapters/db/scope.py` (the search section). This is the one authorization and
candidate scope for lexical (MVP-025), vector (MVP-026) and final hydration. It has no route and no
ranking; those issues only add ORDER/LIMIT, columns or score joins to the statement it returns.

- **`search_read_transaction(session_factory)`.** One short transaction: `SET TRANSACTION ISOLATION
  LEVEL REPEATABLE READ READ ONLY` as its first statement. Authorization (`resolve_scope`), candidate
  selection and hydration all run on that session, so one response never mixes two memberships or
  archival states. `resolve_scope` checks `current_setting('transaction_isolation')` and
  `transaction_read_only` first and raises `RuntimeError` on any other session. No DB transaction is
  open during query embedding; the embedding happens before this transaction starts.
- **`resolve_scope(session, identity, command, version_scope) -> SearchScope`.** `validate_search_command`
  runs first (`ValidationError`, 422 territory, no DB read). `version_scope` must equal
  `command.version_scope`. Then, inside the snapshot:
  - `collection_ids` supplied: the rows of `collections` selected under `tenant_id = identity.tenant_id
    AND <collection_owner_predicate> AND lifecycle_status = 'ACTIVE'` must equal the requested set.
  - `version_scope = explicit`: the rows of `document_versions` joined to `documents`, selected under
    `tenant_id = identity.tenant_id AND <document_read_predicate> AND documents.lifecycle_status =
    'ACTIVE'`, must equal the requested set. A readable version with no active generation is allowed
    and yields no chunks.
  - Any mismatch, including mixed valid and invalid IDs, raises `ScopeNotFound`. It is the only
    authorization failure: missing, archived, other owner, other tenant and malformed-by-existence are
    indistinguishable. The message is fixed (`"Search scope not found."`) and carries no IDs. The
    caller maps it to one uniform `404` (a later issue).
  - `document_types` and `reference` are pure values (no query). `SearchScope` can be constructed only
    by `resolve_scope`; direct construction raises `TypeError`.
- **`eligible_chunks_stmt(scope) -> Select[ChunkRow]`.** Every joined table is also equated on
  `tenant_id` and on the composite lineage columns. The tenant comparison is a top-level AND term. The
  document read predicate is `document_read_predicate(identity)` (same tenant AND (owner OR TENANT OR
  admin)). The admin term is the Python-side `identity.is_admin`; for an admin the owner/visibility
  disjunction compiles away. Client values are bound parameters only; arrays are typed
  (`ARRAY(UUID)`, `ARRAY(TEXT)`). Full-filter example (published scope, `collection_ids` of two IDs,
  `document_types=['permit']`, reference `PERMIT/REF-1`, PostgreSQL psycopg dialect, columns elided):

  ```sql
  SELECT chunks.id, ... (all ChunkRow columns)
  FROM chunks JOIN index_generations ON index_generations.tenant_id = chunks.tenant_id AND index_generations.document_id = chunks.document_id AND index_generations.document_version_id = chunks.document_version_id AND index_generations.id = chunks.index_generation_id JOIN document_versions ON document_versions.tenant_id = chunks.tenant_id AND document_versions.document_id = chunks.document_id AND document_versions.id = chunks.document_version_id AND document_versions.active_index_generation_id = chunks.index_generation_id JOIN documents ON documents.tenant_id = chunks.tenant_id AND documents.id = chunks.document_id
  WHERE chunks.tenant_id = %(tenant_id_1)s::VARCHAR AND documents.tenant_id = %(tenant_id_2)s::VARCHAR AND (documents.owner_user_id = %(owner_user_id_1)s::VARCHAR OR documents.visibility = %(visibility_1)s::VARCHAR) AND documents.lifecycle_status = %(lifecycle_status_1)s::VARCHAR AND index_generations.status = %(status_1)s::VARCHAR AND documents.search_version_id = document_versions.id AND documents.doc_type = ANY (%(param_1)s::TEXT[]) AND (EXISTS (SELECT document_references.document_id
  FROM document_references
  WHERE document_references.tenant_id = documents.tenant_id AND document_references.document_id = documents.id AND document_references.ref_type = %(ref_type_1)s::VARCHAR AND document_references.ref_id = %(ref_id_1)s::VARCHAR)) AND (EXISTS (SELECT collection_documents.document_id
  FROM collection_documents JOIN collections ON collections.tenant_id = collection_documents.tenant_id AND collections.id = collection_documents.collection_id
  WHERE collection_documents.tenant_id = documents.tenant_id AND collection_documents.document_id = documents.id AND collection_documents.collection_id = ANY (%(param_2)s::UUID[]) AND collections.lifecycle_status = %(lifecycle_status_2)s::VARCHAR AND collections.tenant_id = %(tenant_id_3)s::VARCHAR AND collections.owner_user_id = %(owner_user_id_2)s::VARCHAR))
  ```

  Explicit scope replaces `documents.search_version_id = document_versions.id` with
  `document_versions.id = ANY (%(param)s::UUID[])`. With no collection filter the collection EXISTS is
  absent. Collections are one EXISTS over all requested IDs, so a document in several selected
  collections appears once. Both EXISTS subqueries use `correlate_except` so their own tables are never
  correlated to an outer query: callers must not rely on the collection tables in an outer FROM.
- **`eligible_chunk_ids_subquery(scope)`.** The same predicates as a named CTE `eligible_chunk_ids(id)`,
  for `IN`/join use by later queries.
- **`hydrate_chunks_stmt(scope, chunk_ids)`.** `eligible_chunks_stmt(scope)` plus
  `chunks.id = ANY (%(param)s::UUID[])`. The same scope is re-applied in the same snapshot; IDs outside
  the scope never return. Duplicate IDs are removed; the caller never passes an unscoped ID set to a
  response.
- **Tests.** `tests/security/test_search_scope.py` (compiled SQL: top-level tenant term, per-table
  tenant equality, bound-only payloads, typed arrays, admin/member difference) and
  `tests/integration/test_search_scope.py` (exact expected sets from the version's active generation,
  whole-request 404 cases, membership changes without reindex, hydration, the repeatable-read
  concurrent detach/archive case, injection strings through PostgreSQL).

## Lexical candidates (MVP-025)

Module: `src/dkms/adapters/db/postgres_search.py`. Function `keyword_candidates(session, scope, query,
*, limit=50) -> list[KeywordCandidate]` runs on the MVP-024 snapshot session with a resolved
`SearchScope`. `keyword_candidates_stmt(scope, query, limit=50)` returns the same statement as a
`Select`. It has no route and no fusion. MVP-026 consumes the list.

- **Candidate source.** Both branches start from `eligible_chunks_stmt(scope)`. The module adds no
  tenant, owner, visibility, lifecycle, generation or collection predicate of its own.
- **Lexical branch (Stage 1 text; the query side changed in S11-014d, see its section).** An eligible chunk matches when either holds:
  - FTS in its own language config: `search_vector @@ websearch_to_tsquery(cfg, query)` where
    `language_config = cfg`, for `cfg` in `english`, `spanish`, `simple` (the fixed allowlist, matching
    `language_config_for`: en->english, es->spanish, und->simple). A chunk is never matched with a
    foreign config.
  - The identifier vector: `identifier_vector @@ websearch_to_tsquery('simple', query)`.
  - A document title, filename or reference equal to the query does NOT by itself make a chunk a
    lexical candidate. Those document-exact hits reach results only through the anchor branch below.
    The lexical `WHERE` clause is the FTS-or-identifier predicate above and nothing else.
- **Exact flag (`exact_match`).** Set to 1 on a lexical-branch chunk when either holds: (a) its
  document's title, authorized version filename or reference equals the normalized query
  (`lower(btrim(documents.title))`, `lower(btrim(document_versions.original_filename))` of the chunk's
  own version, or `lower(btrim(document_references.ref_id))`); or (b) the query is identifier-like and
  its tokens occur adjacently in the chunk (`identifier_vector @@ phraseto_tsquery('simple', query)`).
  A query is identifier-like (`is_identifier_like`, pure) when it contains a digit, or a connector
  character from `- _ / . : #` that sits between two alphanumeric characters (Unicode letters count).
  Examples: `ZON-2024-001`, `A/12`, `PERMIT_REF-1`, `BP.2026` are identifier-like; `setbacks`,
  `What are the setbacks?`, `setbacks.`, `-foo-`, `a, b` and quoted text are not. Sentence punctuation
  therefore never enables the phrase boost. A plain word never makes a chunk exact through content alone.
  Exact is therefore a property of the lexical hit, not a second way to become a candidate.
- **Normalization.** `normalize_exact_term`: NFC, runs of whitespace collapsed, trimmed, lower-cased.
  Empty results and results longer than 512 characters match nothing. Comparison is literal equality
  (no LIKE, no regex, no escaping required). Query text, normalized terms and config names are bound
  parameters. Config names come only from the fixed allowlist.
- **Anchor for exact-only document hits.** When title, filename or reference matches, no chunk of the
  document's active generation is a lexical match, and the chunk has the lowest ordinal in that
  generation, that chunk is returned as the citation anchor with `exact_match=True` and
  `keyword_score=0.0`.
- **Score.** `keyword_score` is `GREATEST(ts_rank_cd(search_vector, own-config query),
  ts_rank_cd(identifier_vector, simple query))`, a `float` (named `keyword_rank` at the API layer). It is
  0.0 for anchors and for exact-only matches.
- **Ordering and limit.** `ORDER BY exact_match DESC, keyword_score DESC, chunk_id ASC`, then
  `LIMIT 50` (`KEYWORD_CANDIDATE_LIMIT`). The two branches are combined with `UNION ALL`. They are disjoint, so
  each chunk appears at most once. `LIMIT` applies only after the scope predicate. `rank_position` is
  1-based and assigned after the query. No total count is computed.
- **Accent handling (observed).** Measured by `test_accent_behaviour_on_spanish_and_simple_configs_is_recorded`
  on the real Compose PostgreSQL: on the `spanish` config, `camión` and the unaccented `camion` both match a
  chunk containing `camión`; `depósito` and `deposito` match likewise. No `unaccent` dictionary or custom
  text search configuration is defined in `migrations/` (grep found none), so this comes from the built-in
  spanish configuration. Accent-insensitive matching is therefore NOT a guarantee of the contract; on the
  `und` config accents were NOT folded in Stage 1. From S11-014c, newly indexed `und` chunks use
  `dkms_simple` (accent-folding), so `camion` and `deposito` match too. Chunks indexed before S11-014c keep
  the old vectors until `REFRESH_LEXICAL` (S11-014e).
- **Empty or stopword-only queries.** Punctuation-only or stopword-only input produces no FTS match
  and an empty list, not a SQL error. Exact title/filename/reference equality can still produce
  results for such a query.
- **Indexes.** `ix_chunks_search_vector` and `ix_chunks_identifier_vector` (GIN, migration 0003) serve the
  FTS predicates. The integration test checks GIN usability with `enable_seqscan=off` on the
  predicate form. No fixed plan is asserted.
- **Tests.** `tests/unit/test_postgres_search_sql.py` (compiled SQL: shared predicates in both branches,
  bound payloads, no LIKE/regex, allowlist, normalization, identifier-like rule, ordering and limit).
  `tests/integration/test_postgres_search.py` (real PostgreSQL: en/es stemming and accents,
  identifier and reference ranking, filename and title equality, reference-only anchor, injection and
  punctuation inputs, unindexed and staged exclusion, owner/tenant/admin/collection/version parity
  with scope, subset of eligible, top 50, GIN usability).

## Lexical and identifier query (S11-014d, design 7.6, ADR-014 addendum)

Modules: `src/dkms/adapters/db/postgres_search.py` (lexical and identifier statements),
`src/dkms/domain/fusion.py` (three-branch RRF), `src/dkms/application/search_service.py` (candidate sets
and ranking), `src/dkms/config.py` (`search_identifier_weight`), `src/dkms/api/services.py` (wiring). No
route, DTO, enum value or OpenAPI change.

- **Candidate source.** Every candidate of every branch comes from `eligible_chunks_stmt(scope)`. The identifier
  branch joins `chunk_identifiers` to that statement. No predicate is added to the scope.
- **Lexical branch, new chunks** (`search_vector_simple IS NOT NULL`, indexed by S11-014c). A chunk matches when
  `search_vector @@ (websearch_to_tsquery('dkms_es', q) || websearch_to_tsquery('dkms_en', q))` or
  `search_vector_simple @@ websearch_to_tsquery('dkms_simple', q)`. The query side ORs the two language configs
  because a chunk's `search_vector` was built with one of them. Accent folding comes from the configs:
  `edificacion` finds `edificación`, and `camion` finds `camión` in an `und` chunk.
- **Lexical branch, legacy chunks** (`search_vector_simple IS NULL`: indexed before S11-014c, until
  `REFRESH_LEXICAL`). The Stage 1 predicate is unchanged: FTS in the chunk's own config
  (`language_config`, `english`, `spanish` or `simple`) or `identifier_vector @@ websearch_to_tsquery('simple', q)`.
  The two families are decided per row, so an existing generation loses no recall before its refresh.
- **Anchor branch.** Unchanged (title, filename or reference equal to the normalized query, lowest ordinal,
  no lexical hit in the generation). "No lexical hit" uses the same per-row lexical predicate.
- **Scores.** New chunks: `greatest(ts_rank_cd(search_vector, OR query), ts_rank_cd(search_vector_simple,
  dkms_simple query))`. Legacy chunks: the Stage 1 value. Default normalization in both.
- **Identifier branch** (`identifier_candidates`). Norms come from `extract_query_identifiers` with the
  enabled kinds (`DKMS_IDENTIFIER_PATTERNS`). The first 32 distinct norms, in query order, are used.
  - *Exact:* `chunk_identifiers.tenant_id = <scope tenant> AND identifier_norm = ANY(:norms)`, served by the
    B-tree `(tenant_id, identifier_norm)`. Order: number of distinct query norms the chunk carries (DESC),
    then chunk ID. `LIMIT 50`. Every kind counts, including `TITLE` and `DOCUMENT_REF`, so a document
    reference finds the first chunk of its document.
  - *Trigram fallback:* only for a norm with NO row in scope (one probe statement returns the norms that do),
    and only when `len(norm) >= 5` (`TRIGRAM_MIN_NORM_CHARS`). At most 4 such norms per query
    (`MAX_TRIGRAM_NORMS`). Statement: `identifier_norm % :norm` after `SET LOCAL
    pg_trgm.similarity_threshold = 0.6` (`TRIGRAM_SIMILARITY_THRESHOLD`) in the snapshot transaction. Order: best
    `similarity` (DESC), then chunk ID. An exact chunk is never repeated as a trigram candidate.
  - *Partial input only (driver decision, S11-014d option B; deviation from design 7.6, see ADR-014).* The
    fallback statement also requires `starts_with(identifier_norm, :norm)` (a bound prefix test, no LIKE) and
    `char_length(identifier_norm) > char_length(:norm)` (the stored norm is strictly longer). So
    `GP-2026-014` (norm `GP2026014`) finds `GP20260142`, while a full-length sibling such as `MVP030CENV2`
    against `MVP030CENV1`, or `GP-2026-0143` against `GP-2026-0142`, never matches, even above 0.6.
  - *Tiers:* exact candidates come first in the identifier ranking, then trigram candidates. Identifier rank
    is the position in that list.
  - *Why these rules.* A norm of 4 characters or fewer shares most of its trigrams with unrelated strings, so
    short partial input would pull noise. A norm that has an exact row must not pull similar identifiers
    next to the exact hit. The `%` operator can use the GIN trigram index (`ix_chunk_identifiers_norm_trgm`);
    `similarity(...) >= 0.6` could not, so it was not used.
  - *Cost per request.* One exact statement, one exact-norm probe, and at most four trigram statements. The
    identifier branch runs only when the query yields a norm.
- **Fusion (`fuse_rrf`).** `RRF = w_kw/(60 + r_kw) + w_vec/(60 + r_vec) + w_id/(60 + r_id)`, `k = 60`,
  defaults `w_kw = 1.0`, `w_vec = 1.0`, `w_id = 2.0` (`DKMS_SEARCH_IDENTIFIER_WEIGHT`, must be finite and
  greater than zero). An absent branch contributes 0. Duplicates inside one branch raise. Ties: chunk ID ASC.
  - *Keyword mode:* identifier and lexical branches are fused. `score_type` stays `keyword_rank`. The score is
    the chunk's lexical `keyword_score`, or 0.0 for a chunk matched only by the identifier branch. The
    returned list is therefore not sorted by score when identifier matches exist.
  - *Hybrid mode:* the three branches. `score_type` stays `rrf`.
  - *Semantic mode:* unchanged (cosine order, `cosine_similarity`).
- **Limits.** `KEYWORD_CANDIDATE_LIMIT` 50, `IDENTIFIER_CANDIDATE_LIMIT` 50, `MAX_QUERY_IDENTIFIER_NORMS` 32,
  `MAX_TRIGRAM_NORMS` 4. `command.limit` applies after fusion. No total counts.
- **Query text and identifiers are bound parameters.** No `LIKE`, no regex, no f-string or `text()` with client
  data. The only SQL constants are the config allowlist (`english`, `spanish`, `simple`, `dkms_es`, `dkms_en`,
  `dkms_simple`) and the fixed `SET LOCAL` line.
- **Known trade-offs (for review).**
  1. Inside the identifier list an exact chunk always precedes a trigram chunk. The fused score is still RRF,
     so a trigram chunk that is also a strong lexical hit can outscore an exact chunk that has no lexical hit.
  2. A chunk matched only by its identifier reports `keyword_rank` 0.0 in keyword mode.
  3. Many chunks sharing one common norm fill the 50 identifier slots by chunk ID. No diversification.
  4. `identifier_vector` is not part of the new-chunk predicate (the accent-folded vectors cover it).
  5. Partial prefixes are the only trigram matches. A query norm that is not a strict prefix of a stored norm
     never falls back, so a sibling identifier of equal length (found by the e2e acceptance module as
     `mvp030cenv2` against `mvp030cenv1`) returns nothing. A complete identifier that is absent from scope
     returns nothing unless a longer stored identifier starts with it.
- **Tests.** `tests/unit/test_fusion_s11_014d.py` (hand-calculated three-branch RRF, missing branches, ties,
  `w_id` effect, weight validation, keyword and hybrid fusion, semantic unchanged).
  `tests/unit/test_identifier_query_s11_014d.py` (norms, enabled kinds, fallback rules, threshold constant,
  compiled structure: bound payloads, `%` operator, B-tree probe, shared predicates once, legacy and new
  branches, setting bounds). `tests/integration/test_lexical_query_s11_014d.py` (real PostgreSQL: accent
  folding for `es` and `und`, legacy chunk through its own config, English superset of the Stage 1
  predicate, three forms of one permit number first in keyword and hybrid, BOE and cadastral references,
  document reference, trigram only without an exact row, exact before trigram, threshold 0.6 inside the
  snapshot, cross-tenant and private-document isolation, hidden documents not changing results, punctuation
  queries, adversarial inputs, EXPLAIN with `enable_seqscan = off` on the tenant-norm B-tree).

## REFRESH_LEXICAL copy path (S11-014e3, ADR-014 addendum)

Modules: `src/dkms/application/refresh_lexical_service.py` (`RefreshLexicalService`, the pure helpers),
`src/dkms/worker/refresh_lexical.py` (`RefreshLexicalHandler`, `refresh_publication_failure`),
`src/dkms/adapters/parsing/artifact.py` (`rebind_artifact`), `src/dkms/application/publication_service.py`
(`publish(..., expected_active_generation_id=)`), `src/dkms/adapters/db/repositories/indexing.py` (source reads,
`copy_embeddings_batch`, `complete_without_publication`), `repositories/jobs.py` (`succeed_fenced`). No migration, route,
DTO or OpenAPI change.

- **Source.** The version's active generation (`document_versions.active_index_generation_id`), read with the tenant,
  document and version predicates. It must be `READY`, its extraction `READY`, its `generation_embedding_status` row
  `COMPLETE`, and its `pipeline_fingerprint` equal to the job's. Otherwise `REFRESH_SOURCE_INVALID` (terminal).
- **Already current.** When the source's `lexical_fingerprint` equals `compute_lexical_fingerprint(settings)`, the job is
  recorded `SUCCEEDED` in the preflight transaction (fenced by lease and claim generation). No generation is created, no
  object is read or written, and no pointer moves.
- **Object IO (the only object calls of the copy).** Exactly one read of the source canonical artifact
  (`structured_json_object_key` of the source extraction, bounded by `MAX_ARTIFACT_BYTES`) and exactly one write of the
  rebound artifact under the new generation's own key, `derived_artifact_key(tenant, document, version, new generation)`.
  The rebound artifact (`rebind_artifact`) carries the new generation and extraction IDs, and is written with the
  indexing writer (`serialize_artifact`). A rebind to the same IDs reproduces the source bytes.
  - Missing, corrupt or over-limit source, or an identity mismatch with the source: `REFRESH_SOURCE_INVALID` (terminal).
  - Store outage on the read or the write: `STORAGE_UNAVAILABLE` (retryable). A write refused as a conflict:
    `ARTIFACT_WRITE_FAILED` (terminal).
  - The read and the rebind run before any row exists. The write runs after the generation row exists.
  - No transaction is open during either object call.
- **Copy.** One `BUILDING` generation and extraction for the source's embedding profile. The extraction copies
  `parser_id`, `parser_version`, `options_hash`, `page_count` and `language_detected`. Its `structured_json_object_key` is
  the new generation's own key (not the source's). `extracted_text_object_key` stays NULL. Chunks are read in ordinal
  order, at most 100 per batch (`REFRESH_BATCH_SIZE`). Each batch is one fenced transaction: `insert_chunks_batch` (new
  lexical vectors and identifier rows, with the title and document references on ordinal 0), then
  `copy_embeddings_batch`, one `INSERT ... SELECT` joined by ordinal and by the source content hash. A copied count that
  differs from the batch size is `REFRESH_SOURCE_INVALID`. Chunk IDs are `uuid5(new extraction id, str(ordinal))`, the
  indexing scheme. The language is the source's single `chunks.language_config` (`english` -> `en`, `spanish` -> `es`,
  `simple` -> `und`); a mixed source is refused.
- **Publication.** `PublicationService.publish(lease, receipt, expected_active_generation_id=source)`. The check runs after
  the version lock. A changed active generation is `PublicationDenied(GENERATION_MISMATCH)`, which the handler maps to
  terminal `REFRESH_SOURCE_CHANGED`. Other denials map as for index jobs (`PUBLICATION_<code>`; a lost lease is retryable
  `LEASE_LOST`). `generation_embedding_status` is not copied; publication inserts `COMPLETE`. The source stays `READY` and
  is no longer active.
- **Failure.** Any failure after the generation row is attempted marks this claim's `BUILDING` generation and its
  extraction `FAILED`, in its own transaction, then re-raises. The active generation is never written. An object written
  by a failed claim sits under its own FAILED generation's prefix and is removed by the reconciler's FAILED sweep.
- **Codes.** `REFRESH_SOURCE_INVALID`, `REFRESH_SOURCE_CHANGED` (terminal; in the closed dead-job label set),
  `STORAGE_UNAVAILABLE`, `ARTIFACT_WRITE_FAILED`, `DATABASE_ERROR` (retryable; a database error inside a copy transaction,
  with its text dropped), `STAGING_COUNT_MISMATCH`, `JOB_INTERRUPTED`, `LEASE_LOST`.
- **Object calls are the only IO.** No embedding provider, parser or chunker is used. The worker wiring passes the one
  object store to the index pipeline and to the refresh service.
- **Logs.** Job IDs and counts only.
- **Tests.** `tests/unit/test_refresh_lexical_s11_014e3.py` (pure helpers, handler contract with fakes, denial mapping,
  store-error classification, chunk IDs, wiring, direct-import guard). `tests/unit/test_artifact_rebind_s11_014e3.py`
  (rebind: writer parity, identity-only changes, text untouched, mismatch refused).
  `tests/integration/test_refresh_lexical_s11_014e3.py` (real PostgreSQL and S3 emulator: byte-equal vectors and identical
  chunks; exactly one source read and one new write, zero embedder calls; the extraction endpoint returns the same blocks
  for a refreshed version; the new key lies under the new generation prefix; keyword superset and newly hit accented and
  identifier queries; semantic ordering; multi-batch order and uuid5 chunk IDs; crash mid-copy and retry; shutdown between
  batches; lease theft; publication guard; already current; tenant isolation; forged lease; missing, corrupt and
  unavailable source; store outage on the write; reconciler removes an orphan).

## REFRESH_LEXICAL backfill (S11-014e4, ADR-014 addendum)

Modules: `src/dkms/application/refresh_lexical_backfill.py` (`RefreshBackfillService`, `skip_reason`,
`refresh_run_key`, `new_retry_run_key`, `REFRESH_RUN_KEY_NAMESPACE`), `src/dkms/adapters/db/repositories/refresh_backfill.py`
(the eligibility and insert SQL), `src/dkms/cli/refresh_lexical.py` (the command). No migration, route, DTO or OpenAPI
change. Runbook: `docs/runbooks/refresh-lexical-backfill.md`.

- **Command.** `python -m dkms.cli refresh-lexical enqueue [--apply] [--limit N] [--tenant-id T] [--retry-dead]
  [--page-size N]` and `python -m dkms.cli refresh-lexical status`. The runtime DSN (`DKMS_DATABASE_URL`) only. Limit 1..10000
  (default 100), page size 1..1000 (default 100), tenant ID 1..128 characters with no control characters. Exit codes:
  0 finished (a dry run included), 1 operational failure (the class name is printed, nothing else), 2 usage or configuration.
- **Stale.** An ACTIVE generation of a READY version whose `lexical_fingerprint` is NULL or differs from
  `compute_lexical_fingerprint(settings)`.
- **Eligible.** Stale, with a COMPLETE `generation_embedding_status` row, a READY extraction, no PENDING, LEASED or
  RETRY_WAIT job of any kind for the version, and a newest REFRESH_LEXICAL job that is not DEAD (or `--retry-dead`).
- **Skip reasons (closed set, first failing check).** `no_complete_embedding`, `extraction_not_ready`,
  `active_job_exists`, `dead_refresh_exists`; apply mode only: `insert_conflict` (the guarded insert wrote no row).
- **Job.** `kind` REFRESH_LEXICAL, `status` PENDING, `attempts` 0, `claim_generation` 0, `max_attempts`
  `DKMS_WORKER_MAX_ATTEMPTS`, `next_attempt_at` DB clock, `pipeline_fingerprint` the SOURCE generation's,
  `run_key` `uuid5(REFRESH_RUN_KEY_NAMESPACE, "<source generation id>:<lexical fingerprint>")`, or a fresh `uuid4` for a
  `--retry-dead` re-enqueue. The namespace is `1631a83b-eb3e-4c5a-92da-6e67805642ee`.
- **Idempotency.** A rerun is a no-op: the one-active index, `uq_processing_jobs_run` and `ON CONFLICT DO NOTHING` (no
  target) absorb every duplicate. The guarded INSERT repeats the predicates in the same statement.
- **Order and transactions.** Keyset pages ordered by the source generation `(created_at, id)`. One short transaction per
  wave (page). A dry run is `SET TRANSACTION READ ONLY`. `--limit` bounds the eligible versions of one run.
- **Audit.** `REFRESH_LEXICAL_ENQUEUED`, outcome `SUCCESS`, actor `system:reconcile`, one row per tenant per committed wave in
  the same transaction as its inserts, `document_id`, `document_version_id` and `collection_id` NULL, metadata exactly
  `{"enqueued": <int>, "retry_dead": <bool>}`.
- **Report (`enqueue`, stdout, `schema_version` 1, sorted keys, indent 2).** Top-level keys: `schema_version`, `command`
  (`enqueue`), `mode` (`dry-run` or `apply`), `limit`, `retry_dead`, `limit_reached`, `counts`. `counts` keys: `scanned`,
  `eligible`, `enqueued`, `would_enqueue` (dry run: the eligible count; apply: 0), `waves`, `skipped` (only the reasons that
  occurred, keys sorted). `limit_reached` is true when the run enqueued or would enqueue exactly `--limit` versions; more may
  remain. The report has no identifier and no content.
- **Report (`status`, stdout, `schema_version` 1).** Top-level keys: `schema_version`, `command` (`status`),
  `active_generations` (`current`, `stale`, `total`), `refresh_jobs` (`pending`, `leased`, `retry_wait`, `dead`; always all four).
- **Progress and errors.** stderr. Per wave: counts only. Errors: the exception class name only. No DSN, SQL text, tenant,
  title, content or identifier is printed.
- **Tests.** `tests/unit/test_cli_refresh_lexical_s11_014e4.py`, `tests/unit/test_refresh_lexical_backfill_s11_014e4.py`,
  `tests/integration/test_refresh_lexical_backfill_s11_014e4.py`.

## Dense retrieval and fusion (MVP-026)

Modules: `src/dkms/adapters/db/postgres_vector.py` (vector candidates, active profile lookup),
`src/dkms/domain/fusion.py` (pure RRF), `src/dkms/application/search_service.py` (service and
ranking). No route, DTO or hydration here (MVP-027). No ANN index, no reranker, no cache.

- **Flow.** `SearchService.search(identity, command)`: `validate_search_command` first. Semantic and
  hybrid embed the query before any DB transaction, through a bounded wait. Then ONE
  `search_read_transaction` (REPEATABLE READ, READ ONLY) runs
  `resolve_scope`, the lexical branch (keyword/hybrid), the active-profile check and the vector branch
  (semantic/hybrid). Ranking runs after the transaction closes.
- **Bounded query embedding (review-fix group 2).** Each `SearchService` owns ONE small pool
  (`_QueryEmbeddingPool`), not a thread per request. At most `embedding_max_inflight` calls
  (`DKMS_EMBEDDING_QUERY_MAX_INFLIGHT`, default 2, minimum 1) are admitted at once. A call holds its
  slot until the provider call really returns or raises, so a call whose requester timed out keeps
  counting while it runs. When every slot is busy, a new semantic or hybrid request fails IMMEDIATELY
  with `EmbeddingUnavailable("query embedding capacity is busy; retry later")` (503
  `EMBEDDING_UNAVAILABLE`), without waiting and without starting work. Workers are daemon threads,
  started lazily, at most `embedding_max_inflight` alive and reused. `ThreadPoolExecutor` is not used
  because its workers are joined at interpreter exit, so a call blocked on a cold model load could hang
  shutdown. Daemon workers never block exit. Keyword mode never touches the pool or the counter.
- **Timeout relation.** The service wait is DERIVED from the provider's query timeout:
  `service_embedding_timeout(provider_query_timeout) = provider_query_timeout + 1.0` second
  (`EMBEDDING_TIMEOUT_MARGIN_SECONDS`). `api/services.py` passes
  `DKMS_EMBEDDING_QUERY_TIMEOUT_SECONDS` (default 10) through it, so the service waits 11 s. The margin
  lets the provider's own "embedding model is busy; query timed out" arrive before the service's generic
  `query embedding timed out`. The provider's query timeout bounds only the wait for the model lock. The
  model load (`_load_lock`) is not bounded by it, so a cold load can hold a slot until the load ends.
- **Open-session entry point.** `select_candidates(session, identity, command, *, provider,
  query_vector) -> CandidateSet` takes an open snapshot session and returns the scope plus both ordered
  candidate lists. MVP-027 hydrates under the same session. `fuse_candidates(mode, candidates, *,
  limit)` ranks them.
- **Query vector.** Must be exactly 1024 finite floats with norm within 1e-3 of 1
  (`validate_query_vector`). Violations raise `InvalidQueryVector`, a subclass of `EmbeddingError`. The
  vector is never repaired and never replaced by a fake.
- **Active profile.** `load_active_profile(session, tenant)` reads the tenant's single active
  `embedding_profiles` row. `check_profile_matches(provider, profile)` must pass, or
  `ProfileMismatchError` is raised. A tenant with no active profile also raises `ProfileMismatchError`.
  The check runs after scope resolution, so authorization errors (`ScopeNotFound`) take precedence.
- **Exact cosine candidates.** `vector_candidates_stmt(scope, query_vector, *, embedding_profile_id,
  limit=50)` is built on `eligible_chunks_stmt(scope)`. It joins `chunk_embeddings` on tenant, chunk
  and profile, and requires `index_generations.embedding_profile_id` to equal the same profile. It
  orders by `embedding <=> :query ASC, chunk_id ASC` and applies `LIMIT 50` after the scope predicate.
  `cosine_similarity = 1 - cosine_distance`.
- **Keyword candidates.** Unchanged MVP-025 `keyword_candidates`, limit 50, on the same session.
- **Ranking by mode (Stage 1; S11-014d changes keyword and hybrid, see its section).** Keyword: lexical order, `keyword_rank` (the `keyword_score`). Semantic: cosine
  order, `cosine_similarity`. Hybrid: RRF with `k = 60` (`RRF_K`), ranks start at 1, an absent branch
  contributes 0, duplicates across branches are merged by chunk ID, order is score DESC then chunk ID
  ASC, and the user limit applies last. Each `SearchHit` carries its `score_type`, `rank` and `score`.
  Scores are never returned without their type. Default mode is `hybrid` (set by the command
  consumer, MVP-027).
- **Failures.** Semantic or hybrid with no provider, all slots busy, or a timeout, raises
  `EmbeddingUnavailable` (mapped to 503 `EMBEDDING_UNAVAILABLE` in MVP-027). The job catches
  `Exception` only: an `EmbeddingError` from the provider is re-raised as is, and any other provider
  exception (torch, OOM, loader) is raised as `EmbeddingUnavailable("query embedding failed")` with the
  original exception chained as `__cause__`. Only the exception class name is logged, never the query
  or the provider text. A job that ends without a vector (a `BaseException` ended it) raises the same
  fixed `EmbeddingUnavailable("query embedding failed")`, with no chained cause. `BaseException`
  (`KeyboardInterrupt`, `SystemExit`) is never re-raised in the caller. Keyword mode never calls the
  provider and is unaffected. No hidden fallback between modes.
- **Limits.** `KEYWORD_CANDIDATE_LIMIT` and `VECTOR_CANDIDATE_LIMIT` are both 50. `command.limit` is
  1..50 (validated). No total counts are computed.
- **Tests.** `tests/unit/test_rrf_fusion.py` (hand-calculated RRF, tie-break, dedup, limit, query-vector
  validation, score-type naming, and service failures that happen before any database access),
  `tests/unit/test_vector_search_sql.py` (compiled SQL: the eligible FROM and WHERE predicates are a
  prefix of the vector statement; ORDER BY and LIMIT; bound-only payloads),
  `tests/integration/test_vector_search.py` (controlled orthonormal vectors with known cosines: exact
  order for alice, admin and other-tenant identities; hand-calculated hybrid score; keyword without
  provider calls; provider outage typed and keyword unaffected; profile mismatch and missing profile;
  authorization regression for private, other-tenant, staged and uploaded-only chunks; mixed unknown
  collection gives `ScopeNotFound`; one document across two matching collections appears once;
  explicit version scope). These vectors prove ordering and authorization only, not semantic quality
  (MVP-031).

### Profile change

- Vectors are only ever compared with a query vector computed under the tenant's ACTIVE embedding
  profile. Vectors built under another profile are never compared with it.
- A READY generation built under another profile is excluded from the vector branch only. It remains
  searchable by keyword, because the lexical branch does not depend on the profile.
- Semantic results omit those generations, so semantic can return fewer hits than before.
- Hybrid for such a generation is keyword-only and is still labelled `rrf`. Its rank comes from the
  keyword branch alone (`1/(60 + keyword_rank)`).
- No automatic fallback between profiles and no cross-profile comparison. A profile change never
  turns into a 503 for the tenant.
- Observability: for semantic and hybrid, `select_candidates` counts, in the same snapshot and
  scope, the distinct in-scope READY generations built under another profile
  (`count_other_profile_generations`, one aggregate query built on `eligible_chunks_stmt`). If the
  count is greater than zero, one warning is logged with the integer count only (no tenant ID,
  document ID or query text). The HTTP response and the OpenAPI snapshot are unchanged.
- Remedy: reindex the affected versions under the active profile with the existing reindex endpoint
  (see `docs/api.md`, reindex of a version).

## Search endpoint (MVP-027)

Module and route: `src/dkms/api/v1/search.py` (`POST /v1/knowledge/search`), `SearchService.search_cited`
in `src/dkms/application/search_service.py`, and `build_query_embedder` in `src/dkms/api/services.py`.
The public description is in `docs/api.md`.

- **One snapshot.** `search_cited` runs `resolve_scope`, the lexical and exact-cosine candidates, RRF
  or single-branch ranking, and hydration inside ONE `search_read_transaction` (REPEATABLE READ, READ
  ONLY). Hydration is `hydrate_chunks_stmt(scope, ids)` with the same scope object, plus
  `DocumentRow.title` and `DocumentVersionRow.version_number`, and the currency join and columns (S11-015b,
  see the Currency block section). IDs outside the scope are dropped (not
  expected inside one snapshot). Final order is the fused order. Each chunk appears once. `rank` is
  contiguous from 1.
- **Embedding before the transaction.** Semantic and hybrid embed the query first, on a bounded daemon
  thread. Keyword never calls the provider. There is no hidden fallback between modes and no fake
  vector on the production path.
- **Errors.** `ScopeNotFound` -> 404 `NOT_FOUND` with the fixed detail `Search scope not found.`
  `ValidationError` -> 422 `VALIDATION_ERROR` with a fixed detail. `EmbeddingInputError` (the query text
  is not embeddable: empty after normalization) -> 422 `VALIDATION_ERROR` with the fixed detail
  `Query text cannot be embedded. Send a non-empty query.`; it is a caller error, not a provider outage.
  Any other `EmbeddingError` (unavailable, profile mismatch, invalid vector, wrapped provider failure)
  -> 503 `EMBEDDING_UNAVAILABLE` with a fixed detail. None of these bodies carries an ID, a query, a
  model path or a traceback.
- **Snippet.** Plain text: `content[:600]` (Unicode characters of the canonical chunk text). No markup
  is generated, and no answer is generated.
- **Citations.** `document_url` and `version_content_url` are relative paths. `page_start`/`page_end`
  come from the chunk (PDF pages, 1-based; `null` for TXT/MD/DOCX unless the parser gives a page).
  `source_locator` and `section_path` come from the chunk.
- **Query embedder wiring.** `ServiceContainer.search()` builds the service lazily. The embedder is
  `FakeEmbeddingProvider` only when `DKMS_EMBEDDING_BACKEND=fake` (refused in production by the fake's
  own constructor), otherwise `provider_from_settings` (manifest only). A failed manifest or
  configuration makes the embedder `None`, which means semantic and hybrid return 503. The failure is
  logged as an exception class name only.
- **Logging.** The query text is never logged. The route logs nothing per request. Search audit is
  MVP-028 and is not implemented here.
- **Index note.** `index_note` says results reflect the currently published index, that the response is
  top-k, not exhaustive, and carries no total count. `next_cursor` is always `null`.
- **OpenAPI.** `tests/contract/snapshots/search_operation.json` snapshots the operation and its
  component schemas (`SearchRequest`, `SearchResponse`, `SearchResult`, `SearchSource`,
  `ProblemDetails`). Regenerate only with `UPDATE_SNAPSHOTS=1` and review the diff.
- **Tests.** `tests/unit/test_api_search_wiring.py` (HTTP mapping with a labelled fake searcher; snippet
  cap; 422 before service; uniform 404; 503 sanitized; query text not logged; embedder factory),
  `tests/integration/test_api_search.py` (real PostgreSQL and S3: citation identity and offsets,
  content-link download with SHA-256, PDF page with a page-tagged parser double, TXT null pages,
  one-document-two-collections, mixed-collection 404 identical to absent, Bob private, other tenant,
  explicit superseded version, unreadable explicit version as whole 404, published scope rejects
  `version_ids`, semantic/hybrid with labelled fake, 503 without provider while keyword works, empty
  200).
- **Not proved here.** Retrieval quality with the real BGE-M3 model and real DOCX/PDF parsing
  (MVP-031). The query-side fake is labelled and proves contracts only.

## Audit, readiness and telemetry (MVP-028)

Decision record: `docs/adr/011-metrics-and-readiness.md`. Source of truth for the vocabulary:
`src/dkms/domain/audit.py`. Action and outcome strings are persisted and must not be renamed or re-valued.

- **Outcomes:** `SUCCESS`, `FAILURE`, `DENIED`.
- **Mutations (same transaction as the change; an audit failure aborts the mutation):** `DOCUMENT_CREATED`,
  `VERSION_APPENDED`, `COLLECTION_CREATED`, `COLLECTION_UPDATED`, `COLLECTION_ARCHIVED`,
  `COLLECTION_DOCUMENT_ATTACHED`, `COLLECTION_DOCUMENT_DETACHED`, `REINDEX_REQUESTED`, `INDEX_PUBLISHED`,
  `JOB_DEAD` (written by the job reaper in the terminalizing transaction, actor `system:worker`,
  tenant taken from the job row), `REFRESH_LEXICAL_ENQUEUED` (operator backfill, actor `system:reconcile`, counts only;
  S11-014e4).
- **Reads and downloads (short separate transactions; failures are logged and counted, except
  `VERSION_DOWNLOADED`, which fails closed):** `DOCUMENT_READ`, `DOCUMENT_LISTED`, `VERSION_LISTED`,
  `PROCESSING_READ`, `EXTRACTION_READ`, `CHUNKS_READ`, `COLLECTION_READ`, `COLLECTION_LISTED`,
  `VERSION_DOWNLOADED`, `DOWNLOAD_FAILED`.
- **Denials:** `ACCESS_DENIED` (outcome `DENIED`). Requested IDs only. No foreign resource details.
- **Upload rejections:** `UPLOAD_REJECTED`. Metadata is `{"code": "<error code>"}` only. No resource IDs.
- **Search:** `SEARCH_EXECUTED`. One row per search request that reaches the service.

`SEARCH_EXECUTED` metadata allowlist (no other keys are written):

| Key | Type | Notes |
|---|---|---|
| `mode` | string | `keyword`, `semantic` or `hybrid` |
| `limit` | integer | Requested top-k |
| `result_count` | integer | Returned results |
| `outcome_code` | string | `OK`, or the failure code such as `EMBEDDING_UNAVAILABLE`, `VALIDATION_ERROR`, `NOT_FOUND` |
| `query_len` | integer | Characters in the raw query |
| `filter_counts` | object of integers | Keys `collection_ids`, `document_types`, `reference`, `version_ids`: counts only, never values |
| `query_hash` | string, optional | 64 hex characters: HMAC-SHA256 keyed by `DKMS_AUDIT_HASH_KEY`, subkeyed per tenant over the normalised query. Omitted when no key is configured. |

Query text, titles, filenames, headers and SQL binds are never written to audit rows or logs.

- **Audit row fields:** `event_id`, `tenant_id`, `actor_user_id`, `request_id`, `action`, `outcome`,
  optional `document_id`, `document_version_id`, `collection_id`, and `metadata`. A missing identity writes
  no row.
- **Readiness.** `GET /health/ready` body: `{"status": "ok" | "unavailable", "checks": {"db", "storage",
  "models"}}`. Check values: `ok | timeout | unavailable | missing | disabled`. `disabled` is valid for
  `models` only. HTTP 200 when no check is `unavailable`, `timeout` or `missing`; 503 otherwise.
- **Liveness.** `GET /health/live` is `{"status": "ok"}` and never depends on a backend.
- **Log events named in this contract:** `audit_write_failed` (`action`, `request_id`, `error_class`),
  `readiness check failed` and `readiness check timed out` (`check`, `error`), `identity rejected`
  (`request_id`, `reason`), `metrics_snapshot` (worker only, structured `metrics`).
- **Metrics (in-process; no exposition endpoint yet):** `dkms_jobs{state}` (`queued`, `dead`),
  `dkms_lease_lost_total`, `dkms_pipeline_duration_seconds{outcome}`, `dkms_upload_failures_total{reason}`,
  `dkms_search_failures_total{reason}`, `dkms_search_latency_seconds{mode}`, `dkms_audit_write_failures_total`,
  `dkms_dead_jobs_total{error_code}` (jobs marked DEAD, counted after commit; codes outside the declared set
  count as `OTHER`), `dkms_idempotency_conflicts_total{reason}` (`IDEMPOTENCY_KEY_REUSED`, `UPLOAD_IN_PROGRESS`,
  `UPLOAD_KEY_ABANDONED`, `VALIDATION_ERROR` for a digest mismatch; successful replays are not counted).
  Label values are the closed sets declared in `src/dkms/telemetry/metrics.py`. Tenant, user, document,
  version, job and request IDs are never labels.

## Upload error codes and abandoned keys (MVP-029a)

Decision record: `docs/adr/012-abandoned-upload-retry.md`. Applies to `POST /v1/documents` and
`POST /v1/documents/{document_id}/versions`, which share `dkms.application.upload_protocol`.

- **New code:** `UPLOAD_KEY_ABANDONED` (`ErrorCode`, `DEFAULT_STATUS` 409, plan 7.3 snapshot in
  `tests/contract/snapshots/problem_details.json`). `UploadError` code `CODE_UPLOAD_KEY_ABANDONED`.
- **Shape:** `application/problem+json` like every 409. **No `Retry-After` header.** The detail text
  tells the client to use a new `Idempotency-Key`.
- **State:** `upload_operations.status = 'ABANDONED'` is terminal for the key
  (`tenant_id, actor_user_id, endpoint_scope, idempotency_key`). `reserve()` never takes it over.
  Reconciliation (MVP-029b) is the only writer of this status; until then no code writes it.
- **No re-allocation:** the abandoned row keeps its document, version and object key. A new key
  allocates fresh IDs through the normal path. The fence of a late request that still holds the old
  reservation raises the same `UPLOAD_KEY_ABANDONED` (`FenceLost`, never released), so it cannot publish.
- **Unchanged:** expired `IN_PROGRESS` takeover (same IDs and key), `COMMITTED` replay, and
  `UPLOAD_IN_PROGRESS` with `Retry-After` for a live lease.

Evaluation order for a request whose key already has a row (decided in the pre-check, then again in
`reserve()`):

| Order | Check | Result |
|---|---|---|
| 1 | Request hash differs from the stored hash | `IDEMPOTENCY_KEY_REUSED` 409 (wins over ABANDONED) |
| 2 | Stored status `COMMITTED` | replay (access re-checked); no later check applies |
| 3 | Pre-checks: collections (create); document writable and expected version current (append) | `COLLECTION_NOT_FOUND`/`COLLECTION_ARCHIVED`, `DOCUMENT_NOT_FOUND`, or `VERSION_CONFLICT`; nothing reserved |
| 4 | Stored status `ABANDONED` (in `reserve()`, or in the fence of a late request) | `UPLOAD_KEY_ABANDONED` 409 |
| 5 | `IN_PROGRESS` with a live lease | `UPLOAD_IN_PROGRESS` 409 with `Retry-After` |
| 6 | `IN_PROGRESS` with an expired lease, or no row | takeover or new reservation |

Step 3 can answer a retry of an abandoned key with a precondition error first. Those errors write
nothing, and the key stays ABANDONED.

| Status | Code | Retry guidance |
|---|---|---|
| 409 | `IDEMPOTENCY_KEY_REUSED` | Different request under the same key: use a new key or the original request |
| 409 | `UPLOAD_IN_PROGRESS` | Same key, live lease: retry the same key after `Retry-After` |
| 409 | `UPLOAD_KEY_ABANDONED` | Terminal for this key: use a new `Idempotency-Key` |
| 409 | `VERSION_CONFLICT` (append) | Reload the document and retry with a new key |
| 503 | `STORAGE_UNAVAILABLE` | Retry with the same key (reservation was released) |


## Reconcile report schema (MVP-029)

Applies to `python -m dkms.cli reconcile uploads|generations` (MVP-029d) and to the report returned
by `UploadReconciler.sweep_uploads` and `GenerationReconciler.sweep_generations`
(`dkms.application.reconcile_service`). Operator notes: `docs/environment.md`, "Reconcile sweep
(MVP-029d)". Retry semantics for the abandoned key: ADR 012 and the MVP-029a section above.

- **Version:** `schema_version: 1`. Pinned by `tests/contract/test_reconcile_report_schema.py` against
  `tests/contract/snapshots/reconcile_report.json`, which lists every key, every enum and one example
  per subject. Any new key, enum value or changed meaning fails that test. Changing the schema needs
  a new `schema_version`, an ADR and a regenerated snapshot (`UPDATE_SNAPSHOTS=1`, reviewed).
- **Serialisation:** the CLI prints `report.to_json()` on stdout and nothing else: JSON with sorted
  keys, indent 2, UTF-8, one trailing newline. Progress, logs and errors go to stderr.
- **Top-level keys (exact):** `schema_version`, `mode`, `grace_seconds`, `counts`, `actions`.
- **`mode`:** `dry-run` (default; nothing changed) or `apply` (`--apply`).
- **`grace_seconds`:** integer; `--grace-hours` multiplied by 3600, truncated.
- **`counts`:** exact keys `scanned`, `eligible`, `applied`, `errors`, `skipped_by_reason`.
  - `scanned`: candidate rows read by the scans (both states for each sweep). `--limit` bounds each
    state separately, so `scanned` is at most `2 * limit`; settled rows still count each run.
  - `eligible`: rows that have an action and passed every recheck (planned or applied). One row counts once.
  - `applied`: database transitions and object deletes performed in apply mode. A row can add two
    (for example the abandon and the original delete), so `applied` can exceed `eligible`.
  - `errors`: per-row failures. Each one also appears in `actions` with result `error` or `audit_failed`.
  - `skipped_by_reason`: object from skip reason to count. Keys are sorted. Only reasons that occurred
    are present.
- **`actions`:** array in scan order (the same database state gives the same order). Each element has
  exactly the keys `kind`, `<id>`, `tenant_id`, `result`, `reason`.
  - `<id>` is `operation_id` for an uploads report (`upload_operations.id`) and `generation_id` for a
    generations report (`index_generations.id`). Both are UUID strings. The CLI keeps the two names
    apart, so a generation ID is never emitted as `operation_id`.
  - `tenant_id` is the opaque tenant identifier of the row. No document, version, collection or user
    identifier is ever in the report.
  - `reason` is `null` except for `error` and `audit_failed` results, where it is the exception class
    name (for example `StorageUnavailable`). Never a message, DSN, SQL text or object key.
- **Identity semantics:** an upload row's ID is stable across the abandon action and the original
  delete action for that row, so both share one `operation_id`. A generation's ID is stable across the
  fail action and the output delete action. The action list is a per-run log, not a key: the same
  object may be reported again after a later run only if its state changed.
- **Enum `kind`:** uploads report `abandon_upload`, `delete_original`. Generations report
  `fail_generation`, `delete_generation_output`.
- **Enum `result`:**
  - `planned`: dry run, the action would be performed.
  - `abandoned`: the upload row is now `ABANDONED` (apply).
  - `abandoned_no_object`: the row is `ABANDONED` and its original was already absent (apply).
  - `original_deleted`: the orphan original was deleted and audited (apply).
  - `failed`: the generation is now `FAILED` (apply). Its output is settled by a separate action.
  - `output_deleted`: the generation's derived objects were deleted and audited (apply).
  - `audit_failed`: the object was deleted but its audit row could not be written. Counted as an error.
    The delete is not undone; the next run finds nothing left to delete.
  - `error`: the row failed. Nothing is undone; the next run retries what is left.
- **Enum `counts.skipped_by_reason` (closed):**
  - `renewed_or_changed`: under the row lock the row is no longer a candidate (lease renewed, status
    changed, or the generation moved on).
  - `key_referenced`: a committed version or extraction stores the key. Never deleted.
  - `malformed_key`: the key is not the builder output for the row's tenant, document and version.
    Never deleted.
  - `no_object`: an `ABANDONED` leftover whose original is absent. No action.
  - `live_job`: the generation's job still holds a live lease. Skipped.
  - `active_pointer`: the version's active pointer names this generation. Never failed or deleted.
  - `key_outside_prefix`: a key of the generation is outside its own derived prefix. Never deleted.
- **Exit codes (CLI):** 0 finished without row errors (dry runs included); 1 operational failure
  (database or storage unavailable; no report is printed) or any row error (the report is printed);
  2 usage or configuration error (argparse usage errors also exit 2). Stdout is empty on exit 2.
- **Never in the report:** object keys, filenames, hashes, file content, DSNs, secrets, SQL text or
  bind values.

### Stage 1.1 upload idempotency additions (S11-013c, ADR-012 addendum, ADR-014 decision 3)

- **Key epochs.** An `Idempotency-Key` lasts one replay window (`DKMS_IDEMPOTENCY_TTL_HOURS`, default
  48). After the window the same key starts a new epoch and is treated as a new upload. The old
  epoch's row stays as history; an old `IN_PROGRESS` row is set to `ABANDONED` first.
- **`Content-Digest` (RFC 9530, `sha-256` member only; other algorithms are ignored).** The digest
  covers the whole request body bytes. Outcomes:
  - Fresh request, claimed digest differs from the received body: `422 VALIDATION_ERROR`. Nothing is
    stored; the reservation is rolled back.
  - Replay, claimed digest differs from the stored body digest: `409 IDEMPOTENCY_KEY_REUSED`.
  - A malformed `sha-256` value: `422 VALIDATION_ERROR` before any work.
- **Retries and multipart boundaries.** A rebuilt multipart body (same metadata and file, another
  boundary) has another digest. A retry that sends the new digest gets `409 IDEMPOTENCY_KEY_REUSED`;
  a retry without `Content-Digest` gets the stored replay. Clients should resend the same body bytes
  or omit `Content-Digest`.
- **Downgrade.** Migration 0006 refuses to downgrade while any row has `key_epoch > 1`. Nothing is
  changed when it refuses; the operator resolves those rows first.

## TENANT visibility API (S11-011c, ADR-014 addendum)

- **Enum (additive).** `CollectionVisibility` is `PRIVATE`, `TENANT`. `DocumentVisibility` was already
  both. The DB CHECK (migration 0007) is unchanged; no migration in this ticket.
- **Service.** `dkms.application.document_visibility_service.DocumentVisibilityService(session_factory,
  sharing=)` with `set_visibility(identity, document_id, expected_revision=, visibility=)` returning a
  `DocumentRecord`. Errors are `DocumentVisibilityError(code, status, detail)`. Container accessor
  `ServiceContainer.document_visibility()`; injection seam `document_visibility_service=`.
- **Gate.** `dkms.domain.visibility`: `TenantSharingPolicy(requires_role, roles).permits(identity)`,
  `parse_sharing_roles(raw)`, `is_tenant_value(value)`. Built from `Settings.tenant_sharing_policy()`.
  The gate is checked where `TENANT` is set: collection create and PATCH, document upload (precheck,
  before any reservation) and document PATCH. A refusal is `403` with code `HTTP_ERROR` (no new
  `ErrorCode` value). It is never checked for a change to `PRIVATE` or for an idempotent replay.
- **Document PATCH.** `PATCH /v1/documents/{document_id}`, body `{"visibility": "PRIVATE" | "TENANT"}`
  (required, not nullable, no other fields). `If-Match` is the strong ETag `"<row_revision>"`:
  absent 428 `PRECONDITION_REQUIRED`; malformed (`W/`, `*`, unquoted, list, zero, non-numeric) or
  stale 412 `PRECONDITION_FAILED`. Order: document missing, not writable by you or archived (404
  `DOCUMENT_NOT_FOUND`), then 412, then the gate (403). A same-value request is a no-op: 200, same
  ETag, no revision bump, no audit. A real change updates `visibility` and `row_revision` in one
  UPDATE and returns 200 with the `DocumentDetailView` and `ETag: "<new row_revision>"`. Writers are
  the document write rule: owner or same-tenant admin. TENANT visibility grants no write.
- **Collection PATCH and create.** `visibility` is optional on create (default `PRIVATE`) and on PATCH.
  `null` is 422 (not clearable). The owner or admin may change it (existing MANAGE rule). A real change
  bumps the revision, lists `visibility` in `COLLECTION_UPDATED`'s `fields`, and adds one
  `COLLECTION_VISIBILITY_CHANGED`. The create response is `visibility: TENANT` when requested. Creating
  a collection as `TENANT` writes no visibility-change event (it is a create, not a change).
- **Audit.** `DOCUMENT_VISIBILITY_CHANGED` (`document_id`) and `COLLECTION_VISIBILITY_CHANGED`
  (`collection_id`), outcome `SUCCESS`, in the same transaction as the change. Metadata is exactly
  `{"old": "<PRIVATE|TENANT>", "new": "<PRIVATE|TENANT>"}`: no titles, names or content.
- **Listing scope.** `GET /v1/collections?scope=mine|shared|all` (default `all`). `mine` is owned by the
  caller in the tenant. `shared` is TENANT-visible and owned by someone else in the tenant (never a
  PRIVATE collection of another user, even for an admin). `all` is `collection_read_predicate`, the
  previous result set. Invalid values are 422 `VALIDATION_ERROR`. The predicates live in
  `dkms.adapters.db.scope` (`collection_mine_predicate`, `collection_shared_predicate`,
  `collection_listing_predicate`).
- **Settings.** `tenant_visibility_requires_role` (`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`, default
  `false`) and `tenant_sharing_roles` (`DKMS_TENANT_SHARING_ROLES`, default `DKMS_ADMIN`). Documented in
  `docs/environment.md` and `.env.example`.
- **Known gap.** `GET /v1/documents/{id}` does not send an `ETag` header. Clients take the revision from
  the body's `row_revision` and send it as `If-Match` on PATCH.
- **Document PATCH body (amended by S11-015c).** The body is now optional `visibility`, `valid_from` and
  `valid_to`, not only `visibility`. See the S11-015c section for the current rules.

## Currency block (S11-015b, ADR-014 addendum)

- **Module.** `dkms.domain.currency` (pure): `NewerVersionStatus`, `CurrencyBlock`, `newer_version_status(index_status)`,
  `derive_currency(...)`, `document_currency(...)`, `count_stale(blocks)`. The SQL side is
  `dkms.adapters.db.currency` (`CurrentVersion` alias, `join_current_version`, `add_currency`,
  `currency_columns`, `currency_from_mapping`). The DTO is `dkms.api.schemas.currency.CurrencyView`.
- **Fields.** `is_latest_version` (bool), `current_version_number` (int or null), `newer_version_status`
  (present only when not latest), `valid_from` and `valid_to` (ISO dates `YYYY-MM-DD` or null) and
  `legally_superseded` (present only when true, see below). `validity_status` is not part of this block yet (S11-015e).
- **`is_latest_version`.** True only when the hit's `version_id` equals `documents.current_version_id`. False
  when the document has no current pointer.
- **`newer_version_status`.** From the CURRENT version's `index_status`, only when `is_latest_version` is false.
  The mapping (`newer_version_status`):

  | `index_status` of the current version | `newer_version_status` |
  |---|---|
  | `STORED`, `QUEUED` | `QUEUED` |
  | `PROCESSING` | `PROCESSING` |
  | `RETRY_WAIT` | `RETRY_WAIT` |
  | `FAILED` | `FAILED` |
  | `READY`, `SUPERSEDED`, any other value, no current version | field omitted (no log line) |

  `FAILED` means the newer revision may never become searchable. The field is omitted from the JSON when it
  is absent (never `null`). Serialization uses `Field(exclude_if=...)`.
- **READY.** Publication sets READY with the search pointer, so a READY current revision is already
  published: the field is omitted (a historical hit is stale but names no pending status).
  `test_historical_hit_after_publish_omits_newer_status` pins it.
- **`legally_superseded` (S11-015d).** True iff a relation with `relation_type` in (`SUPERSEDES`, `REPEALS`)
  exists with `target_document_id` = this document, in the same tenant, and its SOURCE document passes
  `document_read_predicate` for the caller. `AMENDS` and `RELATED` never set it. The flag is per document: every
  block of a superseded document carries it, latest or historical, and it is computed from the document row,
  not from the version.
- **Wire decision: omit when false.** The design example (v0.3.0 section 6.5) shows `"legally_superseded": false`,
  while the acceptance says that a hidden superseding document leaves the flag ABSENT. The implementation omits
  the key whenever the value is false (never `false`, never `null`), exactly like `newer_version_status`. A
  superseding document the caller cannot read is then indistinguishable from no relation. A reader who needs an
  explicit boolean treats an absent key as `false`. The OpenAPI property has `default: false` and is not required.
- **Archived or otherwise unreadable sources.** The source is judged by `document_read_predicate` and nothing else.
  That predicate has no lifecycle term, so an ARCHIVED source the caller can read still sets the flag. A PRIVATE
  source of another user does not, unless the caller is a same-tenant admin.
- **Predicate reuse.** `document_read_predicate(identity, document=...)` takes the documents entity as an optional
  argument (default `DocumentRow`, so every existing caller is unchanged). The flag passes
  `aliased(DocumentRow, name="superseding_document")` (`SupersederDocument`). The alias changes only the table name.
  `tests/security/test_authorization_sql.py` pins that the alias carries the same terms, and the source guard
  still rejects inline owner or TENANT predicates outside `scope.py`.
- **Search response.** Every result has `currency`. `SearchResponse.stale_result_count` is the number of
  returned results with `is_latest_version` false OR `legally_superseded` true (a result counts once). It is counted from the returned list only, so it never
  includes a document the caller cannot read, and it is not a total.
- **Document GET.** `GET /v1/documents/{id}` returns `DocumentCurrencyDetailView`: `DocumentDetailView` plus
  `currency`, computed for the document's current version (`is_latest_version` is true when a current version
  exists, and `newer_version_status` is never set). The list (`GET /v1/documents`), the collection document
  list and the visibility PATCH response keep `DocumentDetailView` without `currency`.
- **One statement, no N+1.** The hydration statement (`search_service._search_cited`) and the document
  reads (`ReadRepository.document_page` and `document_detail`) add `LEFT OUTER JOIN document_versions AS
  current_version ON current_version.tenant_id = documents.tenant_id AND current_version.document_id = documents.id
  AND current_version.id = documents.current_version_id`. The composite foreign key
  `fk_documents_current_version` makes the row exist whenever the pointer is set. The join cannot drop or
  duplicate a row, and it adds no predicate: `tests/unit/test_currency.py` compares the compiled WHERE
  clause with and without it. `tests/integration/test_currency_s11_015b.py` counts the SQL statements of one
  request for one result and for three results and requires equal counts.
- **Authorization.** `scope.py` remains the only read-predicate authority. A hidden document never reaches
  the join's output, so it is absent from results and from `stale_result_count`. The `legally_superseded`
  EXISTS is a SELECT column, not a WHERE term: it cannot add or remove a row (`tests/unit/test_currency.py`
  compares the compiled WHERE clause).
- **Statement and plan.** The EXISTS is correlated to the enclosing `documents` row by `(tenant_id, id)`, so
  there is no per-row query. Its relation lookup can use `ix_document_relations_target (tenant_id,
  target_document_id, relation_type)`. The planner evidence in the S11-015d addendum (ADR-014) shows that the planner decorrelates
  the tenant-wide search statement into one set built per statement from the tenant's SUPERSEDES/REPEALS rows
  (same result). Measured in S11-015f.
- **OpenAPI.** Additive (`docs/openapi.json`, `tests/contract/snapshots/search_response.json`,
  `search_operation.json`). `CurrencyView` gains the optional boolean `legally_superseded` (default false, not
  required, omitted from the JSON when false). New component schemas: `CurrencyView`, `NewerVersionStatus`,
  `DocumentCurrencyDetailView`. New required search fields: `SearchResult.currency`, `SearchResponse.stale_result_count`.
- **Tests.** `tests/unit/test_currency.py` (every `VersionIndexStatus` member has an expectation; the omission
  and the no-log rule; latest and non-latest derivation; DTO shape; no legal or validity-status field accepted),
  `tests/unit/test_api_search_wiring.py` (HTTP shape, omitted key, stale count), `tests/integration/test_currency_s11_015b.py`
  (real PostgreSQL and the real queue: QUEUED, PROCESSING, RETRY_WAIT and FAILED newer revisions; published
  latest; historical explicit scope; stale counts with hidden and other-tenant documents; document GET and list;
  ISO validity dates; statement count; absent current pointer), `tests/integration/test_migration_0010.py`
  (ORM mappings for `documents` validity columns and `document_relations`), and for `legally_superseded`
  (S11-015d) `tests/integration/test_legally_superseded_s11_015d.py` (real PostgreSQL and HTTP: acceptance,
  hidden and flipped sources, archived source, relation types, historical hit, cross-tenant, unchanged result
  set, statement count, index usability), `tests/security/test_authorization_sql.py` (alias predicate) and
  `tests/unit/test_currency.py` (count rule, omission, compiled EXISTS shape).
- **Not proved here.** The p95 overhead of the join and the EXISTS on the pilot corpus (S11-015f). The
  tenant-wide search plan is recorded in the S11-015d addendum (ADR-014); the p95 is not.

## Validity dates and document relations (S11-015c, ADR-014 addendum)

- **Pure rules.** `validate_validity_range(valid_from, valid_to)` raises `ValidationError(field="valid_to")` only
  when both dates are set and `valid_to < valid_from`. The same rule is the DB CHECK `ck_documents_valid_range`
  (migration 0010), so a stored row is always in range. `validate_relation_ends(source, target)` refuses
  `source == target` (the DB CHECK `ck_document_relations_no_self` is the second guard).
- **Upload metadata.** `CreateDocumentMetadata` accepts optional `valid_from` and `valid_to`, each `IsoDate`
  (text `YYYY-MM-DD` only; a number, a timestamp or a date-like string such as `15/01/2026` is refused).
  `valid_to` before `valid_from` in the same body is a field error on `valid_to` (422 `VALIDATION_ERROR`,
  detail `Metadata failed validation: valid_to is invalid`, no value echoed). Both fields default to absent,
  which stores NULL, so Stage 1 clients are unchanged. The request hash includes a validity date only when the
  client sent it, so the hash of every Stage 1 request is byte-identical to the pre-S11-015c hash
  (`tests/unit/test_validity_relations_s11_015c.py` pins it).
- **PATCH body.** `DocumentVisibilityPatch`: `visibility` (`PRIVATE` | `TENANT`), `valid_from` and `valid_to`
  (`IsoDate` or null). At least one field must be present (`{}` is 422). `visibility: null` is 422. An
  explicit null on a date clears it: `"valid_to": null` sets the stored value to NULL. A field that is absent is
  not changed. `Pydantic model_fields_set` distinguishes absent from null. The body is never range-checked
  against stored values in the DTO; the service does that under the row lock.
- **Service (`DocumentVisibilityService.update`).** Under `lock_writable` (the document WRITE rule, ACTIVE): 404
  `DOCUMENT_NOT_FOUND`, then 412 `PRECONDITION_FAILED` (If-Match), then the MERGED range (named fields from the
  request, other fields from the stored row) is checked: 422 `VALIDATION_ERROR` when `valid_to < valid_from`.
  Then the sharing gate (403 `HTTP_ERROR`, only when a change sets `TENANT`), then the no-op rule (no named field
  changes the stored value: 200, same ETag, no revision bump, no audit). A real change updates the changed
  columns and `row_revision + 1` in one UPDATE, and writes one audit row per kind of change in the same
  transaction: `DOCUMENT_VISIBILITY_CHANGED` (`{"old","new"}` of the visibility) and `DOCUMENT_VALIDITY_CHANGED`
  (`{"old": {"valid_from","valid_to"}, "new": {...}}` ISO dates or null). Titles never appear in metadata.
- **Relations table access.** `document_relations` (migration 0010) is read and written by
  `dkms.adapters.db.repositories.relations.DocumentRelationRepository`. The only read predicate is
  `dkms.adapters.db.scope.document_read_predicate`, applied to the OTHER end of each relation in a join.
  No inline authorization predicate is written in `src/` (`tests/security/test_authorization_sql.py` scans for
  one). `scope.py` was not changed.
- **Relation service.** `dkms.application.document_relation_service.DocumentRelationService(session_factory)` with
  `add(identity, source, target_document_id=, relation_type=, effective_date=)`,
  `remove(identity, source, target_document_id=, relation_type=)` and `list_relations(identity, document_id)`.
  Errors are `DocumentRelationError(code, status, detail)`. Container accessor
  `ServiceContainer.document_relations()`; injection seam `document_relation_service=`.
  - Add: lock the source FOR NO KEY UPDATE (write rule, ACTIVE), require the target readable, refuse a duplicate
    (409, code `HTTP_ERROR`, the S11-011c precedent: no new `ErrorCode`), insert, audit, all in one transaction. The
    source `row_revision` is not bumped. FOR NO KEY UPDATE serializes relation writes from one source and excludes a
    concurrent PATCH, but not the FOR KEY SHARE of foreign-key checks, so two reverse-direction creates cannot
    deadlock (SQLAlchemy spells it `with_for_update(key_share=True)`).
  - Remove: the same locks and target check, then no matching row is 404 `NOT_FOUND` (an existing code), else
    delete and audit.
  - List: read only (`SET TRANSACTION READ ONLY`). Path document readable (404 otherwise). Visible rows in both
    directions, sorted by `created_at` then IDs. No audit.
- **Target readability on DELETE.** A remove also needs the target readable. This is a driver decision point: a
  relation to a target that became PRIVATE can be removed by the source's owner only after the target is made
  readable again or by an admin. The alternative (remove without the target check) would let a caller confirm that
  a relation to an unreadable document exists (204 versus 404).
- **Audit vocabulary (additive).** `DOCUMENT_VALIDITY_CHANGED`, `DOCUMENT_RELATION_ADDED`,
  `DOCUMENT_RELATION_REMOVED` (`dkms.domain.audit`). `DOCUMENT_RELATION_*` rows carry `document_id` of the
  source and metadata `{"target_document_id", "relation_type"}` only.
- **Error codes.** No `ErrorCode` value is added (`tests/contract/test_error_codes_contract.py` pins the list).
  The 422 is `VALIDATION_ERROR`. The 409 duplicate is `HTTP_ERROR` with status 409. The 404 of a missing relation
  on DELETE is `NOT_FOUND`. A denied or missing document is `DOCUMENT_NOT_FOUND`, never 403.
- **OpenAPI (additive, with one relaxation).** New paths `/v1/documents/{document_id}/relations` (`get`, `post`,
  `delete`). New schemas `RelationCreate`, `RelationView`, `RelationListView`, `RelationType`, `RelationDirection`.
  `DocumentDetailView` (and so `DocumentView`) gains required `valid_from` and `valid_to` (nullable). The PATCH
  body `DocumentVisibilityPatch` no longer requires `visibility` and its `visibility` is nullable in the schema
  (the server still refuses an explicit null with 422). This is a relaxation for clients, not a removal.
- **Pinned snapshots.** `tests/contract/snapshots/create_document_metadata.json` and `document_view.json` gain
  the two date fields (regenerated with `UPDATE_SNAPSHOTS=1`, reviewed as additive).
- **Not in this section.** `validity_status` or `filters.valid_on` (S11-015e). The flag itself is in the
  S11-015d section above. Relations grant nothing, so none of them is read here.

## Validity status, as_of and valid_on (S11-015e, ADR-014 addendum)

- **Pure rules.** `dkms.domain.currency`: `ValidityStatus` (`IN_FORCE`, `NOT_YET_IN_FORCE`, `EXPIRED`, `UNKNOWN`),
  `validity_status(as_of, valid_from, valid_to)`. Both dates absent is `UNKNOWN`. Before `valid_from` is
  `NOT_YET_IN_FORCE`. After `valid_to` is `EXPIRED`. Otherwise `IN_FORCE`. `valid_to` is INCLUSIVE.
  `check_as_of_pair(as_of, valid_on)` raises `ValidationError(field="as_of")` when both are given and differ.
  `effective_as_of(as_of, valid_on, today)` returns `as_of`, else `valid_on`, else `today`.
  `parse_tenant_timezone(name)` returns `datetime.UTC` for `UTC` (no tz database) and a `ZoneInfo` for any other
  IANA name, or raises `ValueError` with a fixed message. `tenant_today(instant, zone)` refuses a naive instant.
- **Currency block.** `CurrencyBlock.validity_status` is a required field (before the defaulted
  `legally_superseded`). `derive_currency(...)` and `document_currency(...)` take a required keyword `as_of: date`.
  `currency_from_mapping(version_id, row, *, as_of)` (`adapters/db/currency.py`) passes it through. The DTO
  `CurrencyView.validity_status` is required, is an enum string, and is never omitted and never null.
- **Clock and calendar (application).** `dkms.application.tenant_calendar`: `Clock = Callable[[], datetime]`,
  `utc_now()`, and `TenantCalendar(zone, clock).today()`. There was no wall-clock date abstraction in `src/`
  before this ticket. The injectable callable follows `job_gauges` and `subprocess_parser`. `from_settings(settings)`
  reads `DKMS_TENANT_TIMEZONE`. `utc()` is the default when a service is constructed directly. The container
  owns one calendar (`ServiceContainer.tenant_calendar()`, `tenant_calendar=` injection) and passes it to
  `ReadService`, `SearchService`, `DocumentVisibilityService` and `CollectionService`.
- **Config.** `DKMS_TENANT_TIMEZONE` (default `UTC`). `Settings._check_production_safety` calls
  `parse_tenant_timezone`, so an unknown name fails `Settings(...)` at startup in every environment.
- **Filter term (SQL).** `adapters/db/scope.py`: `valid_on_predicate(valid_on, document)` is
  `(valid_from IS NULL OR valid_from <= :d) AND (valid_to IS NULL OR valid_to >= :d)`. It is NULL-safe and inclusive.
  `SearchScope.valid_on` (set by `resolve_scope` from `filters.valid_on`) adds the term in `_constrain`, next to the
  other filters. Every candidate statement is built on `eligible_chunks_stmt` (keyword lexical and anchor, identifier,
  vector, hydration), so each branch filters before ranking. `document_read_predicate` and the authorization terms
  are unchanged. The list uses the same term through `ReadRepository.document_page(valid_on=...)`.
- **Search DTOs.** `SearchRequest.as_of` and `SearchFiltersRequest.valid_on` are `IsoDate` (`YYYY-MM-DD` text only,
  `date` values validated by the calendar). `SearchRequest` refuses differing dates through `validate_search_command`.
  `SearchResponse.as_of` is required and always set. The route resolves the date once with
  `services.tenant_calendar().today()` and passes it to `search_cited`, so the echo and the hits use the same date.
  `SearchService.search_cited` resolves the date itself for direct callers. The `SearchCommand.as_of` field is
  `None` until resolved. `SearchFilters.valid_on` defaults to `None`.
- **Read routes.** `GET /v1/documents/{id}` takes `as_of` (query, `IsoDate`). `ReadService.get_document(identity, id,
  *, as_of=None)` resolves `None` to today in the tenant zone. `GET /v1/documents` takes `valid_on` (query,
  `IsoDate`), carried by `DocumentFilters.valid_on`. The FastAPI query validation maps a bad date to 422
  `VALIDATION_ERROR` through the existing handler.
- **Audit.** No change. `SEARCH_EXECUTED` filter counts keep their four keys: `valid_on` is not counted (an
  open choice, recorded in the ADR addendum).
- **Errors.** No `ErrorCode` added. Inconsistent or impossible dates are `422 VALIDATION_ERROR`.
- **OpenAPI (additive).** `SearchRequest.as_of`, `SearchFiltersRequest.valid_on`, `SearchResponse.as_of` (required),
  `CurrencyView.validity_status` (required; enum `ValidityStatus`), `GET /v1/documents/{document_id}?as_of`,
  `GET /v1/documents?valid_on`. Regenerated `docs/openapi.json` (`scripts/repo_checks.py --write-openapi`) and
  `tests/contract/snapshots/{search_request,search_response,search_operation}.json` (`UPDATE_SNAPSHOTS=1`). The
  only removed lines are two `required` entries re-emitted with a trailing comma.
- **Tests.** `tests/unit/test_validity_status_s11_015e.py` (status matrix and reference grid, timezone today at
  Mexico City and Madrid midnight, config validation, `as_of` rules, DTO rules, SQL shape of the term, HTTP wiring
  through fakes). `tests/integration/test_validity_status_s11_015e.py` (real PostgreSQL: statuses on hits and on
  GET, `as_of` changes the status, `valid_on` in the keyword, identifier, lexical, vector and hybrid branches,
  inclusive boundaries, filter before the limit, hidden and cross-tenant documents, the list filter, the default
  date from the tenant zone over HTTP).
- **Not in this section.** `valid_on` in audit metadata, per-tenant zones, the p95 measurement (S11-015f).

## Purge readiness columns and read exclusion (S11-016b, ADR-014 addendum)

- **Columns (migration 0011).** `documents.purge_state text NULL`, with `ck_documents_purge_state`: NULL,
  `PURGE_REQUESTED` or `PURGED`. `documents.legal_hold boolean NOT NULL DEFAULT false`. No index, no
  trigger, no new grant. Nothing in Stage 1.1 sets `purge_state`; only the migrator sets it, in tests.
- **Grants.** `dkms_runtime` has SELECT and INSERT on `documents` at table level (0001), so it reads both
  columns. It has no UPDATE on either column: the column-level UPDATE set is the 0010 set.
- **Read and write exclusion (one authority).** `adapters/db/scope.py`: `document_read_predicate` and
  `document_write_predicate` carry `documents.purge_state IS NULL` as the second top-level AND term, for
  every identity including a same-tenant admin. The alias argument keeps the term. Every builder on top of
  these predicates inherits it: list and GET, versions, processing, download, extraction, chunks, search
  (every branch, through `eligible_chunks_stmt`), relations, collection listings and attach, PATCH, reindex,
  version append, upload replay, and `legally_superseded` (a purged source does not supersede).
- **Visibility of a purged document.** Absent, never forbidden: the uniform 404 (`DOCUMENT_NOT_FOUND`, the
  collection 404, the relation 404) is the same body as for a missing ID. Search and list omit it.
- **Legal hold.** `legal_hold` has no read, write or API effect in Stage 1.1. A held document is readable
  exactly as an unheld one. The 409 `LEGAL_HOLD` refusal belongs to the Stage 2 purge.
- **Raw SQL outside `scope.py` (the gate written inline).** `repositories/indexing.py` `_LOAD_SOURCE_VERSION_SQL`
  and `_READ_REFRESH_SOURCE_SQL` join `documents` with `purge_state IS NULL`; `repositories/publication.py`
  `_LOCK_DOCUMENT_SQL` locks only a non-purged document; `repositories/processing.py` `active_evidence` and
  `chunk_page` join `documents` with the gate; `repositories/refresh_backfill.py` `_ACTIVE_READY_JOIN` joins
  `documents` with the gate (candidate page, guarded insert and status count). Every other reader is built on
  `scope.py`, runs after one of these checks in the same transaction, or is background maintenance. The
  per-place table is in the ADR-014 S11-016b addendum.
- **Worker refusals (existing closed codes, no new code).** A queued index job for a purged document fails
  terminally with `SOURCE_UNAVAILABLE` before any staging. A refresh job fails with `REFRESH_SOURCE_INVALID`.
  A publication staged before the purge is refused with `PublicationDenied(VERSION_STATE)` at the document
  lock: no pointer moves and no version becomes active. The claim SQL is unchanged.
- **Refresh backfill.** A purged document is never a candidate, never enqueued and never counted in the
  status (`candidate_page`, `insert_refresh_job`, `count_active_generations`).
- **Collection detach.** A collection manager may still remove an existing membership row of a purged
  document (no document content is read or returned). With no row, the purged document gives 404.
- **Errors and OpenAPI.** No `ErrorCode`, DTO, route or OpenAPI change. `docs/openapi.json` is unchanged.
- **Tests.** `tests/integration/test_migration_0011.py` (migration: populated upgrade, CHECK, NOT NULL, grants,
  no grant or trigger or index added, downgrade and round trip with the documented loss, offline SQL, ORM
  mapping). `tests/integration/test_purge_readiness_s11_016b.py` (real PostgreSQL, HTTP and services, the
  matrix above for owner, same-tenant admin and another member; controls before the purge; legal hold).
  `tests/security/test_authorization_sql.py` (the purge gate in the compiled text, and the guard that fails
  when a `src/dkms` module reads `documents` with neither the gate nor a `scope.py` builder).
- **Not in this section.** Purge execution, the tombstone, the purge role and DELETE grants, the
  `idempotency_keys` decision, owner and creator pseudonymisation, the `legal_hold` refusal, retention (all
  Stage 2, ADR-015), and the `dkms purge-plan` command (S11-016d).

## Purge plan (S11-016d, ADR-014 addendum)

Modules: `src/dkms/application/purge_plan.py` (the verdict mapping `DATABASE_RULES`, `OBJECT_ROOT_RULES`,
`EXTERNAL_RULES`; `read_only_session`; `list_bucket`; the pure `build_report`; `PurgePlanService`),
`src/dkms/adapters/db/repositories/purge_plan.py` (the SELECT statements and `PurgePlanRepository`),
`src/dkms/cli/purge_plan.py` (the command). Runbook: `docs/runbooks/purge-plan.md`. No migration, route, DTO or
OpenAPI change.

- **Command.** `python -m dkms.cli purge-plan --tenant-id T --document-id UUID`. Both options are required.
  `--tenant-id` 1..128 characters, no control characters (the refresh-lexical rule). `--document-id` a UUID
  (any case, printed canonically). There is no `--apply` flag and no `--json-only` flag: no sibling command has
  one, and stdout is always the JSON report. The runtime DSN (`DKMS_DATABASE_URL`) only; the migrator DSN is never
  read. The object store is `build_object_store(settings)`, the worker's factory.
- **Exit codes.** 0 plan produced (also under legal hold). 1 document not found in the tenant (stderr
  `error: document not found in this tenant`, the same text for another tenant or no document, no plan printed) or
  an operational failure (stderr names the exception class only, no plan printed). 2 usage or configuration
  (argparse, missing or invalid `DKMS_DATABASE_URL`, non-psycopg driver, invalid settings, `WiringError`).
- **Transactions.** Database facts: one transaction, `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY`
  as its first statement, committed (no write) before any object IO. Object IO: no transaction. Every statement
  is a `SELECT` (the `*_SQL` constants are checked by `tests/unit/test_purge_plan_s11_016d.py`), filtered by
  `tenant_id` and the document ID.
- **Columns read.** Key columns only: IDs, `status`, `state`, `purge_state`, `legal_hold`, `action`,
  `identifier_kind`, and object keys (`object_key`, `structured_json_object_key`, `extracted_text_object_key`). No
  title, filename, description, metadata, chunk text, identifier text (`identifier_raw`, `identifier_norm`), embedding,
  digest (`sha256`, `content_hash`, `request_hash`, `request_body_sha256`, `content_sha256`), external reference ID
  (`ref_id`), error text, or user identifier is selected.
- **Verdicts.** `DELETE`, `REDACT`, `KEEP`, `UNLOCATABLE`, copied from `docs/data-inventory.md`. A unit test
  (`tests/unit/test_purge_plan_s11_016d.py`) checks the mapping against section 2.1 (every table, exactly; the
  audit row for UNLOCATABLE), section 3.1 (both roots), and sections 2.1, 4, 5, 7 and 8 (the external rows). The
  repository's place names equal the mapping's place names.
- **Report (stdout, `schema_version` 1, sorted keys, indent 2, UTF-8, one trailing newline).** Top-level keys, exact:
  `blocked_by_legal_hold`, `command` (`purge-plan`), `consistency`, `database_transaction` (`READ ONLY, REPEATABLE
  READ`), `document_id`, `legal_hold`, `mode` (`dry-run`), `not_enumerable`, `objects`, `places`, `purge_state`,
  `schema_version`, `summary`, `tenant_id`, `tenant_purge_states`.
  - `places`: one entry per inventory table (17, including `alembic_version`), one `audit_events (document_id IS
    NULL)` UNLOCATABLE entry and one `audit_events (other document_id, names this document)` KEEP entry (S11-016f,
    F-30). The last one lists, by `id`, `action` and the other end's `document_id` (the text `NULL` if none), the
    audit rows of other documents that name this document in `metadata` (`target_document_id`, `version_id`,
    `job_id`, `generation_id`) or in `document_version_id`. Keys, exact: `count` (integer, or null for a place with no document locator),
    `details` (object), `inventory` (section), `key_columns` (array), `keys` (array of arrays of strings, key columns
    only), `keys_withheld` (string or null), `locator`, `place`, `reason` (string or null), `verdict`.
    `details` holds `by_status` (`index_generations`, `upload_operations`), `by_action` (`audit_events`, the
    unattributed count; the other-document place, its rows), `by_identifier_kind` (`chunk_identifiers`), `as_source` and `as_target`
    (`document_relations`). `document_references` lists no keys (`keys_withheld` set). `chunk_identifiers` lists the
    chunk IDs with `keys_withheld` set for the text. The unattributed count is tenant-wide.
  - `objects`: keys `found`, `missing`, `orphans`, `prefixes`, `versions`. `prefixes`: one entry per root
    (`originals`, `derived`) with `inventory`, `prefix`, `root`, `verdict`. `found` and `missing` entries: `root`
    (`originals`, `derived` or `outside`), `referenced_by` (sorted column names), `canonical`, `key` (string or
    null), `key_withheld` (only when `key` is null), and `size_bytes` (`found` only). `orphans`: `root`, `canonical`,
    `key`, `key_withheld`, `size_bytes`.
  - `objects.versions`: `status` (`enumerated` or `not enumerated`), `reason` (null, or `unsupported` or
    `access_denied`), `noncurrent` (entries: `root`, `canonical`, `key`, `key_withheld`, `version_id`,
    `size_bytes`), `delete_markers` (entries: `root`, `canonical`, `key`, `key_withheld`, `version_id`, `is_latest`).
  - `not_enumerable`: one entry per external category: `category`, `enumerable` (false), `inventory` (section and row),
    `reason`, `verdict`.
  - `summary`: `delete_markers`, `noncurrent_versions`, `objects_found`, `objects_missing`, `orphans`,
    `versions_status`.
  - `tenant_purge_states`: `[{document_id, purge_state}]` for the tenant's documents in `PURGE_REQUESTED` or
    `PURGED` (IDs only).
- **Printed keys.** A key is printed in full only when it equals the builder output of
  `dkms.adapters.storage.keys` for this tenant and document (`original_object_key` for originals,
  `derived_artifact_key` for extraction artifacts). These contain only the tenant SHA-256 and UUIDs (keys.py
  docstring). Any other key is withheld (`key: null`, `canonical: false`, `key_withheld`): it was not written by DKMS
  and may hold arbitrary text.
- **Listing.** Roots `object_key_prefix_for_cleanup(tenant, document_id)` (`originals/`) and
  `derived_document_prefix(tenant, document_id)` (`derived/`, new in S11-016d, F-08). Every database key is compared
  with the listing. A key outside both roots is checked with a HEAD request (`found` as `outside` if it exists).
- **Port additions (additive).** `ObjectStore.list_objects(prefix)` yields `ListedObject(key, size_bytes)` for every
  current object (ListObjectsV2; no HEAD, no age filter, objects without DKMS metadata included). `ObjectStore.list_object_versions(prefix)`
  yields `ListedVersion(key, version_id, is_latest, is_delete_marker, size_bytes)` for every version and delete marker
  (ListObjectVersions, all pages). `StorageVersionsNotListable(reason)`, a `StorageError`, is raised when the store
  answers `NotImplemented`, `MethodNotAllowed` or HTTP 501 (`unsupported`), or `AccessDenied` or HTTP 403
  (`access_denied`); the plan reports `not enumerated` with that reason. Other failures map as usual (`StorageUnavailable`
  exits 1).
- **Key builder (new).** `derived_document_prefix(tenant_id, document_id)` returns
  `derived/<sha256(tenant)>/<document_id>/` (trailing slash). Listed in the data inventory keys block.
- **Consistency.** The database read ends before the bucket is listed; the listing is not atomic with it. The report
  carries this note (`consistency`). An object written or deleted in between can be an orphan or missing.
- **Legal hold and purge state.** The plan reads `legal_hold` and `purge_state` and does not depend on them: a held or
  purge-requested document still gets a full plan. `blocked_by_legal_hold` is true when `legal_hold` is true.
- **Logs.** Stderr: one `purge-plan: starting` line, one `purge-plan: done` line with counts, and a warning line under
  legal hold. JSON log lines through `configure_logging`. No identifier, key, title or content is logged by the command.
- **Tests.** `tests/unit/test_purge_plan_s11_016d.py` (argument parsing and exit codes through `main`, the migrator DSN
  is not read, the inventory cross-check, report shape, canonical and withheld keys, orphans, missing keys, versions,
  noncurrent versions and delete markers, legal hold, the marker scan, the SQL column and write-keyword guards, the
  read-only statement and session, the not-found path that touches no bucket). `tests/unit/test_storage_s3.py`
  (`list_objects` and `list_object_versions` over Stubber: pages, markers, the two not-listable reasons, outage, a
  truncated page). `tests/unit/test_storage_keys.py` (`derived_document_prefix`). `tests/integration/test_purge_plan_s11_016d.py`
  (real PostgreSQL as `dkms_runtime` and the S3 emulator with a versioned bucket: a completed idempotent upload, a refreshed
  generation, collections, relations both ways, an external reference, a search audit row, an orphan derived object, an
  orphan original, a missing derived object with a noncurrent version and a delete marker; counts and key sets against an
  owner-level scan and a raw boto3 listing; the write refusal in the read-only transaction; every statement a read;
  byte-identical database digests and bucket state before and after; the not-found paths; legal hold and purge state;
  an unversioned bucket). `tests/integration/test_data_inventory_s11_016a.py` (the keys block now declares
  `derived_document_prefix`).
