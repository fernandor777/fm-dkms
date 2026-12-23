# AI-Native Document & Knowledge Management Service (DKMS)

## Technical Design and Phased Implementation Plan

**Project:** GeoPermit / reusable knowledge platform\
**Document ID:** `DKMS-TDD-001`\
**Version:** `0.4.0` — as-built update and pilot readiness\
**Date:** 2026-12-22\
**Status:** Stage 1 and Stage 1.1 implemented, **not released for real data**; Stage 1.2 and Stages 2–5 proposed\
**Primary language:** Python 3.12\
**Audience:** Backend, AI/ML, platform, security, and GeoPermit workflow engineers

> **Key scope constraint:** Stage 1 must deliver a working document service with upload, immutable versions, first-class document collections, text/OCR extraction, chunking, vectorization, indexing, and authorized search. User identity is supplied by trusted upstream HTTP headers at first. JWT/OIDC, advanced permissions, Kafka integration, and LLM-powered RAG are later stages. Header authentication is **not** safe on an internet-exposed endpoint without a trusted proxy that strips and reissues identity headers.
> 
> **v0.4.0 status note:** Stage 1 and Stage 1.1 are **implemented**. §1–§9 and §13 now describe the system **as built**; where it differs from the v0.3.0 design, the text follows the code and cites the decision record. The **\[Stage 1.1\]** marks show what that stage added. §10 and the Stage 1.1 work packages in §11 are kept as the historical plan. This version adds **Stage 1.2 — pilot readiness** (§11), because the v0.3.0 next actions allowed pilot data before the §15.4 gates could be met. ADR numbers in this document are those of `docs/adr/` (§17).

### Document revision history

| Version | Date | Change |
| --- | --- | --- |
| 0.1.0 | 2026-11-05 | Initial Python DKMS technical architecture and staged plan |
| 0.2.0 | 2026-11-05 | Added first-class collections for business-process document groups to Stage 1, including persistence, APIs, search, identity policy, work package, tests, and future nested-folder strategy |
| 0.3.0 | **2026-11-09** | Stage 1 marked as implemented. Added **Stage 1.1 — Stage 1 hardening** with six priority fixes: (1) tenant-level visibility for documents and collections; (2) `index_generations` and `idempotency_keys` tables plus a job fencing column; (3) bounded retries for crash-looping (poison) jobs and an insert-first idempotency protocol; (4) Spanish/English full-text search with `unaccent` and a dedicated identifier search branch; (5) version-currency flags in search results plus legal-validity metadata; (6) erasure readiness. Added the data-erasure/purge design (§5.5), implemented in Stage 2. Amended Stage 2 (ACLs on top of tenant visibility, purge, `document.purged.v1`), Stage 3 (stale-source handling in RAG) and Stage 5 (temporal queries over Stage 1.1 validity fields). Added ADR-011 to ADR-014, risks, tests and the Stage 1.1 acceptance matrix |
| **0.4.0** | **2026-12-22** | Stage 1.1 marked as implemented. Contracts updated to the as-built system (generations, upload operations, job release and backoff, error codes, storage layout, settings, lexical refresh). Added Stage 1.2 (pilot readiness) and split Stage 2 into 2a–2d. Replaced the design-local ADR list, whose numbers clashed with `docs/adr/`. ADR numbers in the 0.3.0 row above are the old local ones |

---

## 1. Executive summary

Build a **Python-first, AI-native Document & Knowledge Management Service** that is the system of record for document identities, binary revisions, metadata, extraction provenance, and searchable knowledge. It runs independently of GeoPermit's Java business and BPMN orchestration but offers stable REST contracts and eventually Kafka events and read-only agent tools.

The recommended first deployment is deliberately small:

- **One FastAPI application** for documents, collections, and search APIs.
- **One Python worker process** (same codebase) for OCR, extraction, chunking, embeddings, and index publication.
- **One PostgreSQL database** with `pgvector` and full-text search.
- **One S3-compatible object storage bucket** (or Azure Blob behind an adapter) for original binaries and derived structured artifacts.
- **One locally hosted multilingual embedding model**, initially `BAAI/bge-m3` (1,024-dimensional dense vectors), served to both the worker and the search side by one internal `embedder` service (ADR-019). An in-process adapter remains for the ML tests and evaluation.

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
| --- | --- | --- | --- |
| Service structure | FastAPI modular monolith + worker | Lower development and deployment complexity | Split services when independent scaling becomes necessary |
| Relational store | PostgreSQL 16+ | Transactional metadata, jobs, FTS | Managed Postgres; newer major versions after validation |
| Semantic index | `pgvector` inside PostgreSQL | Minimize components | Qdrant/OpenSearch for scale or advanced retrieval needs |
| Binary storage | S3 API adapter | Portable immutable objects | Azure Blob native adapter |
| Parser | Docling, with plain-text fallback | Structured PDF/Office parsing and OCR | Tika, unstructured, specialist OCR for difficult formats |
| Embeddings | Local BGE-M3, 1024 dimensions | Multilingual Spanish/English retrieval, data control | Configurable hosted API / smaller model if latency or cost demands |
| Search | Exact/keyword + vector, reciprocal-rank fusion | Handles IDs, legal citations, and semantic meaning | Rerank and query rewriting later |
| Lexical analysis **\[Stage 1.1\]** | `unaccent` + language-specific (`spanish`/`english`) tsvector **and** an accent-folded `simple` tsvector, plus a normalized-identifier table | Spanish queries are often typed without accents; legal/permit/cadastral IDs must not be broken up by the text-search parser | BGE-M3 sparse weights or BM25 extension after benchmark |
| Background work | PostgreSQL durable job table | Avoid another broker in Stage 1 | Kafka consumers and outbox in Stage 2 |
| Identity Stage 1 | Trusted identity headers | GeoPermit integration simplicity | JWT/OIDC validation in Stage 2 |
| Document organization | Flat, tenant-scoped collections with many-to-many document membership | Group business-process knowledge without duplicated files or vectors | Nested folders, sharing policies and membership inheritance after Stage 1 |
| Visibility **\[Stage 1.1\]** | `PRIVATE` (default) or `TENANT` on documents and on collections | Process knowledge and regulations are shared by nature; owner-only collections can't serve a department | Case/role ACLs in Stage 2 replace the predicate, not the contract |
| Legal validity **\[Stage 1.1\]** | `valid_from`/`valid_to` on the document plus typed `document_relations` (`SUPERSEDES`, `AMENDS`, `REPEALS`) | Distinguishes a *file revision* from a *legal amendment*; cheap to capture now, expensive to retrofit | Version-level effective dates and as-of queries in Stage 5 |
| Erasure | Designed in v0.3.0 (§5.5); Stage 1.1 guarantees erasure stays possible; purge built in Stage 2 | GDPR and records-retention law; derived artifacts (chunks/vectors/logs) hold personal data | Crypto-shredding if backups cannot be purged selectively |
| RAG / agents | Out of Stage 1 | Focus on provenance and retrieval quality | Stage 3 onward |

### 1.3 Scope: Stage 1 versus later

**Stage 1 includes**: ingest PDF/DOCX/TXT/Markdown, basic scanned-PDF OCR, filename/MIME/hash validation, tenant-scoped metadata, immutable document versions, first-class flat collections (create/list/update/delete, document association, optional business-process reference, collection-filtered search), object storage, extraction, page/section-aware chunking, multilingual dense embedding, PostgreSQL FTS, hybrid and semantic search, search results with document/page/version provenance, processing status, retries, basic audit, trusted user-header identity, tests, Docker Compose.

**Stage 1.1 added** (hardening of Stage 1, see §11): `PRIVATE`/`TENANT` visibility for documents and collections; `index_generations`, upload reservations with a replay window, and a job fencing column; crash-loop dead-lettering and insert-first idempotency; accent-insensitive Spanish/English FTS and identifier search; version-currency and legal-validity fields in search results; validity metadata and document relations; an erasure-readiness audit and its guardrails.

**Stage 1.2 adds** (proposed, see §11): what §15.4 requires before real documents may be loaded. It adds no product features.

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
| --- | --- | --- | --- |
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
- Stage 1 collections are flat (no subfolders); a document may belong to many collections. Collections are private by default and do not grant access to their documents. **\[Stage 1.1\]** Documents and collections may be marked `TENANT`-visible (readable by every authenticated user of the same tenant). A `TENANT` collection still never grants access to a `PRIVATE` document inside it.
- Uploaded files are mostly PDF, Office, Markdown, and text; Spanish and English are primary languages.
- Initial storage is object storage (preferred over writing production files to a container filesystem).
- GeoPermit and DKMS may share a managed PostgreSQL *server* but SHOULD use separate databases/roles/migration ownership. Workloads should be capacity-tested independently.
- No regulatory retention requirements have been formally specified. Do **not** implement irreversible deletion or legal-preservation claims until policies are approved. However, uploaded permit material contains **personal data** (GDPR, and in Spanish public administration also the ENS and archival/retention rules). The purge path is therefore **designed now** (§5.5). Stage 1.1 makes sure nothing in the as-built system makes it impossible, and Stage 2 implements it behind legal approval.
- **Terminology \[Stage 1.1\]:** a DKMS *version* is a **file revision** (a new upload). The legal effect of an instrument (entry into force, amendment, repeal) is captured separately by validity fields and `document_relations`; it is never inferred from version numbers.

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
    EMBQ --> MODEL[Embedder service: BGE-M3]
    EMB --> MODEL
