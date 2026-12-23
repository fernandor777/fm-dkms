# DKMS data inventory (S11-016a)

Status: audit output for S11-016a. No production code, migration, API or shared contract was
changed. The findings in section 9 are the input to S11-016c (fixes), S11-016b (migration 0011),
S11-016d (`dkms purge-plan`) and S11-016e (ADR-015 and the backup-retention window).

Baseline: `main` at commit 690f9d0 (S11-015f accepted). Migration head `0010_validity_relations`.
Update S11-016b: migration head `0011_purge_readiness` adds `documents.purge_state` and
`documents.legal_hold` (columns and read exclusion only). Sections 1, 2.1, 2.6, 9 (status notes)
and 11 were updated for it. No audit verdict or finding was changed.
Update S11-016c: findings F-01, F-05, F-06, F-07, F-11, F-12, F-16, F-18 and F-20 are FIXED or
NOT FIXED with a reason. Each has a `S11-016c status` line in section 9 with the test or check that
pins it. No schema, migration, object-key builder or API DTO changed, so sections 2, 3 and 11 are
unchanged. Sections 4 and 5 keep the audited verdicts; section 9 is the current state.
Update S11-016d: `dkms.adapters.storage.keys.derived_document_prefix` is added (F-08), so the keys
block gains one symbol. The purge plan (`python -m dkms.cli purge-plan`, design 5.5 step 3) reads
this file for its verdicts: the mapping in `src/dkms/application/purge_plan.py` is checked against
sections 2.1, 3.1, 4, 5, 7 and 8 by `tests/unit/test_purge_plan_s11_016d.py`. No verdict and no
schema row changed; the schema block is unchanged.
Update S11-016f (F-30): audit rows that name a document, a version, a job or a generation in their
metadata (`target_document_id`, `version_id`, `job_id`, `generation_id`) are locators too. The purge plan
lists them in its own place, `audit_events (other document_id, names this document)`, verdict KEEP (section
2.1, 2.3 and F-30). The audit row's locator set changed, so the `audit_events` row of section 2.1 and section
2.3 changed. No column, schema row, object key or machine-checked block changed.
Design baseline: `docs/design/DKMS_Technical_Design_v0.3.0.md` section 5.4 (invariant 18) and
section 5.5 (purge design), DKMS-016.

Method. Schema: a disposable PostgreSQL 16 with pgvector 0.8.7 from the repo's Compose test file,
upgraded with the real `alembic upgrade head`, then queried through `information_schema` and
`pg_constraint`. Code: every `CREATE`, `INSERT`, `UPDATE`, `DELETE`, every storage builder and
writer, every `logging` call (100 in `src/dkms`), `telemetry/metrics.py`, `telemetry/logging.py`,
the gateway and Compose files. Two runtime probes (section 10) were run against the pinned
uvicorn and SQLAlchemy. No bucket was scanned: the test stack has no populated bucket.

Machine checks. `tests/integration/test_data_inventory_s11_016a.py` reads the two fenced blocks at
the end of this file. It fails when a table, a column or an object-key symbol is added, removed or
renamed until this file is updated in the same change.

## 0. Legend

Verdicts (what the purge (design 5.5, Stage 2) must do with the place):

- **DELETE**: remove the rows or objects.
- **REDACT**: keep the row as a tombstone and overwrite the named columns.
- **KEEP-with-reason**: no document content and no personal data beyond identifiers, or
  configuration. The reason is given.
- **UNLOCATABLE**: no column, key segment or field ties the place to a `document_id`.

Locator: the column, object-key segment or log field that carries `document_id`, or the join path
to it. `NONE` means there is no path.

Column classes (every column in section 2.6 has one):

- `ID`: opaque identifier (UUID or text key).
- `TENANT`: tenant identifier.
- `USER`: user identifier. Personal data under GDPR (pseudonymous).
- `TITLE`: document title. `FILENAME`: client-supplied filename.
- `CONTENT`: document text or data derived from it (chunks, identifiers, vectors, tsvectors, JSON).
- `USER_TEXT`: user-entered free text (descriptions, metadata JSON, labels, client strings).
- `EXTREF`: external reference or context identifier (may be personal).
- `HASH`: digest of content, of a request, or of a configuration.
- `KEY`: object storage key (identifiers and hashes only).
- `TELEMETRY`: codes, enums, flags, allowlisted metadata.
- `NONE`: number, date, timestamp or revision.

## 1. Summary

- Public tables: 17 (16 DKMS tables plus `alembic_version`). Columns: 192 (190 at S11-016a, plus
  `documents.purge_state` and `documents.legal_hold`, migration 0011).
- Column classes: CONTENT 8, EXTREF 5, FILENAME 1, HASH 11, ID 44, KEY 4, NONE 50, TELEMETRY 37, TENANT 16, TITLE 1, USER 9, USER_TEXT 6.
- Object storage: two roots, `originals/` and `derived/`, both segmented by
  `sha256(tenant)` and then `document_id`. No staging or temporary prefix exists in object storage.
- Log and telemetry streams reviewed: 9 (section 4). Caches: 6 entries (section 5). Metrics: 9, none with an
  identifier label (section 6). External categories: backups, WAL, replicas, bucket versions
  (section 7).
- Findings (section 9): 4 High, 13 Medium, 6 Low, 7 Info (confirmed clean or scope notes).
- The purge cannot run yet. The blocking items are F-02 (READY generations and most derived tables
  cannot be deleted under the 0003, 0005 and 0008 triggers, and the runtime role has no DELETE on
  ten tables), F-03 (titles and filenames cannot be overwritten under NOT NULL, CHECK and the
  immutability trigger) and F-04 (`upload_operations` is never deleted and holds digests of titles).
- Invariant 18 (every derived artifact can be located by `tenant_id` and `document_id`) holds as a
  locator for every table and object root. Three tables reach `document_id` only by a join (F-19).
  The purge cannot list orphan derived objects by `document_id`, because no builder exists (F-08). The inventory does not find a place that holds document content and cannot be reached by
  `document_id`, except the search telemetry rows (F-13) and the physical backups (F-17).

## 2. (a) Database

### 2.1 Table index

Every table is in the `public` schema of the `dkms` database. Tenant scoping is a `tenant_id`
column on every table except `alembic_version`, enforced by composite foreign keys to the parent
rows. Writers are the modules that issue the statements. "Indefinite" means the Stage 1.1 code has
no path that deletes the row.

