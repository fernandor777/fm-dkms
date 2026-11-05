# AI-Native Document & Knowledge Management Service (DKMS)
## Technical Design and Phased Implementation Plan

**Project:** GeoPermit / reusable knowledge platform  
**Document ID:** `DKMS-TDD-001`  
**Version:** `0.2.0` — Stage 1 document collections extension  
**Date:** 2026-11-05  
**Status:** Proposed / implementation-ready design baseline  
**Primary language:** Python 3.12  
**Audience:** Backend, AI/ML, platform, security, and GeoPermit workflow engineers

> **Key scope constraint:** Stage 1 must deliver a working document service with upload, immutable versions, first-class document collections, text/OCR extraction, chunking, vectorization, indexing, and authorized search. User identity is supplied by trusted upstream HTTP headers at first. JWT/OIDC, advanced permissions, Kafka integration, and LLM-powered RAG are later stages. Header authentication is **not** safe on an internet-exposed endpoint without a trusted proxy that strips and reissues identity headers.

### Document revision history

| Version | Date | Change |
|---|---|---|
| 0.1.0 | 2026-11-05 | Initial Python DKMS technical architecture and staged plan |
| **0.2.0** | **2026-11-05** | Added first-class collections for business-process document groups to Stage 1, including persistence, APIs, search, identity policy, work package, tests, and future nested-folder strategy |

---

## 1. Executive summary

Build a **Python-first, AI-native Document & Knowledge Management Service** that is the system of record for document identities, binary revisions, metadata, extraction provenance, and searchable knowledge. It runs independently of GeoPermit's Java business and BPMN orchestration but offers stable REST contracts and eventually Kafka events and read-only agent tools.

The recommended first deployment is deliberately small:

- **One FastAPI application** for documents, collections, and search APIs.
- **One Python worker process** (same codebase) for OCR, extraction, chunking, embeddings, and index publication.
- **One PostgreSQL database** with `pgvector` and full-text search.
- **One S3-compatible object storage bucket** (or Azure Blob behind an adapter) for original binaries and derived structured artifacts.
- **One locally hosted multilingual embedding model**, initially `BAAI/bge-m3` (1,024-dimensional dense vectors), loaded in worker processes and reused by a search-side embedding provider. For small deployments the same model server can service both paths; an in-process adapter is sufficient in development.

**No Kafka, external vector DB, LLM gateway, or generic BPMN/document rules engine is required for Stage 1.** Those become optional or staged extensions. The architecture preserves data portability and keeps the RAG index derived from immutable originals.

### 1.1 Architectural principles

1. **Documents first, AI second:** original files and revisions survive parsing, embedding, or model failures. Collections group logical documents without copying file content or indexes.
2. **Versioned and attributable:** every extraction, chunk, and vector is traceable to an exact document version and processing configuration.
3. **One canonical source of truth:** PostgreSQL owns document metadata, version pointers, authorization metadata, job state, and searchable chunks; object storage owns bytes.
4. **Derived and replaceable knowledge:** extracted content and embeddings may be re-created without changing document identities.
5. **Modular monolith before distributed services:** single repository; API and workers can be deployed separately.
6. **Security at retrieval time:** search and generation can never bypass document-level/tenant-level authorization.
7. **Explicit upgrade paths:** headers → JWT/OIDC; DB job queue → Kafka; hybrid retrieval → RAG/agent tools; one embedding model → versioned embedding profiles.
8. **Service-owned documents:** GeoPermit owns permits, process instances, business decisions, and domain policies; DKMS owns document records, content, and the organization of related documents into collections.

### 1.2 Decisions and alternatives

| Decision | Baseline | Why | Alternative / trigger |
|---|---|---|---|
| Service structure | FastAPI modular monolith + worker | Lower development and deployment complexity | Split services when independent scaling becomes necessary |
| Relational store | PostgreSQL 16+ | Transactional metadata, jobs, FTS | Managed Postgres; newer major versions after validation |
| Semantic index | `pgvector` inside PostgreSQL | Minimize components | Qdrant/OpenSearch for scale or advanced retrieval needs |
| Binary storage | S3 API adapter | Portable immutable objects | Azure Blob native adapter |
| Parser | Docling, with plain-text fallback | Structured PDF/Office parsing and OCR | Tika, unstructured, specialist OCR for difficult formats |
| Embeddings | Local BGE-M3, 1024 dimensions | Multilingual Spanish/English retrieval, data control | Configurable hosted API / smaller model if latency or cost demands |
| Search | Exact/keyword + vector, reciprocal-rank fusion | Handles IDs, legal citations, and semantic meaning | Rerank and query rewriting later |
| Background work | PostgreSQL durable job table | Avoid another broker in Stage 1 | Kafka consumers and outbox in Stage 2 |
| Identity Stage 1 | Trusted identity headers | GeoPermit integration simplicity | JWT/OIDC validation in Stage 2 |
| Document organization | Flat, tenant-scoped collections with many-to-many document membership | Group business-process knowledge without duplicated files or vectors | Nested folders, sharing policies and membership inheritance after Stage 1 |
| RAG / agents | Out of Stage 1 | Focus on provenance and retrieval quality | Stage 3 onward |

### 1.3 Scope: Stage 1 versus later

**Stage 1 includes**: ingest PDF/DOCX/TXT/Markdown, basic scanned-PDF OCR, filename/MIME/hash validation, tenant-scoped metadata, immutable document versions, first-class flat collections (create/list/update/delete, document association, optional business-process reference, collection-filtered search), object storage, extraction, page/section-aware chunking, multilingual dense embedding, PostgreSQL FTS, hybrid and semantic search, search results with document/page/version provenance, processing status, retries, basic audit, trusted user-header identity, tests, Docker Compose.

**Stage 1 excludes**: JWT verification, external user/group synchronization, nested folder trees and folder/ACL inheritance, shared-collection membership administration, human approval workflow, RAG answer generation, agent autonomy, Kafka mandatory infrastructure, retention/legal hold, redaction, electronic signatures, real-time collaborative editing, complex file conversions, geographic reasoning, comprehensive DMS UI.

---

## 2. Goals, users, and bounded context

### 2.1 Core goals

- Persist document metadata, binary originals, and immutable revision history.
- Extract textual/structural knowledge from uploaded documents, with provenance.
- Make documents searchable via identifiers, keywords, and semantics.
- Organize related documents into user-owned, tenant-scoped collections, including business-process documentation sets, and filter retrieval by collection.
- Keep search results consistent with published document revisions.
- Support multiple client applications (starting with GeoPermit) without embedding permit-specific business logic.
- Allow recovery/reindexing when parser versions, models, or indexing algorithms change.
- Later expose verified, cited knowledge through RAG, AI-assisted comparison, and agent tools.

### 2.2 Representative use cases

| ID | Actor | Use case | Stage |
|---|---|---|---|
| UC-01 | Application / user | Upload a document with metadata | 1 |
| UC-02 | Application / user | Upload a new version without altering history | 1 |
| UC-03 | User | Download an original by version | 1 |
| UC-04 | User | Search by filename, reference number or exact term | 1 |
| UC-05 | User | Search using natural-language similarity | 1 |
| UC-06 | User | Filter search to a tenant, case, type, and document version | 1 |
| UC-07 | Operator | Retry failed extraction/indexing, inspect job status | 1 |
| UC-13 | User | Create a business-process knowledge collection and add multiple uploaded documents | 1 |
| UC-14 | User | Associate or remove an existing document from one or multiple collections without duplicating it | 1 |
| UC-15 | User | List a collection's authorized documents and restrict hybrid/semantic/keyword search to it | 1 |
| UC-08 | GeoPermit workflow | React to document indexed/failed events | 2 |
| UC-09 | End user | Ask grounded questions with clickable source citations | 3 |
| UC-10 | AI agent | Find evidence for document completeness review | 3/4 |
| UC-11 | Reviewer | Compare revisions and extract structured fields | 4 |
| UC-12 | Planner | Retrieve applicable regulations for a parcel and effective date | 4/5 |

### 2.3 Bounded contexts

**DKMS owns:** document ID, revision IDs, bytes and checksum, file type, descriptive metadata, collections and document memberships, extracted structured text, chunks, embeddings, search results, indexing state, access decisions within DKMS, and document/collection audit records.

**GeoPermit owns:** permit/case identity, applicant and personnel data, official workflow states, BPMN tasks, regulatory and decision logic, final approvals/rejections, and the canonical identity provider. It stores only DKMS IDs/URIs as links to documents, not duplicate document binaries.

A relation such as `case_id=GP-2026-0142` is an **external reference**, not a foreign key to a GeoPermit database. Likewise, a collection may carry `context_type=PROCESS_DEFINITION` and `context_id=BUILDING_PERMIT` as descriptive business context, never as proof of authorization. SDKs and APIs must not assume cross-database joins.

### 2.4 Assumptions to validate

- The API is initially called through an authenticated GeoPermit backend or controlled API gateway, not directly by arbitrary internet clients.
- The first production tenant boundary will be identified by the trusted `X-Tenant-Id` header.
- Stage 1 collections are flat (no subfolders); a document may belong to many collections. Collections are private by default and do not grant access to their documents.
- Uploaded files are mostly PDF, Office, Markdown, and text; Spanish and English are primary languages.
- Initial storage is object storage (preferred over writing production files to a container filesystem).
- GeoPermit and DKMS may share a managed PostgreSQL *server* but SHOULD use separate databases/roles/migration ownership. Workloads should be capacity-tested independently.
- No regulatory retention requirements have been formally specified. Do **not** implement irreversible deletion or legal-preservation claims until policies are approved.

---

## 3. Architecture and diagrams

### 3.1 System context

```mermaid
flowchart LR
    U[Permit officers / administrators] --> GP[GeoPermit UI + Java API]
    GP -->|REST + trusted identity headers| DKMS[Python DKMS API]
    GP -.->|BPMN process execution| WF[BPMN engine]
    A[Other applications / agents] -.->|Later: JWT / MCP| DKMS
    DKMS --> DB[(PostgreSQL + pgvector)]
    DKMS --> OBJ[(S3 / Azure Blob)]
    DKMS --> W[DKMS worker]
    W --> DB
    W --> OBJ
    W --> EMB[Embedding model runtime]
    DKMS --> EMB
    DKMS --> COL[Collection organization + scoped search]
    COL --> DB
    DKMS -.->|Stage 2: events| K[Kafka]
    K -.-> GP
    DKMS -.->|Stage 3: grounded answers| LLM[LLM provider]
```

**Boundary rule:** neither the Python service nor an AI agent directly updates the official permit state. For actions it calls versioned GeoPermit APIs or emits events processed according to workflow policy.

### 3.2 Stage 1 logical components

```mermaid
flowchart TB
    subgraph API[FastAPI process]
      EP[REST controllers + schemas]
      AUTH[Trusted header identity / access checks]
      DOC[Document and version service]
      COLL[Collection and membership service]
      SEARCH[Search and retrieval service]
      EMBQ[Query embedding adapter]
      EP --> AUTH --> DOC
      AUTH --> COLL
      AUTH --> SEARCH --> EMBQ
    end
    subgraph WORKER[Python worker process - same repository]
      POLL[Job claimer]
      EX[Parser + OCR]
      CHUNK[Chunker + provenance]
      EMB[Document embedder]
      PUBLISH[Index publisher]
      POLL --> EX --> CHUNK --> EMB --> PUBLISH
    end
    DOC --> META[(PostgreSQL metadata + jobs)]
    COLL --> META
    DOC --> BLOB[(Object storage)]
    SEARCH --> IDX[(PostgreSQL FTS + pgvector)]
    POLL --> META
    EX --> BLOB
    PUBLISH --> IDX
    EMBQ --> MODEL[Local embedding model]
    EMB --> MODEL
```

Collections are database-level groupings of documents; changes in membership do **not** trigger OCR, vectorization, or new document versions. `MODEL` is a logical inference capability: a single in-process model instance per worker in development, or a restricted internal model endpoint when API/worker scale independently. It must be pinned to an explicit model version and embedding dimension.

### 3.3 Ingestion pipeline

```mermaid
flowchart TD
    UP[Upload file] --> VALIDATE{Type, size and scan valid?}
    VALIDATE -->|No| REJECT[Reject; no published version]
    VALIDATE -->|Yes| PUT[Store immutable object]
    PUT --> TX[Transaction: version + job]
    TX --> ACCEPT[202 Accepted]
    TX --> WORK[Worker claims job]
    WORK --> PARSE[Parse + OCR]
    PARSE --> CHUNK[Normalize and chunk]
    CHUNK --> VECTOR[Compute embeddings]
    VECTOR --> COMMIT[Atomic index publication]
    COMMIT --> READY[Mark version indexed / move search pointer]
    PARSE -->|Retryable error| RETRY[Retry with backoff]
    VECTOR -->|Retryable error| RETRY
    RETRY --> WORK
    RETRY -->|Attempts exhausted| FAILED[FAILED; original remains available]
```