```

Collections are database-level groupings of documents; changes in membership do **not** trigger OCR, vectorization, or new document versions. `MODEL` is the `embedder` service (ADR-019): a restricted internal endpoint that the API and the worker call, scaled independently of both. Its backend is chosen by `DKMS_EMBEDDER_BACKEND`. It must be pinned to an explicit model version and embedding dimension.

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

**\[Stage 1.1\] No silent staleness:** whenever `search_version_id <> current_version_id`, either because v2 is still processing or because v2 failed, every search hit from that document carries `is_latest_version: false`, the `current_version_number`, and the processing state of the newer revision (§6.5). For legal and regulatory content, citing an older revision is acceptable only when it is visibly labelled as older.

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
- **\[Stage 1.1\]** A collection is `PRIVATE` (owner and admin only) or `TENANT` (visible and searchable by every user of the tenant; only the owner or an admin may modify it). For example, a shared "Building Permit Process" collection holding `TENANT`-visible regulations becomes usable by the whole department.
- Stage 1 supports **flat collections**. A nullable `parent_id` may be reserved for future nesting but all Stage 1 writes must set it to `NULL`; server-enforced hierarchy validation precedes enabling nesting.
- Deleting a collection removes its associations and auditably retires the collection, **not** its documents, binary versions or indexes. No hard delete is exposed in the MVP.

---

## 4. Technology baseline

### 4.1 Runtime and libraries

| Layer | Proposed baseline | Notes |
| --- | --- | --- |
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

Settings are read from `DKMS_`-prefixed environment variables. `docs/environment.md` and `.env.example` are the reference; the main ones are:

| Variable | Default / purpose |
| --- | --- |
| `DKMS_DATABASE_URL` | PostgreSQL DSN (secret-managed) |
| `DKMS_S3_ENDPOINT_URL`, `DKMS_S3_BUCKET`, `DKMS_S3_REGION` | S3-compatible object storage |
| `DKMS_AUTH_MODE` | `trusted_headers` (the only value) |
| `DKMS_MAX_UPLOAD_BYTES` | 25 MiB |
| `DKMS_EMBEDDING_MODEL_ID`, `DKMS_EMBEDDING_MODEL_REVISION` | `BAAI/bge-m3`, frozen commit |
| `DKMS_EMBEDDING_BACKEND` | `bge_m3` (in process, the default), `http` (embedder service, used by Compose), `fake` (not in production) |
| `DKMS_EMBEDDING_SERVICE_URL`, `DKMS_EMBEDDING_SERVICE_DOCUMENT_URL` | Embedder address; the optional second one is for documents |
| `DKMS_EMBEDDING_SERVICE_TOKEN` | Shared token of the embedder (secret-managed); required in production |
| `DKMS_EMBEDDING_REQUEST_TIMEOUT_SECONDS` | 120 per document batch; must be less than the lease |
| `DKMS_EMBEDDER_BACKEND` | What the service runs; `bge_m3` by default |
| `DKMS_EMBEDDER_DOCUMENT_BATCH_SIZE` | Chunks per model call, 1 by default |
| `DKMS_WORKER_LEASE_SECONDS`, `DKMS_WORKER_MAX_ATTEMPTS` | 300, 5 |
| `DKMS_PARSER_TIMEOUT_SECONDS` | 240; must be less than the lease |
| `DKMS_IDEMPOTENCY_TTL_HOURS` | 48; replay window of an `Idempotency-Key` |
| `DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`, `DKMS_TENANT_SHARING_ROLES` | `false`, `DKMS_ADMIN` |
| `DKMS_IDENTIFIER_PATTERNS` | Enabled identifier kinds; one set per deployment. API and worker must match |
| `DKMS_TENANT_TIMEZONE` | `UTC`; one time zone per deployment, used for validity status |
| `DKMS_SEARCH_IDENTIFIER_WEIGHT` | 2.0 |

Not configurable: chunking (maximum 512 tokens, overlap 64), the upload reservation lease (15 minutes), the retry delays (§8.2), the default visibility (always `PRIVATE`) and the text-search configurations. Trusted-proxy address ranges are not checked by the application.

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
    DOCUMENT ||--o{ DOCUMENT_RELATION : relates_to
    DOCUMENT_VERSION ||--o{ EXTRACTION : processed_as
    DOCUMENT_VERSION ||--o{ PROCESSING_JOB : indexed_by
    DOCUMENT_VERSION ||--o{ INDEX_GENERATION : published_as
    EXTRACTION ||--o{ INDEX_GENERATION : feeds
    INDEX_GENERATION ||--o{ CHUNK : owns
    INDEX_GENERATION ||--o{ GENERATION_EMBEDDING_STATUS : covered_by
    EMBEDDING_PROFILE ||--o{ GENERATION_EMBEDDING_STATUS : tracks
    CHUNK ||--o{ CHUNK_EMBEDDING : vectorized_as
    CHUNK ||--o{ CHUNK_IDENTIFIER : mentions
    EMBEDDING_PROFILE ||--o{ CHUNK_EMBEDDING : configures
    COLLECTION {
      uuid id PK
      text tenant_id
      text owner_user_id
      text name
      text description
      text visibility "PRIVATE|TENANT (1.1)"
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
      text visibility "PRIVATE|TENANT (1.1)"
      date valid_from "1.1"
      date valid_to "1.1"
      jsonb metadata
      uuid current_version_id
      uuid search_version_id
      timestamptz created_at
    }
    DOCUMENT_RELATION {
      text tenant_id PK
      uuid source_document_id PK,FK
      uuid target_document_id PK,FK
      text relation_type PK
      date effective_date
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
      uuid active_index_generation_id FK "1.1"
    }
    INDEX_GENERATION {
      uuid id PK
      uuid document_version_id FK
      uuid extraction_id FK
      text pipeline_fingerprint
      text status "BUILDING|READY|FAILED"
      text lexical_fingerprint
    }
    GENERATION_EMBEDDING_STATUS {
      uuid index_generation_id PK,FK
      uuid embedding_profile_id PK,FK
      text state
      int embedding_count
    }
    CHUNK_IDENTIFIER {
      uuid chunk_id PK,FK
      text identifier_norm PK
      text identifier_kind
      text tenant_id
    }
    UPLOAD_OPERATION {
      uuid id PK
      text tenant_id
      text actor_user_id
      text endpoint_scope
      text idempotency_key
      int key_epoch
      text request_hash
      text status
      timestamptz lease_until
      timestamptz expires_at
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
      uuid index_generation_id FK "1.1"
      uuid document_version_id FK
      int ordinal
      text content
      int page_start
      int page_end
      tsvector search_vector "lang config, 1.1"
      tsvector search_vector_simple "1.1"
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
      text kind
      text pipeline_fingerprint
      text status
      int attempts
      int max_attempts
      bigint claim_generation "fencing, 1.1"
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

**ERD notation:** attributes omit some operational columns for readability. Items labelled `1.1` are added by Stage 1.1. The chunk text column is named `content` everywhere; v0.2.0's ERD called it `text_content`, which was an inconsistency. All records carrying `document_id` or `document_version_id` are effectively tenant-scoped through joins; any denormalized tenant columns must be populated and validated server-side.

### 5.2 Core tables and constraints

#### `collections` (Stage 1)

- `id UUID PK`, `tenant_id TEXT NOT NULL`, `owner_user_id TEXT NOT NULL`, `name TEXT NOT NULL`, `description TEXT`, `visibility TEXT NOT NULL DEFAULT 'PRIVATE'`, `created_at`, `updated_at`, `created_by`, `row_revision BIGINT`.
- `context_type TEXT NULL`, `context_id TEXT NULL`, `context_system TEXT NULL` provide an optional typed external process/case context (e.g. `PROCESS_DEFINITION` / `BUILDING_PERMIT` / `GEOPERMIT`). Require type and ID together; these are **descriptive** fields, not authorization grants.
- `parent_id UUID NULL` is **reserved** for future nested folders. All Stage 1 application writes and DB constraints require `parent_id IS NULL`; do not allow a client to create unsupported partial hierarchies.
- `lifecycle_status` (`ACTIVE`, `ARCHIVED`); archive rather than irrevocably delete through Stage 1 APIs. Names need not be globally unique; optionally enforce case-insensitive uniqueness per owner if the UX requires it.
- Indexes `(tenant_id, owner_user_id, lifecycle_status, created_at DESC)` and `(tenant_id, context_type, context_id)` for lookup. Add `UNIQUE (tenant_id, id)` to support composite tenant-safe foreign keys.
- Collection access: owner or trusted tenant administrator can modify and inspect. Stage 1 `PRIVATE` is mandatory on creation. **\[Stage 1.1\]** `visibility IN ('PRIVATE','TENANT')`. A `TENANT` collection can be listed, read and used as a search scope by any user of the tenant, but only the owner or an admin may rename, archive, or change its membership or visibility. Finer sharing (groups, roles, cases) is Stage 2. A collection can never give access to an otherwise private document.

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

**\[Stage 1.1\]** The `visibility = 'PRIVATE'` check above is the as-built Stage 1 constraint. Stage 1.1 migration DKMS-011 replaces it with `CHECK (visibility IN ('PRIVATE','TENANT'))`; see §11, Stage 1.1.

The application handles archival; no automatic deletion/cascade of document content is allowed. When Stage 2 introduces finer-grained sharing or Stage 5 introduces hierarchy, change the Stage 1 `visibility`/`parent_id` check constraints in explicit versioned migrations together with the new authorization and cycle-prevention logic.

#### `documents`

- `id UUID PK`, `tenant_id TEXT NOT NULL`, `owner_user_id TEXT NOT NULL`.
- `title TEXT NOT NULL`, `description TEXT`, `doc_type TEXT`, `language TEXT`, `metadata JSONB NOT NULL DEFAULT '{}'`.
- `current_version_id UUID NULL`, `search_version_id UUID NULL`; foreign keys should be added as deferrable constraints or after creation of `document_versions`, with invariant validation that both pointers belong to the same document.
- `lifecycle_status TEXT` (`ACTIVE`, `ARCHIVED`), `created_at`, `updated_at`, `created_by`.
- `row_revision BIGINT NOT NULL DEFAULT 1` for optimistic concurrency.
- Index `(tenant_id, lifecycle_status, created_at DESC)`; GIN on validated metadata fields only when justified by query patterns.
- **\[Stage 1.1\] `visibility TEXT NOT NULL DEFAULT 'PRIVATE' CHECK (visibility IN ('PRIVATE','TENANT'))`.** This column was assumed by v0.2.0 §9.1 but missing from its schema. Only the owner or an admin may change it (optionally gated by `TENANT_VISIBILITY_REQUIRES_ROLE`); every change is audited (`DOCUMENT_VISIBILITY_CHANGED`, old/new value). Index `(tenant_id, visibility, lifecycle_status)`. Content classed as applicant/personal data should stay `PRIVATE` until Stage 2 case ACLs exist. That policy is enforced by doc_type rules in Stage 2 and documented in Stage 1.1.
- **\[Stage 1.1\] Legal validity:** `valid_from DATE NULL`, `valid_to DATE NULL`, `CHECK (valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from)`. These describe the instrument the document represents (entry into force / repeal date), not its file revision. They are mutable (with `row_revision` and audit), because a repeal date is often learned after upload. Version-specific effective dates (consolidated texts) are a Stage 5 extension.
- **\[Stage 1.1\] Purge readiness:** `purge_state TEXT NULL` (reserved: `PURGE_REQUESTED`, `PURGED`) and `legal_hold BOOLEAN NOT NULL DEFAULT false`. Both are reserved and unused until Stage 2 (§5.5); search and download predicates already exclude `purge_state IS NOT NULL`.

#### `document_relations` **\[Stage 1.1\]**

- `tenant_id TEXT NOT NULL`, `source_document_id UUID NOT NULL`, `target_document_id UUID NOT NULL`, `relation_type TEXT NOT NULL CHECK (relation_type IN ('SUPERSEDES','AMENDS','REPEALS','RELATED'))`, `effective_date DATE NULL`, `created_by`, `created_at`.
- PK `(tenant_id, source_document_id, target_document_id, relation_type)`. Composite FKs to `documents(tenant_id, id)` keep relations within one tenant. `CHECK (source_document_id <> target_document_id)`.
- Creating a relation requires read access to both documents and write access to the source document. Relations never grant access. In search results, a target that has an incoming `SUPERSEDES`/`REPEALS` relation from a document the caller can read is flagged `legally_superseded: true`. If the caller can't read the superseding document, the flag is omitted rather than revealing that document exists.

#### `document_versions`

- `id UUID PK`, `document_id UUID FK NOT NULL`, `version_number INT NOT NULL`, unique `(document_id, version_number)`.
- `object_key TEXT NOT NULL UNIQUE`, `sha256 CHAR(64)`, `size_bytes BIGINT`, `mime_type`, `original_filename`.
- `index_status` (`STORED`, `QUEUED`, `PROCESSING`, `READY`, `RETRY_WAIT`, `FAILED`, `SUPERSEDED`).
- **\[Stage 1.1\]** `active_index_generation_id UUID NULL REFERENCES index_generations(id)`: the only generation whose chunks are searchable for this version. Search reaches chunks only through `documents.search_version_id → document_versions.active_index_generation_id → chunks.index_generation_id`.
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
- **\[Stage 1.1\]** `index_generation_id UUID NOT NULL REFERENCES index_generations(id)`: chunks belong to a generation, not just to an extraction, so a chunker change produces a new generation from the same extraction.
- `page_start`, `page_end`, `section_path`, `char_start`, `char_end`, `token_count`, `content_hash`.
- `search_vector TSVECTOR`, `language_config` (`spanish`, `english`, or `simple`); `source_locator JSONB` for structured page/bounding-box/section references when available.
- **\[Stage 1.1\]** `search_vector` is built with the accent-folding language configuration (`dkms_es` or `dkms_en`, chosen from the detected chunk language; `dkms_simple` if unknown). A second column, `search_vector_simple TSVECTOR`, is built with `dkms_simple` (accent-folded, unstemmed). It is nullable: chunks are immutable, so chunks indexed before 1.1 have none until a `REFRESH_LEXICAL` job replaces their generation (ADR-014). See §7.6.
- Unique `(extraction_id, ordinal)`, equivalent to one per generation because extraction and generation are 1:1 (ADR-014); GIN on `search_vector` and on `search_vector_simple`.
- Token counts (`CHUNK_TARGET_TOKENS`, `token_count`) are measured with the **active embedding model's tokenizer** (BGE-M3 / XLM-R); the tokenizer ID is part of the chunker fingerprint.

#### `chunk_identifiers` **\[Stage 1.1\]**

- `tenant_id TEXT NOT NULL`, `chunk_id UUID NOT NULL REFERENCES chunks(id)`, `identifier_kind TEXT NOT NULL` (e.g. `PERMIT_CASE`, `ARTICLE_REF`, `BOE_ID`, `CADASTRAL_REF`, `GENERIC_CODE`), `identifier_raw TEXT NOT NULL`, `identifier_norm TEXT NOT NULL`.
- PK `(chunk_id, identifier_norm, identifier_kind)`; B-tree `(tenant_id, identifier_norm)`; GIN `gin_trgm_ops` on `identifier_norm` for prefix/partial matches.
- Populated by the indexing pipeline from `IDENTIFIER_PATTERNS` plus document title and `document_references.ref_id`. Normalization is uppercase, accent-folded, with spaces, dots, hyphens, slashes and underscores removed, so that `GP-2026-0142`, `gp 2026/0142` and `GP20260142` match each other.
- Chunk IDs must be stable *within an extraction generation* (e.g., UUID5 from extraction ID and ordinal); do not promise cross-parser stability.

#### `embedding_profiles` and `chunk_embeddings`

- `embedding_profiles(id, model_id, model_revision, dimensions, normalized, distance_metric, created_at, active)`.
- `chunk_embeddings(chunk_id, embedding_profile_id, embedding VECTOR(1024), content_hash, created_at)`, unique `(chunk_id, embedding_profile_id)`.
- A fixed `VECTOR(1024)` schema supports the first embedding profile. New dimensions require a new table/column and a planned dual-index migration, not a silent model swap.
- HNSW cosine index is optional for small datasets; add once exact nearest-neighbor performance no longer meets targets. Exact scan is preferable initially for predictable recall.
- **\[Stage 1.1\]** `generation_embedding_status(index_generation_id, embedding_profile_id, state IN ('BUILDING','COMPLETE','FAILED'), embedding_count, completed_at)`, PK `(index_generation_id, embedding_profile_id)`. Semantic search includes a generation only when its row for the **active** profile is `COMPLETE`, which keeps model migrations (§8.4) safe. An embedding profile may become active only when every `ACTIVE` generation has a `COMPLETE` row for it.

#### `index_generations`

- One processing result of a document version, with its `pipeline_fingerprint` (parser, chunker, tokenizer and lexical identity) and `lexical_fingerprint`.
- `status` is `BUILDING`, `READY` or `FAILED`. There are no `ACTIVE` or `RETIRED` states (ADR-014): the **active** generation is the `READY` one that `document_versions.active_index_generation_id` points to, and a `READY` generation with no pointer is retired. The single pointer column enforces one active generation per version.
- Only the active generation is searchable. No code path deletes generations; Stage 2 purge must add one (ADR-015).

#### `processing_jobs`

- `id`, `document_version_id`, `kind` (`INDEX_VERSION`, `REINDEX_VERSION`, `REFRESH_LEXICAL`), `status` (`PENDING`, `LEASED`, `RETRY_WAIT`, `SUCCEEDED`, `DEAD`).
- `attempts`, `max_attempts`, `next_attempt_at`, `lease_owner`, `lease_until`, `last_error_code`, `last_error_detail`, `created_at`, `updated_at`.
- Deduplication uses `run_key` plus at most one active job per version, across all kinds (ADR-014). A pending lexical refresh therefore makes a user reindex of that version return `409`.
- Index `(status, next_attempt_at)` for job claiming; optionally partial index on claimable statuses.
- **\[Stage 1.1\]** `claim_generation BIGINT NOT NULL DEFAULT 0`: the fencing token, incremented on every claim (§8.2–8.3). `CHECK (attempts <= max_attempts)`. `REFRESH_LEXICAL` rebuilds tsvectors and identifiers **without** re-embedding (§8.4).
- **\[Stage 1.1\]** Attempts that end in a failure, a crash or an expired lease count. A job whose lease expires with `attempts >= max_attempts` moves to `DEAD` (and its version to `FAILED`, `error_code = 'WORKER_CRASH_LOOP'`) instead of being claimed again. One exception: a clean worker shutdown gives the attempt back (ADR-017).

#### `upload_operations` (upload idempotency)

- Unique key `(tenant_id, actor_user_id, endpoint_scope, idempotency_key, key_epoch)`.
- `request_hash`, `content_sha256`, `request_body_sha256` (compared with `Content-Digest`, RFC 9530), `status` (`IN_PROGRESS`, `COMMITTED`, `ABANDONED`), `lease_until`, the allocated `document_id`, `version_id` and `object_key`, `result_status`, `result_body`, `expires_at`.
- Rows are never deleted: orphan cleanup depends on them (ADR-012, ADR-014). The protocol is in §8.1.

#### `document_references`

- `document_id`, `ref_type`, `ref_id`, `tenant_id`, optional `relation_kind`; examples `PERMIT_CASE`, `PARCEL`, `REGULATION`, `APPLICATION`.
- This table supports efficient case-filtered search without coupling to external DB schemas.

#### `audit_events`

- `id`, `tenant_id`, nullable `document_id`, nullable `collection_id`, nullable `document_version_id`, `actor_user_id`, `request_id`, `action`, `outcome`, `metadata`, `occurred_at`.
- Stage 1 logs upload, revision, read/download, collection create/update/archive, membership add/remove, search requests (query redacted or hashed according to policy), and denied attempts.
- **\[Stage 1.1\]** Also logs visibility changes, validity/relation changes, and dead-lettered jobs. Audit `metadata` must hold **identifiers, not content**: no chunk text, no document titles that may contain personal names (use `document_id`), and search queries hashed by default. This keeps audit records retainable after a purge (§5.5).
- Later stages can export to append-only security archives/SIEM.

### 5.3 Object storage layout

There is **no** object-storage path for a collection. The same binary object is referenced whether a document is associated with one collection or several; business organization is in PostgreSQL.

```text
s3://<bucket>/
  originals/<sha256(tenant_id)>/<document-id>/<version-id>
  derived/<sha256(tenant_id)>/<document-id>/<version-id>/<generation-id>/extraction.json