| Table | Created in | Holds content or personal data | Document locator | Written by | Retention today | Verdict |
|---|---|---|---|---|---|---|
| `alembic_version` | Alembic | No | NONE | Alembic | indefinite | KEEP-with-reason: schema revision only |
| `documents` | 0001, +0010, +0011 | Yes: `title`, `description`, `doc_type`, `metadata` (user JSON), `owner_user_id`, `created_by` | `id` | `repositories/documents.py` (insert, `lock_writable`, `set_current_version`); `application/document_visibility_service.py` (visibility and validity on the locked row); `repositories/publication.py` (search pointer) | indefinite; DELETE blocked by trigger; ARCHIVED is reversible; `purge_state` NULL (reserved; nothing in Stage 1.1 sets it; no runtime UPDATE, see ADR-014 S11-016b) | REDACT (design step 3e); blocked by F-03, F-14. Read and write exclusion of `purge_state IS NOT NULL` in `scope.py` (S11-016b) |
| `document_versions` | 0001 | Yes: `original_filename`, `object_key`, `sha256`, `created_by` | `document_id` | `repositories/documents.py` (insert); `repositories/publication.py`, `repositories/jobs.py` (status, pointer, error code) | indefinite; DELETE blocked by trigger | REDACT (design step 3e); blocked by F-03 |
| `document_references` | 0001 | Yes (EXTREF): `ref_type`, `ref_id` (external identifiers) | `document_id` | `repositories/documents.py` (insert) | indefinite; no DELETE grant | DELETE (design step 3d); blocked by F-02 |
| `upload_operations` | 0001, +0006 | Yes: `actor_user_id`, `idempotency_key` (client text), `request_hash` and `request_body_sha256` (digests of title, metadata and filename), `content_sha256`, `object_key`; `result_body` holds IDs and links only | `document_id`, `version_id`; `object_key` contains `document_id` | `repositories/uploads.py` (reserve, commit, release, abandon); `application/upload_protocol.py` | indefinite; rows are never deleted; `expires_at` ends only the replay window | DELETE (replaces design "idempotency_keys", step 3c); blocked by F-04 |
| `audit_events` | 0001 | Identifiers and allowlisted metadata; `actor_user_id` (user identifier) | `document_id` (NULL on search, upload-rejected and some denials), `document_version_id`, `collection_id`; metadata keys `target_document_id`, `version_id`, `job_id`, `generation_id` (F-30) | `repositories/audit.py` via `application/audit_recorder.py` and the mutation services | indefinite; append-only (UPDATE, DELETE and TRUNCATE blocked) | KEEP-with-reason (design step 4: identifiers only); search rows UNLOCATABLE; rows of another document that name this one: KEEP, listed (F-30); retention decision F-13 |
| `collections` | 0002 | User labels (`name`, `description`), external context IDs (`context_type`, `context_id`, `context_system`), owner and creator IDs | NONE (membership is in `collection_documents`) | `repositories/collections.py`; `application/collection_service.py` | indefinite; archive only | KEEP-with-reason: not derived from documents; personal labels need their own review (F-14) |
| `collection_documents` | 0002 | Membership only: IDs and `added_by` (user identifier) | `document_id` | `repositories/collections.py` (attach, `delete_membership`) | removed on detach | DELETE (design step 3d); grant present |
| `embedding_profiles` | 0003 | No: model identifier and revision, configuration digest | NONE | `cli/models.py` (`seed-profile`) | indefinite | KEEP-with-reason: configuration only |
| `processing_jobs` | 0003 | No content: IDs, step and status, lease owner, error codes. `last_error_detail` is never written with content | `document_id`, `document_version_id` | `repositories/jobs.py`, `repositories/publication.py`, `repositories/reconcile.py`, `repositories/refresh_backfill.py` | indefinite; no DELETE (trigger); parent of `index_generations` | KEEP-with-reason: identifiers and codes only; must be listed by purge-plan (F-09) |
| `index_generations` | 0003, +0009 | Derived lineage: fingerprints, status, counts (no text) | `document_id`, `document_version_id` | `repositories/indexing.py` (create); `repositories/publication.py` (READY); `repositories/reconcile.py` (FAILED) | indefinite; READY and FAILED are terminal; no DELETE grant | DELETE (design step 3b); blocked by F-02 |
| `extractions` | 0003 | Yes, through the object key: the full-text JSON object; parser metadata | `document_id` | `repositories/indexing.py` (create); refresh copy | indefinite; no DELETE grant | DELETE (design step 3b); blocked by F-02 |
| `chunks` | 0003, +0008 | Yes: chunk text, `section_path` (headings), three tsvectors | `document_id` | `repositories/indexing.py` (staging insert); `application/refresh_lexical_service.py` (copy) | indefinite per generation; READY rows undeletable | DELETE (design step 3b); blocked by F-02 |
| `chunk_embeddings` | 0003 | Yes (derived): vector of the chunk text, `content_hash` | indirect: `chunk_id` to `chunks.document_id` | `repositories/indexing.py` | indefinite; DELETE grant present; READY guarded | DELETE (design step 3b); blocked by F-02, F-19 |
| `chunk_identifiers` | 0008 | Yes: identifier text; the TITLE kind stores the verbatim title, DOCUMENT_REF the external reference IDs | indirect: `chunk_id` to `chunks.document_id` | `repositories/indexing.py` (identifier rows, title and references on the ordinal-0 chunk) | as `chunks`; DELETE grant present | DELETE (design step 3b); blocked by F-02, F-15, F-19 |
| `generation_embedding_status` | 0005 | No: state and counts | indirect: `index_generation_id` to `index_generations.document_id` | `repositories/indexing.py`; `repositories/publication.py` | indefinite; COMPLETE rows undeletable by trigger; no DELETE grant | DELETE (design step 3b); blocked by F-02, F-19 |
| `document_relations` | 0010 | IDs, relation type, legal effective date, `created_by` | `source_document_id` and `target_document_id` (both ends) | `repositories/relations.py` (ORM insert and delete); `application/document_relation_service.py` | removed on relation delete | DELETE, both directions (design step 3d); grant present |

Verified facts behind the table (live catalogue, section 10):

- Runtime role `dkms_runtime` has DELETE on five tables only: `chunks`, `chunk_embeddings`,
  `chunk_identifiers`, `collection_documents`, `document_relations`. It has INSERT and SELECT only
  on `documents`, `document_versions`, `document_references`, `upload_operations`, `audit_events`,
  `collections`, `embedding_profiles`, `extractions`, `generation_embedding_status`,
  `index_generations`, `processing_jobs`.
- Only two DELETE statements exist in the application code: `repositories/collections.py:220-230`
  (membership) and `repositories/relations.py:85` (relation). The object deletes are
  `application/reconcile_service.py:509` (orphan original) and `:808` (FAILED generation output).
- All 17 tables have `tenant_id` except `alembic_version`. Every foreign key that reaches a
  document is composite and includes `tenant_id`.

### 2.2 Delete triggers and immutability guards

- `documents`, `document_versions`, `processing_jobs`, `embedding_profiles`, `audit_events`:
  DELETE (and TRUNCATE) blocked for every role by 0001 or 0003 triggers.
- `document_versions`: original fields immutable (`dkms_guard_version_original_fields`,
  `migrations/sql/0001_documents_uploads_audit.sql:53-75`), trigger at line 223.
- `upload_operations`: identity, digest and allocation fields immutable
  (`dkms_guard_upload_operation_keys`, 0001:80-98); a COMMITTED row must hold `result_body`
  (0001:319).
- `index_generations`: lineage immutable and READY or FAILED terminal
  (`dkms_guard_index_generation_update`, 0003:117-142). DELETE of a READY row refused (0003:146-158).
- `extractions`, `chunks`: DELETE refused while the owning generation is READY (0003:217-232,
  0003:258-273). `chunk_embeddings`: guarded (0003:309). `chunk_identifiers`: guarded by 0008:167-185.
- `generation_embedding_status`: a COMPLETE row cannot be deleted (0005, `dkms_guard_generation_
  embedding_status_delete`).
- Existing tests pin these refusals (`tests/integration/test_migration_0005.py`,
  `test_migration_0008.py:759`, `test_migration_0001.py:453,850`).

### 2.3 Audit metadata keys written by the code

Audit rows are written in the same transaction as the change, or in their own short transaction for
reads, denials and rejections. Metadata is an allowlist in every writer below. No writer puts a
title, a filename, query text, chunk text or a user-entered string in `metadata`.

Locators (S11-016f, F-30). An audit row names a document in its `document_id` and `document_version_id` columns,
and, when it names an artifact of another row's document, in its metadata: `target_document_id` (the other end of a
relation), `version_id`, `job_id` and `generation_id`. The writers put these keys in the table below. The purge
plan reads all of them, by ID, in the place `audit_events (other document_id, names this document)` (verdict
KEEP). The key set is pinned against the writers by `tests/unit/test_purge_plan_s11_016f.py`.

| Action (`domain/audit.py`) | Writer (file:line) | Metadata keys |
|---|---|---|
| `DOCUMENT_CREATED` | `application/document_service.py:~333` | `version_id`, `job_id`, `collection_count` |
| `VERSION_APPENDED` | `application/version_service.py:~308` | `version_id`, `version_number`, `job_id` |
| `COLLECTION_CREATED`, `COLLECTION_ARCHIVED`, `COLLECTION_DOCUMENT_ATTACHED`, `COLLECTION_DOCUMENT_DETACHED` | `application/collection_service.py:269, 376, 403, 441` | none (`{}`) |
| `COLLECTION_UPDATED` | `application/collection_service.py:340` | `fields` (field NAMES, comma list) |
| `COLLECTION_VISIBILITY_CHANGED` | `application/collection_service.py:350` | `old`, `new` (visibility values) |
| `DOCUMENT_VISIBILITY_CHANGED` | `application/document_visibility_service.py:193` | `old`, `new` (visibility values) |
| `DOCUMENT_VALIDITY_CHANGED` | `application/document_visibility_service.py:207` | `old`, `new` (ISO dates or null) |
| `DOCUMENT_RELATION_ADDED`, `DOCUMENT_RELATION_REMOVED` | `application/document_relation_service.py:212` | `target_document_id`, `relation_type` |
| `REINDEX_REQUESTED` | `application/reindex_service.py:127` | `job_id`, `version_id` |
| `INDEX_PUBLISHED` | `application/publication_service.py:276-284` | `generation_id`, `job_id`, `claim_generation`, `promoted`, `chunk_count` |
| `DOCUMENT_READ`, `DOCUMENT_LISTED`, `VERSION_LISTED`, `COLLECTION_READ`, `COLLECTION_LISTED`, `PROCESSING_READ`, `EXTRACTION_READ`, `CHUNKS_READ` | `application/read_service.py:~300-630`, `collection_service.py:460, 493, 551` | `page_size`, `result_count` or `action` |
| `VERSION_DOWNLOADED`, `DOWNLOAD_FAILED` | `application/read_service.py:786, 808` | `action`, `reason` (reason class) |
| `ACCESS_DENIED` | `application/read_service.py:735`, `application/audit_recorder.py` (`record_denied`) | `action` (name only); requested IDs in the columns |
| `UPLOAD_REJECTED` | `application/audit_recorder.py` (`record_upload_rejected`) | `code` |
| `SEARCH_EXECUTED` | `application/audit_recorder.py:152-176` | `mode`, `limit`, `result_count`, `outcome_code`, `query_len`, `filter_counts`, and `query_hash` only when `DKMS_AUDIT_HASH_KEY` is set (keyed, tenant-scoped HMAC; `domain/audit.py`). `document_id` is NULL |
| `JOB_DEAD` | `application/job_queue.py:134` | `code`, `attempts` |
| `UPLOAD_ABANDONED` | `application/upload_protocol.py:439-444`, `reconcile_service.py:458` | `reason` and `key_epoch`, or `age_seconds` |
| `ORIGINAL_ORPHAN_DELETED` | `application/reconcile_service.py:551` | `age_seconds` |
| `GENERATION_ABANDONED` | `application/reconcile_service.py:730-735` | `error_code`, `age_seconds` |
| `GENERATION_OUTPUT_DELETED` | `application/reconcile_service.py:871` | `objects` (a count) |
| `REFRESH_LEXICAL_ENQUEUED` | `application/refresh_lexical_backfill.py:369` | `enqueued` (count), `retry_dead` (flag) |