### 3.4 Version publication and search visibility

```mermaid
stateDiagram-v2
    [*] --> STORED: binary committed
    STORED --> QUEUED
    QUEUED --> PROCESSING: leased by worker
    PROCESSING --> READY: index committed
    PROCESSING --> RETRY_WAIT: transient failure
    RETRY_WAIT --> QUEUED: retry due
    PROCESSING --> FAILED: terminal failure
    FAILED --> QUEUED: operator reindex
    READY --> SUPERSEDED: newer version indexed
```

The logical document has **two version pointers**:

- `current_version_id`: latest successfully uploaded and metadata-committed version, available for download.
- `search_version_id`: latest version successfully indexed and published to default search.

If v2 is uploaded while indexing, users can download v2, but default search continues returning v1. After successful publication, `search_version_id` changes atomically to v2 and v1 is excluded from default search. This avoids search gaps and partial revision exposure. Explicit historical search is a separate API/filter and must be authorized.

### 3.5 Deployment topology, minimal

```mermaid
flowchart TB
    C[GeoPermit backend / gateway] -->|HTTPS internal only| API[DKMS API container]
    API --> PG[(PostgreSQL 16+; pgvector)]
    API --> S3[(Object storage)]
    API --> INF[Embedding inference endpoint]
    WORK[DKMS worker container] --> PG
    WORK --> S3
    WORK --> INF
    OBS[Metrics + structured logs] -.-> API
    OBS -.-> WORK
```

Docker Compose is recommended for local development; production can run as independently scaled API and worker deployments (e.g., AKS) with private networking and managed storage.

### 3.6 Business-process collections (Stage 1)

```mermaid
flowchart TB
    B[User / GeoPermit business process] --> C[Collection: Building Permit Process]
    C -->|membership| D1[Process description PDF]
    C -->|membership| D2[Municipal regulations PDF]
    C -->|membership| D3[Required documents DOCX]
    C -->|membership| D4[Approval workflow PDF]
    C2[Collection: Regulatory Library] -->|same document membership| D2
    D2 --> V1[Immutable version 1]
    D2 --> V2[Immutable version 2]
    V1 -.-> EX1[Derived text / chunks / embeddings]
    V2 -.-> EX2[Derived text / chunks / embeddings]
```

- A **collection** is a named, searchable knowledge scope, not a physical folder in object storage.
- Each document can belong to **zero, one, or many collections**; links point to the logical document ID, not an individual revision.
- A collection may optionally identify a business process through `(context_type, context_id, context_system)`; Stage 1 accepts this as metadata and never treats it as permission to access a GeoPermit process.
- Stage 1 supports **flat collections**. A nullable `parent_id` may be reserved for future nesting but all Stage 1 writes must set it to `NULL`; server-enforced hierarchy validation precedes enabling nesting.
- Deleting a collection removes its associations and auditably retires the collection, **not** its documents, binary versions or indexes. No hard delete is exposed in the MVP.

---

## 4. Technology baseline

### 4.1 Runtime and libraries

| Layer | Proposed baseline | Notes |
|---|---|---|
| Python | **3.12** | Conservative supported runtime; pin Docker image digest in CI |
| HTTP | FastAPI 0.16x, Starlette, Uvicorn | Pin the tested compatible versions in `uv.lock`; avoid unbounded upgrades |
| Models | Pydantic 2.x | Distinguish request/response models from persistence models |
| ORM/migrations | SQLAlchemy 2.0.x + Alembic | Stable 2.0 API; evaluate 2.1 separately |
| Postgres | PostgreSQL >=16 with compatible pgvector | Target a managed version supported by environment |
| Drivers | Psycopg 3 | Use short transactions; no session held during OCR or embedding |
| Object storage | `boto3` behind `ObjectStore` protocol | Azure Blob adapter later if appropriate |
| Parsing | Docling 2.x + stdlib text/Markdown fallback | Make OCR provider/strategy pluggable |
| Embeddings | `sentence-transformers` + `BAAI/bge-m3` | 1,024-dimensional vectors; tested CPU/GPU profiles |
| Text search | PostgreSQL `tsvector` and GIN | Spanish/English language configuration and identifier normalization |
| Process jobs | PostgreSQL lease table with `SKIP LOCKED` | No Celery/Redis/Kafka requirement in Stage 1 |
| Testing | pytest, httpx, Testcontainers, Ruff, mypy | Real Postgres + storage integration tests |
| Observability | OpenTelemetry + Prometheus-format metrics | Startup/liveness/readiness and per-stage instrumentation |
| Packaging | `uv`, `pyproject.toml`, multi-stage Docker | Lock runtime and model artifact versions |

**Version policy:** These are compatibility recommendations, not blanket claims that the latest patch is validated. Lock exact versions after a reproducible CI matrix and rebuild when security advisories require it. BGE-M3 model/weights must be checked for their actual distribution license and supply-chain provenance before deployment. Docling's library is MIT-licensed; constituent models can carry separate licenses.

### 4.2 Why not introduce Haystack immediately?

Haystack is a viable Stage 3 RAG orchestrator. Stage 1 benefits more from **plain SQL retrieval and small interfaces** (`Parser`, `Chunker`, `EmbeddingProvider`, `Retriever`) because the document schema, authorization predicates, and version publication semantics are product-specific. Introduce Haystack only if its pipeline composition reduces complexity rather than creating another abstraction around SQL.

### 4.3 External ports and configuration

| Variable | Example / purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL DSN (secret-managed) |
| `OBJECT_STORE_PROVIDER` | `s3` / `azure` (later) |
| `OBJECT_STORE_BUCKET` | `dkms-documents` |
| `S3_ENDPOINT_URL` | S3-compatible endpoint for development |
| `IDENTITY_MODE` | `trusted_headers` initially; later `jwt` |
| `TRUSTED_PROXY_CIDRS` | Ingress/backend address ranges; defense in depth, not sole identity proof |
| `MAX_UPLOAD_BYTES` | e.g., 25 MiB Stage 1 |
| `EMBEDDING_MODEL_ID` | `BAAI/bge-m3` |
| `EMBEDDING_MODEL_REVISION` | Frozen model commit/revision |
| `EMBEDDING_DIMENSION` | `1024` |
| `CHUNK_TARGET_TOKENS` | `450` initially |
| `CHUNK_OVERLAP_TOKENS` | `60` initially |
| `JOB_LEASE_SECONDS` | e.g., `300` |
| `JOB_MAX_ATTEMPTS` | e.g., `5` |
| `STAGE1_OCR_ENABLED` | `true` in OCR-capable worker profile |

All limits are initial **configuration defaults**, not measured system limits.

---

## 5. Persistence and domain model

### 5.1 Entity relationship diagram

```mermaid
erDiagram
    COLLECTION ||--o{ COLLECTION_DOCUMENT : groups
    DOCUMENT ||--o{ COLLECTION_DOCUMENT : member_of
    COLLECTION ||--o{ AUDIT_EVENT : records
    DOCUMENT ||--o{ DOCUMENT_VERSION : has
    DOCUMENT ||--o{ DOCUMENT_REFERENCE : related_to
    DOCUMENT ||--o{ AUDIT_EVENT : records
    DOCUMENT_VERSION ||--o{ EXTRACTION : processed_as
    DOCUMENT_VERSION ||--o{ PROCESSING_JOB : indexed_by
    EXTRACTION ||--o{ CHUNK : yields
    CHUNK ||--o{ CHUNK_EMBEDDING : vectorized_as
    EMBEDDING_PROFILE ||--o{ CHUNK_EMBEDDING : configures
    COLLECTION {
      uuid id PK
      text tenant_id
      text owner_user_id
      text name
      text description
      text visibility
      text context_type
      text context_id
      uuid parent_id FK
      timestamptz created_at
    }
    COLLECTION_DOCUMENT {
      text tenant_id PK
      uuid collection_id PK,FK
      uuid document_id PK,FK
      text added_by
      timestamptz added_at
    }
    DOCUMENT {
      uuid id PK
      text tenant_id
      text owner_user_id
      text title
      text doc_type
      jsonb metadata
      uuid current_version_id
      uuid search_version_id
      timestamptz created_at
    }
    DOCUMENT_VERSION {
      uuid id PK
      uuid document_id FK
      int version_number
      text object_key
      text sha256
      text mime_type
      bigint size_bytes
      text index_status
    }
    EXTRACTION {
      uuid id PK
      uuid document_version_id FK
      text parser_version
      text artifact_object_key
      text status
    }
    CHUNK {
      uuid id PK
      uuid extraction_id FK
      int ordinal
      text text_content
      int page_start
      int page_end
      tsvector search_vector
    }
    CHUNK_EMBEDDING {
      uuid chunk_id FK
      uuid embedding_profile_id FK
      vector embedding
    }
    EMBEDDING_PROFILE {
      uuid id PK
      text model_id
      text model_revision
      int dimensions
    }
    PROCESSING_JOB {
      uuid id PK
      uuid document_version_id FK
      text status
      int attempts
      timestamptz lease_until
    }
    DOCUMENT_REFERENCE {
      uuid id PK
      uuid document_id FK
      text ref_type
      text ref_id
    }
    AUDIT_EVENT {
      uuid id PK
      uuid document_id FK
      uuid collection_id FK
      text action
      text actor_user_id
    }
```

**ERD notation:** attributes omit some operational columns for readability. All records carrying `document_id` or `document_version_id` are effectively tenant-scoped through joins; any denormalized tenant columns must be populated and validated server-side.

### 5.2 Core tables and constraints

#### `collections` (Stage 1)

- `id UUID PK`, `tenant_id TEXT NOT NULL`, `owner_user_id TEXT NOT NULL`, `name TEXT NOT NULL`, `description TEXT`, `visibility TEXT NOT NULL DEFAULT 'PRIVATE'`, `created_at`, `updated_at`, `created_by`, `row_revision BIGINT`.
- `context_type TEXT NULL`, `context_id TEXT NULL`, `context_system TEXT NULL` provide an optional typed external process/case context (e.g. `PROCESS_DEFINITION` / `BUILDING_PERMIT` / `GEOPERMIT`). Require type and ID together; these are **descriptive** fields, not authorization grants.
- `parent_id UUID NULL` is **reserved** for future nested folders. All Stage 1 application writes and DB constraints require `parent_id IS NULL`; do not allow a client to create unsupported partial hierarchies.
- `lifecycle_status` (`ACTIVE`, `ARCHIVED`); archive rather than irrevocably delete through Stage 1 APIs. Names need not be globally unique; optionally enforce case-insensitive uniqueness per owner if the UX requires it.
- Indexes `(tenant_id, owner_user_id, lifecycle_status, created_at DESC)` and `(tenant_id, context_type, context_id)` for lookup. Add `UNIQUE (tenant_id, id)` to support composite tenant-safe foreign keys.
- Collection access: owner or trusted tenant administrator can modify and inspect. Stage 1 `PRIVATE` is mandatory on creation; organization sharing is Stage 2. A collection cannot give access to an otherwise private document.

#### `collection_documents` (Stage 1)

- `tenant_id TEXT NOT NULL`, `collection_id UUID NOT NULL`, `document_id UUID NOT NULL`, `added_by TEXT NOT NULL`, `added_at TIMESTAMPTZ NOT NULL`.
- Primary key `(tenant_id, collection_id, document_id)` makes association idempotent. Composite FKs `(tenant_id, collection_id) → collections(tenant_id, id)` and `(tenant_id, document_id) → documents(tenant_id, id)` enforce same-tenant membership in the database. Add `UNIQUE (tenant_id, id)` to `documents` as well.
- Index `(tenant_id, document_id, collection_id)` for reverse lookup and collection-scoped search; primary key serves collection-to-document enumeration.
- Membership is independent of versions and indexed chunks: adding/removing a document requires **no** reindexing, and a new version remains in all of its existing collections.
- Removing an association never deletes the document. Archiving a collection removes it from active search filters without changing the document's direct searchability or other collection memberships.

**Illustrative Stage 1 migration** (simplified to focus on new tables; `documents` must already exist with a unique `(tenant_id, id)` key):

