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