### 2.4 Idempotency payloads (`upload_operations`)

- `result_body` is the 202 body: `document_id`, `version_id`, `version_number`, `job_id`,
  `index_status`, and two links built from `document_id`
  (`application/upload_protocol.py:157-171`). It holds no title, no filename and no metadata. This is
  the as-built equivalent of the design's `response_body` (DKMS-016), and the check the design asks
  for passes.
- `request_hash` is an unsalted SHA-256 over canonical JSON that contains `title`, `description`,
  `doc_type`, `metadata`, `references`, `collection_ids`, `source_client`, the file hash and size,
  the MIME type and the display filename (`application/document_service.py:108-148`). It is a
  pseudonymous digest of personal data: the title and metadata can be guessed and checked against it.
- `request_body_sha256` is the digest of the whole multipart body, which includes the metadata
  part (`api/upload/receiver.py:253`).
- `idempotency_key` is client-chosen text (up to 128 characters) and is never deleted.
- Rows are never deleted. `expires_at` only ends the replay window
  (`application/upload_protocol.py:350`, `repositories/uploads.py:182`).

### 2.5 `processing_jobs` payload and error fields

- There is no payload column. The row holds IDs, `kind`, `pipeline_fingerprint`, `run_key` (the
  upload operation ID), status, step, attempts and the lease fields.
- `last_error_code` holds a closed code. `last_error_detail` and `document_versions.error_summary`
  are never written with content: every SQL write to them is `NULL`
  (`repositories/jobs.py:165, 182, 198, 255, 531`; `repositories/publication.py:160, 189`;
  `repositories/documents.py:95`). The API does not expose `last_error_detail`
  (`application/read_service.py:202`). The purge still REDACTs them.

### 2.6 Column classification (all 190 columns, live catalogue)

Generated from the live `information_schema.columns` dump. Every column has a class.

#### `alembic_version`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `version_num` | character varying | no | NONE | migration revision |

#### `documents`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID | document_id |
| `tenant_id` | text | no | TENANT |  |
| `owner_user_id` | text | no | USER | not updatable by the runtime role |
| `title` | text | no | TITLE | NOT NULL, 1..512 characters |
| `description` | text | yes | USER_TEXT |  |
| `doc_type` | text | yes | USER_TEXT | user category text |
| `language` | text | no | NONE | en, es or und |
| `metadata` | jsonb | no | USER_TEXT | user JSON object, up to 16 KiB |
| `visibility` | text | no | TELEMETRY |  |
| `lifecycle_status` | text | no | TELEMETRY |  |
| `current_version_id` | uuid | yes | ID |  |
| `search_version_id` | uuid | yes | ID |  |
| `row_revision` | bigint | no | NONE |  |
| `created_by` | text | no | USER |  |
| `created_at` | timestamp with time zone | no | NONE |  |
| `updated_at` | timestamp with time zone | no | NONE |  |
| `valid_from` | date | yes | NONE | user-set legal validity date |
| `valid_to` | date | yes | NONE | user-set legal validity date |
| `purge_state` | text | yes | TELEMETRY | S11-016b (0011): NULL, `PURGE_REQUESTED` or `PURGED`; every document predicate excludes non-NULL; no runtime UPDATE |
| `legal_hold` | boolean | no | TELEMETRY | S11-016b (0011): default false; stored only, no read effect; no runtime UPDATE |

#### `document_versions`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `document_id` | uuid | no | ID | locator |
| `version_number` | integer | no | NONE |  |
| `object_key` | text | no | KEY | tenant hash, document and version IDs |
| `sha256` | character | no | HASH | sha256 of the original bytes |
| `size_bytes` | bigint | no | NONE |  |
| `mime_type` | text | no | TELEMETRY | validated type, not a filename |
| `original_filename` | text | no | FILENAME | client filename; NOT NULL |
| `source_client` | text | yes | TELEMETRY | client system name |
| `index_status` | text | no | TELEMETRY |  |
| `active_index_generation_id` | uuid | yes | ID |  |
| `error_code` | text | yes | TELEMETRY |  |
| `error_summary` | text | yes | TELEMETRY | never written with content (F-27) |
| `created_by` | text | no | USER |  |
| `created_at` | timestamp with time zone | no | NONE |  |

#### `document_references`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `tenant_id` | text | no | TENANT |  |
| `document_id` | uuid | no | ID | locator |
| `ref_type` | text | no | EXTREF |  |
| `ref_id` | text | no | EXTREF | external reference identifier |
| `relation_kind` | text | no | TELEMETRY |  |

#### `upload_operations`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `actor_user_id` | text | no | USER |  |
| `endpoint_scope` | text | no | TELEMETRY |  |
| `idempotency_key` | text | no | USER_TEXT | client-chosen string, never deleted |
| `request_hash` | character | no | HASH | sha256 of title, description, metadata, filename |
| `status` | text | no | TELEMETRY |  |
| `lease_until` | timestamp with time zone | yes | NONE |  |
| `document_id` | uuid | no | ID | locator |
| `version_id` | uuid | no | ID | locator |
| `object_key` | text | no | KEY | contains document_id |
| `result_status` | integer | yes | TELEMETRY |  |
| `result_body` | jsonb | yes | TELEMETRY | IDs and links only (upload_protocol.py:157) |
| `created_at` | timestamp with time zone | no | NONE |  |
| `updated_at` | timestamp with time zone | no | NONE |  |
| `content_sha256` | character | yes | HASH | sha256 of the file bytes |
| `request_body_sha256` | character | yes | HASH | digest of the multipart body |
| `expires_at` | timestamp with time zone | no | NONE | ends the replay window only |
| `key_epoch` | integer | no | NONE |  |

#### `audit_events`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `document_id` | uuid | yes | ID | locator; NULL on search, upload-rejected and some denials |
| `collection_id` | uuid | yes | ID |  |
| `document_version_id` | uuid | yes | ID |  |
| `actor_user_id` | text | no | USER | user identifier kept indefinitely |
| `request_id` | text | no | TELEMETRY | client X-Request-ID, pattern-checked |
| `action` | text | no | TELEMETRY | closed vocabulary, domain/audit.py |
| `outcome` | text | no | TELEMETRY |  |
| `metadata` | jsonb | no | TELEMETRY | allowlisted keys only, section 2.3 |
| `occurred_at` | timestamp with time zone | no | NONE |  |

#### `collections`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `owner_user_id` | text | no | USER |  |
| `name` | text | no | USER_TEXT | user label; not derived from documents |
| `description` | text | yes | USER_TEXT |  |
| `visibility` | text | no | TELEMETRY |  |
| `parent_id` | uuid | yes | ID |  |
| `context_type` | text | yes | EXTREF | external context category |
| `context_id` | text | yes | EXTREF | external context identifier |
| `context_system` | text | yes | EXTREF | external system name |
| `lifecycle_status` | text | no | TELEMETRY |  |
| `row_revision` | bigint | no | NONE |  |
| `created_by` | text | no | USER |  |
| `created_at` | timestamp with time zone | no | NONE |  |
| `updated_at` | timestamp with time zone | no | NONE |  |

#### `collection_documents`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `tenant_id` | text | no | TENANT |  |
| `collection_id` | uuid | no | ID |  |
| `document_id` | uuid | no | ID | locator |
| `added_by` | text | no | USER |  |
| `added_at` | timestamp with time zone | no | NONE |  |

#### `embedding_profiles`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `model_id` | text | no | TELEMETRY |  |
| `model_revision` | text | no | TELEMETRY |  |
| `dimensions` | integer | no | NONE |  |
| `normalized` | boolean | no | NONE |  |
| `distance_metric` | text | no | TELEMETRY |  |
| `preprocessing_hash` | character | no | HASH | configuration digest |
| `active` | boolean | no | NONE |  |
| `created_at` | timestamp with time zone | no | NONE |  |

#### `processing_jobs`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `document_id` | uuid | no | ID | locator |
| `document_version_id` | uuid | no | ID |  |
| `kind` | text | no | TELEMETRY |  |
| `pipeline_fingerprint` | character | no | HASH | configuration digest |
| `run_key` | uuid | no | ID | upload operation ID |
| `status` | text | no | TELEMETRY |  |
| `step` | text | yes | TELEMETRY |  |
| `attempts` | integer | no | NONE |  |
| `max_attempts` | integer | no | NONE |  |
| `next_attempt_at` | timestamp with time zone | no | NONE |  |
| `lease_owner` | text | yes | TELEMETRY | worker instance identifier |
| `lease_until` | timestamp with time zone | yes | NONE |  |
| `claim_generation` | bigint | no | NONE |  |
| `last_error_code` | text | yes | TELEMETRY |  |
| `last_error_detail` | text | yes | TELEMETRY | never written with content (F-27) |
| `created_at` | timestamp with time zone | no | NONE |  |
| `updated_at` | timestamp with time zone | no | NONE |  |