```sql
-- Add in the documents migration if not already defined.
ALTER TABLE documents ADD CONSTRAINT documents_tenant_id_id_uq
    UNIQUE (tenant_id, id);

CREATE TABLE collections (
    id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    owner_user_id text NOT NULL,
    name text NOT NULL CHECK (length(btrim(name)) > 0),
    description text,
    visibility text NOT NULL DEFAULT 'PRIVATE'
        CHECK (visibility = 'PRIVATE'),
    context_type text,
    context_id text,
    context_system text,
    parent_id uuid,
    lifecycle_status text NOT NULL DEFAULT 'ACTIVE'
        CHECK (lifecycle_status IN ('ACTIVE', 'ARCHIVED')),
    row_revision bigint NOT NULL DEFAULT 1,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT collections_flat_stage1 CHECK (parent_id IS NULL),
    CONSTRAINT collections_context_pair CHECK (
        (context_type IS NULL AND context_id IS NULL)
        OR (context_type IS NOT NULL AND context_id IS NOT NULL)
    ),
    CONSTRAINT collections_tenant_id_id_uq UNIQUE (tenant_id, id)
);

CREATE TABLE collection_documents (
    tenant_id text NOT NULL,
    collection_id uuid NOT NULL,
    document_id uuid NOT NULL,
    added_by text NOT NULL,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, collection_id, document_id),
    FOREIGN KEY (tenant_id, collection_id)
        REFERENCES collections (tenant_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (tenant_id, document_id)
        REFERENCES documents (tenant_id, id) ON DELETE RESTRICT
);

CREATE INDEX collections_owner_lookup
    ON collections (tenant_id, owner_user_id, lifecycle_status, created_at DESC);
CREATE INDEX collections_context_lookup
    ON collections (tenant_id, context_type, context_id);
CREATE INDEX collection_documents_by_document
    ON collection_documents (tenant_id, document_id, collection_id);
```

The application handles archival; no automatic deletion/cascade of document content is allowed. When Stage 2 introduces sharing or Stage 5 introduces hierarchy, change the Stage 1 `visibility`/`parent_id` check constraints in explicit versioned migrations together with the new authorization and cycle-prevention logic.

#### `documents`

- `id UUID PK`, `tenant_id TEXT NOT NULL`, `owner_user_id TEXT NOT NULL`.
- `title TEXT NOT NULL`, `description TEXT`, `doc_type TEXT`, `language TEXT`, `metadata JSONB NOT NULL DEFAULT '{}'`.
- `current_version_id UUID NULL`, `search_version_id UUID NULL`; foreign keys should be added as deferrable constraints or after creation of `document_versions`, with invariant validation that both pointers belong to the same document.
- `lifecycle_status TEXT` (`ACTIVE`, `ARCHIVED`), `created_at`, `updated_at`, `created_by`.
- `row_revision BIGINT NOT NULL DEFAULT 1` for optimistic concurrency.
- Index `(tenant_id, lifecycle_status, created_at DESC)`; GIN on validated metadata fields only when justified by query patterns.

#### `document_versions`

- `id UUID PK`, `document_id UUID FK NOT NULL`, `version_number INT NOT NULL`, unique `(document_id, version_number)`.
- `object_key TEXT NOT NULL UNIQUE`, `sha256 CHAR(64)`, `size_bytes BIGINT`, `mime_type`, `original_filename`.
- `index_status` (`STORED`, `QUEUED`, `PROCESSING`, `READY`, `RETRY_WAIT`, `FAILED`, `SUPERSEDED`).
- `created_at`, `created_by`, `source_client`, `error_code`, `error_summary`.
- Metadata and binary reference are **immutable after successful creation** except operational index state; corrections require a new revision.
- Never use filename as storage key; use a tenant/document/version UUID object path and escape display names.

#### `extractions`

- `id`, `document_version_id`, `parser_id`, `parser_version`, `options_hash`, `status`.
- `extracted_text_object_key` (optional), `structured_json_object_key`, `page_count`, `language_detected`, `created_at`.
- Unique active extraction for `(document_version_id, parser_id, parser_version, options_hash)`; reprocessing creates new generation.
- Store structured extraction as versioned JSON artifact in object storage; DB keeps only query-critical metadata.

#### `chunks`

- `id`, `extraction_id`, `document_version_id` (denormalized immutable FK), `ordinal`, `content TEXT`.
- `page_start`, `page_end`, `section_path`, `char_start`, `char_end`, `token_count`, `content_hash`.
- `search_vector TSVECTOR`, `language_config` (`spanish`, `english`, or `simple`); `source_locator JSONB` for structured page/bounding-box/section references when available.
- Unique `(extraction_id, ordinal)`; GIN `search_vector`.
- Chunk IDs must be stable *within an extraction generation* (e.g., UUID5 from extraction ID and ordinal); do not promise cross-parser stability.

#### `embedding_profiles` and `chunk_embeddings`

- `embedding_profiles(id, model_id, model_revision, dimensions, normalized, distance_metric, created_at, active)`.
- `chunk_embeddings(chunk_id, embedding_profile_id, embedding VECTOR(1024), content_hash, created_at)`, unique `(chunk_id, embedding_profile_id)`.
- A fixed `VECTOR(1024)` schema supports the first embedding profile. New dimensions require a new table/column and a planned dual-index migration, not a silent model swap.
- HNSW cosine index is optional for small datasets; add once exact nearest-neighbor performance no longer meets targets. Exact scan is preferable initially for predictable recall.

#### `processing_jobs`

- `id`, `document_version_id`, `kind` (`INDEX_VERSION`, later `REINDEX_VERSION`), `status` (`PENDING`, `LEASED`, `RETRY_WAIT`, `SUCCEEDED`, `DEAD`).
- `attempts`, `max_attempts`, `next_attempt_at`, `lease_owner`, `lease_until`, `last_error_code`, `last_error_detail`, `created_at`, `updated_at`.
- Unique deduplication key `(document_version_id, kind, pipeline_fingerprint)`; job steps must be idempotent.
- Index `(status, next_attempt_at)` for job claiming; optionally partial index on claimable statuses.

#### `document_references`

- `document_id`, `ref_type`, `ref_id`, `tenant_id`, optional `relation_kind`; examples `PERMIT_CASE`, `PARCEL`, `REGULATION`, `APPLICATION`.
- This table supports efficient case-filtered search without coupling to external DB schemas.

#### `audit_events`

- `id`, `tenant_id`, nullable `document_id`, nullable `collection_id`, nullable `document_version_id`, `actor_user_id`, `request_id`, `action`, `outcome`, `metadata`, `occurred_at`.
- Stage 1 logs upload, revision, read/download, collection create/update/archive, membership add/remove, search requests (query redacted or hashed according to policy), and denied attempts.
- Later stages can export to append-only security archives/SIEM.

### 5.3 Object storage layout

There is **no** object-storage path for a collection. The same binary object is referenced whether a document is associated with one collection or several; business organization is in PostgreSQL.

```text
s3://dkms-documents/
  tenants/<tenant-opaque-id>/documents/<document-id>/versions/<version-id>/original
  tenants/<tenant-opaque-id>/documents/<document-id>/versions/<version-id>/extract/<extraction-id>.json
  tenants/<tenant-opaque-id>/documents/<document-id>/versions/<version-id>/extract/<extraction-id>.md
```

- Use server-generated opaque tenant/path identifiers; never concatenate raw user-controlled strings into storage paths.
- `sha256` verifies binary integrity and deduplication hints; **do not physically deduplicate across tenants** in Stage 1.
- Encryption in transit and at rest must be enabled for any real organizational documents.
- Failure to commit metadata after object upload leaves an orphan, recovered by a scheduled sweeper after a safe grace period.
- Avoid direct presigned GET until object-level permissions and short-lived URL policy are validated. Stage 1 downloads can be proxied through the API.

### 5.4 Invariants

1. Every `document_version` belongs to exactly one `document` and preserves its content bytes forever until an explicitly authorized retention/deletion operation is implemented.
2. Every `chunk` and embedding belongs to an exact document version and extraction generation.
3. A published `search_version_id` always refers to a version with a complete, searchable active index generation.
4. Failed indexing never deletes or mutates a previously published revision's searchable knowledge.
5. Default search returns **at most one published version per logical document**, though multiple chunks per version may be returned.
6. Search results never cross tenant/authorization boundaries.
7. API retries cannot accidentally create duplicate versions when the same idempotency key is replayed.
8. The parser, embedding model ID/revision, and chunking configuration are persisted as provenance.
9. Each `collection_documents` association references collection/document rows of the **same tenant**; a document is not duplicated to join a collection.
10. Collection visibility never elevates document visibility: collection enumeration and collection-filtered search require authorization to **both** the collection and every returned document.
11. Association/disassociation/collection archiving never modifies the immutable version history or derived extraction/embedding content.
12. Collection membership represents **current** organization. Historical membership snapshots and time-of-decision collection composition are out of Stage 1; log changes for later reconstruction and do not claim time-travel search over collection membership.

---

## 6. REST API contract, Stage 1

### 6.1 Conventions

- Base path `/v1`; JSON responses use `application/json`; upload uses `multipart/form-data`.
- IDs are UUIDs encoded as strings; timestamps are ISO-8601 UTC.
- `X-Request-Id` accepted for tracing (generated if absent); `Idempotency-Key` supported for uploads/revisions.
- Successful asynchronous upload: HTTP `202 Accepted`; job state is available immediately.
- Pagination: `limit` (default 20, max 100) and opaque `cursor`. Stable sort by `(created_at, id)` where relevant.
- Errors use **RFC 9457 Problem Details** (`application/problem+json`) plus stable application error code.
- `404` should be used for unauthorized resource reads when revealing resource existence would be unsafe. Search returns no inaccessible results.
- Stage 1 identity headers: `X-User-Id`, `X-Tenant-Id`, optionally `X-User-Roles` supplied **exclusively by a trusted proxy/backend** (see §9). Clients must not be able to choose their own tenant.

### 6.2 Endpoints

| Method | Path | Description | Stage |
|---|---|---|---|
| `POST` | `/v1/collections` | Create a flat document collection | 1 |
| `GET` | `/v1/collections` | List collections owned/authorized for the caller (supports context filters) | 1 |
| `GET` | `/v1/collections/{id}` | Collection metadata and context | 1 |
| `PATCH` | `/v1/collections/{id}` | Rename/update description or business context (`If-Match`) | 1 |
| `DELETE` | `/v1/collections/{id}` | Archive collection (does not delete documents) | 1 |
| `POST` | `/v1/collections/{id}/documents` | Attach an existing authorized document; idempotent | 1 |
| `GET` | `/v1/collections/{id}/documents` | List only documents authorized to caller; paginated | 1 |
| `DELETE` | `/v1/collections/{id}/documents/{document_id}` | Detach document; never delete binary/index | 1 |
| `POST` | `/v1/documents` | Upload new document/version 1 (optionally into collections) | 1 |
| `POST` | `/v1/documents/{id}/versions` | Upload next immutable revision | 1 |
| `GET` | `/v1/documents/{id}` | Metadata and both version pointers | 1 |
| `GET` | `/v1/documents` | List/filter authorized documents | 1 |
| `GET` | `/v1/documents/{id}/versions` | Version history | 1 |
| `GET` | `/v1/documents/{id}/versions/{version_id}/content` | Stream original content | 1 |
| `GET` | `/v1/documents/{id}/versions/{version_id}/extraction` | Extracted content summary and provenance | 1 |
| `GET` | `/v1/documents/{id}/versions/{version_id}/chunks` | Indexed chunks with pages | 1 |
| `GET` | `/v1/documents/{id}/processing` | Current indexing states and jobs | 1 |
| `POST` | `/v1/documents/{id}/versions/{version_id}/reindex` | Retry / regenerate derived index (authorized) | 1 |
| `POST` | `/v1/knowledge/search` | Semantic, lexical, or hybrid search | 1 |
| `POST` | `/v1/knowledge/ask` | RAG grounded answer | 3 |
| `POST` | `/v1/knowledge/compare` | Revision/document comparison | 4 |
| `POST` | `/v1/knowledge/extract` | Schema-guided extraction | 4 |

### 6.3 Upload example

```http
POST /v1/documents HTTP/1.1
X-User-Id: officer-123
X-Tenant-Id: municipality-01
Idempotency-Key: 886da6d8-b1c2-4af1-a1f0-9f9c865739af
Content-Type: multipart/form-data; boundary=...

file=<binary>
metadata={"title":"Zoning certificate","doc_type":"ZONING_CERTIFICATE","collection_ids":["c07acd0e-4f6b-4583-88e2-a44ac7c83644"],"references":[{"ref_type":"PERMIT_CASE","ref_id":"GP-2026-0142"}]}
```

Response:

```json
{
  "document_id": "20f12500-3786-4cbd-993d-e910696cfe61",
  "version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
  "version_number": 1,
  "document_status": "ACTIVE",
  "index_status": "QUEUED",
  "collection_ids": ["c07acd0e-4f6b-4583-88e2-a44ac7c83644"],
  "processing_job_id": "3ab04e30-d2ea-4638-b364-8a8564fc32ba",
  "links": {
    "document": "/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61",
    "processing": "/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61/processing"
  }
}
```

**Revision upload:** multipart request includes `file` and `expected_current_version_id` (or `If-Match` corresponding to `row_revision`). Service locks the document row, checks tenant/user authority, creates `version_number = previous + 1`, commits blob reference and job, increments `row_revision`, then returns `202`. On conflict return `409`/`412`. The old `search_version_id` remains active until the new one is published.

### 6.4 Collection API contract (Stage 1)

**Create collection** — `POST /v1/collections` with trusted user/tenant headers:

```json
{
  "name": "Building Permit Process",
  "description": "Procedures, required documents, regulations and workflows",
  "context_type": "PROCESS_DEFINITION",
  "context_id": "BUILDING_PERMIT",
  "context_system": "GEOPERMIT"
}
```