```

- Use server-generated opaque tenant/path identifiers; never concatenate raw user-controlled strings into storage paths.
- `sha256` verifies binary integrity and deduplication hints; **do not physically deduplicate across tenants** in Stage 1.
- Encryption in transit and at rest must be enabled for any real organizational documents.
- Failure to commit metadata after object upload leaves an orphan, recovered by a scheduled sweeper after a safe grace period.
- Avoid direct presigned GET until object-level permissions and short-lived URL policy are validated. Stage 1 downloads can be proxied through the API.

### 5.4 Invariants

1. Every `document_version` belongs to exactly one `document` and preserves its content bytes until an explicitly authorized retention or erasure operation (§5.5, implemented in Stage 2) removes them. Immutability means *no in-place change*; it does **not** mean that erasure is impossible.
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
13. **\[Stage 1.1\]** `TENANT` visibility never crosses a tenant boundary, and a `TENANT` collection never makes a `PRIVATE` document readable. The document read predicate is evaluated independently on every returned row.
14. **\[Stage 1.1\]** Every search hit states whether it comes from the document's latest uploaded revision (`is_latest_version`). Results are never silently stale.
15. **\[Stage 1.1\]** Searchable chunks are exactly those of the active generation of each document's `search_version_id`: the one `active_index_generation_id` points to.
16. **\[Stage 1.1\]** A job's counted `attempts` never exceed `max_attempts`. Claims can exceed it only by the number of clean worker shutdowns that interrupted the job (ADR-017).
17. **\[Stage 1.1\]** Within one replay window an `Idempotency-Key` is bound to one request hash, and at most one request per key holds a live reservation.
18. **\[Stage 1.1\]** Every artifact derived from a document (objects, extraction artifacts, chunks, identifiers, embeddings, idempotency responses) can be located by `tenant_id` + `document_id`. This keeps the purge in §5.5 complete.

### 5.5 Data erasure and purge design (designed v0.3.0; implemented Stage 2)

**Why now:** permit files contain personal data. GDPR (erasure, storage limitation) applies, as do — for Spanish public bodies — the ENS and the administrative archive/retention rules. Derived artifacts hold copies of that data: chunk text, identifiers, embeddings (which can partially reconstruct text), extraction JSON, logs and search telemetry. If immutability is built into every invariant without an erasure path, compliance becomes a redesign. Stage 1.1 only **guarantees feasibility** (DKMS-016); Stage 2 builds the operation, after the legal and records owner approves the retention policy.

**Status:** Stage 1.1 delivered the readiness work (data inventory, reserved columns, read exclusion, `purge-plan`). Nothing purges. Stage 2 must first remove three obstacles (ADR-015, proposed): derived rows of a `READY` generation cannot be deleted, `original_filename` is immutable and `title` is required, and upload operations are never deleted.

**Two operations, deliberately different:**

| Operation | Meaning | Reversible | Stage |
| --- | --- | --- | --- |
| Archive (exists) | Hidden from default browsing/search; bytes and index kept | Yes | 1 |
| Purge | Bytes and all derived content irreversibly removed; a minimal tombstone remains | No | 2 |

**Purge protocol (Stage 2):**

1. `POST /v1/documents/{id}/purge` (role `DKMS_RECORDS_OFFICER`, not ordinary admin) with `reason_code` and `legal_basis_ref`. It is refused with `409 LEGAL_HOLD` when `legal_hold = true` or when a retention rule says the record must still be kept.
2. Transaction A: set `purge_state = 'PURGE_REQUESTED'`. From that commit the document is excluded from search, listing, download and collection listings (the predicate already exists from Stage 1.1). Insert a `PURGE_DOCUMENT` job and an outbox event.
3. Worker, idempotent and resumable in steps: - (a) delete every object under both prefixes of §5.3, **including all non-current object versions** when bucket versioning is enabled; - (b) delete `chunk_embeddings`, `chunk_identifiers`, `chunks`, `generation_embedding_status`, `index_generations`, `extractions`; - (c) delete the document's `upload_operations` rows after their replay window, and account for `processing_jobs`; - (d) delete `collection_documents` and `document_references`, and `document_relations` in both directions; - (e) redact `documents`/`document_versions` to a tombstone: keep IDs, tenant, version numbers, sha256, size, timestamps and purge metadata; replace title, description, metadata, filenames and validity fields with empty or placeholder values (option to be decided, ADR-015); - (f) set `purge_state = 'PURGED'` and emit `document.purged.v1`.
4. Audit: a `DOCUMENT_PURGED` event stores who, when, reason and legal basis, plus counts of deleted artifacts per type. It never stores content. Earlier audit rows remain valid because they hold identifiers only (§5.2 audit rule).
5. Logs and telemetry: logs never contain content (§14.3), so they need no rewrite. Log retention must not exceed the agreed storage-limitation period.
6. Backups: database PITR and object-store replicas age out within the documented backup-retention window. The purge record lists that window as "residual copies until ". If the regulator or DPO requires immediate effect in backups, adopt **crypto-shredding**: envelope-encrypt each document's objects and extraction artifacts with a per-document data key wrapped by a tenant KMS key, and destroy the data key at purge. Embeddings and chunk text in PostgreSQL would then need column-level encryption or a separate per-tenant database. This is a Stage 2 decision point, recorded in ADR-015.
7. Kafka consumers (GeoPermit) must react to `document.purged.v1` by removing cached titles or snippets. Events never carried content (§12.2), so no topic compaction or rewrite is needed.

**Guardrails already required in Stage 1.1** (so the steps above stay possible): invariant 18; no content in audit or logs; no copying of chunk text into other services or caches without a `document_id` key; query-embedding caches keyed so they can be flushed per tenant; object keys always under the document prefix.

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
| --- | --- | --- | --- |
| `POST` | `/v1/collections` | Create a flat document collection | 1 |
| `GET` | `/v1/collections` | List collections owned/authorized for the caller (supports context filters) | 1 |
| `GET` | `/v1/collections/{id}` | Collection metadata and context | 1 |
| `PATCH` | `/v1/collections/{id}` | Rename/update description or business context (`If-Match`); **\[1.1\]** also `visibility` (`PRIVATE`/`TENANT`) | 1 / 1.1 |
| `DELETE` | `/v1/collections/{id}` | Archive collection (does not delete documents) | 1 |
| `POST` | `/v1/collections/{id}/documents` | Attach an existing authorized document; idempotent | 1 |
| `GET` | `/v1/collections/{id}/documents` | List only documents authorized to caller; paginated | 1 |
| `DELETE` | `/v1/collections/{id}/documents/{document_id}` | Detach document; never delete binary/index | 1 |
| `POST` | `/v1/documents` | Upload new document/version 1 (optionally into collections) | 1 |
| `POST` | `/v1/documents/{id}/versions` | Upload next immutable revision | 1 |
| `GET` | `/v1/documents/{id}` | Metadata and both version pointers | 1 |
| `PATCH` | `/v1/documents/{id}` | Update `visibility`, `valid_from`, `valid_to` (`If-Match` on `row_revision`); owner/admin; audited | 1.1 |
| `GET` / `POST` / `DELETE` | `/v1/documents/{id}/relations` | List / add / remove `SUPERSEDES`, `AMENDS`, `REPEALS`, `RELATED` relations | 1.1 |
| `GET` | `/v1/documents` | List/filter authorized documents; **\[1.1\]** `visibility` and `valid_on` filters | 1 / 1.1 |
| `POST` | `/v1/documents/{id}/purge` | Irreversible erasure per §5.5 (`DKMS_RECORDS_OFFICER`) | 2 |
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
metadata={"title":"Zoning certificate","doc_type":"ZONING_CERTIFICATE","visibility":"PRIVATE","valid_from":"2026-01-15","collection_ids":["c07acd0e-4f6b-4583-88e2-a44ac7c83644"],"references":[{"ref_type":"PERMIT_CASE","ref_id":"GP-2026-0142"}]}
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

**\[Stage 1.1\]** `visibility` (default `PRIVATE`), `valid_from` and `valid_to` are optional, additive metadata fields. Stage 1 clients that omit them keep the previous behaviour (`PRIVATE`, no validity dates). The response adds `"visibility"`.

**Revision upload:** multipart request includes `file` and `metadata` with `expected_current_version_id` (there is no `If-Match` alternative). Service locks the document row, checks tenant/user authority, creates `version_number = previous + 1`, commits blob reference and job, increments `row_revision`, then returns `202`. A stale expected version returns `409 VERSION_CONFLICT`. The old `search_version_id` remains active until the new one is published.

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

Return `201 Created` on a new association; return `200 OK` on an identical replay (or `204 No Content` for idempotent implementations, but choose **one** documented contract). This design chooses `200 OK` for a replay. Both the collection and document must be in the caller's tenant; the caller must have mutation rights to the collection **and** authorization to associate the document (Stage 1: document owner or trusted tenant admin). If not, return `404` without disclosing resource existence. **\[Stage 1.1\]** The association right becomes **read access** to the document: owner, admin, or `visibility = 'TENANT'`. A user can therefore add a regulation uploaded by a colleague to their own collection. Read access is still checked on every listing and search, so if the document later becomes `PRIVATE` it disappears from other users' views of the collection while its membership row is kept.

**Upload directly into collections:** `POST /v1/documents` takes optional `collection_ids: UUID[]` in the metadata JSON. All collections must be authorized, active and in the same tenant; the service commits the new document, version, memberships and job atomically **after** storing the original object. Invalid collections fail the request before it commits metadata. The same uploaded document can be linked to multiple collections; each association is unique. `POST /v1/documents/{id}/versions` does not alter membership.

**Read/list:** `GET /v1/collections/{id}/documents` returns authorized logical documents with their current/search version pointers and pagination; `GET /v1/collections?context_type=PROCESS_DEFINITION&context_id=BUILDING_PERMIT` lists relevant authorized groups. Never expose the number or titles of documents that the caller cannot read.

**Update/archive:** `PATCH` supports `name`, `description`, `context_type`, `context_id`, `context_system`, checked using `If-Match` / `row_revision`. `DELETE` sets `lifecycle_status=ARCHIVED` (respond `204`), archives the collection from ordinary browsing/search, retains audit and memberships, and **never deletes** its documents; future explicit restore can be added. Neither operation causes document reprocessing. Stage 1 rejects `parent_id`, arbitrary `visibility`, membership-inheritance settings, and cross-tenant references. **\[Stage 1.1\]** `POST` and `PATCH` accept `visibility ∈ {PRIVATE, TENANT}` (owner/admin only; optionally role-gated); other values return `422`. `GET /v1/collections` takes `scope=mine|shared|all` (default `all`); `shared` means `TENANT`-visible and owned by someone else. A refused sharing role returns `403` with code `HTTP_ERROR`.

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
      "matched_branches": ["identifier", "keyword", "semantic"],
      "currency": {
        "is_latest_version": false,
        "current_version_number": 2,
        "newer_version_status": "PROCESSING",
        "valid_from": "2024-03-01",
        "valid_to": null,
        "validity_status": "IN_FORCE"
      },
      "source": {
        "document_url": "/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61",
        "version_content_url": "/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61/versions/78fb7215-0a52-4b56-bda9-76badbd9d16d/content"
      }
    }
  ],
  "next_cursor": null,
  "stale_result_count": 1,
  "index_note": "Search covers published versions; a recently uploaded revision may still be processing."
}
```