#### `index_generations`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `document_id` | uuid | no | ID | locator |
| `document_version_id` | uuid | no | ID |  |
| `job_id` | uuid | no | ID |  |
| `claim_generation` | bigint | no | NONE |  |
| `pipeline_fingerprint` | character | no | HASH | configuration digest |
| `embedding_profile_id` | uuid | no | ID |  |
| `status` | text | no | TELEMETRY | BUILDING, READY, FAILED |
| `chunk_count` | integer | yes | NONE |  |
| `created_at` | timestamp with time zone | no | NONE |  |
| `ready_at` | timestamp with time zone | yes | NONE |  |
| `lexical_fingerprint` | character | yes | HASH | configuration digest |

#### `extractions`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `index_generation_id` | uuid | no | ID |  |
| `document_id` | uuid | no | ID | locator |
| `document_version_id` | uuid | no | ID |  |
| `parser_id` | text | no | TELEMETRY |  |
| `parser_version` | text | no | TELEMETRY |  |
| `options_hash` | character | no | HASH |  |
| `structured_json_object_key` | text | no | KEY | points at the full-text JSON object |
| `extracted_text_object_key` | text | yes | KEY | reserved; no writer in code |
| `page_count` | integer | yes | NONE |  |
| `language_detected` | text | no | NONE |  |
| `status` | text | no | TELEMETRY |  |
| `created_at` | timestamp with time zone | no | NONE |  |

#### `chunks`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `id` | uuid | no | ID |  |
| `tenant_id` | text | no | TENANT |  |
| `document_id` | uuid | no | ID | locator |
| `document_version_id` | uuid | no | ID |  |
| `index_generation_id` | uuid | no | ID |  |
| `extraction_id` | uuid | no | ID |  |
| `ordinal` | integer | no | NONE |  |
| `content` | text | no | CONTENT | chunk text |
| `content_hash` | character | no | HASH | sha256 of content |
| `page_start` | integer | yes | NONE |  |
| `page_end` | integer | yes | NONE |  |
| `section_path` | jsonb | no | CONTENT | heading texts (docling.py:245) |
| `char_start` | integer | yes | NONE |  |
| `char_end` | integer | yes | NONE |  |
| `token_count` | integer | no | NONE |  |
| `source_locator` | jsonb | no | TELEMETRY | block ordinals, pages, bbox, origin; no text |
| `language_config` | text | no | NONE |  |
| `search_vector` | tsvector | no | CONTENT | tsvector of chunk text |
| `identifier_vector` | tsvector | no | CONTENT | tsvector of chunk text, identifier config |
| `search_vector_simple` | tsvector | yes | CONTENT | tsvector of chunk text, simple config |

#### `chunk_embeddings`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `tenant_id` | text | no | TENANT |  |
| `chunk_id` | uuid | no | ID | indirect locator: chunks.document_id |
| `embedding_profile_id` | uuid | no | ID |  |
| `embedding` | USER-DEFINED | no | CONTENT | vector of chunk text; partly invertible |
| `content_hash` | character | no | HASH | sha256 of chunk text |
| `created_at` | timestamp with time zone | no | NONE |  |

#### `chunk_identifiers`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `tenant_id` | text | no | TENANT |  |
| `chunk_id` | uuid | no | ID | indirect locator: chunks.document_id |
| `identifier_kind` | text | no | TELEMETRY | includes TITLE and DOCUMENT_REF |
| `identifier_raw` | text | no | CONTENT | TITLE: verbatim title; pattern kinds: text |
| `identifier_norm` | text | no | CONTENT | normalised form of identifier_raw |

#### `generation_embedding_status`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `tenant_id` | text | no | TENANT |  |
| `index_generation_id` | uuid | no | ID | indirect locator |
| `embedding_profile_id` | uuid | no | ID |  |
| `state` | text | no | TELEMETRY |  |
| `embedding_count` | integer | no | NONE |  |
| `completed_at` | timestamp with time zone | yes | NONE |  |

#### `document_relations`

| Column | Type | Null | Class | Note |
|---|---|---|---|---|
| `tenant_id` | text | no | TENANT |  |
| `source_document_id` | uuid | no | ID | locator (source end) |
| `target_document_id` | uuid | no | ID | locator (target end) |
| `relation_type` | text | no | TELEMETRY |  |
| `effective_date` | date | yes | NONE | legal effective date |
| `created_by` | text | no | USER |  |
| `created_at` | timestamp with time zone | no | NONE |  |


## 3. (b) Object storage

### 3.1 Key roots written by the code

Keys are built only in `src/dkms/adapters/storage/keys.py`. The S3 adapter
(`adapters/storage/s3.py`) takes the key as given and validates only its shape (`_validate_key`).

| Key template | Content | Written by | Read by | Deleted by today | Locator | Verdict |
|---|---|---|---|---|---|---|
| `originals/<sha256(tenant)>/<document_id>/<version_id>` | The uploaded bytes (personal data). S3 metadata holds only the SHA-256 and the size; the content type is the validated MIME type | `application/upload_protocol.py:480` (`put_stream`), S3 `put_object` with `IfNoneMatch="*"` (`s3.py:298-306`) | `application/read_service.py` (download), `application/reconcile_service.py` | `reconcile_service.py:509` (orphan original of an ABANDONED upload) | path segment 3 = `document_id`; listing by document with `object_key_prefix_for_cleanup(tenant, document_id)` (`keys.py:41-50`) | DELETE (design step 3a) |
| `derived/<sha256(tenant)>/<document_id>/<version_id>/<generation_id>/extraction.json` | Canonical parsed JSON: full text, blocks, section paths, page data | `application/indexing_service.py:333` (`_write_artifact`, before the rows at :430); `application/refresh_lexical_service.py:343, 490-505` (copy under the new generation) | `application/read_service.py:679` (evidence), refresh copy | `reconcile_service.py:771-808` (output of FAILED generations only) | path segment 3 = `document_id`; no document-level builder exists (F-08) | DELETE (design step 3a), for every generation including READY history |
| object-key temp or staging prefix | none | none | none | none | none | n/a. Verified by grep: only `originals/` and `derived/` roots exist. No `tenants/`, `uploads/` or `tmp/` prefix |

Symbols of `keys.py` that name a root or a key shape (checked by the test in section 11):
constants `ORIGINALS_PREFIX` (`originals/`) and `DERIVED_PREFIX` (`derived/`); builders
`object_key_prefix_for_cleanup`, `original_object_key`, `derived_document_prefix`,
`derived_generation_prefix` and `derived_artifact_key`. The parsers `parse_original_key` and `original_key_matches` do not build keys.

Builder outputs (executed, section 10): `object_key_prefix_for_cleanup("tenant-a")` gives
`originals/<64 hex>/`; with a document ID it gives `originals/<64 hex>/<document_id>/`. The
generation prefix is `derived/<64 hex>/<document_id>/<version_id>/<generation_id>/`, and the key adds
`extraction.json`.

The design's purge path `tenants/<t>/documents/<id>/` (design 5.5 step 3a) does not exist in the
code (F-09).

### 3.2 Versions and bucket versioning

- The code never overwrites an object. Original keys are created with `IfNoneMatch="*"`, and a
  412 (precondition failed) is accepted only for identical bytes (`s3.py:306, 326-340`). Derived keys carry a new
  generation UUID per claim, and the refresh copy writes under a new generation, so no derived key
  is reused.
- No code path sets or reads `VersionId`. `delete_object` (`s3.py:412`) is issued without it.
- The repo does not enable bucket versioning, lifecycle rules or object lock. `infra/storage_init.py`
  calls `create_bucket` only (line 62). `docs/s3-provider-smoke.md:147` lists versioning as not
  tested. The bucket state of a real deployment is unknown to the repo (F-10).
- Consequence for the purge: if versioning is on, a delete leaves noncurrent versions, so the
  purge must list object versions and delete each (design 5.5 step 3a).

### 3.3 Temporary and staging storage outside object storage

Local temporary storage is covered in section 8 (g). Nothing in the object store is written before
its database row except the original, which the upload path writes before the metadata commit by
design (`upload_protocol.py:17`). Reconciliation covers it (`reconcile_service.py:509`).

In transit (ADR 019, added after this audit): with `DKMS_EMBEDDING_BACKEND=http`, chunk text (worker)
and query text (API) are sent to the internal embedder service. It holds them in memory for the call,
writes nothing to disk and logs no text. The link has no TLS on the dev stack.

## 4. (c) Log and telemetry streams

Every `logging` call in `src/dkms` was read (100 call sites; the grep output is in the scratch
evidence). The application logger has one denylist (`telemetry/logging.py:45-80`) for field names
(`title`, `filename`, `content`, `text`, `query`, `object_key`, `body`, `secret` and others). It
scrubs credentials and long tokens in free text. It does not look at free text for titles or
content.