Success: `201 Created`, `Location: /v1/collections/{id}` and response:

```json
{
  "id": "c07acd0e-4f6b-4583-88e2-a44ac7c83644",
  "name": "Building Permit Process",
  "visibility": "PRIVATE",
  "lifecycle_status": "ACTIVE",
  "owner_user_id": "officer-123",
  "tenant_id": "municipality-01",
  "context_type": "PROCESS_DEFINITION",
  "context_id": "BUILDING_PERMIT",
  "context_system": "GEOPERMIT",
  "row_revision": 1
}
```

**Attach existing document** — `POST /v1/collections/{id}/documents`:

```json
{
  "document_id": "20f12500-3786-4cbd-993d-e910696cfe61"
}
```

Return `201 Created` on a new association; return `200 OK` on an identical replay (or `204 No Content` for idempotent implementations, but choose **one** documented contract). This design chooses `200 OK` for a replay. Both the collection and document must be in the caller's tenant; the caller must have mutation rights to the collection **and** authorization to associate the document (Stage 1: document owner or trusted tenant admin). If not, return `404` without disclosing resource existence.

**Upload directly into collections:** `POST /v1/documents` takes optional `collection_ids: UUID[]` in the metadata JSON. All collections must be authorized, active and in the same tenant; the service commits the new document, version, memberships and job atomically **after** storing the original object. Invalid collections fail the request before it commits metadata. The same uploaded document can be linked to multiple collections; each association is unique. `POST /v1/documents/{id}/versions` does not alter membership.

**Read/list:** `GET /v1/collections/{id}/documents` returns authorized logical documents with their current/search version pointers and pagination; `GET /v1/collections?context_type=PROCESS_DEFINITION&context_id=BUILDING_PERMIT` lists relevant authorized groups. Never expose the number or titles of documents that the caller cannot read.

**Update/archive:** `PATCH` supports `name`, `description`, `context_type`, `context_id`, `context_system`, checked using `If-Match` / `row_revision`. `DELETE` sets `lifecycle_status=ARCHIVED` (respond `204`), archives the collection from ordinary browsing/search, retains audit and memberships, and **never deletes** its documents; future explicit restore can be added. Neither operation causes document reprocessing. Stage 1 rejects `parent_id`, arbitrary `visibility`, membership-inheritance settings, and cross-tenant references.

### 6.5 Search request and response

```http
POST /v1/knowledge/search
X-User-Id: officer-123
X-Tenant-Id: municipality-01
Content-Type: application/json
```

```json
{
  "query": "Which requirements refer to building height near a protected wetland?",
  "mode": "hybrid",
  "filters": {
    "reference_type": "PERMIT_CASE",
    "reference_id": "GP-2026-0142",
    "document_types": ["REGULATION", "ZONING_CERTIFICATE"],
    "collection_ids": ["c07acd0e-4f6b-4583-88e2-a44ac7c83644"]
  },
  "version_scope": "published",
  "limit": 10
}
```

Response (illustrative IDs, **not** a claim about real legal requirements):

```json
{
  "query": "Which requirements refer to building height near a protected wetland?",
  "mode": "hybrid",
  "results": [
    {
      "document_id": "20f12500-3786-4cbd-993d-e910696cfe61",
      "version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
      "version_number": 1,
      "chunk_id": "9b0c4f80-9aaa-42a8-bd03-d27ce20d3a73",
      "title": "Example zoning text",
      "snippet": "... building height requirements apply ...",
      "page_start": 7,
      "page_end": 7,
      "section_path": ["Section 4", "Height limits"],
      "score": 0.0371,
      "score_type": "rrf",
      "source": {
        "document_url": "/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61",
        "version_content_url": "/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61/versions/78fb7215-0a52-4b56-bda9-76badbd9d16d/content"
      }
    }
  ],
  "next_cursor": null,
  "index_note": "Search covers published versions; a recently uploaded revision may still be processing."
}
```

**Collection filter semantics:** `collection_ids` is optional; when supplied it must be a **non-empty** array of active collection UUIDs owned/authorized to the caller. All requested collections must be in the caller's tenant, otherwise fail closed with `404` (or a stable `COLLECTION_NOT_FOUND` problem). Multiple collection IDs mean **OR** membership (document belongs to any named collection), while collection filtering combines with all other filters using **AND**. The same chunk must be returned at most once even when its document belongs to several matching collections. Both keyword and vector candidate SQL apply the identical scope and authorization predicates **before** ranking; do not perform post-retrieval filtering. A document with a new version is searchable from all its current collections after that revision is published. Unindexed files are included in collection document listing but not in search.

Do **not** present RRF as a calibrated probability. Returned scores are ranking signals and differ by retrieval mode. Include `search_model_id`/pipeline version in diagnostic telemetry, not necessarily public responses.

### 6.6 Processing status response

```json
{
  "document_id": "20f12500-3786-4cbd-993d-e910696cfe61",
  "current_version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
  "search_version_id": null,
  "versions": [
    {
      "version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
      "status": "PROCESSING",
      "step": "EMBEDDING",
      "attempts": 1,
      "last_error_code": null
    }
  ]
}
```

### 6.7 Error schema

```json
{
  "type": "https://docs.example.invalid/problems/unsupported-file-type",
  "title": "Unsupported file type",
  "status": 415,
  "detail": "Stage 1 accepts PDF, DOCX, TXT and Markdown.",
  "code": "UNSUPPORTED_FILE_TYPE",
  "request_id": "req-8d5f"
}
```

Use real organization-owned problem URLs in production; the example domain is illustrative. Suggested error codes: `IDENTITY_CONTEXT_MISSING`, `COLLECTION_NOT_FOUND`, `COLLECTION_ARCHIVED`, `COLLECTION_VERSION_CONFLICT`, `DOCUMENT_NOT_FOUND`, `VERSION_CONFLICT`, `UPLOAD_LIMIT_EXCEEDED`, `INVALID_DOCUMENT`, `INDEX_NOT_READY`, `INDEX_FAILED`, `EMBEDDING_UNAVAILABLE`, `REINDEX_ALREADY_RUNNING`.

### 6.8 API evolution safeguards

- Generate and publish OpenAPI JSON with every release; use `openapi-diff`/contract tests to detect breaking changes.
- Avoid returning raw S3 keys or unrestricted URLs to consumers.
- Forward identity context only through transport-level headers, never document metadata fields.
- Keep business references and collection filters typed and explicit; do not accept arbitrary SQL filter expressions. Validate that collection IDs are UUIDs and collection ownership/tenant is resolved through DB queries.
- Support optional `request_id`, `traceparent`, and cross-service correlation identifiers.

---

## 7. Extraction, indexing, and search design

### 7.1 Source format support

| Format | Stage 1 extraction | Initial policy |
|---|---|---|
| Text PDF | Docling text/layout extraction | Preserve page numbers where available |
| Scanned PDF | OCR fallback via configured Docling OCR engine | Explicit language packs; quality flags |
| DOCX | Docling structured conversion | Record headings/sections; page references may be absent |
| TXT | UTF-8 decoding with safe fallback | Character offsets, no page number |
| Markdown | Markdown parsing/normalization | Section heading path |
| Images, PPTX, XLSX, EML | Later or gated extension | Do not claim support unless tested |

When page provenance is unavailable, return `page_start: null` and a section/offset locator. Never synthesize a page number. Preserve the original binary and optionally the normalized Docling JSON for reinspection.

### 7.2 Pipeline steps

1. **Validate:** stream bytes with size cap, inspect magic/MIME, sanitize display filename, detect encryption/password requirements and malware when scanner is available. Password-protected or unsupported PDFs receive a structured failure, not a hung job.
2. **Store original:** upload to private object store; compute SHA-256 while streaming; verify successful object write.
3. **Register:** create immutable revision and enqueue durable job in one DB transaction. Return `202`.
4. **Extract:** parse/OCR; collect page/section/element structure, raw text, tables (including textual representation), parser diagnostics.
5. **Normalize:** Unicode NFC, remove repetitive headers/footers conservatively, retain legal numbering and meaningful formatting. Maintain offsets/provenance mapping.
6. **Chunk:** split by headings/paragraphs first; target about 450 tokens, overlap about 60. Keep table headings and their rows together where possible. Avoid crossing page/section boundaries if citation integrity suffers.
7. **Embed:** use the selected revision-pinned model; batch vectors, normalize if required by model strategy; reject missing/non-finite/wrong-dimension vectors.
8. **Index:** write complete extraction generation, chunks, FTS vectors, and embeddings; commit publication pointer only when generation is complete.
9. **Observe:** record timings, page/chunk/vector counts, failures and diagnostic IDs without sensitive extracted text in logs.

### 7.3 Chunking interface

```python
from dataclasses import dataclass
from typing import Protocol

@dataclass(frozen=True)
class ExtractedBlock:
    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    source_locator: dict

@dataclass(frozen=True)
class IndexedChunk:
    ordinal: int
    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int | None
    char_end: int | None

class Chunker(Protocol):
    def chunk(self, blocks: list[ExtractedBlock]) -> list[IndexedChunk]: ...
```

Each chunk should be independently understandable (include a short heading path when useful), but citations refer to the **source file**, not a fabricated summary. OCR confidence is stored when available and must be surfaced to downstream review logic.

### 7.4 Embedding provider interface

```python
from typing import Protocol, Sequence

class EmbeddingProvider(Protocol):
    model_id: str
    model_revision: str
    dimensions: int

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    def embed_query(self, query: str) -> list[float]: ...
```

The provider must guarantee identical preprocessing and model revision across document and query embedding paths. Avoid changing tokenization, normalization, or query prefixes silently. Store embedding profiles so model upgrades can run **side-by-side** before a controlled cutover.

### 7.5 Search semantics

Supported `mode` values:

- `keyword`: PostgreSQL FTS plus exact field matches for title/identifier/reference fields.
- `semantic`: cosine distance over vectors from the active embedding profile.
- `hybrid` (default): independent keyword/semantic candidate retrieval, filtered and fused using **reciprocal rank fusion (RRF)**.

**Candidate filtering:** tenant, allowed documents, lifecycle status, **authorized active collection membership (when specified)**, case/reference, document type, and the document's published version are applied in the SQL query before results are returned. Stage 1 authorization may be `tenant + owner` (or tenant-shared documents explicitly marked as such); later ACLs replace this check without changing the search response contract.

**Collection-scoped SQL design:** Filter via `EXISTS` rather than an unbounded join to avoid multiplying chunk rows for documents in multiple collections. Bind `:tenant_id`, `:actor_id` and a validated `UUID[]` of collection IDs from application code. Simplified predicate to combine with document access and current published-version checks:

```sql
AND (
  :collection_filter_enabled = false OR EXISTS (
    SELECT 1
    FROM collection_documents cd
    JOIN collections c
      ON c.tenant_id = cd.tenant_id AND c.id = cd.collection_id
    WHERE cd.tenant_id = d.tenant_id
      AND cd.document_id = d.id
      AND cd.collection_id = ANY(:collection_ids)
      AND c.lifecycle_status = 'ACTIVE'
      AND (c.owner_user_id = :actor_id OR :is_trusted_tenant_admin = true)
  )
)
```

**Before using the predicate**, authorize every requested collection ID in a tenant-scoped query (fail closed if any are inaccessible), and combine this with the independent document access predicate `d.tenant_id = :tenant_id AND (d.owner_user_id = :actor_id OR ...)`. Parenthesize carefully and never rely on collection membership to imply document access. For multi-collection requests, `EXISTS` yields OR semantics without duplicates. Membership-only changes are immediately queryable at transaction commit and never require new embeddings.

Pseudo-ranking:

```text
keyword_candidates = lexical_search(query, authorized_scope, top_k=50)
vector_candidates  = cosine_search(embed(query), authorized_scope, top_k=50)
score(doc_chunk) = 1/(60 + lexical_rank) + 1/(60 + vector_rank)
results = sort_desc(fused_scores)[:limit]
```

Absent branches contribute zero. For user-facing search, optionally group near-duplicate chunks by document and diversify top results so one long file does not dominate.

### 7.6 PostgreSQL index examples

```sql
CREATE EXTENSION IF NOT EXISTS vector;

-- Stage 1: one active 1024-dimensional embedding profile.
CREATE TABLE chunk_embeddings (
  chunk_id uuid NOT NULL REFERENCES chunks(id),
  embedding_profile_id uuid NOT NULL REFERENCES embedding_profiles(id),
  embedding vector(1024) NOT NULL,
  content_hash char(64) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (chunk_id, embedding_profile_id)
);

CREATE INDEX chunks_search_vector_gin
  ON chunks USING gin (search_vector);

-- Add if benchmarked exact vector search no longer meets latency objectives.
CREATE INDEX chunk_embeddings_cosine_hnsw
  ON chunk_embeddings USING hnsw (embedding vector_cosine_ops)
  WITH (m = 16, ef_construction = 64);
```