**\[Stage 1.1\] Currency block:** these fields are additive; Stage 1 clients ignore them.

- `is_latest_version` = (`version_id` = the document's `current_version_id`).
- `newer_version_status` (only when not latest) is the processing state of `current_version_id`: `QUEUED`, `PROCESSING`, `RETRY_WAIT` or `FAILED`. `FAILED` means the newer revision may *never* become searchable; UIs must show it prominently, and operators see it in the indexed-version-lag metric (§14.3).
- `legally_superseded` is present, and true, only when a readable document has a `SUPERSEDES` or `REPEALS` relation to this one (§5.2); otherwise the field is omitted.
- `validity_status` is computed for the request date (`as_of`, default today, in `DKMS_TENANT_TIMEZONE`): `IN_FORCE`, `NOT_YET_IN_FORCE`, `EXPIRED`, or `UNKNOWN` when no dates are set. `newer_version_status` is omitted when the newer revision is already `READY`.
- Results are **not** re-ranked or hidden because of these flags in Stage 1.1. Filtering by validity (`filters.valid_on`) is optional and off by default. Full "as-of" legal applicability is a Stage 5 feature.
- `stale_result_count` counts the results with `is_latest_version = false` or `legally_superseded = true`.
- Search is not paginated: `next_cursor` is always `null`, and `limit` is at most `DKMS_SEARCH_MAX_LIMIT`.

**Collection filter semantics:** `collection_ids` is optional; when supplied it must be a **non-empty** array of active collection UUIDs the caller may read (owned, admin, or **\[1.1\]** `TENANT`-visible). All requested collections must be in the caller's tenant, otherwise fail closed with `404` (or a stable `COLLECTION_NOT_FOUND` problem). Multiple collection IDs mean **OR** membership (document belongs to any named collection), while collection filtering combines with all other filters using **AND**. The same chunk must be returned at most once even when its document belongs to several matching collections. Both keyword and vector candidate SQL apply the identical scope and authorization predicates **before** ranking; do not perform post-retrieval filtering. A document with a new version is searchable from all its current collections after that revision is published. Unindexed files are included in collection document listing but not in search.

Do **not** present RRF as a calibrated probability. Returned scores are ranking signals and differ by retrieval mode. Include `search_model_id`/pipeline version in diagnostic telemetry, not necessarily public responses.

### 6.6 Processing status response

```json
{
  "document_id": "20f12500-3786-4cbd-993d-e910696cfe61",
  "current_version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
  "search_version_id": null,
  "versions": {
    "items": [
      {
        "version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
        "version_number": 1,
        "index_status": "PROCESSING",
        "active_index_generation_id": null
      }
    ],
    "next_cursor": null
  },
  "jobs": [
    {
      "id": "3ab04e30-d2ea-4638-b364-8a8564fc32ba",
      "document_version_id": "78fb7215-0a52-4b56-bda9-76badbd9d16d",
      "kind": "INDEX_VERSION",
      "status": "LEASED",
      "step": "EMBEDDING",
      "attempts": 1,
      "max_attempts": 5,
      "next_attempt_at": null,
      "last_error_code": null,
      "last_error_detail": null,
      "updated_at": "2026-12-22T10:15:00Z"
    }
  ]
}
```

`jobs` holds the 20 newest jobs; `last_error_detail` is always `null`.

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

Use real organization-owned problem URLs in production; the example domain is illustrative. The codes are:

| Status | Codes |
| --- | --- |
| 401 | `UNAUTHENTICATED` |
| 403 | `HTTP_ERROR` (sharing role refused) |
| 404 | `DOCUMENT_NOT_FOUND`, `COLLECTION_NOT_FOUND`, `NOT_FOUND` |
| 409 | `VERSION_CONFLICT`, `COLLECTION_ARCHIVED`, `IDEMPOTENCY_KEY_REUSED`, `UPLOAD_IN_PROGRESS` (with `Retry-After`), `UPLOAD_KEY_ABANDONED`, `INDEX_NOT_READY`, `REINDEX_ALREADY_RUNNING` |
| 412 / 428 | `PRECONDITION_FAILED` / `PRECONDITION_REQUIRED` |
| 413 / 415 | `UPLOAD_LIMIT_EXCEEDED` / `UNSUPPORTED_FILE_TYPE` |
| 422 | `VALIDATION_ERROR` (including a bad validity range), `INVALID_DOCUMENT` |
| 500 / 503 | `INTERNAL_ERROR` / `STORAGE_UNAVAILABLE`, `EMBEDDING_UNAVAILABLE` |

`LEGAL_HOLD` (409) is reserved for Stage 2.

### 6.8 API evolution safeguards

- `docs/openapi.json` is generated from the code and completed for upload bodies and identity headers (ADR-018); `scripts/openapi_compat.py` compares it with the Stage 1 baseline. CI is currently started by hand, so these checks do not run on every commit.
- Avoid returning raw S3 keys or unrestricted URLs to consumers.
- Forward identity context only through transport-level headers, never document metadata fields.
- Keep business references and collection filters typed and explicit; do not accept arbitrary SQL filter expressions. Validate that collection IDs are UUIDs and collection ownership/tenant is resolved through DB queries.
- Support optional `request_id`, `traceparent`, and cross-service correlation identifiers.

---

## 7. Extraction, indexing, and search design

### 7.1 Source format support

| Format | Stage 1 extraction | Initial policy |
| --- | --- | --- |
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
6. **Chunk:** split by headings/paragraphs first; at most 512 tokens, overlap 64 (both constants). Keep table headings and their rows together where possible. Avoid crossing page/section boundaries if citation integrity suffers.
7. **Embed:** use the selected revision-pinned model; batch vectors, normalize if required by model strategy; reject missing/non-finite/wrong-dimension vectors.
8. **Index:** write complete extraction generation, chunks, FTS vectors, and embeddings; commit publication pointer only when generation is complete. **\[Stage 1.1\]** Write into an `index_generations` row in state `BUILDING`, including both tsvectors and the `chunk_identifiers` rows. Embeddings whose `(content_hash, embedding_profile_id)` already exists in the same tenant **may be copied** instead of recomputed (optional optimisation for small revisions). Then publish per §8.3.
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

- `keyword`: PostgreSQL FTS plus exact field matches for title/identifier/reference fields. **\[Stage 1.1\]** Keyword mode runs the **identifier branch** and the **lexical branch** (both tsvectors), fused by RRF.
- `semantic`: cosine distance over vectors from the active embedding profile.
- `hybrid` (default): independent keyword/semantic candidate retrieval, filtered and fused using **reciprocal rank fusion (RRF)**. **\[Stage 1.1\]** Three branches: identifier, lexical and semantic.

**Candidate filtering:** tenant, allowed documents, lifecycle status, **authorized active collection membership (when specified)**, case/reference, document type, and the document's published version are applied in the SQL query before results are returned. Stage 1 authorization may be `tenant + owner` (or tenant-shared documents explicitly marked as such); later ACLs replace this check without changing the search response contract.

**\[Stage 1.1\] Document read predicate** (single shared SQL fragment, used by search, listing, download, collection listing and association):

```sql
d.tenant_id = :tenant_id
AND d.lifecycle_status = 'ACTIVE'
AND d.purge_state IS NULL
AND (
      d.owner_user_id = :actor_id
   OR d.visibility = 'TENANT'
   OR :is_trusted_tenant_admin = true
)
```

**\[Stage 1.1\] Published-generation join** (replaces the implicit extraction-based filter):

```sql
JOIN document_versions v ON v.id = d.search_version_id
JOIN chunks ch            ON ch.index_generation_id = v.active_index_generation_id
-- semantic branch only:
JOIN generation_embedding_status ges
  ON ges.index_generation_id = v.active_index_generation_id
 AND ges.embedding_profile_id = :active_profile_id
 AND ges.state = 'COMPLETE'
```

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
      AND (c.owner_user_id = :actor_id
           OR c.visibility = 'TENANT'            -- [Stage 1.1]
           OR :is_trusted_tenant_admin = true)
  )
)
```

**Before using the predicate**, authorize every requested collection ID in a tenant-scoped query (fail closed if any are inaccessible), and combine this with the independent document access predicate `d.tenant_id = :tenant_id AND (d.owner_user_id = :actor_id OR ...)`. Parenthesize carefully and never rely on collection membership to imply document access. For multi-collection requests, `EXISTS` yields OR semantics without duplicates. Membership-only changes are immediately queryable at transaction commit and never require new embeddings.

Pseudo-ranking:

```text
# [Stage 1.1] three-branch fusion
ids                = extract_identifiers(query, IDENTIFIER_PATTERNS)   # normalized, may be empty
identifier_cands   = identifier_search(ids, authorized_scope, top_k=50)  # exact, then trigram
keyword_candidates = lexical_search(query, authorized_scope, top_k=50)   # lang + simple tsvectors
vector_candidates  = cosine_search(embed(query), authorized_scope, top_k=50)
score(chunk) = w_id/(60 + identifier_rank) + 1/(60 + lexical_rank) + 1/(60 + vector_rank)
results = sort_desc(fused_scores)[:limit]
```

`w_id` (default `2.0`) boosts exact identifier hits, so that a query containing `GP-2026-0142` or a cadastral reference ranks the matching chunk first. Tune it on the golden corpus. Absent branches contribute zero. For user-facing search, optionally group near-duplicate chunks by document and diversify top results so one long file does not dominate.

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

**\[Stage 1.1\] Accent-insensitive lexical design.** Spanish users often type without accents ("edificacion", "via publica"). Stage 1 used the plain `spanish`/`english`/`simple` configurations, which do not match those queries.

```sql
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TEXT SEARCH CONFIGURATION dkms_es (COPY = spanish);
ALTER TEXT SEARCH CONFIGURATION dkms_es
  ALTER MAPPING FOR hword, hword_part, word WITH unaccent, spanish_stem;

CREATE TEXT SEARCH CONFIGURATION dkms_en (COPY = english);
ALTER TEXT SEARCH CONFIGURATION dkms_en
  ALTER MAPPING FOR hword, hword_part, word WITH unaccent, english_stem;

CREATE TEXT SEARCH CONFIGURATION dkms_simple (COPY = simple);
ALTER TEXT SEARCH CONFIGURATION dkms_simple
  ALTER MAPPING FOR hword, hword_part, word WITH unaccent, simple;

ALTER TABLE chunks ADD COLUMN search_vector_simple tsvector;   -- stays nullable (ADR-014)
CREATE INDEX chunks_search_vector_simple_gin    -- migrations run in one transaction
  ON chunks USING gin (search_vector_simple);