| Stream | Producer and sink | Titles | Filenames | Query text | Chunk text | User IDs | Document locator | Verdict |
|---|---|---|---|---|---|---|---|---|
| L1 DKMS application JSON logs (api, worker, CLI) | `telemetry/logging.py` root handler, stderr (`main.py:49`, `worker/main.py:198`, `cli/reconcile.py:156`) | No | No | No (`search_service.py:703` logs the exception class only) | No, except L2 below and F-16 | No (`x_user_id` denied; the log carries `request_id`) | Version, job, operation and generation IDs (`read_service.py:683-706`, `reconcile_service.py:515-565`). `document_id` is never logged (0 call sites) | KEEP-with-reason (IDs only); F-16 latent |
| L2 uvicorn error traceback (`uvicorn.error`, stderr) | Starlette `ServerErrorMiddleware` re-raises after the 500 handler (`starlette/middleware/errors.py:186`); uvicorn prints the traceback | Yes, when a DB error escapes a route | No | Possible, if a statement carries it | Possible, if the statement binds it | Possible (`actor_user_id`, tenant) | From bind values only | REDACT (F-01); reproduced |
| L3 uvicorn access log (`uvicorn.access`, stdout) | Default on: `Dockerfile:59` has no `--no-access-log`. Own handler, `propagate=False` (`uvicorn/config.py`) | No | No | No (search is a POST body) | No | Client IP address; no user ID | `document_id` in the path; external reference IDs in the query string (`reference_id`, `doc_type`, `collection_id`, `valid_on`) | REDACT (F-05); reproduced |
| L4 nginx gateway access log (stdout) | `infra/gateway/nginx.conf:56-59`: `$remote_addr`, `$uri` (no arguments), `rid`, `user="$auth_user" tenant="$auth_tenant"` | No | No | No | No | Yes: user and tenant identifiers, client IP | `document_id` in `$uri` | REDACT the user and tenant fields (F-06) |
| L5 nginx error log (stderr, `warn`) | `infra/gateway/nginx.conf:24` | Not verified | Not verified | Not verified (nginx may print the request line with arguments) | No | Not verified | Path | UNVERIFIED (F-18) |
| L6 PostgreSQL server log | Container stderr. No log settings in the repo. `DETAIL: Key (...)=(...)` on unique and foreign-key errors | Only through `identifier_norm` (duplicate key, not observed) | No | No (STATEMENT lines carry `$n` placeholders; observed 0 bind-value lines) | No | Yes: `tenant_id`, `actor_user_id` and `idempotency_key` on `uq_upload_operations_idempotency` errors | `object_key`, IDs in DETAIL | REDACT by configuration (F-11) |
| L7 metrics snapshot (`metrics_snapshot`, `application/job_gauges.py:64`) | DKMS JSON log | No | No | No | No | No | No (closed label values) | KEEP-with-reason |
| L8 CLI stdout | `cli/reconcile.py:207` (report JSON: `operation_id`, `tenant_id`, `kind`, `result`); `cli/main.py:93` (`seed-profile` prints `tenant=`); `cli/refresh_lexical.py:191`; `cli/artifacts.py` | No | No | No | No | No | IDs and tenant; operator output, not stored by the repo | KEEP-with-reason (operator output; F-28) |
| L9 CI and test logs (`.ci-logs/`, gitignored) | `scripts/ci.sh` saves `compose.log` (includes L6 and L1 of the test stack) | No (checked: no E2E title in any saved log) | No | No | No | Synthetic IDs | Synthetic | KEEP for development only; prune (F-28) |

Notes on L1: a call site that logged a title or chunk text would pass the denylist when the value is
positional; the filter scrubs only credentials in free text. No call site does this today (F-21).

## 5. (d) Caches

| Cache | Process and lifetime | Content | Keyed by | Bound | Purge hook | Verdict |
|---|---|---|---|---|---|---|
| `_ArtifactCache` (`application/read_service.py:910-965`; constants at `:123-125`) | API process memory; lost on restart | The canonical artifact: full chunk text | `(tenant_id, version_id, generation_id, extraction_id)`. Tenant yes; `document_id` no | 4 entries, 32 MiB | none | DELETE on purge, needs a hook (F-12). Access is gated first: `_active_evidence` checks readability before the lookup (`read_service.py:630-651, 666-674`) |
| Query-embedding cache | none | none | none | none | none | NONE exists (`search_service.py:15`: "no cache"). Query text is never stored or logged |
| Result cache | none | none | none | none | none | NONE exists (grep: no `lru_cache`, `functools.cache`, TTL dictionary in `src/dkms` outside the artifact cache) |
| Embedding model, tokenizer and Docling or Tesseract model files | disk under `DKMS_MODELS_DIR` (`models/cache`); child environment `HF_HUB_OFFLINE` (`subprocess_parser.py:180`) | Model weights and configuration | model revision | disk | n/a | KEEP-with-reason: no document data |
| Idempotent replay | the `upload_operations` table (not a cache) | IDs and links (section 2.4) | tenant, actor, scope, key | `expires_at` | none (rows kept) | covered in section 2 (F-04) |
| HTTP caches (browsers, proxies, consumers) | outside the repo | Original downloads: `cache-control: private, no-store` (`api/v1/reads.py:528`). JSON responses: no `Cache-Control` set by DKMS | n/a | n/a | design 5.5 step 7: consumers must drop cached titles on `document.purged.v1` | KEEP-with-reason for downloads; JSON responses F-20 |

## 6. (e) Metrics (Prometheus-style, in-process)

`telemetry/metrics.py` has no HTTP exposition; the registry returns a dictionary and the only
export is the `metrics_snapshot` log line. The label guard refuses identifier-like label names
(`tenant`, `user`, `document`, `version`, `job`, `request`, `id`; `metrics.py:22-24`) and any value
outside a declared closed set. The nine metrics:

| Metric | Type | Labels (closed values) | Identifier label | Verdict |
|---|---|---|---|---|
| `dkms_jobs` | gauge | `state` = queued, dead | no | KEEP |
| `dkms_lease_lost_total` | counter | none | no | KEEP |
| `dkms_pipeline_duration_seconds` | histogram | `outcome` = success, failure, lease_lost | no | KEEP |
| `dkms_upload_failures_total` | counter | `reason` = validation, storage, conflict, internal | no | KEEP |
| `dkms_search_failures_total` | counter | `reason` = embedding_unavailable, invalid, internal | no | KEEP |
| `dkms_search_latency_seconds` | histogram | `mode` = keyword, semantic, hybrid | no | KEEP |
| `dkms_audit_write_failures_total` | counter | none | no | KEEP |
| `dkms_dead_jobs_total` | counter | `error_code`: closed set of codes plus OTHER (`metrics.py:360-415`) | no | KEEP |
| `dkms_idempotency_conflicts_total` | counter | `reason`: four public codes | no | KEEP |

No metric can carry a document ID, a title, a tenant or a user. The series count is capped at 64 per
metric (`metrics.py`, `MAX_SERIES_PER_METRIC`).

## 7. (f) Backups, WAL and replicas (external category)

Nothing in the repository configures or documents any of these. `docs/environment.md:375` states
that no retention policy exists. ADR-015 (crypto-shredding decision point) and the backup-retention
window are S11-016e deliverables and do not exist yet.

| Copy | What it contains | Repo configuration | Locator | Verdict |
|---|---|---|---|---|
| PostgreSQL base backups and WAL archive (point-in-time recovery) | Every table in section 2, including content, titles, user IDs, digests and audit rows, until the copy expires | none | UNLOCATABLE at the file level; logically by row | KEEP-with-reason until the ADR-015 window is set (F-17) |
| Streaming or logical replicas | Same as the primary | none | as above | KEEP-with-reason until documented (F-17) |
| Object-store replicas, versions and noncurrent objects | Original and derived bytes | not configured (section 3.2) | `originals/` and `derived/` keys, if versioned | UNLOCATABLE unless versions are listed (F-10) |
| Persistent dev volume `dkms-dev-pgdata` (`compose.yaml:181`, survives `make infra-down`) | A full dev database if real data is loaded | dev only | as above | KEEP-with-reason: dev; must not hold real data before S11-017 (CLAUDE.md) |

## 8. (g) Derived stores outside the database

| Store | Location (container) | Content | Lifetime | Verdict |
|---|---|---|---|---|
| Stage copy of the original | worker `/tmp/dkms-stage-*/source.bin` (`application/indexing_service.py:208-209`); `/tmp` is tmpfs, 512 MiB (`compose.yaml:165-166`) | The full original bytes | removed on normal exit (`TemporaryDirectory`); after a crash it is never swept (F-07) | DELETE; crash residue F-07 |
| Parser call directory | worker `/tmp/dkms-parse-*/` (`worker/subprocess_parser.py:381`): `out/artifact.json` (the full parsed text), `home/`, `home/tmp` (`TMPDIR`, `:173-175`) | Parsed text; whatever scratch files the parser creates under `TMPDIR` (which files are created is not verified here) | removed in `finally` (`:391-395`); crash residue swept after one hour at worker start (`:205-236`, `worker/main.py:177-186`) | DELETE; bounded residue |
| API upload temporary file | API `/tmp/dkms-upload-*/upload-*.part` (`api/upload/receiver.py:56, 219, 426`) | The raw upload bytes | removed in `finally`; after a crash it is never swept (F-07) | DELETE; crash residue F-07 |
| S3 spool | API or worker memory, then `/tmp` above 8 MiB (`adapters/storage/s3.py:56, 179-185`) | The bytes being written | closed with the `with spool:` block | DELETE (ephemeral) |
| Evaluation reports | `eval/runner.py:959-964` (`report.json`, `report.md`); committed `docs/evaluation-report.json` | Synthetic corpus titles and queries (`eval/corpus/build.py:935-951`) | committed | KEEP while the corpus is synthetic (F-22) |
| Model artifacts | `models/cache` (`config.py:133`) | Weights only | cache | KEEP-with-reason: no document data |
| Docling converter instance | per parse child (`adapters/parsing/docling.py`) | No document data (configuration) | process | KEEP-with-reason |

## 9. Findings (ranked)