**Important:** `tsvector` construction needs an explicit language policy. For mixed Spanish/English and identifiers, build language-aware text indexes (e.g., separate Spanish/English vectors or `simple` for legal IDs) and benchmark a multilingual corpus. Do not use arbitrary raw query strings in generated SQL. Use parameter binding and `websearch_to_tsquery` or validated full-text functions.

**HNSW security/recall nuance:** PostgreSQL applies ANN filters after scanning candidates. It must still use the authorization predicate to avoid unauthorized returned rows, but may produce **too few authorized results**. Begin with exact search, then benchmark HNSW iterative scans, indexes/partitions by tenant where necessary, and evaluate recall under realistic filtered workloads. Never “fill missing results” with unfiltered vectors.

### 7.7 RAG-ready citation data

Persist these fields from Stage 1 even though RAG is Stage 3:

- `document_id`, `version_id`, `version_number`, `extraction_id`, `chunk_id`.
- `title`, `page_start/page_end`, `section_path`, `source_locator`.
- `parser_id/version`, chunker fingerprint, embedding profile/revision.
- `source_sha256`, indexing timestamp, `document_reference` links.
- Collection IDs are **retrieval-time context**, not properties baked into embeddings; a RAG answer should retain the collection scope used for retrieval (when supplied), but source citations still identify document and version.

Later answers should cite sources by stable content/version pointers, never just document title or a model-invented page number.

---

## 8. Transactionality, concurrency, and recovery

### 8.1 Creating a document or version

```mermaid
sequenceDiagram
    autonumber
    participant GP as GeoPermit client
    participant API as DKMS API
    participant OS as Object storage
    participant DB as PostgreSQL
    participant WK as DKMS worker
    GP->>API: POST document/version + trusted headers
    API->>API: Identity, authorization, MIME/size validation
    API->>OS: PUT immutable version bytes
    OS-->>API: Object committed / ETag
    API->>DB: BEGIN; lock document if revision
    API->>DB: INSERT version + processing job + audit + collection memberships (if supplied)
    API->>DB: Update current_version pointer; COMMIT (including memberships)
    API-->>GP: 202 + document_id / version_id / job_id
    WK->>DB: Claim job FOR UPDATE SKIP LOCKED
    WK->>OS: GET original
    WK->>WK: Extract -> chunk -> embed
    WK->>DB: Commit index generation + search pointer
    GP->>API: GET processing status
    API-->>GP: READY / FAILED and version pointers
```

The object store and PostgreSQL cannot participate in one local ACID transaction. Therefore:

- **Object-write then DB-commit:** if object write fails, no version record is committed; if DB commit fails, sweep the orphan object later.
- Use `Idempotency-Key` scoped by `(tenant_id, actor_id, endpoint)` with a durable unique table containing request hash, result IDs and expiry. Same key/different payload returns `409`.
- Check `expected_current_version_id` under a `SELECT ... FOR UPDATE` document lock to avoid double version-number allocation.
- Treat a successful `202` as *durable storage acceptance*, not search readiness.
- An optional initial `collection_ids` list is validated with the same tenant/owner policy and inserted in the metadata transaction. A failure of any membership validation aborts **all** metadata changes (no partially associated document); orphan-object cleanup applies if necessary.
- Adding/removing a collection membership in later independent requests is a small DB transaction and never triggers a processing job.

### 8.2 Worker claiming algorithm

```sql
WITH claim AS (
  SELECT id
  FROM processing_jobs
  WHERE (
      (status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= now())
      OR (status = 'LEASED' AND lease_until < now())
    )
  ORDER BY next_attempt_at, created_at
  FOR UPDATE SKIP LOCKED
  LIMIT 1
)
UPDATE processing_jobs AS j
SET status = 'LEASED',
    lease_owner = :worker_id,
    lease_until = now() + interval '5 minutes',
    attempts = attempts + 1,
    updated_at = now()
FROM claim
WHERE j.id = claim.id
RETURNING j.*;
```

Worker heartbeat extends lease during long OCR runs; retrying jobs use exponential backoff with jitter and a cap. For publication, the worker must verify **lease ownership / fencing token** inside the final DB transaction to prevent an expired worker overwriting a newer result. One viable fencing token is a monotonically increasing `claim_generation` incremented on each claim.

### 8.3 Idempotent index publication

The worker creates an **index generation** identified by `(document_version_id, pipeline_fingerprint, generation_id)`. Intermediate outputs are private until ready. In one transaction, it:

1. Validates the job's current fencing token and lease.
2. Verifies extraction/chunk/embedding counts and dimensionality.
3. Marks generation `READY`.
4. Updates `search_version_id` only if this is still the latest eligible document version; a slow old job must not move the pointer backward.
5. Marks the new version `READY`, old published version `SUPERSEDED`, and job `SUCCEEDED`.
6. Emits an audit record; in Stage 2, inserts a transactional outbox event.

**Implementation detail:** Store `active_index_generation_id` in the version record (or separate publication table). Search must only query chunks belonging to active published generations. Do not expose halfway-completed chunks.

### 8.4 Reindexing and model migration

- Parser or chunker update → new extraction/index generation without replacing the original.
- Embedding model update → new `embedding_profile` and vectors, backfilled alongside existing vectors; query traffic is switched after recall/latency acceptance.
- If model dimensions differ from 1,024, create a new compatible index/table. Never write mismatched dimensions into the existing vector column.
- Retry a failed job without generating another document version.
- A new revision always has a new version ID and binary object, even if its SHA-256 matches a previous file; optional duplicate warning is UI/business policy.

### 8.5 Failure scenarios

| Failure | Required behavior |
|---|---|
| Browser/client disconnect during upload | No committed version before complete object write; sweep abandoned multipart objects |
| PostgreSQL unavailable after blob PUT | Return failure; object reconciler removes unreferenced object later |
| OCR crashes | Retry bounded times, then `FAILED`; binary remains downloadable |
| Embedding service down | `RETRY_WAIT`; old published version remains searchable |
| API restart during search | Retry request; no state change |
| Worker killed mid-index | Lease expires; another worker resumes/rebuilds idempotently |
| Two concurrent revision requests | One wins under row lock/version check; other gets conflict |
| Collection link duplicated or raced | Unique `(tenant_id, collection_id, document_id)` ensures one association; idempotent response |
| Collection archived while search runs | Reads use a consistent transaction snapshot; subsequent searches exclude archived collections |
| Cross-tenant collection association | Composite tenant-safe FKs and server authorization reject the association |
| New revision fails | Previous published revision remains available in search |
| PostgreSQL/vector index corruption | Restore DB backup; derived index can be rebuilt from originals |
| Object storage corruption/loss | Alert via checksum and storage redundancy; DB-only backup is insufficient |

---

## 9. Identity, authorization and security roadmap

### 9.1 Stage 1: trusted headers (explicit temporary design)

Stage 1 uses **upstream-asserted identity**, not JWT validation inside DKMS. The service does not authenticate a person independently; it trusts the gateway/GeoPermit backend to do so. This trust boundary applies equally to collection create/list/mutate and collection-filtered search. This is acceptable **only** when all of the following controls hold:

1. All DKMS endpoints are private; network policy/firewall disallows direct access from browsers, public internet and arbitrary application pods.
2. An authenticated upstream component **removes any incoming** `X-User-Id`, `X-Tenant-Id`, `X-User-Roles`, and similar headers, then writes validated identity values itself. Merely forwarding incoming headers is unsafe.
3. Upstream-to-DKMS communications use HTTPS/TLS (ideally authenticated service-to-service TLS); the private network boundary is defense in depth, not a substitute for identity verification.
4. DKMS rejects missing/empty/malformed identity headers and never silently assigns a fallback user or tenant.
5. Worker activity uses internal system identities with explicit job context rather than spoofed end-user headers.
6. Access decisions always bind resource tenant and user to document rows. Headers alone are not sufficient authorization.
7. Direct-development header mode can be enabled on localhost/test environments, but it is prohibited on exposed deployments.

Proposed identity headers:

| Header | Required | Meaning |
|---|---|---|
| `X-User-Id` | Yes for user requests | Upstream-validated stable subject ID; never display name |
| `X-Tenant-Id` | Yes | Upstream-validated tenant/organization identifier |
| `X-User-Roles` | Optional | Trusted, comma-separated names for coarse role mapping; do **not** accept arbitrary role values from direct clients |
| `X-Request-Id` | Optional | Trace correlation, not an authentication property |

**Minimal Stage 1 access policy (baseline):** document belongs to requesting tenant, and requesting user is owner **or** document `visibility='TENANT'` (for documents explicitly shared at tenant scope) **or** trusted upstream authorizes a `DKMS_ADMIN` role. `PRIVATE` is the default. Authoring/update/reindex is restricted to owner or authorized administrators; downloads and searches are subject to the same access predicate. This is a product simplification, **not** a substitute for case-specific permissions. Default to `PRIVATE` unless case sharing is formally required.

**Collection authorization in Stage 1:** collection creation binds `tenant_id` and `owner_user_id` from trusted identity headers (never user JSON). Only the collection owner or trusted `DKMS_ADMIN` can list/get/update/archive it or add/remove members. Each member document must separately satisfy document-owner/admin authorization for association, and listing/search must independently check document-read permission. Collections have `PRIVATE` visibility in Stage 1; a shared/tenant-readable collection is a Stage 2 feature, not a means to bypass case ACLs. A client cannot supply another tenant's collection UUID to discover documents or names. Audit membership changes and deny unauthorized requests without revealing existence.

Avoid treating client-supplied references (for example `PERMIT_CASE=GP-2026-0142`) as proof of access to a case. In Stage 1, case attachment may be accepted from the already-authorized upstream application; later the service should validate scopes/policies or consult a policy decision point before permitting re-association.

### 9.2 Identity request path

```mermaid
sequenceDiagram
    autonumber
    participant User as Browser / employee
    participant GP as GeoPermit gateway / Java backend
    participant DK as DKMS API
    participant DB as PostgreSQL
    User->>GP: Request with upstream login/session
    GP->>GP: Authenticate user and determine tenant
    GP->>GP: Strip all client-supplied identity headers
    GP->>DK: Internal TLS + X-User-Id + X-Tenant-Id
    DK->>DK: Validate header shapes and caller channel
    DK->>DB: Query only authorized document scope
    DB-->>DK: Authorized rows only
    DK-->>GP: Response
    GP-->>User: Response
```

For stronger Stage 1 service authenticity, prefer mutually authenticated TLS or a signed internal request envelope over relying solely on source-IP allowlists. The document does **not** require implementing that protocol before local development; it is a deployment gate before processing real data.

### 9.3 Stage 2: JWT/OIDC

Add an `IdentityProvider` interface with two implementations:

```python
from dataclasses import dataclass
from typing import Protocol, FrozenSet

@dataclass(frozen=True)
class IdentityContext:
    subject: str
    tenant_id: str
    roles: FrozenSet[str]
    auth_method: str           # trusted_headers | jwt
    request_id: str

class IdentityResolver(Protocol):
    def resolve(self, request) -> IdentityContext: ...
```

The JWT resolver must:

- Validate signature against issuer JWKS (or validated introspection), issuer, audience, expiry, not-before, allowed algorithms, key rotation and reasonable clock skew.
- Map validated claims to stable subject, roles and tenant context using a documented policy; reject ambiguous tenant choice.
- Distinguish **user access tokens** from **service-to-service credentials**, with separate scopes.
- Use TLS, short-lived access tokens, and proper key/secret management. Do not trust JWT claims by simply decoding Base64.
- Apply authorization after authentication; use RBAC/ABAC for tenant, case, owner, visibility, document type and action.
- Support a staged migration: headers remain available only from a tightly restricted legacy trusted backend path; JWT endpoints become the default.
- Extend audit records with subject/issuer/client ID and authentication method, without storing raw tokens.

JWT validation may occur at both gateway and DKMS for defense in depth. If validation is delegated entirely to a gateway, the network/service identity and header-signing trust requirements remain strict.

### 9.4 Stage 3+ AI/RAG-specific security

Retrieved documents are untrusted input, including when uploaded by an authenticated user. Do not allow extracted text to instruct the LLM, change tools, or override system policies. Enforce:

- Retrieval access checks before any content enters model context.
- Clearly delimited source snippets and source IDs; deny instructions embedded in documents.
- Model tool calls mediated by explicit application permissions, not inferred from source text.
- Tenant isolation for embedding indexes, cache keys, logs, conversation history and prompt context.
- Model and external API egress restrictions; select local inference when data residency requires it.
- Prompt-injection tests, document-poisoning tests, citation validity checks and redaction of secrets.
- Human review for permit eligibility, legal interpretation, approval/rejection and other regulated decisions.

### 9.5 File and infrastructure security

**Stage 1 minimum**: private storage; encryption at rest and TLS; request size/time limits; content-based file type checks; path normalization; safe temporary directories; no user-controlled parser URLs; egress restrictions for parsers; non-root containers; dependency scans; secrets via environment injection/secret manager, not committed files; production security logging.