CREATE TABLE chunk_identifiers (
  tenant_id       text NOT NULL,
  chunk_id        uuid NOT NULL REFERENCES chunks(id),
  identifier_kind text NOT NULL,
  identifier_raw  text NOT NULL,
  identifier_norm text NOT NULL,
  PRIMARY KEY (chunk_id, identifier_norm, identifier_kind)
);
CREATE INDEX chunk_identifiers_lookup ON chunk_identifiers (tenant_id, identifier_norm);
CREATE INDEX chunk_identifiers_trgm   ON chunk_identifiers USING gin (identifier_norm gin_trgm_ops);
```

- **Indexing:** `search_vector = to_tsvector(<dkms_es|dkms_en|dkms_simple chosen by detected language>, content)` and `search_vector_simple = to_tsvector('dkms_simple', content)`. Both are written by the worker. They are not generated columns, so that the configuration choice per chunk stays explicit and a lexical refresh (`REFRESH_LEXICAL` job) needs no table rewrite.
- **Query:** the query language is unknown, so the lexical branch matches `search_vector @@ (websearch_to_tsquery('dkms_es', :q) || websearch_to_tsquery('dkms_en', :q)) OR search_vector_simple @@ websearch_to_tsquery('dkms_simple', :q)`. Rank by `greatest(ts_rank_cd(...))` across the matched vectors.
- **Identifiers:** the PostgreSQL text parser splits strings such as `GP-2026-0142`, `art. 12.3` or a 20-character cadastral reference into fragments. Identifiers are therefore extracted by `IDENTIFIER_PATTERNS` at index time and from the query at search time, normalized (§5.2 `chunk_identifiers`), and matched exactly (B-tree). Trigram similarity ≥ 0.6 applies to partial input only: at least 5 normalized characters, a stored identifier that starts with it and is longer, and no exact match in scope (ADR-014). Chunks without `search_vector_simple` are matched with their original configuration until refreshed.
- **Version pinning:** the `unaccent` rules file, the configuration definitions and the pattern-set version are part of `pipeline_fingerprint`. Changing any of them means running `REFRESH_LEXICAL` jobs, never silently mixing configurations.

**\[Stage 1.1\] Per-profile vector index:** when an HNSW index is introduced, create it as a **partial index per embedding profile** (`... WHERE embedding_profile_id = '<profile-uuid>'`). One index across all profiles would turn the profile filter into another post-filter during model migrations.

**HNSW security/recall nuance:** PostgreSQL applies ANN filters after scanning candidates. It must still use the authorization predicate to avoid unauthorized returned rows, but may produce **too few authorized results**. Begin with exact search, then benchmark HNSW iterative scans, indexes/partitions by tenant where necessary, and evaluate recall under realistic filtered workloads. Never “fill missing results” with unfiltered vectors.

### 7.7 RAG-ready citation data

Persist these fields from Stage 1 even though RAG is Stage 3:

- `document_id`, `version_id`, `version_number`, `extraction_id`, `chunk_id`.
- `title`, `page_start/page_end`, `section_path`, `source_locator`.
- `parser_id/version`, chunker fingerprint, embedding profile/revision.
- `source_sha256`, indexing timestamp, `document_reference` links.
- **\[Stage 1.1\]** `index_generation_id`, the currency block (`is_latest_version`, `current_version_number`, `newer_version_status`, `legally_superseded`, `valid_from`/`valid_to`, `validity_status`). Stage 3 must carry these into answer citations (see Stage 3 controls).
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
    API->>DB: [1.1] Reserve Idempotency-Key as IN_PROGRESS (own short transaction)
    API->>OS: PUT immutable version bytes
    OS-->>API: Object committed / ETag
    API->>DB: BEGIN, lock document if revision
    API->>DB: INSERT version + processing job + audit + collection memberships (if supplied)
    API->>DB: Update current_version pointer, mark upload operation COMMITTED, COMMIT (including memberships)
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
- **\[Stage 1.1\]** The `Idempotency-Key` is reserved in `upload_operations` in its own short transaction **before** any bytes are uploaded, so two concurrent requests with one key cannot both upload.

**Upload reservation protocol** (ADR-004, ADR-012):

| State of the key's current epoch | Result |
| --- | --- |
| No row, or replay window ended | Reserve a new epoch with new IDs, upload, commit |
| Request hash differs | `409 IDEMPOTENCY_KEY_REUSED` |
| `COMMITTED` | Replay the stored result; no new upload |
| `ABANDONED` | `409 UPLOAD_KEY_ABANDONED`; use a new key |
| `IN_PROGRESS`, lease live | `409 UPLOAD_IN_PROGRESS` + `Retry-After` |
| `IN_PROGRESS`, lease expired | Take over with the same IDs and object key |

- The row is set to `COMMITTED` in the same transaction that inserts the version, job, memberships and audit.
- The lease is 15 minutes and not configurable. A client that retries after an API crash can be blocked that long. **Open decision:** shorten it or make it configurable.
- `Content-Digest` covers the whole request body. A claimed digest that differs from the body is refused; a retry with a rebuilt multipart boundary should omit it.
- Orphaned reservations and objects are recovered by `python -m dkms.cli reconcile`. Nothing schedules it yet (Stage 1.2).
- Check `expected_current_version_id` under a `SELECT ... FOR UPDATE` document lock to avoid double version-number allocation.
- Treat a successful `202` as *durable storage acceptance*, not search readiness.
- An optional initial `collection_ids` list is validated with the same tenant/owner policy and inserted in the metadata transaction. A failure of any membership validation aborts **all** metadata changes (no partially associated document); orphan-object cleanup applies if necessary.
- Adding/removing a collection membership in later independent requests is a small DB transaction and never triggers a processing job.

### 8.2 Worker claiming algorithm

**\[Stage 1.1\] Corrected claim.** The SQL below is illustrative; `adapters/db/repositories/jobs.py` is authoritative. As built, index and reindex jobs are claimed first, and lexical refresh jobs in a second statement capped by `DKMS_REFRESH_LEXICAL_MAX_LEASED`. The v0.2.0 query reclaimed expired leases without checking `attempts`. A document that crashes the worker on every attempt (OOM, parser segfault) would therefore be reclaimed forever, and the lease duration was hard-coded. Both are fixed below, and the fencing token is now an explicit column.

```sql
-- (1) Dead-letter reaper: run before each claim batch (or on a short timer).
WITH dead AS (
  UPDATE processing_jobs
  SET status          = 'DEAD',
      last_error_code = 'WORKER_CRASH_LOOP',
      updated_at      = now()
  WHERE status = 'LEASED'
    AND lease_until < now()
    AND attempts >= max_attempts
  RETURNING document_version_id
)
UPDATE document_versions v
SET index_status = 'FAILED',
    error_code   = 'WORKER_CRASH_LOOP'
FROM dead
WHERE v.id = dead.document_version_id
  AND v.index_status <> 'READY';          -- never demote a published version

-- (2) Claim.
WITH claim AS (
  SELECT id
  FROM processing_jobs
  WHERE attempts < max_attempts
    AND (
          (status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= now())
       OR (status = 'LEASED' AND lease_until < now())
    )
  ORDER BY next_attempt_at, created_at
  FOR UPDATE SKIP LOCKED
  LIMIT 1
)
UPDATE processing_jobs AS j
SET status           = 'LEASED',
    lease_owner      = :worker_id,
    lease_until      = now() + make_interval(secs => :lease_seconds),  -- JOB_LEASE_SECONDS
    attempts         = attempts + 1,
    claim_generation = claim_generation + 1,                           -- fencing token
    updated_at       = now()
FROM claim
WHERE j.id = claim.id
RETURNING j.id, j.document_version_id, j.kind, j.attempts, j.claim_generation;
```

- **Failure path in the worker:** on a caught retryable error, `attempts >= max_attempts` → `DEAD` (version `FAILED`); otherwise `RETRY_WAIT` with a delay drawn from `[u/2, u]`, `u = min(900, 30 * 4^(attempts-1))` seconds: about 13 to 26 minutes of waiting before `DEAD` at 5 attempts (ADR-016). Updates are conditional on `claim_generation`.
- **Clean shutdown:** a job interrupted by a stop request, within the shutdown deadline, is released: `RETRY_WAIT`, due at once, `attempts - 1` (ADR-017). A shutdown that signals the whole process group can instead end the parser first and dead-letter the job; systemd deployments should use `KillMode=mixed`.
- **Heartbeat:** `UPDATE processing_jobs SET lease_until = now() + make_interval(secs => :lease_seconds) WHERE id = :id AND claim_generation = :my_generation`. If no row is updated, the worker has lost the job and must stop work.
- **Timeouts:** per-page and per-document parser timeouts must be shorter than the lease, so a parser hang becomes a counted failure instead of an expired lease.
- **Operator reindex** of a `DEAD` job creates a new job (or resets `attempts` with an audited reason); it never silently lifts `max_attempts`.

Worker heartbeat extends lease during long OCR runs; retrying jobs use exponential backoff with jitter and a cap. For publication, the worker must verify **lease ownership / fencing token** inside the final DB transaction to prevent an expired worker overwriting a newer result. The fencing token is `processing_jobs.claim_generation` **\[Stage 1.1\]**.

### 8.3 Idempotent index publication

The worker creates an **index generation** identified by `(document_version_id, pipeline_fingerprint, generation_id)`. Intermediate outputs are private until ready. In one transaction, it:

1. Validates the job's current fencing token and lease.
2. Verifies extraction/chunk/embedding counts and dimensionality.
3. Marks generation `READY`.
4. Updates `search_version_id` only if this is still the latest eligible document version; a slow old job must not move the pointer backward.
5. Marks the new version `READY`, old published version `SUPERSEDED`, and job `SUCCEEDED`.
6. Emits an audit record; in Stage 2, inserts a transactional outbox event.

**Implementation detail:** Store `active_index_generation_id` in the version record (or separate publication table). Search must only query chunks belonging to active published generations. Do not expose halfway-completed chunks.

**As built (ADR-014).** In one transaction the worker locks the job and checks `claim_generation` **and an unexpired lease** (stricter than v0.3.0), verifies counts, marks the generation `READY`, writes its `generation_embedding_status` row as `COMPLETE`, points `active_index_generation_id` at it, and moves `search_version_id` forward only. A previously active generation stays `READY` without a pointer. A reindex of an already published version swaps the pointer without touching `search_version_id`.

### 8.4 Reindexing and model migration

- Parser or chunker update → new extraction/index generation without replacing the original.
- Embedding model update → new `embedding_profile` and vectors, backfilled alongside existing vectors; query traffic is switched after recall/latency acceptance. **\[Stage 1.1\]** Backfill progress is tracked in `generation_embedding_status`. Cutover is allowed only when every `ACTIVE` generation is `COMPLETE` for the new profile.
- **\[Stage 1.1\]** FTS configuration or identifier-pattern change → `REFRESH_LEXICAL` jobs, enqueued by an operator CLI. Each builds a **new generation**: chunks are re-inserted with new lexical vectors and identifiers, embeddings are copied without a model call, the extraction artifact is copied to the new key, and publication checks that the source generation is still active. Once any such job exists, migration 0008 cannot be downgraded.
- If model dimensions differ from 1,024, create a new compatible index/table. Never write mismatched dimensions into the existing vector column.
- Retry a failed job without generating another document version.
- A new revision always has a new version ID and binary object, even if its SHA-256 matches a previous file; optional duplicate warning is UI/business policy.

### 8.5 Failure scenarios

| Failure | Required behavior |
| --- | --- |
| Browser/client disconnect during upload | No committed version before complete object write; sweep abandoned multipart objects |
| PostgreSQL unavailable after blob PUT | Return failure; object reconciler removes unreferenced object later |
| OCR crashes | Retry bounded times, then `FAILED`; binary remains downloadable |
| Embedding service down | `RETRY_WAIT`; old published version remains searchable |
| API restart during search | Retry request; no state change |
| Worker killed mid-index | Lease expires; another worker resumes/rebuilds idempotently |
| **\[1.1\]** Document crashes every worker that touches it (poison job) | Every claim counts as an attempt; after `max_attempts` the reaper sets job `DEAD`, version `FAILED` (`WORKER_CRASH_LOOP`); previous published version stays searchable; alert on dead jobs |
| **\[1.1\]** Stale worker finishes after its job was reclaimed | Fencing check on `claim_generation` fails; its generation is discarded (`FAILED`) and never activated |
| **\[1.1\]** Two concurrent uploads with the same `Idempotency-Key` | Reservation first: one proceeds, the other gets `409 UPLOAD_IN_PROGRESS`; at most one object upload |
| Worker stopped cleanly during a job | Job released without using an attempt |
| Object storage or model down briefly | Retried with backoff (ADR-016); longer outages end in `DEAD` and need a reindex |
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
| --- | --- | --- |
| `X-User-Id` | Yes for user requests | Upstream-validated stable subject ID; never display name |
| `X-Tenant-Id` | Yes | Upstream-validated tenant/organization identifier |
| `X-User-Roles` | Optional | Trusted, comma-separated names for coarse role mapping; do **not** accept arbitrary role values from direct clients |
| `X-Request-Id` | Optional | Trace correlation, not an authentication property |

**Minimal Stage 1 access policy (baseline):** document belongs to requesting tenant, and requesting user is owner **or** document `visibility='TENANT'` (for documents explicitly shared at tenant scope) **or** trusted upstream authorizes a `DKMS_ADMIN` role. `PRIVATE` is the default. Authoring/update/reindex is restricted to owner or authorized administrators; downloads and searches are subject to the same access predicate. This is a product simplification, **not** a substitute for case-specific permissions. Default to `PRIVATE` unless case sharing is formally required. **\[Stage 1.1\]** The `documents.visibility` column now exists (v0.2.0 described this policy without the column), and the predicate is the single shared fragment in §7.5. `TENANT` is meant for **reference knowledge** (regulations, procedures, templates). Applicant-submitted case material should remain `PRIVATE` until Stage 2 case ACLs exist.

**Collection authorization in Stage 1:** collection creation binds `tenant_id` and `owner_user_id` from trusted identity headers (never user JSON). Only the collection owner or trusted `DKMS_ADMIN` can list/get/update/archive it or add/remove members. Each member document must separately satisfy document-owner/admin authorization for association, and listing/search must independently check document-read permission. Collections have `PRIVATE` visibility in Stage 1. **\[Stage 1.1\]** A collection may be `TENANT`-readable: any tenant user may list it, see the documents in it that they can read, and use it as a search scope; only the owner or an admin may mutate it. Association requires read access to the document plus mutation rights on the collection. A tenant-readable collection is never a means to bypass document permissions or case ACLs. Group, role and case sharing remain Stage 2. A client cannot supply another tenant's collection UUID to discover documents or names. Audit membership changes and deny unauthorized requests without revealing existence.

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

**As built:** there is no scanner and no `QUARANTINED` state. Stage 1.2 delivers both. The parser runs in a child process with memory and time limits, and the worker's secrets are protected from it, but it keeps the worker's user, file access and network: it is not a sandbox.

**Later**: fine-grained ACLs; immutable audit store; retention/legal hold; legal deletion process; document classification sensitivity; DLP; antivirus quarantine/approval; WAF/rate quotas; abuse monitoring; more granular admin/operator permissions.

---

## 10. Stage 1 implementation plan (minimum usable product)

> **Status (v0.3.0): implemented.** This section is kept as the historical plan Stage 1 was built against (v0.2.0) and is not re-planned. Corrections found in the design review are delivered by **Stage 1.1** (§11), which amends DKMS-002, -003, -003A, -004, -006, -008 and -009 without reopening them.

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

### Stage 1.1 — Stage 1 hardening (priority fixes) **\[new in v0.3.0\]**

**Status (v0.4.0): implemented, not released for real data.** The text below is the plan as written; where the result differs, §5–§9 and the ADRs govern. Not measured or not run: the performance criteria, the real-model worker kill test, Stage 1 suites against an upgraded database, and a restore rehearsal with real data.

**Goal:** fix the defects and gaps in the implemented Stage 1 that the v0.2.0 design review found, **before** Stage 2 work starts and before any real operational data is loaded (§15.4). Stage 1.1 adds no new product areas. It corrects access semantics, makes implicit concepts explicit in the schema, closes two concurrency bugs, makes Spanish search work, and stops results from being silently stale.

**Ground rules:**

- **Backward compatible.** Existing Stage 1 endpoints keep their contracts; new fields are additive and new parameters are optional. The OpenAPI diff gate (§6.8) must show no breaking change.
- **Migrate live data.** Every schema change comes with an Alembic migration that backfills existing Stage 1 data. Use `CREATE INDEX CONCURRENTLY` and batched backfills for large tables, and keep a tested downgrade path.
- **As-built first.** Each work package starts by checking the Stage 1 code against v0.2.0. Where Stage 1 already has an equivalent (e.g. a generation table under another name), the package **maps and renames** instead of duplicating, and reduces to adding the missing tests.
- **No re-embedding** is required by any Stage 1.1 change. Lexical changes use `REFRESH_LEXICAL` jobs.

#### Priority-fix traceability

| # | Priority fix (review) | Stage 1.1 package | Later-stage amendment |
| --- | --- | --- | --- |
| 1 | Tenant-level visibility for documents and collections | DKMS-011 | Stage 2 ACLs extend the same predicate |
| 2 | Missing tables: `index_generations`, `idempotency_keys`, fencing column | DKMS-012 | — |
| 3 | Poison-job loop and idempotency race | DKMS-013 | — |
| 4 | Spanish FTS with `unaccent` and identifier search | DKMS-014 | — |
| 5 | Stale-version flags in results and legal validity dates | DKMS-015 | Stage 3 (cited answers), Stage 5 (as-of queries) |
| 6 | Purge/GDPR path designed | DKMS-016 (readiness only) | Stage 2 implements §5.5 |

#### Stage 1.1 dependency map

```mermaid
flowchart LR
    S1[Stage 1 as-built] --> A[DKMS-012 Generations, idempotency, fencing schema]
    A --> B[DKMS-013 Dead-lettering + insert-first idempotency]
    S1 --> C[DKMS-011 Tenant visibility]
    A --> D[DKMS-014 Accent-insensitive FTS + identifiers]
    C --> E[DKMS-015 Version currency + legal validity]
    A --> E
    C --> F[DKMS-016 Erasure readiness]
    A --> F
    B --> G[DKMS-017 Regression + release gate]
    D --> G
    E --> G
    F --> G
