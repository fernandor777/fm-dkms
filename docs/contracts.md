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
| `can_write_document(identity, DocumentFacts)` | same tenant AND (owner OR admin); TENANT visibility grants no write, append or association |
| `can_manage_collection(identity, CollectionFacts)` | same tenant AND (owner OR admin); collections are PRIVATE only |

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