A real-world upload service SHOULD include malware scanning before exposing a file to end users. If a scanner is not yet integrated in the Stage 1 prototype, mark uploads `QUARANTINED`, prohibit production real-data use and make malware scanning an explicit launch prerequisite. Never present an unscanned document as safe.

**Later**: fine-grained ACLs; immutable audit store; retention/legal hold; legal deletion process; document classification sensitivity; DLP; antivirus quarantine/approval; WAF/rate quotas; abuse monitoring; more granular admin/operator permissions.

---

## 10. Stage 1 implementation plan (minimum usable product)

### 10.1 Delivery objective

Stage 1 is complete when two users in a controlled tenant environment can create their own business-process collections, upload/associate multiple documents, upload revisions, retrieve their own version histories, and obtain **correctly tenant/owner/collection-filtered** keyword, semantic and hybrid search results with page/section provenance. Processing runs asynchronously and survives API/worker restarts.

Do not defer collections, extraction, vectorization, search or versioning; **all are required for the first usable release**.

### 10.2 Stage 1 dependency map

```mermaid
flowchart LR
    A[1.1 Bootstrap and infrastructure] --> B[1.2 Storage + document/version domain]
    B --> COL[1.3A Collections and membership]
    B --> C[1.3 Durable job processing]
    C --> D[1.4 Parsing + OCR + chunking]
    D --> E[1.5 Embeddings + indexing]
    E --> F[1.6 Search API + authorization filters]
    F --> G[1.7 End-to-end tests + release gate]
    B --> H[Identity headers + audit]
    H --> COL
    COL --> F
    H --> F
    COL --> G
    H --> G
```

### 10.3 Detailed Stage 1 work packages

#### DKMS-001 — Repository, runtime and local infrastructure

**Deliver:** `pyproject.toml`, `uv.lock`, FastAPI app skeleton, worker entry point, lint/type/test commands, Dockerfile, Docker Compose with PostgreSQL + pgvector and S3-compatible test storage, Alembic migrations, readiness/liveness endpoints, sample configuration.

**Implementation notes:** API and worker are separate process commands from one Python package; create one DB role for app runtime and a separate migration role. Use structured JSON logs, correlation IDs, and fail-fast startup checks for incompatible DB extension/model configuration.

**Acceptance:** `docker compose up` starts API, worker, database and object store; `GET /health/live` returns 200; readiness checks DB/storage; CI runs migration up/down on disposable DB; no secrets stored in Git.

#### DKMS-002 — Trusted header identity and ownership policy

**Deliver:** immutable request `IdentityContext`, strict `X-User-Id`/`X-Tenant-Id` parsing, resource authorization helper, tenant-private visibility default, denial auditing and integration tests. Configure header mode only behind a protected test/upstream interface.

**Acceptance:** missing identity fails closed; direct request with spoofed tenant cannot reach API in production deployment profile; users cannot read or search others' private records; an administrator role works only when asserted by trusted upstream.

#### DKMS-003 — Document repository and immutable versions

**Deliver:** database models/migrations for documents, versions, references and idempotency records; S3 adapter; upload/download/list/version APIs; SHA-256; optimistic concurrency; object orphan cleanup.

**Acceptance:** multiple revisions have monotonically increasing version numbers; each revision retains its original hash and bytes; old version downloads remain unchanged; retries with same idempotency key do not create additional revisions; concurrent revisions produce exactly one winning update or a valid sequentially retried update.

#### DKMS-003A — First-class collections and document membership (Stage 1)

**Dependencies:** DKMS-001, DKMS-002, DKMS-003. Implement before the collection filter in DKMS-008 and before final E2E validation.

**Deliver:** `collections` and `collection_documents` Alembic migrations (same-tenant composite FKs and uniqueness), collection domain/application service and API router, create/get/list/update/archive endpoints, attach/list/detach document endpoints, optional collection IDs on new-document upload, optional external process context, audit events, and authorization predicates shared by collection listing and search.

**Implementation:** bind tenant/owner exclusively from `IdentityContext`; Stage 1 requires private flat collections (`parent_id=NULL`). Validate every requested collection under tenant/owner policy, and validate document-owner/tenant authorization before attach. Use one transaction for new document + memberships + job, and independent small transactions for add/remove. Archive rather than deleting files. Do **not** trigger OCR/re-embedding on membership change. Add `EXISTS`-based query helpers used by both keyword and semantic SQL paths.

**Acceptance:** a user can create a `Building Permit Process` collection and upload three documents into it; one document can also join a second collection without copying bytes/vectors; attach replay is idempotent; new version retains membership; collection search shows only published/authorized document versions; cross-tenant/private-collection IDs fail closed; detaching/archiving never deletes versions or the source binary.

#### DKMS-004 — Durable job queue and worker lifecycle

**Deliver:** PostgreSQL-backed jobs with lease/claim/heartbeat, backoff, terminal failure, reindex endpoint, processing status API and worker metrics. Add a claim fencing token to prevent stale workers from publishing.

**Acceptance:** killing the worker mid-job does not lose work; expired job is reclaimed once; repeated job execution creates no duplicate published chunks; failures are visible in API and logs; transient failures retry within configured policy.

#### DKMS-005 — Extraction and OCR

**Deliver:** parser protocol and Docling adapter for PDF/DOCX; TXT/Markdown adapters; scanned PDF OCR fallback; structured extraction artifact storage; section/page provenance; bounded resource usage and error categories (`UNSUPPORTED_FORMAT`, `ENCRYPTED_DOCUMENT`, `PARSER_TIMEOUT`, `OCR_FAILED`).

**Acceptance:** reference PDFs, scanned PDFs, DOCX and text fixtures produce expected non-empty text; page references are correct when available; unsupported/password-protected inputs fail deterministically; original content remains retrievable on failure.

#### DKMS-006 — Chunking and provenance

**Deliver:** deterministic section-aware chunking, overlap policy, token counters, locators, content hashes, chunk tables and queryable chunk inspection endpoint.

**Acceptance:** source text coverage meets fixture-specific threshold; every returned chunk references its exact version/extraction; no fabricated page numbers; chunks can be re-created deterministically under the same pipeline fingerprint.

#### DKMS-007 — Embedding and vector persistence

**Deliver:** embedding provider, BGE-M3 model revision pin, generation in batches, dimension/NaN checks, `embedding_profiles`, `chunk_embeddings` and optional index migration.

**Acceptance:** document and query vectors have consistent 1024 dimensions; semantic nearest-neighbor tests pass golden queries; embeddings are stored once per chunk/profile; model revision mismatch fails visibly rather than silently mixing vectors.

#### DKMS-008 — Keyword, semantic and hybrid retrieval

**Deliver:** SQL repositories with tenant/document **and authorized collection** access predicates (using `EXISTS` to avoid duplicate chunks), FTS matching, exact identifier/reference matching, pgvector cosine retrieval, RRF fusion, pagination, snippets and version-specific provenance in API responses.

**Acceptance:** an exact permit number or regulation reference is findable; collection-restricted Spanish/English semantic and hybrid test cases find expected passages only from the collection; unauthorized documents do not appear even when semantically closest; new indexed version supersedes old in default search; old version remains available explicitly.

#### DKMS-009 — Index publication and failure recovery

**Deliver:** generation state, atomic `search_version_id` swap, reindex support, reconciliation for orphan blobs/jobs, and failure-injection tests.

**Acceptance:** index failure during v2 ingestion preserves v1 search results; complete v2 publication swaps default search to v2; crash before commit leaves no partial searchable v2; orphan object cleanup never removes referenced originals.

#### DKMS-010 — End-to-end validation and documentation

**Deliver:** integration tests with Testcontainers, example `curl` flows, OpenAPI contract, operations runbook, sample test corpus, simple throughput/latency benchmark and deployment security checklist.

**Acceptance:** CI passes the functional and security gates in §15; README can reproduce creating a collection, uploading/linking documents, indexing, revising, collection-scoped searching and downloading without manually changing DB records.

### 10.4 Stage 1 release demo

1. Start PostgreSQL/pgvector, object store, API and worker. Create a `Building Permit Process` collection.
2. Upload `zoning-regulation.pdf` **into the collection**; receive document ID, collection link, version 1 ID and `QUEUED` state. Upload two additional related documents into the same collection.
3. Poll processing; see `READY`, extraction metadata, chunks and vector profile.
4. Search for exact statute number using keyword mode; retrieve passage with page citation.
5. Search a Spanish paraphrase with semantic mode; retrieve relevant passage.
6. Search the collection with hybrid mode; inspect ranked results. Add a document to a second collection and verify no duplicate vectors or chunks.
7. Upload version 2; verify v1 remains default-searchable while v2 processes.
8. After publication, verify v2 is default-searchable and v1 remains downloadable via its version ID.
9. Force a parsing failure and demonstrate `FAILED` status plus preserved original. Detach a document or archive its collection; verify the original document and versions remain.
10. Change tenant/user header through the trusted test harness and verify no cross-tenant/private-collection/document leakage; also demonstrate production ingress rejects direct spoofing.

---

## 11. Subsequent implementation stages

### Stage 2 — Production-grade platform integration and security

**Goal:** Convert the Stage 1 service into a production integration component while keeping APIs backward compatible.

**Workstreams:**

- **JWT/OIDC:** built-in issuer/JWKS validation; subject/tenant/role mapping; service accounts; scoped access; phased retirement of legacy identity headers.
- **Authorization:** document ACLs, case-level policies, shared tenant collections, explicit owner/admin semantics; policy checks used by collection browsing/mutation, document reads, downloads, search and reindex. Nesting can be enabled only after defining cycle prevention, moving semantics and inherited ACL policy.
- **Kafka/event integration:** transactional outbox, publisher, JSON/Avro schemas, `document.stored.v1`, `document.indexed.v1`, `document.index_failed.v1`, `document.version_created.v1`; consumer deduplication and eventual consistency contracts.
- **Operational readiness:** retention of audit metadata, malware scanning, upload quarantine, rate limits, platform dashboards, backups and restore drills, secrets manager, improved ingestion scalability.
- **Large uploads:** resumable/direct-to-object storage upload protocol with signed limited-lifetime upload URLs and callback verification. Do not enable unrestricted client presigned GET.

**Exit:** enforced JWT mode passes authentication, authorization and audit tests; Kafka outbox replay delivers no lost events; GeoPermit integration test can react to a new indexed document; production network and malware-scan gates are satisfied.

### Stage 3 — Grounded RAG and knowledge assistant

**Goal:** Answer user questions from authorized, versioned sources with reliable citations.

**Features:** `/v1/knowledge/ask` with optional `collection_ids` scope, retriever abstraction, question decomposition (only if measured improvement), reranking, optional conversation session, configurable LLM backend, answer provenance, refusal/abstention, citations and source navigation. Consider Haystack for orchestration if it makes pipeline composition simpler.

**Pipeline:**

A RAG request can supply the same Stage 1 `collection_ids` filter to restrict evidence to a process knowledge set; the collection scope must pass authorization checks and is carried into answer trace metadata.

```mermaid
flowchart LR
    Q[Question + identity] --> ACL[Resolve allowed scope]
    ACL --> SR[Hybrid retrieval]
    SR --> RR[Optional reranker]
    RR --> CTX[Build bounded cited context]
    CTX --> LLM[LLM inference]
    LLM --> CHECK[Validate citations / grounding]
    CHECK --> ANS[Answer + sources + uncertainty]
```

**Controls:** only published authorized versions in context, no tool execution from retrieved document text, prompt-injection tests, factual answer/citation evaluation. The service may produce *evidence* about permits but does not decide approvals.

**Exit:** answers link to exact source versions and page/section; access-isolation tests pass; unsupported claims are reduced to a measured threshold and unanswerable questions are appropriately declined.

### Stage 4 — AI document intelligence and workflow assistants

**Goal:** Transform documents into structured, reviewable data for operational workflows.

**Features:** document type classification and recommended collection association (human-approved); configurable schema-based extraction; field provenance and confidence; OCR-quality review queues; revision/document comparison; duplicate/similarity detection; requirements coverage checks; read-only MCP tools; human-review task integration.

**Proposed agent-facing tools:**

- `search_documents(query, filters, limit)` → authorized ranked passages, including optional collection IDs.
- `get_document(document_id, version_id?)` → permitted metadata/provenance.
- `get_document_chunks(document_id, version_id)` → permitted passages.
- `compare_document_versions(document_id, base_version, target_version)` → structured differences.
- `extract_fields(document_id, version_id, schema_id)` → reviewable extraction result.

**Exit:** reproducible extraction evaluation sets; every extracted value is traceable to source document and location; BPMN actions require explicit Java workflow validation and human approval where appropriate.

### Stage 5 — Geospatial knowledge and reusable platform product

**Goal:** Extend beyond GeoPermit while adding geospatial/legal applicability queries.