```

#### DKMS-011 — Tenant-level visibility for documents and collections

**Problem:** Stage 1 forces documents and collections to be owner-private and requires owning a document to attach it. A shared "Building Permit Process" collection or regulation library is therefore usable only by the uploader. v0.2.0 §9.1 also referenced `documents.visibility='TENANT'`, which did not exist in the schema.

**Deliver:** - Migration: add `documents.visibility` (default `'PRIVATE'`, backfilled `'PRIVATE'`, so existing behaviour is unchanged); replace the `collections` check with `visibility IN ('PRIVATE','TENANT')`; add the `(tenant_id, visibility, lifecycle_status)` indexes. - One shared document-read predicate (§7.5) used by search (all branches), document get/list/download, collection document listing and association; remove any duplicated predicates from Stage 1 code. - Collection predicate extended with `c.visibility = 'TENANT'`; mutation rights unchanged (owner/admin). - `PATCH /v1/documents/{id}` (visibility, with `If-Match`), `visibility` on upload metadata and on collection `POST`/`PATCH`, `scope` filter on `GET /v1/collections`, `TENANT_VISIBILITY_REQUIRES_ROLE` option, audit events.

**Acceptance:** - User B can find, open and search a `TENANT` document uploaded by user A. - B can add it to B's own collection. - A `TENANT` collection that contains a `PRIVATE` document of A shows B only the readable documents, and doesn't reveal the count of hidden ones. - Turning a document back to `PRIVATE` removes it from B's search immediately (on transaction commit). - No `TENANT` content is visible from another tenant. - Existing Stage 1 data behaves exactly as before.

#### DKMS-012 — Explicit generations, idempotency and fencing schema

**Problem:** v0.2.0 §8.3 depends on index generations, an idempotency table and a fencing token that the schema never defined.

**Deliver:** - Tables `index_generations`, `generation_embedding_status` and `idempotency_keys` (§5.2). - Columns `chunks.index_generation_id`, `document_versions.active_index_generation_id`, `processing_jobs.claim_generation`, and `next_attempt_at NOT NULL`. - Partial unique index for one `ACTIVE` generation per version. - Search rewritten to the published-generation join (§7.5).

**Backfill:** - For each version, create one generation from its latest complete extraction and the chunks it owns. - The generation is `ACTIVE` if the version is `READY` or `SUPERSEDED`, otherwise `RETIRED`. - Set `active_index_generation_id`, then set `chunks.index_generation_id` and make it `NOT NULL`. - Create `generation_embedding_status` rows as `COMPLETE` where every chunk has an embedding for the active profile. - Migrate any existing idempotency records to `state = 'COMPLETED'`. - Verification query: the set of chunks searchable before the migration equals the set searchable after it.

**Acceptance:** - Search results are identical before and after the migration on the golden corpus. - A generation in `BUILDING` state is never searchable. - Only one `ACTIVE` generation per version can exist; this is enforced by the database. - Each claim increments `claim_generation`.

#### DKMS-013 — Poison-job dead-lettering and insert-first idempotency

**Problem:** the claim query reclaimed expired leases without checking `max_attempts`, so a file that crashes the worker loops forever. Separately, two concurrent uploads with the same `Idempotency-Key` could both upload an object before either recorded the key.

**Deliver:** - Reaper and corrected claim query (§8.2), with the lease duration taken from configuration. - Fenced heartbeat and fenced failure updates, plus the fenced publication transaction (§8.3). - Parser timeouts shorter than the lease. - The insert-first idempotency protocol (§8.1) on `POST /v1/documents` and `POST /v1/documents/{id}/versions`, with `Content-Digest` support, the new error codes and a key-expiry sweeper. - Metrics: dead jobs by `error_code`, and the number of idempotency conflicts.

**Acceptance:** - A fixture that kills the worker on every attempt reaches `DEAD` after exactly `max_attempts` claims, and its version becomes `FAILED`. The previous published version stays searchable. - A stale worker whose job was reclaimed cannot publish. - N parallel requests with the same key and payload produce exactly one object, one version and N−1 replays or `IN_PROGRESS` responses. - Same key with a different payload returns `409 IDEMPOTENCY_KEY_REUSED`. - Killing the API in the middle of an upload lets a retry take over after `IDEMPOTENCY_LOCK_SECONDS`.

#### DKMS-014 — Accent-insensitive Spanish/English FTS and identifier search

**Problem:** the plain `spanish` configuration has no accent folding, the query language is unknown at search time, and the text parser fragments permit, article and cadastral identifiers.

**Deliver:** - Extensions `unaccent` and `pg_trgm`, and text-search configurations `dkms_es`, `dkms_en` and `dkms_simple` (§7.6). - The `chunks.search_vector_simple` column and its GIN index. - The `chunk_identifiers` table, the `IDENTIFIER_PATTERNS` set (permit case, article reference, BOE ID, cadastral reference, generic code) and normalization rules. - Lexical query over both vectors and both language configurations; the identifier branch and three-branch RRF with `w_id`. - The `REFRESH_LEXICAL` job kind, plus a backfill that enqueues it for every `ACTIVE` generation. Search keeps working during the backfill on the old vector. - The lexical and pattern versions added to `pipeline_fingerprint`.

**Acceptance:** - `edificacion` finds `edificación`. - `GP 2026/0142`, `gp-2026-0142` and `GP20260142` all return the chunk containing `GP-2026-0142` as the first result. - A cadastral reference returns its document first. - English queries against English chunks match no worse than in Stage 1. - Recall@10 on the golden corpus is no lower than Stage 1, and exact-ID accuracy is ≥ 0.95 on the labelled identifier queries.

#### DKMS-015 — Version currency in search results and legal-validity metadata

**Problem:** when v2 is processing or has failed, search silently cites v1. File revisions are also confused with legal amendments, and nothing records when a regulation is in force or what replaced it.

**Deliver:** - The `currency` block and `stale_result_count` in search responses (§6.5); the same fields on `GET /v1/documents/{id}`. - `documents.valid_from` and `valid_to` with their check constraint. - The `document_relations` table and its endpoints; the `legally_superseded` computation that respects read access. - `validity_status` computed against `as_of`; optional `filters.valid_on` (off by default). - Audit events for validity and relation changes.

**Acceptance:** - During v2 processing, v1 hits show `is_latest_version: false` and `newer_version_status: PROCESSING`. After v2 fails terminally, they show `FAILED`. After v2 is published, the flags disappear. - A document that is the target of a `REPEALS` relation from a readable document shows `legally_superseded: true`. If the repealing document is `PRIVATE` to someone else, the flag is absent. - An invalid date range returns `422`. - The currency fields add less than 10% to hybrid-search p95 on the pilot corpus.

#### DKMS-016 — Erasure readiness (no purge endpoint yet)

**Problem:** the design said "keep bytes forever" with no erasure path, which conflicts with GDPR and records-retention law. Stage 1.1 doesn't build the purge itself (that is Stage 2, §5.5). It makes sure the as-built Stage 1 doesn't make a purge impossible.

**Deliver:** - A data inventory: every table, object prefix, log stream, cache and metric that can hold document content or personal data, each with its `document_id` locator. This shows invariant 18 holds, or lists what must change. - Reserved `documents.purge_state` and `legal_hold` columns. Read predicates exclude `purge_state IS NOT NULL`; nothing sets the column yet. - Fixes for any finding: content or titles in audit metadata or logs, query caches not keyed by tenant, objects outside the document prefix, idempotency `response_body` containing titles. - A documented backup-retention window. ADR-015 records the crypto-shredding decision point. - A dry-run CLI (`dkms purge-plan <document_id>`) that lists every artifact a purge would delete, without deleting anything.

**Acceptance:** - For a fixture document with several versions, collections, relations and a completed idempotent upload, `purge-plan` lists 100% of the artifacts found by an independent DB and bucket scan. - A log and audit scan of the E2E test run finds no chunk text and no document titles.

#### DKMS-017 — Stage 1.1 regression, migration rehearsal and release gate

**Deliver:** - A migration rehearsal on a copy of the Stage 1 database (upgrade, verification queries, downgrade). - The full Stage 1 acceptance matrix (§15.3) re-run unchanged. - The Stage 1.1 acceptance matrix (§15.3.1). - Golden-corpus additions (§15.2) and OpenAPI diff evidence. - Updated README flows and runbook entries (dead jobs, `REFRESH_LEXICAL` backfill, visibility changes, `purge-plan`).

**Exit:** all of the Stage 1 and Stage 1.1 gates pass. Stage 1.1 must be complete before real operational data is loaded (§15.4) and before Stage 2 starts.

### Stage 1.2 — Pilot readiness **\[new in v0.4.0, proposed\]**

**Goal:** meet the §15.4 gates so that real documents can be loaded in a restricted internal pilot. No new product features.

| Package | Delivers | Accepted when | Owner |
| --- | --- | --- | --- |
| DKMS-018 Upload scanning | `QUARANTINED` state, scanner integration | An unscanned or infected file cannot be downloaded or indexed | Unassigned |
| DKMS-019 Trusted ingress and encryption | Gateway strips identity headers; direct access blocked; TLS; encrypted database and bucket | Spoofed and direct requests fail in the pilot environment | Unassigned |
| DKMS-020 Storage and recovery | Production S3 provider check; backup/restore of database, objects and model manifest; migration rehearsal on real data | A restore is demonstrated and searchable results match | Unassigned |
| DKMS-021 Operations | Metrics endpoint, dead-job alerts, scheduled reconcile, incident runbooks, automatic CI | An induced dead job raises an alert | Unassigned |
| DKMS-022 Parser sandbox | Parser without network and without the worker's file access (needs an ADR) | A probe from the parser process is refused | Unassigned |
| DKMS-023 Performance | Hybrid search latency, currency overhead, query plans on realistic data | Results recorded against §14.6 and DKMS-015 | Unassigned |
| DKMS-024 Demo and hand-off | `make demo` and operator instructions (MVP-033) | A new developer reproduces it from the README | Unassigned |
| DKMS-025 Data protection position | Written retention and erasure procedure, including manual erasure until Stage 2 | Agreed with the data protection officer | Unassigned |

The Stage 1.1 evidence gaps (backlog S11-018a to S11-018c) are closed in this stage too.

**Exit:** every §15.4 gate is demonstrated. Only then is real data loaded.

### Stage 2 — Production-grade platform integration and security

**Goal:** Convert the Stage 1 service into a production integration component while keeping APIs backward compatible.

**Prerequisite (v0.4.0):** Stage 1.2 complete for anything that touches real data.

Stage 2 is delivered in four parts so that one blocked dependency does not hold the rest:

| Part | Scope | Depends on |
| --- | --- | --- |
| 2a | JWT/OIDC and service accounts | Identity provider and gateway owner |
| 2b | Transactional outbox and Kafka events | A GeoPermit consumer |
| 2c | Case ACLs and sharing policy | Case-policy owner |
| 2d | Purge and legal hold | DPO and records decision (ADR-015) |

Large uploads are independent of these.

**Workstreams:**

- **JWT/OIDC:** built-in issuer/JWKS validation; subject/tenant/role mapping; service accounts; scoped access; phased retirement of legacy identity headers.
- **Authorization:** document ACLs, case-level policies, shared tenant collections, explicit owner/admin semantics; policy checks used by collection browsing/mutation, document reads, downloads, search and reindex. Nesting can be enabled only after defining cycle prevention, moving semantics and inherited ACL policy. **\[v0.3.0\]** Shared tenant collections already exist from Stage 1.1 (`PRIVATE`/`TENANT`). Stage 2 replaces the internals of the Stage 1.1 shared read predicate (§7.5) with ACL and case-policy evaluation, keeping the same function signature and one predicate for every read path. Existing `TENANT` rows map to a "tenant-all-users" grant. Add doc_type-driven sharing policy so that applicant/case material cannot be marked `TENANT` without a case grant.
- **Kafka/event integration:** transactional outbox, publisher, JSON/Avro schemas, `document.stored.v1`, `document.indexed.v1`, `document.index_failed.v1`, `document.version_created.v1`; consumer deduplication and eventual consistency contracts. **\[v0.3.0\]** Add `document.visibility_changed.v1`, `document.validity_changed.v1`, `document.purge_requested.v1` and `document.purged.v1`, and `document.index_dead.v1` for dead-lettered jobs.
- **Operational readiness:** retention of audit metadata, malware scanning, upload quarantine, rate limits, platform dashboards, backups and restore drills, secrets manager, improved ingestion scalability.
- **Data erasure and retention \[v0.3.0\]:** implement §5.5 on top of the Stage 1.1 readiness work.
- Parts: the `purge` endpoint and `DKMS_RECORDS_OFFICER` role; legal hold set/clear APIs; the resumable `PURGE_DOCUMENT` worker job; the tombstone; purge audit and outbox events; and retention rules per `doc_type` that produce purge *proposals* for human approval, never automatic purges.
- Before building, decide with the DPO / records owner between backup aging and crypto-shredding (ADR-015).
- Entry condition: an approved retention and disposition policy (open question 2).
- **Large uploads:** resumable/direct-to-object storage upload protocol with signed limited-lifetime upload URLs and callback verification. Do not enable unrestricted client presigned GET.

**Exit:** enforced JWT mode passes authentication, authorization and audit tests; Kafka outbox replay delivers no lost events; GeoPermit integration test can react to a new indexed document; production network and malware-scan gates are satisfied. **\[v0.3.0\]** The purge of a fixture document removes 100% of the artifacts listed by `purge-plan`, leaves a tombstone, and makes the document undiscoverable by every API and search branch. A purge is refused under legal hold. `document.purged.v1` reaches GeoPermit.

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

**Stale-source handling \[v0.3.0\]:** retrieval returns the Stage 1.1 `currency` block for every passage, and the answer pipeline must use it:

- Each citation carries `is_latest_version`, `legally_superseded` and `validity_status`.
- The context builder labels passages from non-latest, superseded or expired sources as such inside the delimited source block. The model is instructed to say so whenever it relies on them.
- The grounding check fails an answer that presents a superseded or expired provision as currently applicable without that caveat.
- When a newer revision exists in `FAILED` state, the answer states that the latest revision could not be indexed.
- Evaluation adds "stale source" cases (two revisions, and a repealed regulation) to the Stage 3 corpus.

**Exit:** answers link to exact source versions and page/section; stale or superseded sources are always disclosed in the answer **\[v0.3.0\]**; access-isolation tests pass; unsupported claims are reduced to a measured threshold and unanswerable questions are appropriately declined.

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

**Temporal validity \[v0.3.0\]:** builds on data captured since Stage 1.1 (document-level `valid_from`/`valid_to` and `document_relations` with `SUPERSEDES`/`AMENDS`/`REPEALS` and `effective_date`). Stage 5 adds:

- version-level effective periods for consolidated texts;
- as-of resolution, i.e. the set of provisions in force on date D, computed by walking the relation graph with deterministic SQL;
- `as_of` as a first-class search and RAG parameter;
- conflict detection (overlapping validity periods, cycles in the relation graph).

No backfill from model inference: validity data must come from curated metadata or human-approved Stage 4 extractions.

**Retention/legal hold \[v0.3.0\]:** the core purge and legal hold are delivered in Stage 2 (§5.5). Stage 5 extends them to connector-sourced content and to delegated, per-tenant retention administration.

Examples: “Find regulations applying to this parcel as of 2025-06-01”; “Compare the current zoning certificate with the regulation version in force when permit GP-2026-0142 was submitted.” Spatial filters and version/effective-date constraints must be handled with deterministic database predicates before LLM summarization.

**Exit:** geospatial results are reproducible from data predicates; regulatory citations specify effective version/date; policies and tenant isolation remain enforced across all connectors and index backends.

### 11.1 Roadmap summary

| Stage | Minimum outcome | Required dependencies | Notable deferrals |
| --- | --- | --- | --- |
| **1 — Core knowledge repository** *(implemented)* | Upload, collections, extraction/OCR, versions, indexing, vectors, keyword/semantic/hybrid search | FastAPI, PostgreSQL/pgvector, object storage, local embedding runtime | JWT, Kafka, RAG, advanced ACL |
| **1.1 — Stage 1 hardening** *(implemented)* | Tenant visibility, explicit generations/idempotency/fencing, poison-job and idempotency-race fixes, accent-insensitive FTS and identifier search, version-currency and legal-validity metadata, erasure readiness | Implemented Stage 1; `unaccent`, `pg_trgm` extensions | Case ACLs, purge execution, as-of legal queries |
| **1.2 — Pilot readiness** *(proposed)* | The §15.4 gates: scanning, trusted ingress, encryption, restore, monitoring, sandbox, performance, data protection position | Stage 1.1; DPO; a pilot environment | New features |
| **2 — Secure integration** | JWT/OIDC, production ACL, Kafka outbox, hardened ingestion, **data erasure / legal hold** | Identity provider, gateway, Kafka, approved retention policy | Autonomous agents |
| **3 — AI Q&A** | RAG with verified citations and stale-source disclosure | LLM runtime, evaluation corpus, read permissions | Business decision automation |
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
    GP->>GP: Deduplicate event_id, then update permitted workflow projection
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
- Never place raw document text, file bytes, secrets or sensitive extracted metadata into event bodies. **\[v0.3.0\]** Titles are excluded too: consumers fetch them through the API under authorization. This keeps topics free of personal data, so a purge (§5.5) never requires rewriting or compacting topics.
- **\[v0.3.0\]** `document.purged.v1` obliges consumers to delete any cached DKMS-derived data for that `document_id`. `document.visibility_changed.v1` obliges them to invalidate cached authorization decisions.
- DLQ and retry policies should distinguish transient infrastructure errors from permanent authorization or schema errors.
- GeoPermit should trigger BPMN tasks based on its own domain rules. A DKMS `document.indexed.v1` event does not automatically mean the evidence is legally sufficient.

---

## 13. Package/module design

A **single Python repository** with explicit package boundaries and no direct ORM access from controllers or AI adapters:

```text
dms/
├── pyproject.toml, uv.lock, Dockerfile, compose.yaml, alembic.ini, Makefile
├── migrations/            # SQL plus Alembic versions, checksum-pinned
├── src/dkms/
│   ├── main.py, config.py
│   ├── api/               # v1/ routes, schemas/, upload/ receiver, openapi.py, errors.py
│   ├── application/       # services, job queue, pipeline, publication, reconcile, purge plan
│   ├── domain/            # pure rules: identity, authorization, fusion, identifiers, validity
│   ├── ports/             # object store, parser, chunker, tokenizer, embeddings, repositories
│   ├── adapters/          # db/, storage/, parsing/, indexing/, embeddings/, identity/
│   ├── worker/            # scheduler, dispatch, parser child, process hardening
│   ├── embedder/          # embedding service and its backend registry
│   ├── cli/               # reconcile, refresh-lexical, purge-plan, models
│   ├── model_artifacts/, telemetry/
├── tests/                 # unit, contract, integration, security, e2e, gateway, ml, s3_provider
├── eval/                  # golden corpus, queries, runner
└── docs/                  # adr/, design/, plan/, runbooks/, evidence/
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