Severity: High blocks the purge, or leaks content on a reachable path (an error path counts).
Medium is a leak or a gap with a bounded or conditional effect. Low is hygiene. Info records a
checked place that is clean.

**F-01 High (leak, logs; reproduced).** An unhandled exception in an API route prints its
SQLAlchemy `[parameters: ...]` text, including bind values, to the unfiltered `uvicorn.error`
stream. The engine is created without `hide_parameters` (`src/dkms/adapters/db/session.py:30`).
`install_problem_handlers` registers `Exception` (`api/errors.py:294`). Starlette re-raises after the
500 handler (`starlette/middleware/errors.py:186`), so uvicorn logs the traceback through its own
logger, which has `propagate=False`. Probe `uvicorn_exc_probe`: the traceback contains
`[parameters: {'title': 'MARKER-TITLE-...', 'metadata': {...}}]`, while the DKMS JSON line does not
(section 10). Fix: `create_engine(..., hide_parameters=True)`; route `uvicorn.error` and
`uvicorn.access` through the DKMS handler with `RedactingFilter` (`log_config`); add a log-scan test
that raises a driver error with a marker title. Owner: S11-016c.
S11-016c status: FIXED. `hide_parameters=True` on the engine (`adapters/db/session.py`). The uvicorn
loggers go through the DKMS JSON handler with `RedactingFilter` (`telemetry/uvicorn_log_config.json`,
used by the image CMD, the gateway API and the e2e runner). The JSON formatter never writes traceback
text. Tests: `tests/integration/test_leak_fixes_s11_016c.py::test_engine_error_text_has_no_bind_values`
and `::test_uvicorn_error_log_does_not_carry_driver_error_text` (with a default-logging control).

**F-02 High (purge obstacle).** READY generations, and the chunks, extractions, chunk identifiers,
chunk embeddings and COMPLETE status rows that belong to them, cannot be deleted. READY and FAILED
are terminal (`migrations/sql/0003_index_pipeline.sql:135-139`). The runtime role has no DELETE on
`index_generations`, `extractions`, `generation_embedding_status`, `processing_jobs`, `documents`,
`document_versions`, `document_references`, `upload_operations`, `embedding_profiles` and
`collections` (live grants, section 10). `document_versions.active_index_generation_id` and
`documents.search_version_id` point at generations and versions (`0001`, `0003`). Fix in
migration 0011 (S11-016b): an explicit purge path, either a purge-only function owned by the
migrator or `purge_state`-gated exceptions in the guards plus a purge role with DELETE. The order
must clear the pointers, then the derived rows, then the generations. Decision for ADR-015.
S11-016b status: NOT changed. Migration 0011 adds only `purge_state` and `legal_hold` and the read
exclusion. No DELETE grant, guard or purge path was added; the obstacle is Stage 2 (ADR-015).

**F-03 High (purge obstacle).** The tombstone of design step 3e cannot be written. `documents.title`
is NOT NULL with a 1..512 CHECK (`0001:111, 0001:132`). `document_versions.original_filename` is
NOT NULL with a 1..255 CHECK (`0001:179, 0001:208`), and the original-fields trigger blocks any
change to it (`0001:53-75, 0001:223`). The runtime role has no UPDATE on it (`0001:411` and the live
column grants). `owner_user_id` and `created_by` are not updatable either. Fix in 0011: a documented
placeholder for `title` and `original_filename` (for example `[purged]`), a purge-only exception in
the guard keyed on `purge_state`, and an ADR-015 decision on the owner and creator IDs (F-14).
Owner: S11-016b.
S11-016b status: NOT changed. The columns and the NOT NULL, CHECK and immutability rules of `title`
and `original_filename` are as in 0001; the placeholder and the guard exception are Stage 2 work.

**F-04 High (purge obstacle and personal data).** `upload_operations` keeps a pseudonymous digest
of the title, description, metadata and filename (`request_hash`,
`application/document_service.py:108-148`), a digest of the whole multipart body
(`request_body_sha256`), the actor ID, the client's `idempotency_key` and the `object_key`. The
trigger blocks changes to all of them (`0001:80-98`), a COMMITTED row must keep `result_body`
(`0001:319`), no DELETE is granted, and no code path removes rows (section 2.4). Fix in 0011: the
purge role may DELETE the rows of a purged document (they have no dependents); document the replay
effect (a replayed key after purge returns the purge state, not the old 202). Design step 3c names a
table `idempotency_keys` that does not exist: correct it in ADR-015. Owner: S11-016b, S11-016e.
S11-016b status: NOT changed. `upload_operations` keeps its rows and digests; no purge path exists.

**F-05 Medium (leak, configuration; reproduced).** The uvicorn access log is on by default and
writes the raw query string to stdout, outside the redaction filter (`uvicorn/protocols/utils.py:58-62`,
`uvicorn/config.py` access handler on `sys.stdout`, `Dockerfile:59`). The GET routes accept
`reference_id`, `doc_type`, `valid_on`, `collection_id` and `cursor` in the query (`api/v1/reads.py:
395-402`; `api/v1/collections.py:230-235`). Probe `access_probe`: the line carries
`?reference_id=MARKER-REF-PERSON-123` and the client address (section 10). Fix: `--no-access-log`, or
an access formatter that logs the path only, and move the reference filters to a POST body or hash
them. Owner: S11-016c.
S11-016c status: FIXED. The access log writes the path only (`AccessLogPathFilter`,
`telemetry/logging.py`). No route or parameter changed, so the reference filters stay in the query;
moving them to a body is a route change outside this ticket. Tests:
`tests/integration/test_leak_fixes_s11_016c.py::test_access_log_line_has_no_query_string`,
`tests/unit/test_uvicorn_logging_s11_016c.py::test_access_filter_keeps_the_path_and_drops_the_query`;
host check `scripts/ci-gateway.sh` exit 6.

**F-06 Medium (leak, infrastructure).** The gateway access log records the authenticated user ID,
the tenant ID and the client IP for every request, with no retention
(`infra/gateway/nginx.conf:56-59`). Fix: drop `user=` and `tenant=` from the format or hash them;
set the retention in ADR-015. Owner: S11-016c and S11-016e.
S11-016c status: FIXED. `user=` and `tenant=` are removed from the gateway `log_format`
(`infra/gateway/nginx.conf`); the client address, `rid`, status, bytes and `auth=` remain. The
retention window is still open (ADR-015, S11-016e). Host check: `scripts/ci-gateway.sh` exit 7.

**F-07 Medium (temporary residue).** The worker's stage copy (`dkms-stage-*/source.bin`, the full
original, `indexing_service.py:208-209`) and the API's upload file (`dkms-upload-*`,
`api/upload/receiver.py:56, 219, 426`) are removed in `finally` and never after a crash. The startup
sweep handles only `dkms-parse-*` (`worker/subprocess_parser.py:80, 205-236`;
`worker/main.py:177-186`). The residue sits in tmpfs (`compose.yaml:99, 165-166`) until the container
restarts. Fix: extend the startup sweep to both prefixes with the same age rule, and sweep the API
prefix in the API process. Owner: S11-016c.
S11-016c status: FIXED. `adapters/temp_dirs.py` holds the shared rule (real directories only, no
symlinks, mtime older than one hour, startup only). The worker sweeps `dkms-parse-*` and
`dkms-stage-*`; the API lifespan sweeps `dkms-upload-*`. Tests: `tests/unit/test_temp_dirs_s11_016c.py`
(each prefix, the symlink and file cases, the worker and API startup, a sweep failure that does not
stop startup).

**F-08 Medium (object-key gap).** `keys.py` has no document-level builder for the derived root:
`object_key_prefix_for_cleanup` covers only `originals/` (`keys.py:41-50`), and
`derived_generation_prefix` needs a version and a generation (`keys.py:62-79`). The stage writes the
derived object before its generation row (`indexing_service.py:333` against the row at `:430`), so a
crash in between leaves an object that no database row can locate, and no listing can find it by
`document_id`. Fix: add `derived_document_prefix(tenant_id, document_id)` and list both roots in the
purge plan. Owner: S11-016b and S11-016d (shared module: the completeness test in S11-016a will
flag the new symbol).
S11-016d status: FIXED. `derived_document_prefix` is in `keys.py` (`derived/<sha256(tenant)>/<id>/`,
trailing slash). The purge plan lists both roots (`originals/` and `derived/`) for the document, so
a derived object written before its generation row is reported as an orphan. Tests:
`tests/unit/test_storage_keys.py::test_derived_document_prefix_covers_every_generation_of_a_document`
and `tests/integration/test_purge_plan_s11_016d.py` (the orphan written under the derived prefix).

**F-09 Medium (design versus as-built).** Design 5.5 step 3a says `tenants/<t>/documents/<id>/`; the
code writes `originals/<sha256(t)>/<id>/` and `derived/<sha256(t)>/<id>/` (`keys.py:1-16`). Step 3c
names `idempotency_keys` (the table is `upload_operations`). Step 3's list omits `processing_jobs`
and `upload_operations`, both of which hold `document_id`. Fix: ADR-015 errata; purge-plan uses the
as-built names. Owner: S11-016e.