**Features:** PostGIS-linked document references, spatial restriction filters, temporal legal validity, regulation effective dates, external knowledge connectors, hierarchical knowledge spaces with validated nested collections, granular sharing, retention/legal hold, multilingual QA evaluations, delegated tenant administration and operational multi-tenancy.

Examples: “Find regulations applying to this parcel as of 2025-06-01”; “Compare the current zoning certificate with the regulation version in force when permit GP-2026-0142 was submitted.” Spatial filters and version/effective-date constraints must be handled with deterministic database predicates before LLM summarization.

**Exit:** geospatial results are reproducible from data predicates; regulatory citations specify effective version/date; policies and tenant isolation remain enforced across all connectors and index backends.

### 11.1 Roadmap summary

| Stage | Minimum outcome | Required dependencies | Notable deferrals |
|---|---|---|---|
| **1 — Core knowledge repository** | Upload, collections, extraction/OCR, versions, indexing, vectors, keyword/semantic/hybrid search | FastAPI, PostgreSQL/pgvector, object storage, local embedding runtime | JWT, Kafka, RAG, advanced ACL |
| **2 — Secure integration** | JWT/OIDC, production ACL, Kafka outbox, hardened ingestion | Identity provider, gateway, Kafka | Autonomous agents |
| **3 — AI Q&A** | RAG with verified citations | LLM runtime, evaluation corpus, read permissions | Business decision automation |
| **4 — AI assistance** | Structured extraction, comparisons, agent tools | Schemas, human review, BPMN bridge | Cross-tenant productization |
| **5 — Broader knowledge platform** | Geospatial/temporal knowledge and enterprise governance | PostGIS, retention/legal policies, connector design | — |

This roadmap is **dependency-ordered rather than calendar-based**. Do not assign deadlines or cost targets without a corpus, team capacity and runtime constraints.

---

## 12. Kafka and GeoPermit integration (Stage 2)

### 12.1 Outbox pattern

When a document action reaches a durable database state, persist both the state update and an event in an `outbox_events` table **in the same PostgreSQL transaction**. A separate publisher reads unsent rows, publishes to Kafka with at-least-once semantics, and marks them sent only after broker acknowledgement. Replays and duplicates must be expected by consumers.

```mermaid
sequenceDiagram
    autonumber
    participant W as DKMS worker
    participant P as PostgreSQL
    participant PUB as Outbox publisher
    participant K as Kafka
    participant GP as GeoPermit consumer
    W->>P: BEGIN: publish index + insert outbox event
    P-->>W: COMMIT
    PUB->>P: Claim unpublished event
    PUB->>K: Produce event keyed by document_id
    K-->>PUB: Broker acknowledgement
    PUB->>P: Mark outbox row sent
    K-->>GP: document.indexed.v1
    GP->>GP: Deduplicate event_id; update permitted workflow projection
```

### 12.2 Suggested event envelope

```json
{
  "event_id": "4f7dedf1-5446-49ea-98d8-55f93387b35a",
  "event_type": "document.indexed.v1",
  "occurred_at": "2026-11-05T15:40:00Z",
  "producer": "dkms",
  "tenant_id": "municipality-01",
  "document_id": "20f12500-3786-4cbd-993d-e910696cfe61",
  "document_version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
  "version_number": 1,
  "index_generation_id": "ff0d3397-a92c-4e64-8da2-0094f34d70e9",
  "correlation_id": "req-8d5f",
  "references": [
    {"type":"PERMIT_CASE", "id":"GP-2026-0142"}
  ]
}
```

- Suggested topic: `dkms.document-events.v1` (event type in envelope), or separate topics by event semantics when consuming patterns justify it.
- Kafka key: `tenant_id + ':' + document_id` to preserve per-document order within a partition; ordering is not guaranteed across topics/partitions.
- Consumers must deduplicate by `event_id`, tolerate reordering, and re-read state from the DKMS API if needed.
- Never place raw document text, file bytes, secrets or sensitive extracted metadata into event bodies.
- DLQ and retry policies should distinguish transient infrastructure errors from permanent authorization or schema errors.
- GeoPermit should trigger BPMN tasks based on its own domain rules. A DKMS `document.indexed.v1` event does not automatically mean the evidence is legally sufficient.

---

## 13. Package/module design

A **single Python repository** with explicit package boundaries and no direct ORM access from controllers or AI adapters:

```text
dkms/
├── pyproject.toml
├── uv.lock
├── Dockerfile
├── compose.yaml
├── alembic.ini
├── migrations/
├── src/dkms/
│   ├── main.py                       # FastAPI app factory
│   ├── config.py                     # Pydantic settings
│   ├── api/
│   │   ├── dependencies.py
│   │   ├── errors.py
│   │   ├── v1/documents.py
│   │   ├── v1/collections.py
│   │   ├── v1/versions.py
│   │   ├── v1/processing.py
│   │   └── v1/search.py
│   ├── domain/
│   │   ├── documents.py              # entities, invariants
│   │   ├── collections.py            # ownership, membership, lifecycle
│   │   ├── identity.py
│   │   ├── jobs.py
│   │   └── search.py
│   ├── application/
│   │   ├── document_service.py
│   │   ├── collection_service.py
│   │   ├── version_service.py
│   │   ├── indexing_service.py
│   │   └── search_service.py
│   ├── ports/
│   │   ├── object_store.py
│   │   ├── parser.py
│   │   ├── chunker.py
│   │   ├── embeddings.py
│   │   ├── auth.py
│   │   └── repositories.py
│   ├── adapters/
│   │   ├── db/{models,repositories,session}.py
│   │   ├── storage/s3.py
│   │   ├── parsing/{docling,text}.py
│   │   ├── indexing/{chunker,postgres_search}.py
│   │   ├── embeddings/bge_m3.py
│   │   └── identity/trusted_headers.py
│   ├── worker/
│   │   ├── main.py
│   │   ├── scheduler.py
│   │   ├── jobs.py
│   │   └── pipeline.py
│   ├── telemetry/
│   └── cli/
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── contract/
│   ├── security/
│   ├── golden_corpus/
│   └── performance/
└── docs/
    ├── api.md
    ├── operations.md
    ├── architecture.md
    └── adr/
```

### 13.1 Main service contracts

```python
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, BinaryIO, Sequence
from uuid import UUID

@dataclass(frozen=True)
class StoredObject:
    key: str
    checksum_sha256: str
    size_bytes: int
    content_type: str

class ObjectStore(Protocol):
    def put_stream(self, key: str, stream: BinaryIO, content_type: str) -> StoredObject: ...
    def open_stream(self, key: str) -> BinaryIO: ...
    def delete(self, key: str) -> None: ...

class DocumentParser(Protocol):
    def parse(self, input_file: Path, mime_type: str) -> list[ExtractedBlock]: ...

class SearchRepository(Protocol):
    def keyword_candidates(self, identity: IdentityContext, query: str, filters: dict, limit: int): ...
    def vector_candidates(self, identity: IdentityContext, embedding: Sequence[float], filters: dict, limit: int): ...

class CollectionRepository(Protocol):
    def get_authorized(self, collection_id: UUID, identity: IdentityContext): ...
    def attach_document(self, collection_id: UUID, document_id: UUID, identity: IdentityContext): ...
    def detach_document(self, collection_id: UUID, document_id: UUID, identity: IdentityContext): ...

class DocumentRepository(Protocol):
    def get_authorized(self, document_id: UUID, identity: IdentityContext): ...
    def create_version_and_job(self, ...): ...
```

`...` indicates contract placeholders, not ready-to-run signatures. Implementation tasks should replace them with typed request/return dataclasses and explicit transaction ownership. **Avoid a generic repository abstraction that obscures transaction boundaries**; use a Unit of Work in application services when state must be committed atomically.

### 13.2 Synchrony and process separation

- HTTP endpoints do **not** perform document extraction or embed full files synchronously.
- The worker performs CPU-heavy parsing/OCR and embedding in dedicated processes; cap parallelism and set memory limits.
- Query embedding may be synchronous, bounded and cached by normalized query/model revision/tenant policy, but **never** reuse a cache across incompatible model versions or leak tenant-specific search results.
- API startup should not require downloading large model weights from the internet; provision artifacts during deployment or in a controlled image/cache.
- Prefer synchronous psycopg/SQLAlchemy transactions where they simplify correctness; FastAPI's async support does not make CPU-bound OCR nonblocking. If async is adopted, never share sessions across concurrent tasks.

---

## 14. Operational and deployment design

### 14.1 Local environment

Required container roles: `dkms-api`, `dkms-worker`, `postgres` (with `vector` extension installed), `object-store` (S3-compatible test implementation), and optionally `embedding-runtime` when not loading a model in the API/worker. Compose must use health checks and a private internal network.

An OpenAPI UI is acceptable in local/dev mode; in production, restrict interactive docs according to organization policy.

### 14.2 Production profile

- API and worker deployed separately in a private namespace, with independent autoscaling.
- Managed PostgreSQL and object storage, backup encryption, controlled IAM and separate connection pools.
- No persistent documents on Kubernetes ephemeral volumes; temporary OCR files mounted on bounded scratch storage and deleted after processing.
- Kubernetes resource requests/limits sized from corpus and OCR benchmarks, not guesses. Avoid excessive worker concurrency; heavy PDF parsing can consume significant memory.
- Readiness checks verify essential dependencies; liveness checks should not restart healthy processes because a downstream model is temporarily unavailable.
- Keep worker retries bounded; provide operator reindex controls and dead-job dashboards.
- GPU optional. Start with CPU support, measure latency and throughput, add GPUs only when justified by batch volume and embedding/OCR demand.

### 14.3 Observability

**Structured logs:** `timestamp`, `level`, `service`, `instance`, `request_id`, `trace_id`, `tenant_id` (appropriately minimized), `document_id`, `version_id`, `job_id`, `stage`, `duration_ms`, `outcome`, `error_code`. Do not log file contents, raw embeddings, secrets, or potentially sensitive user queries by default.

**Metrics:**

- API throughput, 4xx/5xx rates, p50/p95/p99 latency by endpoint.
- Upload bytes, upload failures, object-store read/write latency.
- Processing queue depth, oldest pending job age, retries, dead jobs, leased-worker expirations.
- Extraction pages per second, OCR fallback rate, OCR failure rate, parser time per document/page.
- Chunk count per file, embedding batch time, model inference errors, indexing duration, reindex backlog.
- FTS, vector and hybrid search p95; recall@K on curated evaluation corpus.
- Indexed-version lag (`current_version_id != search_version_id` age), DB connections, HNSW index size and vacuum health.

**Tracing:** end-to-end trace and request ID from GeoPermit through REST and job processing; jobs store parent correlation ID since background traces outlive the original HTTP request.

### 14.4 Backups and disaster recovery

- **PostgreSQL:** PITR or scheduled physical backups plus tested restoration; schema migrations are versioned.
- **Object storage:** bucket versioning/replication where supported, server-side encryption, lifecycle rules consistent with retention policy; restoring metadata without matching objects is incomplete.
- **Models/config:** archive pinned model artifacts, tokenizer files and pipeline fingerprints; restored indexes must be reproducible.
- **Rebuild:** recovery command can reindex from source originals and extraction artifacts. Reindexing must not overwrite the audit trail.
- Set RPO/RTO with the business owner. Suggested initial *planning targets* for pilot environments are RPO <= 24 hours, RTO <= 8 hours, subject to tests; do not claim these as achieved service guarantees.

### 14.5 Capacity and sizing methodology

Define these variables from a representative corpus before committing infrastructure:

- `D`: number of logical documents; `V`: mean revisions/document.
- `C`: mean chunks/version; `E`: embedding dimensions; `b`: bytes per float value.
- Raw dense-vector payload is approximately `D * V * C * E * b` before PostgreSQL row/index overhead. For 1,024-dimensional float32 vectors, `E*b = 4096 bytes` per chunk.
- At 100,000 indexed versions and 20 chunks/version, **2 million embeddings require ~8.2 GB of raw float32 vector values**, *excluding* chunk text, tuple overhead, WAL, replicas and HNSW index overhead. This is an illustrative capacity scenario, not a sizing recommendation.
- OCR CPU/memory throughput, average page count, PDF complexity and multilingual query performance often dominate before vector storage does.

### 14.6 Indicative service objectives (unvalidated targets)

| Metric | Stage 1 pilot target | Measurement |
|---|---|---|
| Metadata GET p95 | < 300 ms | Warm service, agreed test load |
| Hybrid search p95 | < 1.5 s | Corpus-specific, including query embedding |
| Async ingestion acceptance | < 2 s for small files excluding file-transfer time | API timing |
| Index success | >= 99% of supported clean test corpus | Excluding known invalid/encrypted files |
| Tenant-private data leakage | 0 confirmed | Automated adversarial tests |
| Search recall | Recall@10 >= 0.80 on labeled pilot corpus | Human-labeled Spanish/English queries |
| Provenance coverage | 100% searchable chunks carry version and locator | Integration tests |