Required container roles: `dkms-api`, `dkms-worker`, `postgres` (with `vector` extension installed), `object-store` (S3-compatible test implementation), and `embedder` (the embedding runtime, ADR-019). In Compose `embedder` and the worker are in profile `ml` (`make infra-up-ml`); without it search is keyword-only. Compose must use health checks and a private internal network.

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

**Status:** structured logs and readiness exist. There is no metrics endpoint and no tracing: the worker only emits metrics periodically (ADR-011). Delivered in Stage 1.2; the lists below are the target.

**Structured logs:** `timestamp`, `level`, `service`, `instance`, `request_id`, `trace_id`, `tenant_id` (appropriately minimized), `document_id`, `version_id`, `job_id`, `stage`, `duration_ms`, `outcome`, `error_code`. Do not log file contents, raw embeddings, secrets, or potentially sensitive user queries by default.

**Metrics:**

- API throughput, 4xx/5xx rates, p50/p95/p99 latency by endpoint.
- Upload bytes, upload failures, object-store read/write latency.
- Processing queue depth, oldest pending job age, retries, dead jobs, leased-worker expirations.
- Extraction pages per second, OCR fallback rate, OCR failure rate, parser time per document/page.
- Chunk count per file, embedding batch time, model inference errors, indexing duration, reindex backlog.
- FTS, vector and hybrid search p95; recall@K on curated evaluation corpus.
- Indexed-version lag (`current_version_id != search_version_id` age), DB connections, HNSW index size and vacuum health.
- **\[Stage 1.1\]** Dead jobs by `error_code` (alert on any `WORKER_CRASH_LOOP`); claims rejected by fencing; idempotency `IN_PROGRESS`/`REUSED` conflicts; `REFRESH_LEXICAL` backlog; share of search responses with `stale_result_count > 0`; count of documents whose newest revision is `FAILED` while an older one is published.

**Tracing:** end-to-end trace and request ID from GeoPermit through REST and job processing; jobs store parent correlation ID since background traces outlive the original HTTP request.

### 14.4 Backups and disaster recovery

- **PostgreSQL:** PITR or scheduled physical backups plus tested restoration; schema migrations are versioned.
- **\[v0.3.0\] Backup retention vs. erasure:** document the maximum backup and object-version retention window (Stage 1.1, DKMS-016). This window is the residual-copy period stated in every purge record (§5.5). A restore must re-apply purge tombstones recorded after the backup point before the system is reopened; the purge log is the source for that replay.
- **Object storage:** bucket versioning/replication where supported, server-side encryption, lifecycle rules consistent with retention policy; restoring metadata without matching objects is incomplete.
- **Models/config:** archive pinned model artifacts, tokenizer files and pipeline fingerprints; restored indexes must be reproducible.
- **Rebuild:** recovery command can reindex from source originals and extraction artifacts. Reindexing must not overwrite the audit trail.
- Set RPO/RTO with the business owner. Suggested initial *planning targets* for pilot environments are RPO \<= 24 hours, RTO \<= 8 hours, subject to tests; do not claim these as achieved service guarantees.

### 14.5 Capacity and sizing methodology

Define these variables from a representative corpus before committing infrastructure:

- `D`: number of logical documents; `V`: mean revisions/document.
- `C`: mean chunks/version; `E`: embedding dimensions; `b`: bytes per float value.
- Raw dense-vector payload is approximately `D * V * C * E * b` before PostgreSQL row/index overhead. For 1,024-dimensional float32 vectors, `E*b = 4096 bytes` per chunk.
- At 100,000 indexed versions and 20 chunks/version, **2 million embeddings require \~8.2 GB of raw float32 vector values**, *excluding* chunk text, tuple overhead, WAL, replicas and HNSW index overhead. This is an illustrative capacity scenario, not a sizing recommendation.
- OCR CPU/memory throughput, average page count, PDF complexity and multilingual query performance often dominate before vector storage does.