**F-10 Medium (configuration unknown).** Bucket versioning, lifecycle rules and object lock are not
configured or documented (`infra/storage_init.py:62`; `docs/s3-provider-smoke.md:147`). `delete_object`
never names a version (`s3.py:412`). Fix: record the production bucket state in
`docs/environment.md`; the purge lists versions when versioning is on (`ListObjectVersions`).
Owner: S11-016e and S11-016d.
S11-016d status: PARTLY FIXED. `S3ObjectStore.list_object_versions` lists every version and delete
marker under a prefix. The purge plan reports them in `objects.versions`; when the store or the
credential refuses the call it reports `versions.status: not enumerated` with the reason. The
production bucket state is still not recorded in the repository (S11-016e).

**F-11 Medium (leak, database server log).** PostgreSQL's `ERROR` lines carry `DETAIL: Key (...)=(...)`
with key values: `tenant_id`, `actor_user_id` and `idempotency_key` for
`uq_upload_operations_idempotency`, `object_key`, and `identifier_norm` for the `chunk_identifiers`
key. The saved CI logs show the pattern: for example 183 lines `Key (tenant_id)=(...) already exists.`
 and `uq_upload_operations_idempotency` errors. Example: `.ci-logs/dkms-test-1793926188-2943057/compose.log:1341` prints `Key (tenant_id, actor_user_id, endpoint_scope, idempotency_key)=(..., alice, POST /v1/documents, idem-1)` (section 4, L6). Fix: set
`log_error_verbosity = terse` in the PostgreSQL service configuration and record the server log
retention. Owner: S11-016c and S11-016e.
S11-016c status: FIXED for the two compose files that define `postgres` (`compose.yaml`,
`compose.test.yaml`; the repository has no production compose file). `log_error_verbosity=terse`.
Measured with the pinned image: the same unique violation logged one `DETAIL: Key (k)=(...)` line before
and none after. Residual: `STATEMENT` lines still carry literal values for simple-protocol
statements (psql `-c`); the application uses bind parameters, which log as `$n`. Server log retention
is still unset (ADR-015). Tests (`tests/integration/test_leak_fixes_s11_016c.py`):
`test_postgres_server_logs_terse_error_verbosity` and `test_client_still_receives_detail_for_unique_violations`.

**F-12 Medium (cache keying).** `_ArtifactCache` keeps up to 4 canonical artifacts (32 MiB) keyed by
tenant and IDs, not by `document_id`, with no invalidation (`read_service.py:123-125, 666-674,
910-965`). Access is gated before the lookup, so this is retention, not an access leak. Fix: add
`document_id` to the key; the purge calls `invalidate(document_id)` in its own process; a short TTL
covers other API replicas. Owner: S11-016c.
S11-016c status: FIXED. `_ArtifactCache` keys carry `document_id`; `invalidate(document_id)` drops
that document's entries (`ReadService.invalidate_artifacts` is the hook). A load in flight during an
invalidation is returned but not retained. Nothing calls the hook yet (the purge is Stage 2), and no
TTL exists for other replicas (ADR-014 addendum). Tests (`tests/unit/test_artifact_cache.py`):
`test_cache_key_includes_document_id`, `test_invalidate_drops_only_the_named_document`,
`test_load_in_flight_during_invalidation_is_returned_but_not_retained`.

**F-13 Medium (retention and locatability).** The audit and search telemetry is kept indefinitely
(`audit_events` is append-only; `0001` triggers). `actor_user_id` is personal data. The
`SEARCH_EXECUTED` rows have `document_id` NULL (`audit_recorder.py:152-176`), so a document purge
cannot reach them (UNLOCATABLE). `query_hash` exists only when `DKMS_AUDIT_HASH_KEY` is set
(`config.py:101`; production requires it at `config.py:172`; development warns at
`search_service.py:327`). Fix: decide the audit retention and pseudonymisation in ADR-015; no code
change for the purge. Owner: S11-016e.
S11-016d status: LOCATABLE COUNT ONLY. The purge plan reports the tenant-wide count of audit rows
with `document_id` NULL, by action, as UNLOCATABLE (`places`, `audit_events (document_id IS NULL)`).
It never attributes them to a document.
S11-016f status: RESOLVED BY F-30. The metadata-locator rows of other documents are listed by the plan. The
retention decision (F-13) is unchanged.

**F-14 Medium (personal data kept without a decision).** Owner and creator IDs are kept in
`documents.owner_user_id`, `documents.created_by`, `document_versions.created_by`,
`collections.owner_user_id`, `collections.created_by`, `collection_documents.added_by` and
`document_relations.created_by`, and they are not updatable under the grants. The design keeps "IDs"
in the tombstone without naming these. Fix: ADR-015 decides whether the tombstone pseudonymises them
(which needs 0011 grants) or keeps them with a reason. Owner: S11-016b and S11-016e.
S11-016b status: NOT changed. 0011 adds no grant on the owner and creator columns; ADR-015 records
the decision (S11-016e).

**F-15 Medium (copies of the title and headings).** `chunk_identifiers` stores the verbatim title as
a `TITLE` row and each external reference as a `DOCUMENT_REF` row, once per generation, on the
ordinal-0 chunk (`repositories/indexing.py:111-146`, rows at `:133` and `:140`). `chunks.section_path`
stores heading texts (`adapters/parsing/docling.py:245`). The purge must delete these per
generation; this is blocked by F-02. Fix: list them explicitly in the purge plan. Owner: S11-016d.
S11-016d status: LISTED. The plan reports `chunk_identifiers` as the chunk IDs and the counts per
identifier kind (TITLE and DOCUMENT_REF included; the primary key holds the identifier text, so the text
is never read or printed). The plan does not read `chunks.section_path`. Deletion stays blocked by F-02.

**F-16 Medium (latent leak, debug level).** The parse child's stderr is logged at DEBUG with no
content filter (`worker/subprocess_parser.py:293`). The worker runs at INFO (`worker/main.py:198`),
so the line is dormant, but a level change would expose parser output. Fix: remove the line or log
the byte count only. Owner: S11-016c.
S11-016c status: FIXED. The parse child's stderr is not logged at any level. The DEBUG line logs its
byte count only (`worker/subprocess_parser.py`). Test:
`tests/unit/test_subprocess_parser.py::test_child_stderr_is_never_logged_only_its_byte_count`.

**F-17 Medium (external category).** Backups, WAL archives, replicas and object replicas have no
repository configuration and no retention window; `docs/environment.md:375` says no retention policy
exists. Fix: S11-016e: the window, the residual-copies statement for the purge record, and the ADR-015
crypto-shredding decision point. Owner: S11-016e.

**F-18 Low (unverified).** nginx's `error_log` at `warn` may write the request line with its query
arguments (`infra/gateway/nginx.conf:24`). Not reproduced here (no gateway run in this audit). Fix:
verify with the gateway image (`make test-gateway`) and redact if confirmed. Owner: S11-016c.
S11-016c status: FIXED by severity. Reproduced with the pinned gateway image before the change: the
`[error]` lines carried `request: "GET /v1/collections?reference_id=... HTTP/1.1"`. `error_log` is now
`crit`, the lowest level that writes none of them (`infra/gateway/nginx.conf`). Connection and upstream
error lines are no longer written; the access log keeps status and `auth=`. Tests:
`tests/gateway/test_gateway.py::test_gateway_error_log_does_not_carry_query_arguments`; host check
`scripts/ci-gateway.sh` exit 8.

**F-19 Low (locatability by join only).** `generation_embedding_status`, `chunk_embeddings` and
`chunk_identifiers` have no `document_id`; they reach it through `index_generation_id` or `chunk_id`.
Invariant 18 holds, but the purge must join. Optional fix in 0011: add `document_id` with a composite
foreign key. Owner: S11-016b (optional) and S11-016d.
S11-016d status: JOIN USED. The plan reaches `chunk_embeddings`, `chunk_identifiers` and
`generation_embedding_status` through `chunks` and `index_generations`, always with `tenant_id`.
S11-016b status: the optional column is NOT added (0011 has no `document_id` on these tables). The
purge joins through the chunk and generation keys, as the design allows.

**F-20 Low (HTTP caching).** JSON responses that carry titles, metadata and search results have no
`Cache-Control` set by DKMS; only the original download sets `private, no-store`
(`api/v1/reads.py:528`). Fix: set `Cache-Control: private, no-store` on JSON document, search and
processing responses. Owner: S11-016c.
S11-016c status: FIXED. Every JSON response under `/v1` carries `Cache-Control: private, no-store`
(`api/response_headers.py`, one ASGI middleware), and so does every problem response, including the
500 (`api/errors.py`). The original download keeps its own header. The OpenAPI snapshot is unchanged
(the header is not documented per route). Tests: `tests/unit/test_cache_control_s11_016c.py`.

**F-21 Low (log hygiene).** The redaction filter drops denylisted field names but does not inspect
free text for titles or content (`telemetry/logging.py:45-80, 195-240`). No call site does this today.
Fix: a log-scan test in S11-016f that runs the E2E flow and asserts no title and no chunk text
appears in any captured line (the DKMS-016 acceptance). Owner: S11-016f.
S11-016f status: CHECKED BY TEST, NO LEAK ON THE SCANNED STREAMS. The E2E run
(`tests/e2e/test_log_hygiene_s11_016f.py`) finds none of the fixture's title, filename, description,
metadata, reference, chunk text, query or mixed-case token in the API and worker logs of every process start,
in every column of `audit_events`, `processing_jobs` and `upload_operations`, or in the error columns of
`document_versions`. The host scan (`scripts/ci-e2e.sh`, `tests/e2e/log_hygiene.py`) finds none in
`compose.log` (PostgreSQL server log and the other services) or in the run logs. The gateway scan
(`scripts/ci-gateway.sh`, exit 9) finds none in the gateway and API access logs. Each stream has a positive
control. The design gap stays: the filter does not inspect free text, and PostgreSQL and nginx have no
filter. Not scanned: OCR, real models, production sinks, Docker and host logs. Evidence:
`docs/evidence/s11-016-acceptance.md`.