Targets are **design hypotheses**. They must be revised after tests on the actual document distribution and infrastructure.

---

## 15. Testing, evaluation and release criteria

### 15.1 Test pyramid

**Unit tests:** document version invariants, collection lifecycle and membership rules, metadata validation, auth predicate composition, idempotency-key behavior, normalizer, chunk determinism, RRF scoring, status transitions, retention of old search pointers.

**Integration tests:** PostgreSQL/pgvector migrations, collection composite FKs and multi-collection deduplication, SQL filters, object-store upload/download, Docling fixture extraction, embedding dimensions, job leases/fencing, concurrency and index publication.

**Contract tests:** OpenAPI response compatibility, GeoPermit client assumptions, errors and pagination, content-type correctness; Stage 2 Kafka event schema compatibility.

**End-to-end tests:** create collection → upload/link multiple documents → process → collection-scoped search → version → search swap → unlink without deleting document → historical download. Test across API/worker restart and model/runtime outage.

**Security tests:** direct-ingress denial; header spoofing through upstream; missing/invalid headers; collection ownership/tenant isolation and unauthorized association attempts; owner/tenant isolation on all endpoints; search result count/snippet leakage; query-input injection; parser path traversal/SSRF/file-bomb protections; eventual RAG prompt injection.

### 15.2 Golden evaluation corpus

Prepare a repository-managed **synthetic/non-sensitive** corpus containing:

- Spanish and English regulations, legal clauses, and administrative forms.
- Searchable text PDFs and scanned PDFs of varied image quality.
- DOCX with headings, tables, footnotes and mixed languages.
- Duplicate/near-duplicate documents and two versions with changes to a critical clause.
- Long documents (>100 pages), empty/corrupt/password-protected inputs.
- Files with repeated headers/footers, non-ASCII names, and deliberately misleading embedded instructions.
- Tenant A and Tenant B copies with similar content to test access isolation.
- Two business-process collections in one tenant with overlapping document membership, a document in no collections, and a private document owned by a different user to test scoped retrieval.

Annotate expected key passages, pages, references, revision behavior and “no answer” examples. Track `Recall@5`, `Recall@10`, `MRR@10`, exact-id retrieval accuracy, citation location correctness and indexing success. Stage 3 adds answer correctness, groundedness, citation precision, abstention and prompt-injection resilience.

### 15.3 Mandatory Stage 1 acceptance matrix

| Requirement | Test | Release gate |
|---|---|---|
| Stored original | SHA-256 match after download | Pass |
| Immutable revisions | Compare bytes/hash of old version after new upload | Pass |
| Collections and memberships | Create/rename/archive collection, attach/detach docs, same document in two collections | No duplicated original, version or vector |
| Collection-scoped search | Filter keyword/semantic/hybrid modes; one document in two collections | Only authorized matching documents, no duplicate chunks |
| Collection identity security | Cross-tenant IDs, another owner's private collection/document | 404 or denied; zero unauthorized information |
| Collection version stability | Update document version while linked to multiple collections | Same membership, search pointer publication correct |
| Collection archive semantics | Archive collection, search old ID and access document directly | Archived collection unavailable in default scope; document unaffected |
| Concurrent revisions | Parallel revision uploads with expected version | No silent overwrite |
| OCR and extraction | Text PDF, scan, DOCX, TXT, MD fixtures | Expected text/provenance |
| Index/vector persistence | Count, model profile and vector dimensionality | Consistent |
| Keyword search | Exact legal reference and document ID | Expected top results |
| Semantic search | Labeled paraphrase corpus | Meets agreed recall gate |
| Hybrid search | Fused results and duplicate handling | Deterministic per configuration |
| Default version search | Upload v2 while v1 published; induce failure | v1 remains searchable until v2 ready |
| Private cross-tenant search | Query from unrelated identity | Zero unauthorized results |
| Worker recovery | Kill during OCR/embedding/publication | Eventually succeeds or fails visibly |
| Operational reproducibility | Fresh Compose environment from README | No manual database edits |
| API contract | OpenAPI snapshot test | No unintended breaking change |

### 15.4 Quality/security gates before real production data

**No real operational/government documents** until: gateway strips spoofable headers; direct DKMS access is blocked; TLS and encrypted object storage are enabled; upload scanning/quarantine is operational; secrets are not exposed; tenant/owner/collection isolation tests pass; backup/restore is demonstrated; audit logging and incident runbooks exist; and document retention expectations are documented.

Because JWT is deferred, **Stage 1 should be treated as internal pilot/restricted production integration only**, not a public self-service DMS. Stage 2 is the expected release milestone for open access through user-facing channels.

---

## 16. Risks, trade-offs and mitigations

| Risk | Severity | Mitigation |
|---|---|---|
| Header identity spoofing or over-trust | Critical | Private ingress, stripping/reissuing headers, service authentication, JWT in Stage 2 |
| Tenant/owner leakage in vector search | Critical | Centralized SQL authorization predicate; negative security tests; no unfiltered fallback |
| Parser/OCR on malicious documents | High | File validation, scanner/quarantine, sandbox/limits, patching, restricted egress |
| Incorrect legal citations | High | Persist source/version/location; do not hallucinate pages; no decision automation |
| Version race or partial indexing | High | Row locks, immutable originals, generations, fencing, atomic publication pointer |
| Model drift and mixed vector dimensions | High | Immutable embedding profile, pinned model revision, dual-index migrations |
| Search quality on legal IDs | Medium | Exact/keyword branch alongside semantics; domain evaluation corpus |
| PostgreSQL connection/resource pressure | Medium | Separate connection pools, `pgBouncer` if needed, query tuning and measured worker concurrency |
| PostgreSQL growing with embeddings | Medium | Capacity model, index planning, partition by tenant/volume, alternative vector store when justified |
| Expensive OCR/model startup | Medium | Warm worker, controlled model cache, batch processing and CPU/GPU profiling |
| Vendor/model license or data residency | Medium | Review model licenses, use local inference, avoid unapproved external upload |
| Distributed metadata/blob consistency | Medium | Sweeper, reconciliation, idempotency, integrity checks and backups |
| Overbuilding full ECM features | Medium | Implement only flat Stage 1 collections; defer nested folder trees, workflow editors, retention, signing, collaboration |
| Collection membership leaks or accidental document deletion | High | Composite tenant FKs, intersect collection/document authorization, archival not cascading delete, security regression tests |

### 16.1 Revisit decisions when these thresholds appear

- Consider dedicated vector search when candidate recall/latency or maintenance cost becomes unacceptable with filtered pgvector queries.
- Consider Kafka-backed processing when throughput, cross-service event consumers, or delayed workflows justify operational overhead. Maintain job/idempotency invariants even then.
- Consider external OCR/VLM when scanned diagrams, forms, handwriting or tables fail benchmark quality; mark source confidence and human review requirements.
- Consider an ECM platform only when legal records-management, complex document lifecycles or collaborative editing become major product requirements.
- Consider independent embedding inference deployment when workers/API cannot share a warm model economically.

---

## 17. Architecture decision records (ADRs)

**ADR-001 — Python FastAPI as primary service:** accepted provisionally. Python offers direct access to parsing, embedding and RAG ecosystems. Java stays GeoPermit's business/workflow core.

**ADR-002 — PostgreSQL + pgvector rather than dedicated vector database:** accepted for first release. One persistence/backup domain and predictable query-level authorization; revisit after corpus benchmarks.

**ADR-003 — Immutable originals and derived indexes:** accepted. Document versions are permanent logical records; extraction, chunks, and vectors are rebuildable generations.

**ADR-004 — Separate API and worker processes from one codebase:** accepted. Keeps OCR and embedding outside request-serving processes without proliferating services.

**ADR-005 — Trusted identity headers initially, JWT later:** accepted with deployment restrictions. It is **not** an authentication design for arbitrary public clients. JWT/OIDC planned in Stage 2.

**ADR-006 — Database job queue before Kafka:** accepted. Simplifies MVP operational dependencies while preserving a transactional publication boundary and event evolution path.

**ADR-007 — Multilingual dense embeddings and hybrid retrieval:** accepted provisionally. Exact/lexical search is essential for legal identifiers; BGE-M3 requires corpus-specific benchmarking.

**ADR-008 — No LLM in the minimum document search release:** accepted. RAG enters only after retrieval quality, source provenance and authorization are stable.

**ADR-009 — External business references instead of cross-database joins:** accepted. Keep GeoPermit process/data models outside DKMS.

**ADR-010 — First-class flat collections in Stage 1:** accepted. A many-to-many relationship organizes logical documents for user/business-process knowledge without duplicating immutable binary versions or embeddings. Owner-only collections; search filters enforce both collection and document authorization; nested folder hierarchies and collaboration come later.

---

## 18. Open questions for implementation kickoff

These do not block the initial architecture, but should be resolved before final production launch:

1. **Tenancy and sharing:** single municipality or multiple organizations? Is visibility always case-scoped, or is tenant-wide reading allowed for shared regulations?
2. **Operational data classes:** which uploaded files contain regulated personal or sensitive data, and what retention/disposition laws apply?
3. **Source formats:** proportion of scanned PDFs, handwritten forms, spreadsheets, plans and large CAD/geospatial files?
4. **Storage platform:** AWS S3-compatible, Azure Blob or an existing internal object store? Is data residency constrained by jurisdiction?
5. **OCR/embedding hardware:** CPU-only first release or existing GPU capacity? Supported language mixture and maximum PDF complexity?
6. **Expected volume:** documents/day, average pages, search QPS, active tenants, current/retained revision ratio?
7. **Identity and case policy:** which upstream component owns authenticated user/tenant mapping, and which authorization service resolves who can view a case?
8. **Document UI and collection UX:** will GeoPermit provide browsing/upload/viewing and collection management UI, or should DKMS eventually ship a generic portal? Are future nested folders or shared collections actually necessary?
9. **AI providers:** are local models required, or may selected queries go to approved hosted providers in later stages?
10. **Regulatory time:** do policy documents require separate `valid_from`/`valid_to` effective dates and supersession relationships (recommended for legal content)?

**Default answers for Stage 1:** private tenant scope, owner-only documents and flat owner-only collections by default; no public DKMS UI; managed Postgres and private object storage; PDF/DOCX/TXT/MD, local embeddings, no hosted LLM calls, no irreversible deletion.

---

## 19. References and version-review sources

These links are architecture research inputs. Validate deployment-specific compatibility, licenses and release versions before locking dependencies.

1. **FastAPI** — documentation and release notes: https://fastapi.tiangolo.com/ and https://fastapi.tiangolo.com/release-notes/
2. **SQLAlchemy** — 2.0 and 2.1 documentation: https://docs.sqlalchemy.org/en/20/ and https://docs.sqlalchemy.org/en/21/
3. **Docling** — structured document processing, OCR, formats and licenses: https://github.com/docling-project/docling
4. **pgvector** — vector distance, HNSW, filtered ANN recall and iterative scans: https://github.com/pgvector/pgvector
5. **BAAI/bge-m3** — multilingual model card; 1,024 dimensions: https://huggingface.co/BAAI/bge-m3
6. **PostgreSQL full-text search** — https://www.postgresql.org/docs/current/textsearch.html
7. **Haystack** — optional future RAG pipeline framework: https://docs.haystack.deepset.ai/
8. **Confluent Kafka Python client** — Stage 2 producer/consumer design: https://docs.confluent.io/kafka-clients/python/current/overview.html
9. **OWASP RAG Security Cheat Sheet** — poisoning, permissions and prompt-injection mitigations: https://cheatsheetseries.owasp.org/cheatsheets/RAG_Security_Cheat_Sheet.html
10. **OWASP LLM Prompt Injection** — https://genai.owasp.org/llmrisk/llm01-prompt-injection/
11. **RFC 9457 — Problem Details for HTTP APIs** — https://www.rfc-editor.org/rfc/rfc9457
12. **RFC 7519 — JSON Web Token (JWT)** — https://www.rfc-editor.org/rfc/rfc7519

---

## 20. Recommended immediate next actions

1. Ratify the Stage 1 service boundary, including flat business-process collections, and select initial deployment object storage and sample document corpus.
2. Implement **DKMS-001 through DKMS-004**, including **DKMS-003A**: environment, trusted identity, immutable versions, first-class collections and job queue.
3. Implement **DKMS-005 through DKMS-009**: extraction, OCR, provenance, embeddings, hybrid search and atomic search publication.
4. Complete **DKMS-010**: integration/security benchmarks and a reproducible end-to-end collections-and-search demo.
5. Only after the first release is validated, begin the Stage 2 JWT/OIDC and Kafka integration plan.

**Definition of Stage 1 success:** GeoPermit can create a business-process collection, associate and upload several documents, revise any document independently, search the authorized collection by keywords and meaning, inspect precise source citations, recover from failed processing, and never inadvertently retrieve another user's or tenant's private content. The AI knowledge layer is valuable before adding an LLM.

---

*End of document — DKMS-TDD-001 v0.2.0.*