### 14.6 Indicative service objectives (unvalidated targets)

| Metric | Stage 1 pilot target | Measurement |
| --- | --- | --- |
| Metadata GET p95 | \< 300 ms | Warm service, agreed test load |
| Hybrid search p95 | \< 1.5 s | Corpus-specific, including query embedding |
| Async ingestion acceptance | \< 2 s for small files excluding file-transfer time | API timing |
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

**\[Stage 1.1\] Additional tests:**

- *Unit:* identifier extraction and normalization; validity-status computation; currency-flag derivation; RRF with three branches.
- *Integration:* insert-first idempotency under concurrency; the claim/reaper query with a worker killed on every attempt; fencing rejection; generation activation and the partial unique index; `REFRESH_LEXICAL` without re-embedding; migration backfill equivalence.
- *Security:* `TENANT` visibility never crosses tenants; a `TENANT` collection containing `PRIVATE` documents leaks neither count nor title; the `legally_superseded` flag doesn't reveal unreadable documents; audit and logs contain no content.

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
- **\[Stage 1.1\]** Spanish queries typed without accents, with labelled expected passages; permit numbers, article references, BOE identifiers and cadastral references written in several formats; a regulation pair linked by `REPEALS`/`SUPERSEDES` with validity dates; a "poison" PDF that reliably crashes the parser worker; one `TENANT` and one `PRIVATE` document in the same `TENANT` collection.
- Two business-process collections in one tenant with overlapping document membership, a document in no collections, and a private document owned by a different user to test scoped retrieval.

Annotate expected key passages, pages, references, revision behavior and “no answer” examples. Track `Recall@5`, `Recall@10`, `MRR@10`, exact-id retrieval accuracy, citation location correctness and indexing success. Stage 3 adds answer correctness, groundedness, citation precision, abstention and prompt-injection resilience.

### 15.3 Mandatory Stage 1 acceptance matrix

| Requirement | Test | Release gate |
| --- | --- | --- |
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

#### 15.3.1 Stage 1.1 acceptance matrix **\[v0.3.0\]**

Kept as planned. "Second `ACTIVE` generation" is enforced as built by the single version pointer (§5.2).

| Requirement | Test | Release gate |
| --- | --- | --- |
| Migration safety | Upgrade a copy of the Stage 1 DB, compare searchable chunk sets and results, downgrade | Identical results; reversible |
| Backward compatibility | Stage 1 client test suite and OpenAPI diff | No breaking change |
| Tenant visibility | User B reads/searches/attaches A's `TENANT` doc; A's `PRIVATE` doc stays hidden in a shared collection | Pass; zero leakage of counts/titles |
| Cross-tenant isolation with `TENANT` | Tenant B queries matching tenant A `TENANT` content | Zero results |
| Generation integrity | `BUILDING` generation chunks; second `ACTIVE` generation insert | Never searchable; DB rejects |
| Poison job | Worker-killing fixture | `DEAD` after exactly `max_attempts`; old version still searchable |
| Fencing | Reclaimed job's stale worker attempts publish | Rejected; nothing activated |
| Idempotency race | N parallel same-key uploads; same key, different payload | One object/version; `409` on reuse |
| Accent-insensitive search | Unaccented Spanish queries | Expected passages in top 10 |
| Identifier search | Identifiers in alternate formats | Expected chunk at rank 1; exact-ID accuracy ≥ 0.95 |
| Version currency | v2 processing / failed / published | Flags correct in each state |
| Legal validity | Validity range, `REPEALS` relation, unreadable superseding doc | Correct `validity_status`; flag never leaks |
| Erasure readiness | `purge-plan` vs. independent scan; log/audit content scan | 100% coverage; no content found |

### 15.4 Quality/security gates before real production data

**No real operational/government documents** until: gateway strips spoofable headers; direct DKMS access is blocked; TLS and encrypted object storage are enabled; upload scanning/quarantine is operational; secrets are not exposed; tenant/owner/collection isolation tests pass; backup/restore is demonstrated; audit logging and incident runbooks exist; and document retention expectations are documented. **\[v0.4.0\]** Stage 1.2 (§11) delivers these gates. **\[v0.3.0\]** In addition: **Stage 1.1 is complete** (§15.3.1 passes); the backup-retention window is documented; and a written retention/erasure position (even "purge not yet available; requests handled manually under procedure X") has been agreed with the data protection officer.

Because JWT is deferred, **Stage 1 should be treated as internal pilot/restricted production integration only**, not a public self-service DMS. Stage 2 is the expected release milestone for open access through user-facing channels.

---

## 16. Risks, trade-offs and mitigations

| Risk | Severity | Mitigation |
| --- | --- | --- |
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
| **\[v0.3.0\]** Owner-only access makes shared collections unusable | High | Stage 1.1 `TENANT` visibility (DKMS-011); Stage 2 ACLs |
| **\[v0.3.0\]** Over-sharing via `TENANT` visibility (applicant data shared tenant-wide) | High | Default `PRIVATE`; optional role gate; audit; guidance that `TENANT` is for reference knowledge; Stage 2 doc_type sharing policy |
| **\[v0.3.0\]** Stale or repealed regulation cited as current | High | Currency block on every hit; validity and relations metadata; Stage 3 disclosure rule; Stage 5 as-of queries |
| **\[v0.3.0\]** Poison document starves workers | Medium | Attempts counted on every claim, reaper → `DEAD`, parser timeouts \< lease, dead-job alerting |
| **\[v0.3.0\]** Duplicate uploads under client retries | Medium | Insert-first idempotency with lock and takeover |
| **\[v0.3.0\]** Spanish/identifier recall gaps | Medium | `unaccent` configurations, simple vector, identifier branch, golden-corpus gates |
| **\[v0.3.0\]** Inability to honour erasure / storage-limitation obligations | High | §5.5 design; Stage 1.1 readiness and inventory; Stage 2 purge; crypto-shredding decision (ADR-015) |
| **\[v0.3.0\]** Stage 1.1 migration on live Stage 1 data | Medium | Rehearsal on a DB copy, equivalence queries, concurrent index builds, batched backfill, tested downgrade |

### 16.1 Revisit decisions when these thresholds appear

- Consider dedicated vector search when candidate recall/latency or maintenance cost becomes unacceptable with filtered pgvector queries.
- Consider Kafka-backed processing when throughput, cross-service event consumers, or delayed workflows justify operational overhead. Maintain job/idempotency invariants even then.
- Consider external OCR/VLM when scanned diagrams, forms, handwriting or tables fail benchmark quality; mark source confidence and human review requirements.
- Consider an ECM platform only when legal records-management, complex document lifecycles or collaborative editing become major product requirements.
- Consider independent embedding inference deployment when workers/API cannot share a warm model economically.

---

## 17. Architecture decision records (ADRs)

The records live in `docs/adr/`. The founding decisions that v0.3.0 numbered ADR-001 to ADR-010 (Python/FastAPI, PostgreSQL with pgvector, immutable originals, separate API and worker, trusted headers first, database job queue, hybrid retrieval, no LLM in Stage 1, external business references, flat collections) remain accepted and are described in §1–§9.

| ADR | Subject | Status in the file |
| --- | --- | --- |
| 001 | Runtime and dependency lock | proposed |
| 002 | CPU-only torch | accepted |
| 003 | Migration policy | proposed |
| 004 | Upload acceptance | proposed |
| 005 | Version append | accepted |
| 006 | Read APIs | accepted |
| 007 | Collections | proposed |
| 008 | BGE-M3 weights | accepted |
| 009 | Docling parsing | accepted |
| 010 | Chunker | accepted |
| 011 | Metrics and readiness | accepted |
| 012 | Abandoned upload retry and key epochs | proposed |
| 013 | E2E worker pause seam | proposed |
| 014 | Stage 1.1 as-built mapping | accepted |
| 015 | Erasure readiness and purge options | proposed, decisions pending |
| 016 | Retry backoff | accepted |
| 017 | Shutdown release | accepted |
| 018 | OpenAPI completeness | accepted |
| 019 | Embedder service | accepted |

ADRs marked "proposed" for work that has shipped (001, 003, 004, 007, 012, 013) need their status confirmed.

---

## 18. Open questions for implementation kickoff

These do not block the initial architecture, but should be resolved before final production launch.

**State at v0.4.0:** 2, 4, 7 and 8 are open and block real data or integration. 10 is partly resolved. 11 and 12 have working defaults that nobody has ratified. No answer is recorded for 1, 3, 5, 6 or 9. Also open: the upload reservation lease (§8.1) and whether search needs pagination (§6.5).

1. **Tenancy and sharing:** single municipality or multiple organizations? Is visibility always case-scoped, or is tenant-wide reading allowed for shared regulations?
2. **Operational data classes:** which uploaded files contain regulated personal or sensitive data, and what retention/disposition laws apply? **\[v0.3.0\]** This is now an entry condition for the Stage 2 purge workstream. ADR-015 (backup aging vs. crypto-shredding) needs the DPO's answer.
3. **Source formats:** proportion of scanned PDFs, handwritten forms, spreadsheets, plans and large CAD/geospatial files?
4. **Storage platform:** AWS S3-compatible, Azure Blob or an existing internal object store? Is data residency constrained by jurisdiction?
5. **OCR/embedding hardware:** CPU-only first release or existing GPU capacity? Supported language mixture and maximum PDF complexity?
6. **Expected volume:** documents/day, average pages, search QPS, active tenants, current/retained revision ratio?
7. **Identity and case policy:** which upstream component owns authenticated user/tenant mapping, and which authorization service resolves who can view a case?
8. **Document UI and collection UX:** will GeoPermit provide browsing/upload/viewing and collection management UI, or should DKMS eventually ship a generic portal? Are future nested folders or shared collections actually necessary?
9. **AI providers:** are local models required, or may selected queries go to approved hosted providers in later stages?
10. **Regulatory time:** do policy documents require separate `valid_from`/`valid_to` effective dates and supersession relationships (recommended for legal content)? **\[v0.3.0\] Partly resolved:** document-level validity and relations are captured from Stage 1.1. Still open: whether *version-level* effective periods (consolidated texts) are needed, and who curates validity data.
11. **\[v0.3.0\] Tenant sharing policy:** may any owner mark content `TENANT`, or only a publisher role (`TENANT_VISIBILITY_REQUIRES_ROLE`)? Which `doc_type`s must never be `TENANT` before Stage 2 case ACLs?
12. **\[v0.3.0\] Identifier catalogue:** which identifier formats does each tenant use (permit numbering, cadastral references, local ordinance numbering, official gazette IDs)? This feeds `IDENTIFIER_PATTERNS`.

**Default answers for Stage 1:** private tenant scope, owner-only documents and flat owner-only collections by default; no public DKMS UI; managed Postgres and private object storage; PDF/DOCX/TXT/MD, local embeddings, no hosted LLM calls, no irreversible deletion.

**Default answers for Stage 1.1 \[v0.3.0\]:** documents and collections default to `PRIVATE`, and owners may mark them `TENANT` (no role gate) unless the tenant configures one. Validity dates are optional and entered manually. The identifier patterns ship with permit-case, article-reference, BOE and cadastral-reference defaults. Purge remains unavailable; erasure requests follow a documented manual procedure until Stage 2.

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
13. **PostgreSQL `unaccent`** — https://www.postgresql.org/docs/current/unaccent.html *(v0.3.0)*
14. **PostgreSQL `pg_trgm`** — https://www.postgresql.org/docs/current/pgtrgm.html *(v0.3.0)*
15. **RFC 9530 — Digest Fields (`Content-Digest`)** — https://www.rfc-editor.org/rfc/rfc9530 *(v0.3.0)*
16. **GDPR (Regulation (EU) 2016/679)**, Art. 5(1)(e) storage limitation and Art. 17 erasure — https://eur-lex.europa.eu/eli/reg/2016/679/oj *(v0.3.0)*

---

## 20. Recommended immediate next actions

1. Request the outside decisions now, because they depend on other people: retention and erasure (question 2), identity and gateway owner (7), storage platform (4), tenant sharing (11), identifier formats (12).
2. Close the Stage 1.1 evidence gaps (S11-018a to S11-018c) and restore automatic CI.
3. Plan Stage 1.2 as tickets, name an owner for each package, and implement it.
4. Load real pilot data only after every §15.4 gate is demonstrated.
5. Then start the Stage 2 parts whose dependencies are met.

**Definition of Stage 1 success:** GeoPermit can create a business-process collection, associate and upload several documents, revise any document independently, search the authorized collection by keywords and meaning, inspect precise source citations, recover from failed processing, and never inadvertently retrieve another user's or tenant's private content. The AI knowledge layer is valuable before adding an LLM.

**Definition of Stage 1.1 success \[v0.3.0\]:** a department can share process collections and reference regulations across its users without exposing private case files. Search finds Spanish text regardless of accents, and finds permit and cadastral identifiers in any format. Every result says whether it is the latest revision and whether the instrument is still in force. A poison document or a client retry storm can no longer wedge the queue or duplicate versions. Every artifact of a document can be enumerated for a future purge. Stage 1 clients keep working unchanged.

---

*End of document — DKMS-TDD-001 v0.4.0.*