**F-22 Low (derived store).** The evaluation report keeps the synthetic corpus titles and queries
(`eval/runner.py:959-964`, `docs/evaluation-report.json`). Safe only while the corpus is synthetic.
Fix: the runner refuses a non-synthetic corpus, or a documented rule. Owner: S11-017 and S11-016c.

**F-23 Info (clean).** Audit metadata: no writer puts a title, filename, query text, chunk text or
user-entered string in `metadata` (section 2.3; allowlists in `application/audit_recorder.py:152-161`
and `210-232`). Collection update metadata holds field names and visibility values only
(`collection_service.py:340-350`).

**F-24 Info (clean).** Metrics: closed label sets; identifier-like label names are refused
(`metrics.py:22-24`). No identifier, title, tenant or user can appear in a metric.

**F-25 Info (clean).** Idempotent response bodies (`result_body`) hold IDs and links only
(`application/upload_protocol.py:157-171`). The design's "response_body containing titles" concern
does not apply to the as-built column.

**F-26 Info (clean).** No query-embedding or result cache exists (section 5). Query text is never
stored or logged; the audit keeps a keyed digest only (`domain/audit.py`).

**F-27 Info (clean).** `document_versions.error_summary` and `processing_jobs.last_error_detail` are
never written with content (every write is NULL; section 2.5).

**F-28 Info (scope).** Operator output (L8) and gitignored CI logs (L9) hold IDs, tenant identifiers
and, in CI logs, PostgreSQL detail lines. Prune CI logs after each release. The seed CLI prints the
tenant identifier (`cli/main.py:93`).

**F-29 Info (pseudonymous locator).** The storage log reference is a 12-hex SHA-256 prefix of the
key (`adapters/storage/s3.py:144-146`). It does not reveal the document ID, but a purge can match it
by hashing the builder output. Keep.

**S11-016e status (ADR-015, PROPOSED, no decision taken without the user).** Findings owned by
S11-016e are documented, not fixed, and stay OPEN until Stage 2 or a user decision:
F-02, F-03, F-04 (purge-execution options in ADR-015 section 2; note the F-03 correction: only
`document_versions.original_filename` is immutable, `documents.title` is updatable), F-09 (errata
E1 to E3 in ADR-015 section 1), F-10 (bucket state to be recorded, `docs/runbooks/backup-retention.md`),
F-11 residual (`log_min_error_statement`, ADR-015 section 6), F-13, F-14 (decision needed from the
user), F-17 (backup window parameter). Retention values are parameters for the DPO.

**F-30 Low (audit rows locatable only through metadata).** Audit rows name artifacts in `metadata`, not only
in `document_id`. A relation writes `target_document_id` on the row of the document it is created from, and on the
other end's row the purged document is named only in that metadata (`application/document_relation_service.py:212`).
The writers also put `version_id`, `job_id` and `generation_id` in metadata (`document_service.py`,
`version_service.py`, `reindex_service.py`, `publication_service.py`). The purge plan listed audit rows by
`document_id` only, so the rows that name a purged document from another document's trail were not listed. The
S11-016f completeness scan found one such row (`tests/integration/test_purge_plan_complete_s11_016f.py`). Fix (driver
decision): the plan lists these rows in its own place, `audit_events (other document_id, names this document)`, with
verdict KEEP. The reason is that the rows hold identifiers and action codes only and are the accountability record of
the other document's change. The four keys are pinned against the writers (`tests/unit/test_purge_plan_s11_016f.py`).
Owner: S11-016f.
S11-016f status: FIXED IN PLAN (verdict KEEP). The row is listed by its ID, action and other-end document ID. No
content is read. The other document's audit row keeps the purged document's ID; a purge does not delete it (F-13
decides the retention).

## 10. Verification performed (this audit)

Commands and results. Evidence files are in the agent's scratch directory, not in the repository.

| Step | Command or probe | Result |
|---|---|---|
| Stack | `docker compose -p dkms-test-s11016a-<ts> -f compose.test.yaml build migrate` | exit 0 |
| Stack | `... up -d --wait postgres` (second run; the first was interrupted) | exit 0 |
| Schema | `... run --rm --no-deps migrate` (`alembic upgrade head`) | exit 0; `alembic_version` = `0010_validity_relations` |
| Schema | `information_schema.tables` and `.columns` in `public` | 17 base tables; 190 columns |
| Schema | `pg_constraint` dump (primary, unique, foreign keys) | exit 0 |
| Privileges | `information_schema.role_table_grants` and `column_privileges` for `dkms_runtime` | exit 0 |
| Triggers | `information_schema.triggers` | exit 0 (35 triggers) |
| Keys | `uv run --frozen python -I keys_probe.py` (builder outputs) | exit 0 |
| Probe L2 | `uvicorn_exc_probe.py`: unhandled SQLAlchemy `DBAPIError` with a marker title and metadata | exit 0; marker found in the uvicorn traceback, not in the DKMS JSON line; client status 500 |
| Probe L3 | `access_probe.py`: GET with `?reference_id=`; default access log | exit 0; query value and client address printed on stdout |
| Logs | grep of saved `.ci-logs/` for E2E titles and for `Exception in ASGI application` | no title found; no ASGI traceback found |
| Code | 100 `logging` call sites, `metrics`, writers, deletes, storage builders | read; line references as cited |

Not run, and why:

- A bucket scan. No populated bucket exists in the test stack. The key shapes are verified by the
  builder probe and by grep. The DKMS-016 bucket comparison belongs to S11-016d and S11-016f.
- Mutation probes. Not part of S11-016a.
- The nginx error-log content (F-18). Needs the gateway image.
- Bucket versioning of a real deployment (F-10). Not in the repository.
- Backups, WAL and replicas (section 7). None configured in the repository.

## 11. Machine-checked declarations

The test `tests/integration/test_data_inventory_s11_016a.py` parses the two blocks below. Keep
one table per line in the schema block, in the form `table: column, column`. Keep one symbol per line
in the keys block. Both blocks are compared as sets with the live database and with
`src/dkms/adapters/storage/keys.py`.

```dkms-inventory-schema
alembic_version: version_num
documents: id, tenant_id, owner_user_id, title, description, doc_type, language, metadata, visibility, lifecycle_status, current_version_id, search_version_id, row_revision, created_by, created_at, updated_at, valid_from, valid_to, purge_state, legal_hold
document_versions: id, tenant_id, document_id, version_number, object_key, sha256, size_bytes, mime_type, original_filename, source_client, index_status, active_index_generation_id, error_code, error_summary, created_by, created_at
document_references: tenant_id, document_id, ref_type, ref_id, relation_kind
upload_operations: id, tenant_id, actor_user_id, endpoint_scope, idempotency_key, request_hash, status, lease_until, document_id, version_id, object_key, result_status, result_body, created_at, updated_at, content_sha256, request_body_sha256, expires_at, key_epoch
audit_events: id, tenant_id, document_id, collection_id, document_version_id, actor_user_id, request_id, action, outcome, metadata, occurred_at
collections: id, tenant_id, owner_user_id, name, description, visibility, parent_id, context_type, context_id, context_system, lifecycle_status, row_revision, created_by, created_at, updated_at
collection_documents: tenant_id, collection_id, document_id, added_by, added_at
embedding_profiles: id, tenant_id, model_id, model_revision, dimensions, normalized, distance_metric, preprocessing_hash, active, created_at
processing_jobs: id, tenant_id, document_id, document_version_id, kind, pipeline_fingerprint, run_key, status, step, attempts, max_attempts, next_attempt_at, lease_owner, lease_until, claim_generation, last_error_code, last_error_detail, created_at, updated_at
index_generations: id, tenant_id, document_id, document_version_id, job_id, claim_generation, pipeline_fingerprint, embedding_profile_id, status, chunk_count, created_at, ready_at, lexical_fingerprint
extractions: id, tenant_id, index_generation_id, document_id, document_version_id, parser_id, parser_version, options_hash, structured_json_object_key, extracted_text_object_key, page_count, language_detected, status, created_at
chunks: id, tenant_id, document_id, document_version_id, index_generation_id, extraction_id, ordinal, content, content_hash, page_start, page_end, section_path, char_start, char_end, token_count, source_locator, language_config, search_vector, identifier_vector, search_vector_simple
chunk_embeddings: tenant_id, chunk_id, embedding_profile_id, embedding, content_hash, created_at
chunk_identifiers: tenant_id, chunk_id, identifier_kind, identifier_raw, identifier_norm
generation_embedding_status: tenant_id, index_generation_id, embedding_profile_id, state, embedding_count, completed_at
document_relations: tenant_id, source_document_id, target_document_id, relation_type, effective_date, created_by, created_at
```

```dkms-inventory-keys
ORIGINALS_PREFIX
DERIVED_PREFIX
object_key_prefix_for_cleanup
original_object_key
derived_document_prefix
derived_generation_prefix
derived_artifact_key
```
