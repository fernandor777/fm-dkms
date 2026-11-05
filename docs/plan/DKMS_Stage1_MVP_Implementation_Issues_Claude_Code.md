# DKMS Stage 1 MVP — Claude Code implementation issues
## Sonnet driver and Haiku 5.5 medium implementation agents

**Document:** DKMS-IMPL-001-CLAUDE · **Version:** 1.0.0 · **Date:** 2026-11-05  
**Baseline:** `DKMS_Technical_Design_v0.2.0.md` (DKMS-TDD-001)  
**Project:** CityHall GeoAI / GeoPermit · **Platform:** Linux x86_64, Python 3.12  
**Status:** implementation specification; no application repository has been built or tested by preparing this document.

## 1. Purpose and MVP boundary

This is an executable backlog specification for **Claude Code**, with **Sonnet as the main driver/reviewer** and **Haiku 5.5 at medium effort** implementing **one issue at a time**. Each issue inherits the shared contracts in sections 2–8. Give an agent those contracts, its entire issue, and the current repository; an issue title alone is insufficient. Commit each accepted issue before starting a dependent one. The parent agent reviews correctness and security; completion text from a child is not test evidence.

Deliver a single Python modular monolith with independent API and worker processes, PostgreSQL/pgvector, S3-compatible originals, and locally computed multilingual dense embeddings. It must store PDF/DOCX/TXT/Markdown, retain immutable versions, extract/OCR, index, support keyword/semantic/hybrid search, and organize documents into user-owned collections.

**Folders mean flat collections in this MVP.** Collections have many-to-many document membership; they are not object-storage directories. A user can create “Building permit procedure” and “Regulations”, associate a regulation with both, and filter search by either. There is no nested hierarchy, directory/ZIP bulk importer, browser file-tree UI, or inherited permission model. Upload several files using separate requests and the same `collection_ids`. This preserves the supplied design's explicit Stage 1 boundary. If nested folders become mandatory, revise the design and add hierarchy/cycle/move/authorization issues before implementing them.

Also deferred: JWT/OIDC, Kafka, RAG answer generation, LLM calls, reranking, BPMN integration, public sharing, full ACLs, irreversible document deletion, external vector databases, and a full frontend. No Java service, Flyway runtime, Redis, or Celery is required.

### 1.1 Concrete product acceptance

1. Alice creates a private collection and uploads three different supported documents into it; status is immediately durable and processing is asynchronous.
2. The worker indexes them, including a scanned English or Spanish PDF. Keyword, semantic and hybrid search return citations with actual version/page/section provenance.
3. Alice adds a second collection and associates an existing document without copying objects, chunks or vectors.
4. Alice uploads v 2: downloading v 1 is unchanged; current pointer moves immediately; default search retains v 1 until v 2 is atomically published.
5. Worker restart, expired lease, duplicate request and out-of-order completion preserve these guarantees.
6. Bob cannot enumerate, download, inspect jobs/chunks/extractions, attach, or search Alice's private content. A tenant administrator acts only within the administrator's own tenant.
7. Detaching or archiving a collection never deletes its documents, original versions or derived indexes.

## 2. Decisions agents must share

| Concern | Binding MVP decision |
|---|---|
| Application | FastAPI; synchronous SQLAlchemy 2.0 + psycopg 3; Pydantic 2 request/response DTOs |
| Execution | Sync route functions for blocking services; worker is a separate OS process; OCR in a killable child process |
| Transactions | Application service owns short `Session.begin()` boundaries; repositories never commit; no DB transaction across object IO, parsing or embedding |
| Identity | Trusted `X-User-Id`, `X-Tenant-Id`, optional allowlisted `X-User-Roles`; owner is never client JSON |
| Read access | Same tenant AND (owner OR document visibility TENANT OR trusted DKMS_ADMIN) |
| Write access | Same tenant AND (owner OR trusted DKMS_ADMIN); collections PRIVATE only |
| Defaults | PRIVATE documents and collections; allow explicit TENANT only on document creation; collection membership grants no document permission |
| Storage | Immutable server-generated keys; stream via authenticated API; no public bucket or returned object keys |
| Migrations | Alembic revision chain; explicit PostgreSQL SQL permitted; one migration runner |
| Jobs | PostgreSQL queue, `FOR UPDATE SKIP LOCKED`, leases + increasing fencing generation |
| Search | Exact cosine vector scan initially; SQL authorization before candidate limit; FTS + exact identifiers + RRF |
| Embeddings | BAAI/bge-m 3, 1024-dimensional normalized float 32 dense vectors; no instruction prefix; same revision/preprocessing for queries and documents |
| Publication | Per-version active generation + document search pointer; all DB publication changes atomic |
| Collections | Flat; OR across requested collection IDs, AND with other filters; `EXISTS` prevents duplicates |
| Test infrastructure | Docker Compose owns reference Postgres and HTTP S3 emulator; no nested Docker/Testcontainers requirement |
| Change control | No silent schema, API, version or model changes; record ADR and update contracts when changing a decision |

### 2.1 Clarifications added to the source design

These resolve implementation gaps rather than changing the product scope:

- Introduce explicit `index_generations`, per-version `active_index_generation_id`, and a job `run_key`; otherwise reindexing and fenced publication are underspecified.
- Treat an extraction as one generation's output; retries produce separate unpublished generations. Preserve prior generations instead of deleting ready data in place.
- Store document visibility explicitly in `documents` (the baseline access policy needs it although the core-table summary omits it).
- Add tenant-safe composite keys to every resource relation, not only collections.
- Define a durable upload reservation with allocated object/version IDs so crash cleanup can distinguish in-flight uploads from orphans.
- Default publication chooses the highest successfully indexed version number and never regresses. A newer uploaded but unindexed revision does not prevent an older successful revision from becoming searchable.
- `SUPERSEDED` describes a historical version's default-search role; its indexed generation remains usable for authorized explicit historical retrieval.
- Initial search is bounded top-k with `next_cursor=null`; do not pretend that candidate-limited vector search provides an exhaustive total count or stable deep pagination.

## 3. Environment audit and pinned toolchain

### 3.1 What was actually inspected

The following observations are from the **ChatGPT working container**, not Fernando's future Linux/Claude Code host. Re-run MVP-001 on the target workstation. No Docker daemon, image build, PostgreSQL instance, application tests, OCR pipeline, or BGE model inference was available/executed here.

| Item | Observed 2026-11-05 | Assessment |
|---|---|---|
| OS/CPU | Ubuntu 24.04.3 LTS; x 86_64 | Suitable development host |
| Python | 3.12.14 | Suitable exact runtime; use project venv |
| uv | 0.13.5 | Existing installation is usable; project tool pin below is 0.13.7 |
| Pydantic | 2.14.1 in shared runtime | Do not reuse shared runtime; project pin is 2.14.3 |
| DKMS packages | FastAPI, SQLAlchemy, Alembic, psycopg, boto 3, Docling, sentence-transformers, torch, pytest, httpx, Ruff, mypy absent | Create isolated environment; no need to alter system Python |
| Docker / psql | Neither executable found | Container integration/build verification blocked in this environment |
| Tesseract | 5.3.4; `eng` and `osd`, no `spa` | Insufficient for Spanish OCR acceptance; worker image installs English + Spanish data |
| Resources | About 9.7 GiB visible RAM, no swap; about 60 GiB free workspace | ML/OCR full stack may be constrained; limits/cgroup allocation must be checked on actual host |

**Recommendation:** edit and run unit tests with host Python 3.12 and uv; run migration, storage, queue, search, concurrency and end-to-end tests against containers. Use the same application Docker build for CI and reference build/test. A container is not required to build a pure Python wheel, but is the reproducibility boundary for native ML/OCR dependencies. Planning host size: 16 GiB RAM and 25+ GiB free disk; 24–32 GiB is more comfortable when API and worker each load BGE-M3. These are planning estimates, not measured DKMS requirements.

### 3.2 Exact Python package baseline

Package releases and metadata were checked against PyPI on 2026-11-05. A combined `uv pip compile --python-version 3.12` of the direct dependencies below completed successfully during document preparation: **188 packages resolved in 12.19 seconds**. The resolver reported two normalization warnings in upstream version metadata; MVP-002 should retain and inspect resolver output rather than suppress warnings. This proves dependency metadata resolution only; it does **not** prove imports, native-wheel execution, model compatibility, security status, or end-to-end behavior. MVP-002 must generate the actual committed `uv.lock` with hashes, then MVP-004/MVP-020 verify runtime behavior.

| Placement | Direct pins |
|---|---|
| Interpreter / package manager | Python **3.12.14**; uv **0.13.7** |
| API/base runtime | `fastapi==0.162.0`, `pydantic==2.14.3`, `pydantic-settings==2.16.2`, `uvicorn==0.54.0`, `python-multipart==0.0.33` |
| Persistence/storage | `SQLAlchemy==2.0.57`, `alembic==1.20.1`, `psycopg[binary]==3.3.8`, `pgvector==0.5.1`, `boto3==1.43.125` |
| Shared HTTP client | `httpx==0.28.1` |
| ML optional extra `ml` | `docling==2.147.0`, `sentence-transformers==6.2.0`, `transformers==5.22.1`, `torch==2.15.0` |
| Dev dependency group | `pytest==9.2.0`, `pytest-cov==7.1.0`, `pytest-timeout==2.4.0`, `ruff==0.17.4`, `mypy==2.4.1`, `build==1.6.1` |
| Local/test service group `s3dev` | `moto[server,s3]==5.2.5` |
| Build backend | `hatchling==1.33.0` |

Use `requires-python = ">=3.12,<3.13"` and `.python-version` = `3.12.14`. Pin direct dependencies with `==`; pin all transitive packages through `uv.lock`, including Starlette, botocore, tokenizers, NumPy, Docling subpackages and Hugging Face Hub. Do not independently guess Starlette versions. SQLAlchemy 2.0.57 is a deliberate continuation of the source design's 2.0 baseline; the 2.1 line exists but is not required here. Docling 2.148.0 was visible on the audit date; 2.147.0 is the selected initial pin.

The plain PyPI `torch==2.15.0` dependency resolution is the initial portable baseline; device is explicitly `cpu` unless a separately tested GPU profile is selected. A PyPI Linux torch wheel may bring substantial CUDA dependencies even when running on CPU. MVP-002 must measure image size and check CPU wheel availability on the official PyTorch index. If switching to a CPU-specific distribution, record its **exact available version/build, index, hashes and lock changes**; do not invent a `+cpu` wheel or make a global extra-index fallback. GPU/CUDA/ROCm configuration is outside MVP acceptance.

### 3.3 Images and model artifacts

Registry metadata was queried without a Docker daemon. These are observed **multi-platform index digests**, not proof that an image has run:

| Purpose | Image candidate and observed immutable index digest |
|---|---|
| Python application base | `python:3.12.14-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e` |
| PostgreSQL + extension | `pgvector/pgvector:0.8.7-pg16-bookworm@sha256:0dd3149a06e4579a0d70d8fef9945636cd514005e7237deb27f9b67886f8dc4f` |
| Local HTTP S3 emulator | Build own `s3dev` target from Python base + locked `moto[server,s3]==5.2.5`; do not depend on an unverified third-party image tag |
| API/worker/test | Build from repository Dockerfile; identical lock, worker adds `ml` extra and OCR OS packages |

The pgvector tag fixes extension **0.8.7** and Postgres **major 16**, not inherently a Postgres patch. Inspection of the selected amd64 image configuration reported `PG_VERSION=16.15-1.pgdg12+2`; this was registry configuration inspection, not SQL execution. MVP-004 must execute `SHOW server_version` and `SELECT extversion FROM pg_extension WHERE extname='vector'`, compare the patch against the current supported PostgreSQL 16 security baseline, and record both values. If the observed digest contains an outdated PostgreSQL patch, replace it with a verified patched image, commit the new digest and evidence, then run migrations/tests. Do not confuse Python's `pgvector==0.5.1` adapter with the DB extension version.

MVP-004 creates `infra/images.lock.json`: image name/tag, index/platform digest, platform, inspection date, actual Python/Postgres/vector/OS package versions. Install worker Tesseract plus `eng`/`spa` traineddata and libmagic if used. Resolve exact Debian package versions from a dated Debian snapshot; record versions and traineddata SHA-256 values. The initial spec does not invent apt versions. Locking OS packages and verifying the image are explicit infrastructure deliverables, required before the full-stack gate.

**Embedding artifact pin:** `BAAI/bge-m3` revision **`5617a9f61b028005a4858fdac845db406aefb181`**, returned by Hugging Face model metadata on the audit date. MVP-020 verifies that this revision loads with the selected stack, lists actual downloaded files and SHA-256 hashes, and records licenses. Disable remote code execution (`trust_remote_code=False`); prefer safetensors. The application never follows mutable `main` during startup. Pin Docling layout/table artifacts and OCR data separately in `models/manifest.json`; a Docling Python package pin alone does not lock its model artifacts.

### 3.4 Required host preflight (run before implementation)

MVP-001 implements `scripts/preflight.sh`, with no automatic installation or destructive actions:

```bash
uname -m
cat /etc/os-release
python3 --version
uv --version
git --version
docker version
docker compose version
free -h
df -h .
tesseract --version                 # optional host check
# Also inspect cgroup memory.max where present and report daemon reachability.
```

Use Docker Engine with Compose v 2 and a working daemon; select and record the actual installed supported versions in `docs/environment.md` rather than forcing a system-wide Docker upgrade from this document. Lack of `psql` on host is harmless: use `docker compose exec postgres psql`. If Docker is unavailable, unit tests can proceed; integration/build/ML release gates remain explicitly **blocked**, not passed. Do not substitute SQLite for PostgreSQL.

## 4. Repository and development approach

```text
dkms/
  AGENTS.md       CLAUDE.md
  .claude/agents/dkms-implementer.md
  pyproject.toml   uv.lock   .python-version
  Dockerfile      compose.yaml      compose.test.yaml
  alembic.ini     Makefile          .env.example
  migrations/{env.py,versions/,sql/}
  src/dkms/
    main.py config.py
    api/{dependencies.py,errors.py,schemas/,v1/}
    domain/{identity.py,documents.py,collections.py,jobs.py,indexing.py,search.py}
    application/{document_service.py,collection_service.py,version_service.py,
                 indexing_service.py,search_service.py}
    ports/{object_store.py,parser.py,chunker.py,embeddings.py,repositories.py}
    adapters/
      db/{models/,repositories/,session.py,scope.py}
      storage/s3.py
      parsing/{text.py,docling.py}
      embeddings/bge_m3.py
      indexing/{chunker.py,postgres_search.py}
      identity/trusted_headers.py
    worker/{main.py,scheduler.py,pipeline.py,subprocess_parser.py}
    cli/{main.py,cleanup.py,models.py}
    telemetry/
  tests/{unit,integration,contract,security,e2e,ml,golden_corpus}
  scripts/{preflight.sh,ci.sh,demo.sh,lock_images.py}
  infra/{images.lock.json,proxy/}
  models/manifest.json
  docs/{contracts.md,api.md,environment.md,operations.md,progress.md,adr/}
```

Do not create empty modules solely to imitate this tree; add each module when its issue needs it. Domain dataclasses/protocols import neither FastAPI nor SQLAlchemy. API models are not ORM models. SQLAlchemy mapped `metadata_json` uses SQL column name `metadata` to avoid Declarative's reserved attribute.

Use dependency injection through app factory `create_app(settings: Settings | None = None) -> FastAPI`. Avoid import-time connections, migrations, model downloads or ML imports in base-only unit tests. Sync sessions are request/use-case scoped and never shared across threads. Worker heartbeat uses its own session and connection.

### 4.1 Required Make targets and test tiers

| Target | Required behavior |
|---|---|
| `make bootstrap` | Check Python/uv, create `.venv`, `uv sync --frozen --group dev`; never rewrite lock |
| `make check` | `uv lock --check`, Ruff check/format check, mypy project code, contract snapshot tests |
| `make test-unit` | `uv run --frozen pytest tests/unit tests/contract`; no network, Docker, weights or Postgres |
| `make infra-up` | Start persistent local Postgres + local S3 emulator; health checks; initialize bucket explicitly |
| `make migrate` | One-shot Alembic upgrade with migration role; no API-start migration |
| `make test-integration` | Disposable Compose project with real PostgreSQL/pgvector and HTTP S3 emulator; include security/concurrency tests; deterministic embeddings only here |
| `make test-e2e` | Separate API + worker processes against disposable services; deterministic parser/embedder only if marker says so |
| `make models-fetch` | Download pinned artifacts deliberately, verify hashes; no request-triggered downloads |
| `make test-ml` | Worker test image, real Docling/Tesseract + real BGE-M3; required before MVP complete |
| `make build` | Frozen Docker build + Python wheel build; report image/wheel IDs |
| `make demo` | Run idempotent owner/tenant/collection/version/search workflow against isolated demo data |
| `make verify` | Fast checks + integration + process E2E; report ML gate separately until explicitly run |

Compose services: `postgres`, `s3dev`, `storage-init`, `migrate`, `api`, `worker`, `test`, `test-ml`. Runtime API defaults to `DKMS_EMBEDDING_BACKEND=bge_m3` for semantic/hybrid use; base-only API can run keyword mode with semantic returning 503. One API process and one worker process are the initial model-memory profile; restrict concurrency. A fake provider is accepted only in tests and an explicitly labelled local test configuration. `ENVIRONMENT=production` must reject fake parser/embedding/storage adapters.

The S3 emulator is a test/local convenience, **not** durable production object storage. Its state may be reset when restarted; persistent local demo mode must document this limitation. A pilot uses a configured private S3-compatible store with an adapter contract smoke test. Do not claim Moto validates production IAM, encryption, object locking or provider durability.

Test stack owns lifecycle. Do not mount the Docker socket inside the test container or start Testcontainers within Compose. A shell trap must save logs and tear down only the unique disposable project, including test volumes. It must never run `down -v` on the developer's persistent Compose project. Host dependencies can be run against the same services by explicit DSNs; the reference CI path runs tests in the test image.

### 4.2 Migration policy: the Flyway equivalent

Use **Alembic**, one tool for both SQLAlchemy schema and PostgreSQL-specific DDL. Alembic tracks revisions in `alembic_version`; unlike Flyway it does not automatically provide SQL-file checksums. Keep numbered immutable migrations plus `migrations/checksums.json` checked in CI. Do not also add Flyway or ad-hoc startup DDL.

- `0001_documents_uploads_audit`: documents, versions, references, upload reservations/idempotency and audit.
- `0002_collections`: collections/memberships and tenant-safe constraints.
- `0003_index_pipeline`: extension, profiles, jobs, generations, extractions, chunks, embeddings, deferred active-generation links and indexes.
- Subsequent changes use new revisions; one head, no edited released revision. MVP-006/007/008 own these initial files serially.
- Use explicit SQL for extension, composite deferrable FKs, constraint triggers, GIN and vector types. Alembic `op.execute()` may read checked-in SQL through a deterministic package-relative path. Ship SQL files in wheel/container if referenced at runtime.
- `CREATE EXTENSION vector` may require privileged bootstrap outside the app migration role on managed services. Check installed extension version; never silently upgrade it on API startup.
- Schema owner/migrator differs from runtime API and worker roles. No runtime `create_all`, schema creation, superuser or DDL grants. Runtime cannot rewrite original version fields.
- For development test empty→head; also upgrade a populated pre-change fixture to head. Downgrade only in disposable testing for revisions explicitly reversible. Production rollback = tested backup/restore or forward fix; do not drop originals to make a downgrade pass.
- Generate `alembic upgrade head --sql` as review evidence; inspect autogeneration manually. `alembic check` is useful for supported metadata objects but cannot prove custom SQL constraints/triggers are correct.

## 5. Canonical database contracts

All UUIDs are server-generated UUID4 except chunk UUID5. All timestamps are `TIMESTAMPTZ`, UTC. Text subject/tenant IDs are opaque validated strings, not necessarily UUIDs. Use named constraints, text + CHECK for state enums, JSONB for bounded metadata, and no cascade deletion of originals. Numeric ranges and uniqueness below are DB constraints as well as DTO validation.

### 5.1 Shared tenant keys and invariants

Every resource table has `tenant_id TEXT NOT NULL`. Resource tables with UUID `id` have `PRIMARY KEY(id)` and `UNIQUE(tenant_id,id)`. Denormalized document/version/generation relations use composite FKs so a row cannot point across tenants or documents. Index FK join/filter columns. Request identifiers and opaque IDs are limited to 128 characters without control characters.

| Table | Canonical fields and keys |
|---|---|
| `documents` | `id, tenant_id, owner_user_id, title TEXT(1..512), description TEXT NULL, doc_type TEXT NULL, language TEXT CHECK in ('en','es','und'), metadata JSONB DEFAULT '{}', visibility TEXT DEFAULT 'PRIVATE' CHECK in ('PRIVATE','TENANT'), lifecycle_status TEXT DEFAULT 'ACTIVE' CHECK in ('ACTIVE','ARCHIVED'), current_version_id UUID NULL, search_version_id UUID NULL, row_revision BIGINT DEFAULT 1 CHECK >0, created_by, created_at, updated_at`. Unique `(tenant_id,id)`. Index `(tenant_id,owner_user_id,lifecycle_status,created_at DESC,id DESC)`; additional tenant/shared listing index as justified. |
| `document_versions` | `id, tenant_id, document_id, version_number INT >0, object_key TEXT UNIQUE, sha256 CHAR(64), size_bytes BIGINT >0, mime_type TEXT, original_filename TEXT, source_client TEXT NULL, index_status TEXT, active_index_generation_id UUID NULL, error_code TEXT NULL, error_summary TEXT NULL, created_by, created_at`. Unique `(document_id,version_number)`, `(tenant_id,document_id,id)`. FK `(tenant_id,document_id)`→documents. SHA is lowercase hex; validate at DB level. Original field mutation blocked. |
| `document_references` | `tenant_id,document_id,ref_type TEXT(1..64),ref_id TEXT(1..256),relation_kind TEXT DEFAULT 'RELATED'`; PK all five; FK document. Index `(tenant_id,ref_type,ref_id,document_id)`. No external DB FK. |
| `collections` | `id,tenant_id,owner_user_id,name TEXT(1..200),description TEXT NULL,visibility='PRIVATE',parent_id UUID NULL CHECK IS NULL,context_type TEXT NULL,context_id TEXT NULL,context_system TEXT NULL,lifecycle_status ACTIVE/ARCHIVED,row_revision BIGINT DEFAULT 1 >0,created_by,created_at,updated_at`. Type/ID null together or both present/nonblank; system requires pair. Unique `(tenant_id,id)`; owner/state and context indexes per baseline. Names need not be unique. |
| `collection_documents` | `tenant_id,collection_id,document_id,added_by,added_at`; PK `(tenant_id,collection_id,document_id)`. Composite tenant FKs to both resources, `ON DELETE RESTRICT`; reverse index `(tenant_id,document_id,collection_id)`. Archive keeps rows. |
| `upload_operations` | `id,tenant_id,actor_user_id,endpoint_scope TEXT,idempotency_key TEXT,request_hash CHAR(64),status IN_PROGRESS/COMMITTED/ABANDONED,lease_until,document_id UUID,version_id UUID,object_key TEXT UNIQUE,result_status INT NULL,result_body JSONB NULL,created_at,updated_at`. Unique `(tenant_id,actor_user_id,endpoint_scope,idempotency_key)`; allocations may precede resource creation, so document/version allocations are not FKs until committed. Tenant/document IDs in response are validated before replay. Lease protects object staging. Keep successful records throughout MVP (no automatic expiry that permits duplicate retries). |
| `audit_events` | `id,tenant_id,document_id UUID NULL,collection_id UUID NULL,document_version_id UUID NULL,actor_user_id,request_id,action TEXT,outcome TEXT,metadata JSONB,occurred_at`. Index tenant/time. Nullable resource refs for denials may be opaque requested IDs without FK; never copy foreign resource names. Runtime INSERT only (no UPDATE/DELETE). |
| `embedding_profiles` | `id,tenant_id,model_id,model_revision,dimensions INT CHECK =1024,normalized BOOL CHECK true,distance_metric TEXT CHECK ='cosine',preprocessing_hash CHAR(64),active BOOL,created_at`; unique partial index on tenant WHERE active; exact model identity immutable. Each tenant gets equivalent profile metadata for initial model; profile ID participates in pipeline identity. |
| `processing_jobs` | `id,tenant_id,document_id,document_version_id,kind INDEX_VERSION/REINDEX_VERSION,pipeline_fingerprint CHAR(64),run_key UUID,status PENDING/LEASED/RETRY_WAIT/SUCCEEDED/DEAD,step TEXT,attempts INT DEFAULT 0,max_attempts INT DEFAULT 5,next_attempt_at,lease_owner TEXT NULL,lease_until TIMESTAMPTZ NULL,claim_generation BIGINT DEFAULT 0,last_error_code,last_error_detail,created_at,updated_at`. Composite version FK. Unique `(tenant_id,document_version_id,kind,pipeline_fingerprint,run_key)`; partial unique `(tenant_id,document_version_id)` WHERE status in PENDING/LEASED/RETRY_WAIT; index on claimable due jobs. |
| `index_generations` | `id,tenant_id,document_id,document_version_id,job_id,claim_generation,pipeline_fingerprint,embedding_profile_id,status BUILDING/READY/FAILED,chunk_count INT NULL,created_at,ready_at NULL`. Unique `(tenant_id,document_id,document_version_id,id)`, `(job_id,claim_generation)`. Composite FKs to version/job/profile. Generation output belongs to exactly one fenced attempt. |
| `extractions` | `id,tenant_id,index_generation_id,document_id,document_version_id,parser_id,parser_version,options_hash,structured_json_object_key,extracted_text_object_key NULL,page_count INT NULL,language_detected TEXT,status BUILDING/READY/FAILED,created_at`. Unique generation ID (one extraction/generation); composite FK generation. Retry creates another generation, not an overwrite of READY extraction. |
| `chunks` | `id,tenant_id,document_id,document_version_id,index_generation_id,extraction_id,ordinal INT >=0,content TEXT,content_hash CHAR(64),page_start INT NULL,page_end INT NULL,section_path JSONB array,char_start INT NULL,char_end INT NULL,token_count INT >0,source_locator JSONB,language_config TEXT CHECK in ('english','spanish','simple'),search_vector TSVECTOR NOT NULL,identifier_vector TSVECTOR NOT NULL`. Unique `(extraction_id,ordinal)`, `(tenant_id,id)`; composite FKs enforce extraction/generation/version agreement; GIN indexes both vectors and lookup index `(tenant_id,index_generation_id,ordinal)`. |
| `chunk_embeddings` | `tenant_id,chunk_id,embedding_profile_id,embedding VECTOR(1024),content_hash CHAR(64),created_at`; PK `(tenant_id,chunk_id,embedding_profile_id)`; tenant-safe FKs. Check embedding is finite, nonzero and normalized in application before insert; dimensions constrained by vector type. Start without HNSW/IVFFlat. |

`TEXT(n..m)` above means `TEXT` plus explicit length CHECK, not a literal PostgreSQL type. Bound descriptions to 4,000 characters and metadata to 16 KiB encoded JSON, with <=50 top-level keys. Do not permit identity, visibility, object keys or pointers inside metadata to affect behavior.

### 5.2 Pointer and immutability constraints

The following additional **referenced unique keys and child FKs** are required. Implement all named lineage columns as NOT NULL unless already specified nullable; a generic tenant-only FK is insufficient.

| Referenced table and additional UNIQUE key | Child relation |
|---|---|
| `processing_jobs(tenant_id,document_id,document_version_id,id)` | generation `(tenant_id,document_id,document_version_id,job_id)` |
| `index_generations(tenant_id,document_id,document_version_id,id)` | extraction and chunk `(tenant_id,document_id,document_version_id,index_generation_id)` |
| `extractions(tenant_id,document_id,document_version_id,index_generation_id,id)` | chunk `(tenant_id,document_id,document_version_id,index_generation_id,extraction_id)` |
| `chunks(tenant_id,id)` | embedding `(tenant_id,chunk_id)` |
| `embedding_profiles(tenant_id,id)` | generation and embedding `(tenant_id,embedding_profile_id)` |

The final publication service additionally verifies that every chunk embedding uses its generation's profile and that its content_hash equals the chunk hash. These cross-row checks occur inside the locked publication transaction; presence of an embedding row alone is not enough.

Add deferred composite FKs after table creation:

```sql
FOREIGN KEY (tenant_id, id, current_version_id)
  REFERENCES document_versions (tenant_id, document_id, id)
  DEFERRABLE INITIALLY DEFERRED;
-- Same structure for documents.search_version_id.
FOREIGN KEY (tenant_id, document_id, id, active_index_generation_id)
  REFERENCES index_generations
    (tenant_id, document_id, document_version_id, id)
  DEFERRABLE INITIALLY DEFERRED;
```

Referenced unique keys must exist exactly as listed. Every generation/extraction/chunk composite relation includes the same document/version IDs, not just tenant. Migration tests deliberately attempt same-tenant wrong-document pointer assignments. A deferred constraint trigger verifies a non-null active generation is READY and belongs to its version; a non-null search pointer has a READY active generation. Do not prohibit SUPERSEDED versions from retaining ready generations.

Trigger or column-level DB permissions prevent UPDATE of version `document_id,tenant_id,version_number,object_key,sha256,size_bytes,mime_type,original_filename,created_by,created_at`. Operational index fields remain mutable. Never recycle an original object key. Object-store overwrite protection is enforced by adapter conditional PUT where supported plus unique keys; S3 ETag is not the source SHA-256.

### 5.3 Processing/publication rules

- Upload commits `document_versions.index_status=QUEUED` and job PENDING. Worker claim increments attempt and fencing generation and sets PROCESSING; retryable failure produces RETRY_WAIT; terminal produces FAILED/DEAD. A failed reindex does not invalidate an existing READY published generation.
- Version state values follow the baseline: STORED, QUEUED, PROCESSING, READY, RETRY_WAIT, FAILED, SUPERSEDED. Job state remains authoritative for a reindex already serving an old ready generation; expose both in processing DTO.
- Each new claim creates a generation UUID and extraction UUID. Restarted/expired attempts cannot reuse another attempt's generation.
- Stage bounded chunks/vectors for that private generation, then perform publication under locked job and document rows. All worker paths acquire locks in **job→document→version** order. Upload does not acquire job locks; reindex locks document then inserts a job without waiting on an existing job row. Never invert worker lock order.
- Verify `status=LEASED`, owner, `claim_generation`, and `lease_until > clock_timestamp()` within final transaction. Check exact expected row counts, all hashes/dimensions/profile identity and READY prerequisites.
- Mark generation/extraction READY, switch version active generation, and mark job SUCCEEDED atomically. If candidate version number exceeds current searchable number (or no search pointer), advance search pointer; if same published version is reindexed, replace its active generation; if older, keep document search pointer. Never change upload current pointer during indexing.
- Previous default-search version becomes SUPERSEDED when a higher version publishes. A late lower revision may become SUPERSEDED immediately. Reindex of a historical revision never promotes it over a newer searchable version.
- Search joins only active READY generations. No job-status-based hiding of an already published version while reindexing.
- Metadata `row_revision` increments on document mutations, including pointer changes. New-version concurrency uses required `expected_current_version_id`, not a stale whole-document ETag. Collections use ETag/If-Match for metadata/archive only.

## 6. Typed service and adapter contracts

MVP-005 creates these frozen dataclasses/protocols and the complete DTO module; no `dict`-shaped catch-all requests or untyped repository returns. The following is a signature specification; ellipses in protocol methods mean implementation is supplied by later issues.

```python
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Literal, Protocol
from uuid import UUID

JsonScalar = str | int | float | bool | None
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]

@dataclass(frozen=True)
class IdentityContext:
    tenant_id: str
    user_id: str
    roles: frozenset[str]
    request_id: str

@dataclass(frozen=True)
class ExternalReference:
    ref_type: str
    ref_id: str
    relation_kind: str = 'RELATED'

@dataclass(frozen=True)
class CreateDocumentCommand:
    title: str
    description: str | None
    doc_type: str | None
    language: Literal['en', 'es', 'und']
    visibility: Literal['PRIVATE', 'TENANT']
    metadata: dict[str, JsonValue]
    references: tuple[ExternalReference, ...]
    collection_ids: tuple[UUID, ...]
    source_client: str | None

@dataclass(frozen=True)
class NewVersionCommand:
    expected_current_version_id: UUID
    source_client: str | None

@dataclass(frozen=True)
class ValidatedUpload:
    local_path: Path
    original_filename: str
    mime_type: str
    size_bytes: int
    sha256: str

@dataclass(frozen=True)
class UploadAccepted:
    document_id: UUID
    version_id: UUID
    version_number: int
    job_id: UUID
    index_status: Literal['QUEUED']

@dataclass(frozen=True)
class StoredObject:
    key: str
    checksum_sha256: str
    size_bytes: int
    content_type: str

class ObjectStore(Protocol):
    def put_stream(self, key: str, stream: BinaryIO, *,
                   size_bytes: int, sha256: str, content_type: str) -> StoredObject: ...
    def open_stream(self, key: str) -> AbstractContextManager[BinaryIO]: ...
    def stat(self, key: str) -> StoredObject: ...
    def iter_objects(self, prefix: str, *, older_than: datetime) -> Iterator[StoredObject]: ...
    def delete(self, key: str) -> None: ...  # internal cleanup only

@dataclass(frozen=True)
class ExtractedBlock:
    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    source_locator: dict[str, JsonValue]

@dataclass(frozen=True)
class ParsedDocument:
    blocks: tuple[ExtractedBlock, ...]
    canonical_text: str
    page_count: int | None
    language: Literal['en', 'es', 'und']
    parser_id: str
    parser_version: str
    options_hash: str
    warnings: tuple[str, ...]

class DocumentParser(Protocol):
    def parse(self, input_file: Path, mime_type: str, *,
              language_hint: str, timeout_seconds: int) -> ParsedDocument: ...

@dataclass(frozen=True)
class IndexedChunk:
    id: UUID
    ordinal: int
    content: str
    content_hash: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int
    token_count: int
    source_locator: dict[str, JsonValue]

class Chunker(Protocol):
    def chunk(self, document: ParsedDocument, *, extraction_id: UUID,
              max_tokens: int = 512, overlap_tokens: int = 64
              ) -> tuple[IndexedChunk, ...]: ...

class EmbeddingProvider(Protocol):
    model_id: str
    model_revision: str
    dimensions: int
    preprocessing_hash: str
    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    def embed_query(self, query: str) -> list[float]: ...

@dataclass(frozen=True)
class JobLease:
    job_id: UUID
    tenant_id: str
    document_id: UUID
    version_id: UUID
    worker_id: str
    claim_generation: int
    lease_until: datetime
    pipeline_fingerprint: str
    attempt: int

@dataclass(frozen=True)
class GenerationReceipt:
    generation_id: UUID
    extraction_id: UUID
    embedding_profile_id: UUID
    expected_chunk_count: int
    pipeline_fingerprint: str

@dataclass(frozen=True)
class SearchFilters:
    collection_ids: tuple[UUID, ...] | None
    document_types: tuple[str, ...]
    reference_type: str | None
    reference_id: str | None
    version_ids: tuple[UUID, ...]  # only allowed with explicit scope

@dataclass(frozen=True)
class SearchCommand:
    query: str
    mode: Literal['keyword', 'semantic', 'hybrid']
    filters: SearchFilters
    version_scope: Literal['published', 'explicit']
    limit: int

@dataclass(frozen=True)
class Candidate:
    chunk_id: UUID
    document_id: UUID
    version_id: UUID
    rank_value: float

class SearchRepository(Protocol):
    def keyword_candidates(self, identity: IdentityContext, command: SearchCommand,
                           *, candidate_limit: int) -> list[Candidate]: ...
    def vector_candidates(self, identity: IdentityContext, command: SearchCommand,
                          embedding: Sequence[float], *, embedding_profile_id: UUID,
                          candidate_limit: int) -> list[Candidate]: ...
```

Service entry points (all synchronous; signature notation below):

```text
DocumentService.create(identity: IdentityContext, command: CreateDocumentCommand,
                       upload: ValidatedUpload, *, idempotency_key: str) -> UploadAccepted
VersionService.append(identity: IdentityContext, document_id: UUID,
                      command: NewVersionCommand, upload: ValidatedUpload,
                      *, idempotency_key: str) -> UploadAccepted
CollectionService.create(identity: IdentityContext, command: CreateCollectionCommand) -> CollectionView
CollectionService.patch(identity: IdentityContext, collection_id: UUID,
                        command: PatchCollectionCommand, *, expected_revision: int) -> CollectionView
CollectionService.archive(identity: IdentityContext, collection_id: UUID,
                          *, expected_revision: int) -> None
CollectionService.attach(identity: IdentityContext, collection_id: UUID,
                         document_id: UUID) -> MembershipResult
CollectionService.detach(identity: IdentityContext, collection_id: UUID,
                         document_id: UUID) -> None
JobQueue.claim(worker_id: str, *, lease_seconds: int) -> JobLease | None
JobQueue.heartbeat(lease: JobLease, *, lease_seconds: int) -> bool
JobQueue.fail(lease: JobLease, *, code: str, retryable: bool) -> None
IndexingService.stage(lease: JobLease, parsed: ParsedDocument,
                      chunks: Sequence[IndexedChunk], vectors: Sequence[Sequence[float]]) -> GenerationReceipt
IndexingService.publish(lease: JobLease, receipt: GenerationReceipt) -> PublicationResult
SearchService.search(identity: IdentityContext, command: SearchCommand) -> SearchResponse
```

MVP-005 also defines `CreateCollectionCommand(name,description,context_type,context_id,context_system)`, `PatchCollectionCommand` with an explicit changed-fields set (omitted differs from null), `CollectionView` with all public collection fields/revision, `MembershipResult(collection_id,document_id,created:bool)`, and `PublicationResult(version_id,generation_id,promoted:bool)`. Read repositories return frozen view DTOs or `None`, never lazily loaded ORM objects beyond session lifetime.

Repository classes accept an injected `Session` and expose narrow SQL operations (`lock_document_for_write`, `get_readable_version`, `insert_version`, `insert_job`, `authorize_active_collections`, `fetch_candidates`). They do not begin/commit transactions. Use a small session factory/unit-of-work context in application services; avoid a generic repository framework. Queue methods each own their short transaction because they are complete use cases.

## 7. HTTP contracts and limits

All routes use `/v1`, JSON snake_case, ISO-8601 UTC timestamps and UUID strings. Pydantic models use `extra='forbid'`. Validation is 422; missing/invalid identity is 401. For authenticated callers, missing or inaccessible resource IDs return the same 404 body. No tenant owner or privilege selection in request bodies.

### 7.1 Endpoint matrix

| Route | Request / success contract |
|---|---|
| `POST /v1/collections` | JSON create fields above; 201 + Location + ETag `"1"`; private flat collection |
| `GET /v1/collections` | Owner/admin scoped; optional paired context filters; cursor list |
| `GET /v1/collections/{id}` | 200 CollectionView + strong ETag `"<row_revision>"` |
| `PATCH /v1/collections/{id}` | Whitelisted metadata fields; If-Match required; 428 if absent, 412 if stale; 200 + new ETag |
| `DELETE /v1/collections/{id}` | Archive; If-Match required; 204; retained documents/memberships; already archived + current ETag is 204 |
| `POST /v1/collections/{id}/documents` | `{"document_id":"uuid"}`; 201 new membership, 200 replay; independently authorize both resources |
| `DELETE /v1/collections/{id}/documents/{document_id}` | Authorized idempotent detach 204; authorize document even if association missing |
| `GET /v1/collections/{id}/documents` | Cursor list readable documents, current/search IDs, no unauthorized counts |
| `POST /v1/documents` | Multipart `file` + `metadata` form string containing CreateDocument JSON; required Idempotency-Key; 202 UploadAccepted + links |
| `POST /v1/documents/{id}/versions` | Multipart `file` + `metadata` JSON `{expected_current_version_id,source_client?}`; required Idempotency-Key; 202; version conflict 409 |
| `GET /v1/documents` | Cursor list; optional authorized collection/doc_type/reference filters |
| `GET /v1/documents/{id}` | DocumentView incl. current/search pointers, revision and processing summary |
| `GET /v1/documents/{id}/versions` | Authorized ordered immutable version history; cursor list |
| `GET /v1/documents/{id}/versions/{vid}/content` | Authorized streamed original; safe Content-Disposition attachment; never direct public object URL |
| `GET /v1/documents/{id}/versions/{vid}/extraction` | Published active generation's summary/structured blocks; 409 INDEX_NOT_READY if none; historical ready version allowed |
| `GET /v1/documents/{id}/versions/{vid}/chunks` | Cursor list active generation's chunks; include generation ID; never staging rows |
| `GET /v1/documents/{id}/processing` | Both document pointers; version status and active generation; jobs with attempts, step, safe errors; paginated version entries |
| `POST /v1/documents/{id}/versions/{vid}/reindex` | JSON `{}`; owner/admin; 202 job ID; concurrent active job 409 REINDEX_ALREADY_RUNNING; no new binary version |
| `POST /v1/knowledge/search` | SearchCommand JSON; 200 SearchResponse; strict no-silent-fallback policy |
| `GET /health/live`, `/health/ready` | Liveness independent of models; readiness checks configured DB/storage/model needs with bounded timeouts |

Do not add document hard-delete endpoints. Missing `parent_id` is accepted; **any supplied `parent_id`**, even null, is rejected in Stage 1 request DTOs. `visibility` cannot be set on collection requests. Client-supplied `tenant_id`, `owner_user_id`, version pointers, object keys or model profile IDs are rejected.

### 7.2 Upload and pagination details

Initial caps (configurable, fingerprint relevant limits where processing changes): 25 MiB original, 200 PDF pages, 100 MiB aggregate uncompressed DOCX, 1,000 DOCX ZIP entries, compression ratio <=100, 1 million extracted characters, 5,000 chunks/version, metadata 16 KiB, <=20 collections/upload/filter, search query 1..2,000 characters, limit 1..50. Reject oversized original 413, unsupported/mismatched type 415, malformed/empty file 422. Parser-only discoveries become typed FAILED jobs after durable 202. Limits are a starter pilot policy, not performance guarantees.

Validate extension/MIME/content structure together; do not trust request Content-Type alone. Decode TXT/MD as strict UTF-8 (BOM permitted); no lossy binary-to-text fallback. DOCX is ZIP with expected Office parts, not any ZIP. Reject path traversal, encrypted PDF without password support, macros and external resource fetching. Local temp files use server names, are removed in finally blocks and never enter object keys.

Use an outer ASGI receive/body limit plus multipart spool handling to bound memory **before** full multipart parsing; stream/hash file into a capped private temp file. Content-Length alone is insufficient. API does validation/storage only; parsing/OCR/embedding run in worker.

Lists use `limit` default 20/max 100, opaque base 64url cursor `(created_at,id)` sorted DESC, or `(version_number,id)` for history; validate cursor and all filters on every call. Response `{items:[...],next_cursor:null|string}`. No global counts. Search remains top-k, no deep cursor.

### 7.3 Example requests and responses

Metadata form string on first upload:

```json
{
  "title": "Building permit procedure",
  "description": "Staff guidance",
  "doc_type": "PROCESS_GUIDE",
  "language": "es",
  "visibility": "PRIVATE",
  "metadata": {"department": "Planning"},
  "references": [{"ref_type":"PROCESS_DEFINITION","ref_id":"BUILDING_PERMIT","relation_kind":"RELATED"}],
  "collection_ids": ["c07acd0e-4f6b-4583-88e2-a44ac7c83644"],
  "source_client": "geopermit"
}
```

Upload response:

```json
{
  "document_id":"20f12500-3786-4cbd-993d-e910696cfe61",
  "version_id":"78fb7215-0a52-4b56-bda9-76badbd9d16d",
  "version_number":1,
  "job_id":"5bd5493d-cccb-4a6c-8592-c5c8e4bbac31",
  "index_status":"QUEUED",
  "links":{"document":"/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61","processing":"/v1/documents/20f12500-3786-4cbd-993d-e910696cfe61/processing"}
}
```

```json
{
  "query":"requisitos para construir cerca de un humedal",
  "mode":"hybrid",
  "filters":{"collection_ids":["c07acd0e-4f6b-4583-88e2-a44ac7c83644"],"document_types":["PROCESS_GUIDE"]},
  "version_scope":"published",
  "limit":10
}
```

Search defaults: mode hybrid, filters empty, scope published, limit 10. `collection_ids` omitted = no collection filter; supplied empty = 422. Reference type/ID require a pair. `version_scope=explicit` requires nonempty `version_ids` (max 20); each version must independently be readable, or whole request returns 404. Published scope rejects version_ids. All requested collection IDs must be active/readable before retrieving any candidate.

`SearchResponse` has `query,mode,results,next_cursor=null,index_note`. Each result has `document_id,version_id,version_number,extraction_id,chunk_id,title,snippet,page_start,page_end,section_path,source_locator,score,score_type,source{document_url,version_content_url}`. Snippet <=600 Unicode characters, plain text; no raw HTML. score_type = `keyword_rank`, `cosine_similarity`, or `rrf`; scores are not probabilities. An empty result is 200. If real query embedding is unavailable, semantic/hybrid return 503 EMBEDDING_UNAVAILABLE; keyword still works. Never silently substitute fake vectors or hybrid→keyword.

Errors use `application/problem+json` fields `type,title,status,detail,code,request_id`. Additional codes: IDEMPOTENCY_KEY_REUSED 409, UPLOAD_IN_PROGRESS 409 + Retry-After, COLLECTION_NOT_FOUND 404, DOCUMENT_NOT_FOUND 404, VERSION_CONFLICT 409, COLLECTION_ARCHIVED 409 for an otherwise authorized known resource, PRECONDITION_REQUIRED 428, PRECONDITION_FAILED 412, UNSUPPORTED_FILE_TYPE 415, UPLOAD_LIMIT_EXCEEDED 413, INVALID_DOCUMENT 422, INDEX_NOT_READY 409, REINDEX_ALREADY_RUNNING 409, EMBEDDING_UNAVAILABLE 503. Sanitized detail only; no traceback, SQL, key, model path or other tenant data.

## 8. Algorithms to implement exactly

### 8.1 Idempotent storage acceptance

1. Authenticate and validate upload stream/metadata; compute SHA-256 and bounded file size. Authorize resource access without leaking IDs. Compute request hash over canonical JSON (sorted keys, normalized ordered set fields), file SHA/size/MIME/display filename, endpoint/document ID and expected-current-version ID. Bind key to tenant + actor + endpoint scope (including target document for versions).
2. In a short transaction reserve `upload_operations` with generated document/version IDs, deterministic unique object key and a 15-minute lease. Same key + different hash =409. COMMITTED replay reauthorizes current access and returns original 202 body **before evaluating now-stale version preconditions**. Same live IN_PROGRESS =409 Retry-After. Take over an expired reservation only via locked state transition, using the same allocated key/IDs and validating existing object checksum.
3. Write original object outside DB transaction, verifying checksum/size. Key uses SHA-256 of opaque tenant ID as path segment plus generated document/version UUIDs, never raw user filename or subject ID. Refresh operation lease if slow IO approaches deadline. Same-key conditional-put collision is accepted only if checksum/size match.
4. Final short transaction: lock operation and document when applicable; reauthorize and lock collections in sorted UUID order; check ACTIVE; for append verify required expected-current ID; allocate next number under document row lock. Insert document/version/references/memberships/job/audit, move current pointer, store accepted response, mark operation COMMITTED. Commit once.
5. Storage failure commits no document/version/job. Final DB failure leaves operation/object for retry/reconciliation. Lost HTTP response after commit replays exact IDs; never creates another version. Changed bytes with same key fail. Two append requests with same expected pointer and different keys produce one winner; the loser receives 409.

Reservation rows are ancillary upload state; successful document metadata still follows the design's object-write→atomic document/version/job commit. Do not hold a DB lock while uploading. Use PostgreSQL clock for lease decisions.

### 8.2 Durable worker queue

Claim one due PENDING/RETRY_WAIT or expired LEASED job using SKIP LOCKED, attempts < max_attempts; atomically increment `attempts` and `claim_generation`, set lease owner, lease_until and PROCESSING state. Expired/exhausted jobs are fenced and terminalized separately so they cannot remain unclaimable forever. Default lease 300s, heartbeat every 30s, poll idle interval 1s, graceful shutdown deadline 30s. Parent process heartbeats while parsing child runs.

Heartbeat and fail use conditional UPDATE on ID + owner + generation + status and unexpired lease. Zero affected rows means lease lost: stop work, never publish. Retry delay = uniform(0,min(300,2^attempts)) seconds. Tests inject clock/randomness; no arbitrary sleeps. Transient examples: object-store/model temporary outage, recoverable DB disconnect. Terminal examples: unsupported/encrypted/corrupt file, exceeded limits, profile/dimension mismatch. Sanitize stack traces into private logs, public typed code only. DB connection loss after commit is resolved by rereading job state, not blindly publishing again.

Reference claim SQL (the queue service also updates the version/job step consistently):

```sql
WITH candidate AS (
    SELECT id
    FROM processing_jobs
    WHERE attempts < max_attempts
      AND (
        (status IN ('PENDING', 'RETRY_WAIT') AND next_attempt_at <= clock_timestamp())
        OR (status = 'LEASED' AND lease_until < clock_timestamp())
      )
    ORDER BY next_attempt_at, created_at, id
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE processing_jobs AS j
SET status = 'LEASED',
    lease_owner = :worker_id,
    lease_until = clock_timestamp() + make_interval(secs => :lease_seconds),
    attempts = j.attempts + 1,
    claim_generation = j.claim_generation + 1,
    updated_at = clock_timestamp()
FROM candidate c
WHERE j.id = c.id
RETURNING j.*;
```

All scheduler work is a trusted internal capability across configured tenants; its DB credentials and worker identity are never exposed as user-request impersonation. The service still preserves each job's tenant lineage. A separate reaper handles expired jobs at max_attempts, under the same fence/lock rules, and marks their unfinished generations FAILED without altering ready active generations.

### 8.3 Extraction, chunking and vector validation

`canonical_text` is normalized Unicode NFC, CRLF→LF, blocks joined with `\n\n`. Preserve text and citations; do not invent missing PDF/DOCX page numbers. Each block source locator has canonical start/end offsets. Chunk offsets are half-open **Unicode character** indices in canonical text, not bytes or tokenizer positions. `content == canonical_text[char_start:char_end]`; normalize before computing offsets. Section path is metadata, not silently prepended to content. PDF page numbers are 1-based; DOCX/TXT/MD pages null unless the source parser genuinely provides them.

Use the pinned BGE tokenizer with max 512 tokens including special tokens and overlap 64; prefer block/page/heading boundaries and fall back to bounded tokenizer windows for long blocks. Map token windows back to source offsets with a supported fast tokenizer; do not reconstruct text by joining decoded subwords. Assert progress, positive nonempty text, complete coverage outside deliberate whitespace, and bounded overlap. Chunk ID=UUID5(extraction_id,decimal ordinal); hash=SHA-256 UTF-8 content. Pipeline hash includes parser/options/artifact hashes, normalization algorithm version, tokenizer/model revision, chunker settings, embedding preprocessing and schema pipeline version.

Embedding provider must return count=input count, finite 1024 values each, nonzero unit norm within tolerance 1e-3; query path uses exactly the same normalization/revision. Batch initially 4 documents on CPU, benchmark before increasing. Reject truncated/non-finite results; no all-zero substitutes. A deterministic 1024-dim fake is for relational/ranking contract tests only and never used for retrieval quality claims.

### 8.4 Authorized retrieval and ranking

One shared SQL scope builder applies tenant, document read policy, document ACTIVE, active READY generation, current `search_version_id` (or explicit authorized version IDs), reference/doc_type and collection EXISTS filter. Use this builder in lexical/vector queries and final hydration. Validate all requested collection IDs; mixed valid+invalid fails 404. Use one short REPEATABLE READ read transaction for authorization, candidate selection and hydration so a membership/archival change cannot create mismatched scope within a response. Query embedding is computed beforehand without a DB transaction; authoritative scope checks still occur afterward.

Language configuration: en→english, es→spanish, und→simple. `search_vector = to_tsvector(language_config::regconfig,content)`; `identifier_vector = to_tsvector('simple',content)`. Parameterize query text and filter values; language config selected from a fixed allowlist. Lexical query builds bounded candidates with FTS and exact document title/reference identity matches. For a title/reference-only hit use the earliest chunk of the published generation as a real citation anchor. Define lexical ordering as exact-identifier/title match DESC, FTS rank DESC, chunk_id ASC; use `websearch_to_tsquery` per fixed config and simple config for identifiers. Recompute vectors when inserted; metadata title/reference changes are not in MVP but future changes must not require stale chunk title vectors.

Exact vector query: join authorized published chunks/profile; ORDER BY `embedding <=> :query_vector`, chunk_id; LIMIT50. No ANN index in MVP. Keyword/semantic scores are returned only with their named type. Hybrid takes top 50 from each branch; rank starts 1; missing branch contributes 0; `RRF=1/(60+r_keyword)+1/(60+r_vector)`; dedup by chunk_id; ORDER score DESC, chunk_id ASC; take user limit. A chunk in two matching collections appears once. Do not cap globally before applying authorization or fill gaps using unauthorized candidates.

## 9. Issue index and execution order

This table is a valid topological implementation order. Dependencies refer to issue IDs, not elapsed time estimates. Most issues should fit one focused agent session; splitting rules appear in section 11.

| ID | Deliverable | Depends on |
|---|---|---|
| MVP-001 | Target-host preflight and environment report | none |
| MVP-002 | Package/model policy and exact project lock | 001 |
| MVP-003 | Repository/app factory/settings/error skeleton | 002 |
| MVP-004 | Frozen images and isolated Compose test harness | 003 |
| MVP-005 | Domain/DTO/protocol contracts and fixtures | 003 |
| MVP-006 | Core documents/versions/uploads/audit migration | 004,005 |
| MVP-007 | Collections/membership migration | 006 |
| MVP-008 | Jobs/generations/extraction/vector migration | 007 |
| MVP-009 | Trusted identity and authorization primitives | 005,008 |
| MVP-010 | S3 streaming/immutable-key adapter | 004,005 |
| MVP-011 | Bounded upload and format validation | 003,005 |
| MVP-012 | First upload + atomic metadata/job acceptance | 006–011 |
| MVP-013 | Append version and request replay concurrency | 012 |
| MVP-014 | Authorized metadata/history/content APIs | 013 |
| MVP-015 | Collection APIs and attachment invariants | 009,012,014 |
| MVP-016 | Leased queue, heartbeat, retries and shutdown | 008,009 |
| MVP-017 | Plain-text/Markdown parsing and artifact schema | 005,011 |
| MVP-018 | Docling PDF/DOCX + basic bilingual OCR | 004,017 |
| MVP-019 | Token-aware deterministic chunks/provenance | 017,018 |
| MVP-020 | Pinned model artifacts and BGE adapter | 002,004,005 |
| MVP-021 | Worker extraction/chunk/vector staging | 010,016–020 |
| MVP-022 | Fenced atomic publication and version pointers | 021 |
| MVP-023 | Processing/reindex/extraction/chunk APIs | 014,022 |
| MVP-024 | Shared authorized search scope | 015,022 |
| MVP-025 | Keyword and exact-identifier retrieval | 024 |
| MVP-026 | Exact semantic retrieval and RRF | 020,024,025 |
| MVP-027 | Search HTTP schema and citations | 026 |
| MVP-028 | Auditing, telemetry and readiness | 015,023,027 |
| MVP-029 | Upload/generation reconciliation | 012,022,028 |
| MVP-030 | Isolation/concurrency/failure regression suite | 023–029 |
| MVP-031 | Real OCR/embedding quality and capacity gate | 018–020,027,030 |
| MVP-032 | Build/CI/security boundary and reproducibility | 028–031 |
| MVP-033 | Operations/demo/CLI handoff and release evidence | 029–032 |

## 10. Detailed implementation issues

Every issue must include changed-file list, actual command/exit-code evidence, acceptance-case evidence and remaining blockers in its handoff. Tests listed below verify observable behavior; avoid tests that merely restate helper implementations. Existing relevant checks remain green.

### MVP-001 — Inspect the actual Linux host

**Goal:** decide what runs locally and what requires containers without confusing this document's authoring environment with the target host. **Dependencies:** none.

**Files:** `scripts/preflight.sh`, `docs/environment.md`, initial `docs/progress.md`.

**Implementation:** implement section 3.4 checks, including Python patch, architecture, Docker client/server/Compose reachability, disk, RAM/cgroup limits, optional OCR languages. Do not print environment secrets or automatically install packages. Classify checks required/optional and return nonzero for missing required build/integration prerequisites. State local unit-only mode explicitly when Docker is absent. Record proxy/network availability needed for registries, PyPI and model downloads without persisting credentials.

**Acceptance:** script succeeds on a suitable host, gives actionable missing-Docker/daemon errors, and preserves host configuration. Report whether Python 3.12 is adequate and whether an image is needed for OCR/native dependencies. Do not mark unavailable infrastructure as a skipped success.

**Validation:** run script; review captured version report. Host audit is the deliverable; no application tests required.

### MVP-002 — Lock project packages and artifact policy

**Goal:** exact, isolated dependencies before feature agents work. **Dependencies:**001.

**Files:** `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`, `docs/adr/001-runtime-lock.md`.

**Implementation:** use pins in 3.2; base dependencies, optional `ml` extra, dependency groups `dev`/`s3dev`, Hatchling backend. Declare wheel source layout. Resolve and commit a genuine lock containing hashes; do not copy this document's temporary resolver output as a project lock. Keep CPU/GPU dependency decision explicit. Determine whether CPU-specific torch wheels exist and record chosen source/size. Freeze all transitive packages. No ML import is required to install the base API package.

**Acceptance:** clean base `uv sync --frozen --group dev` and `uv lock --check` succeed; installing the ml extra resolves reproducibly; package wheel builds; re-running frozen sync does not change lock. Record conflicts by package and apply the narrowest documented pin change if necessary. Artifact revisions remain separate from package versions.

**Validation:** lock check, clean-venv base imports, `uv run --frozen python -m build`; full ML runtime acceptance is 020/031, not inferred from lock resolution.

### MVP-003 — Build app/settings/problem skeleton

**Goal:** testable application without infrastructure side effects. **Dependencies:**002.

**Files:** app factory, settings, API errors, Makefile, unit fixture, AGENTS.md and CLAUDE.md (including the section 11 import).

**Implementation:** Pydantic Settings env prefix `DKMS_`; typed environment/auth/backend settings, DSNs, S3 endpoint/bucket/region, upload limits, worker limits, model paths/revision. Secrets use SecretStr and redacted logs. Sync SQLAlchemy factory can be configured but connects lazily. Add health/live and RFC-style problem handlers; map framework validation to section 7 schema. Configure Ruff/mypy/pytest markers. AGENTS.md captures shared invariants; CLAUDE.md imports it and records the Sonnet/Haiku medium workflow from section 11.

**Acceptance:** `create_app(test_settings)` imports without DB/S3/network/weights; health/live 200; unexpected exceptions produce sanitized 500; invalid DTO422 consistent with error schema. Production config rejects development fake backends and debug tracebacks.

**Validation:** unit tests for settings/error mappings/app factory; `make check` can run offline after dependencies installed. Readiness dependency checks arrive in 028.

### MVP-004 — Create frozen container build and Compose harness

**Goal:** repeatable integration environment with owned lifecycle. **Dependencies:**003.

**Files:** Dockerfile targets `base`, `api`, `worker`, `test`, `test-ml`, `s3dev`; Compose files, `.env.example`, scripts/ci.sh, images.lock.json.

**Implementation:** start from 3.3 digests, uv 0.13.7, frozen sync; copy uv.lock before source for caching. Worker adds `ml` and pinned snapshot OCR/libmagic packages. Nonroot runtime, bounded writable temp, read-only model cache; install only selected extras per target. S3dev runs `moto_server -H 0.0.0.0 -p 5000` from locked package. Postgres healthcheck and version probe, storage-init idempotently creates test bucket, migration one-shot separate from API/worker. Compose reference tests receive service-network DSNs; host ports bind loopback only. Test project name unique per run; trap retains failure logs before cleanup.

**Acceptance:** observed Python/Postgres/vector/Tesseract versions and image digests recorded; Postgres patch current for supported 16 baseline; `eng` and `spa` available; two isolated test projects do not share rows/objects/volumes; persistent dev volumes survive integration teardown. No Docker socket in test image. Dependency install cannot rewrite lock.

**Validation:** build base/test/s 3dev/worker, start infra, execute version SQL and S3 PUT/GET smoke; archive logs. If blocked by registry/package access, mark blocked with exact command; do not downgrade silently.

### MVP-005 — Freeze typed contracts and test builders

**Goal:** prevent low-context agents inventing incompatible APIs. **Dependencies:**003.

**Files:** domain, ports, API schemas, docs/contracts.md, tests/contract, test factories.

**Implementation:** materialize sections 5–8 into typed definitions; complete public DTO fields/defaults and error enum. Define lifecycle/job/index enums and command validation once. Create fixture builders for tenantA/Alice, tenantA/Bob, tenantB/Alice and tenantA admin with stable test UUIDs. Freeze multipart JSON schema, search scope, nullable/omitted PATCH semantics, problem response and pagination structure. Define parser/artifact schema_version=1.

**Acceptance:** contract tests validate representative requests/responses; reject unknown identity/pointer/parent fields; valid en/es/und and paired context/reference fields; defaults exactly match 7. Type checking covers protocol implementations when added; no HTTP/ORM dependency in domain imports.

**Validation:** offline tests; check OpenAPI fragment or schema snapshots with readable diffs. Shared contract additions are allowed only as narrow recorded changes; no fabricated stub success methods.

### MVP-006 — Migrate documents, versions, uploads and audit

**Goal:** tenant-safe immutable source records. **Dependencies:**004,005.

**Files:** migration 0001, models/documents.py, models/uploads.py, models/audit.py, migration checksums/test suite.

**Implementation:** tables 5.1 including explicit document visibility/references, state/length/hash/size checks and version unique number. Deferred composite current/search version FKs and immutability trigger. Upload operation reservation schema supports object-before-metadata protocol. Audit table initially permits nullable requested resource IDs. Runtime/migrator grants separated; no create_all in startup/tests. Model row mapping keeps domain DTOs detached.

**Acceptance:** raw SQL attempts cross-tenant and same-tenant wrong-document pointers fail; duplicate version numbers fail; updates to original key/hash/bytes fail; operational index status remains writable; rollback removes all newly inserted source metadata.

**Validation:** empty DB→0001 and constraint/permission tests on real Postgres; inspect generated SQL. Active generation FK/trigger arrives 0003, so current/search readiness trigger is completed there.

### MVP-007 — Migrate flat collections and memberships

**Goal:** database-enforced same-tenant grouping. **Dependencies:**006.

**Files:** migration 0002, collection models/repository insert primitives, migration tests.

**Implementation:** use exact collection/membership design 5.1: PRIVATE-only, parent NULL, context pair check, owner/state/context indexes, composite FKs, reverse membership index, no cascading content deletion. Enforce context lengths and nonblank names. No arbitrary unique-name constraint or folder hierarchy.

**Acceptance:** duplicate association yields one row; cross-tenant attach fails even via raw SQL; non-null parent/TENANT collection rejected; collection archive retains associations; direct deletion of a linked collection is restricted.

**Validation:** 0001→0002 with populated document fixture; raw constraint integration tests. API behavior is 015; do not introduce routes in this issue.

### MVP-008 — Migrate durable indexing state and vectors

**Goal:** generation-scoped private staging and publication schema. **Dependencies:**007.

**Files:** migration 0003 and models/indexing.py/jobs.py, named indexes/triggers, profile seed command, SQL review.

**Implementation:** create vector extension through bootstrap privilege; tables in 5.1 with tenant/document/version-safe composite keys. Use fixed VECTOR(1024), GIN vectors, due-job partial index and one-active-job-per-version index. Add deferred active-generation/published-readiness constraints 5.2. Provide explicit profile seeding via CLI using pinned manifest, no model downloads in migration. Update checksum manifest.

**Acceptance:** wrong-dimension insert fails; chunks cannot refer to another version's extraction; search pointer cannot commit against BUILDING generation; historical generation remains valid; two active jobs/version fail; runtime roles cannot alter schema or immutable originals.

**Validation:** fresh head migration and populated 0002→0003; inspect vector extension version/index definitions; `alembic heads` exactly one. Full metadata custom trigger tests are required; autogeneration is insufficient.

### MVP-009 — Resolve identity and centralize authorization

**Goal:** same policy on every read/write/search path. **Dependencies:**005,008.

**Files:** identity adapter/dependency, db/scope base policy, authorization helpers, security tests.

**Implementation:** strict trusted header parsing: user/tenant 1..128 chars, no blank/control/duplicate values; allowlist `DKMS_ADMIN`, unknown roles grant nothing. Request ID generated if absent/invalid. Select header mode explicitly; documented private network/proxy boundary. Bind owner/tenant from IdentityContext. Provide `document_read_predicate`, `document_write_predicate`, `collection_owner_predicate`; tenant condition is always outside parenthesized owner/admin/TENANT conditions. Worker system identity is internal, never accepted via header.

**Acceptance:** same subject in another tenant cannot read; same-tenant Bob can read explicit TENANT docs but cannot append/associate them; tenant admin cannot access another tenant; inaccessible resources uniformly 404; missing identity 401. Denials contain no foreign title/count.

**Validation:** table-driven policy plus raw SQL integration tests for owner/shared/admin/tenant combinations. Gateway spoof-header test is 032; header parsing alone is not an authentication boundary.

### MVP-010 — Implement immutable streaming S3 adapter

**Goal:** original bytes remain intact and retrievable. **Dependencies:**004,005.

**Files:** ports/object_store.py, adapters/storage/s 3.py, integration storage tests.

**Implementation:** implement ObjectStore including context-managed streaming close, stat, paginated age-filtered listing, delete for internal cleanup. Bounded SDK connection/read timeouts; bounded retries. Use unique server key, expected SHA/size, explicit content type and checksum metadata; conditional create/no-overwrite where supported. Do not compare ETag to SHA. Missing object becomes typed StorageNotFound, unavailable store StorageUnavailable. S3 emulator endpoint uses explicit path-style and dummy credentials; production uses configured credentials/provider chain without embedded secrets.

**Acceptance:** bytes roundtrip/hash; overwrite with different bytes denied; idempotent same bytes validated; stream closes on client disconnect; SDK errors sanitized; iterator handles >one list page. No collections in keys.

**Validation:** HTTP-level S3 emulator tests with actual boto 3 adapter; failure injection for interrupted PUT and missing object. Provider smoke contract is 032.

### MVP-011 — Bound and validate file upload input

**Goal:** upload validation does not permit memory exhaustion or disguised unsupported input. **Dependencies:**003,005.

**Files:** upload receiver/validator, DTO multipart decoding, fixtures, unit/API tests.

**Implementation:** section 7.2 streaming size/hash/temp rules; enforce total multipart body and file limits, metadata size/key count and <=20 collection IDs. Use MIME signature and format structural validation, fixed supported allowlist; inspect DOCX ZIP entry paths, counts, uncompressed size and ratio without extracting unsafe paths. Reject NUL/binary TXT, bad UTF-8 and empty files. Sanitized display filename can retain Unicode but strips path/control; never used as disk path. Cleanup temp files for success/error/disconnect. PDF page/encryption detection may defer to worker if unavailable cheaply; document which validation happens after 202.

**Acceptance:** oversize chunked request 413 even without Content-Length; fake .pdf/.docx 415/422; ZIP bomb/path entry rejected; metadata identity fields 422; valid supported fixtures return ValidatedUpload with correct hash. No parser/model execution in upload route.

**Validation:** bounded multipart API tests and malicious fixture tests; assert temporary directory cleaned and no DB/S3 side effects on early rejection.

### MVP-012 — Accept initial document atomically and idempotently

**Goal:** durable 202 with exact source/version/job/membership semantics. **Dependencies:**006–011.

**Files:** document_service, upload operation repository, document upload route, application/integration tests.

**Implementation:** algorithm 8.1 with optional collection_ids and references. Reserve operation and allocate keys; write object; final transaction revalidates all collections under locks, inserts doc/v 1/links/job/audit, current pointer and stored response. Source_client descriptive only. Seed/load tenant model profile/pipeline fingerprint from validated local configuration. Generate initial job run_key from upload operation UUID. On validation of any collection failure abort all source metadata. Response 202 Location points to document, include processing link.

**Acceptance:** valid upload persists one version/job and correct links; storage failure no source metadata; DB failure leaves reconciliable object; same-key same-request replay identical IDs; changed body 409; concurrent same-key no duplicates; mixed unauthorized collection list creates nothing. New document begins search_version_id null.

**Validation:** API+Postgres+HTTP S3 integration tests; inject failure after PUT and after commit before response. Confirm transaction never spans network IO using instrumentation or explicit service boundary review.

### MVP-013 — Append immutable versions under concurrency

**Goal:** revisions never overwrite history. **Dependencies:**012.

**Files:** version_service, append route, concurrency tests.

**Implementation:** required expected_current_version_id in multipart JSON; same reservation/upload protocol. Lock document and check authorization/precondition in final transaction. Use locked max/current version number +1; unique constraint as backstop. Original version immutable; membership unchanged. Idempotency lookup/replay precedes stale expected-current evaluation for a successful retry, while access is always rechecked. Concurrent distinct-key stale appends fail 409; leftover object reconciled later.

**Acceptance:** sequential v 1/v 2 retained hashes/keys; v 2 current pointer immediately, v 1 search pointer retained; duplicate content with new key creates allowed new version; same-key retry creates none; parallel requests using same expected pointer produce exactly one accepted append. No changes to collection membership or v 1 object.

**Validation:** real concurrent independent DB sessions/API requests synchronized with barriers, not timing sleeps; lost-response replay test and raw immutable-field update test.

### MVP-014 — Serve authorized document metadata and originals

**Goal:** users can inspect and download accepted versions before indexing. **Dependencies:**013.

**Files:** document/version read routes, read repositories, DocumentView/VersionView, pagination module.

**Implementation:** endpoint contracts 7.1; apply policy in SQL. Check vid belongs to path document/tenant; do not authorize just document then fetch arbitrary version UUID. Stream object with safe attachment header and correct MIME/length; client disconnect closes handle. Cursor pagination deterministic under equal timestamps; explicit authorized collection filter validates scope. Do not include raw keys/private errors. Missing/corrupt stored bytes returns sanitized service error and operational audit/metric, never a successful empty file.

**Acceptance:** accepted but unindexed content downloadable; histories ordered and bounded; v 1 remains unchanged after v 2; unauthorized metadata/list/count/download all inaccessible; forged path document+another version 404; no filename header injection.

**Validation:** API storage roundtrips and tenant/owner tests including same user ID in tenantB. Basic successful/denied audit insertion uses existing schema, generalized in 028.

### MVP-015 — Implement collection lifecycle and membership APIs

**Goal:** usable flat folders with independent document permissions. **Dependencies:**009,012,014.

**Files:** collection service/repository/routes, DTOs, tests.

**Implementation:** all collection routes 7.1. Create owner/tenant from identity; exact ETag/If-Match behavior; lock rows in stable order. Membership attach requires collection owner/admin and document owner/admin in same tenant, ACTIVE resources. Race attach uses unique key/ON CONFLICT DO NOTHING then 201/200. Detach idempotent 204 after authorization. Archive changes lifecycle/revision, retains rows; active collection filters stop matching. List members applies document read policy independently and returns both pointers. Metadata-only operations do not enqueue jobs.

**Acceptance:** one doc in two collections; create/list/update context pair; stale patch 412/missing precondition 428; parallel attach one row; attach-vs-archive serializes and never adds after archive; tenant/shared-read permission does not grant association. Archive/detach preserve originals and derived rows.

**Validation:** API+DB security/concurrency tests; compare object/chunk/job counts before/after membership changes. No full-text/model reprocessing.

### MVP-016 — Implement leased worker queue and retry lifecycle

**Goal:** recoverable work without broker infrastructure. **Dependencies:**008,009.

**Files:** queue repository/use case, worker scheduler/main, shutdown handler, tests.

**Implementation:**8.2; claim SQL bound parameters; fencing token included in every update. Separate short sessions for heartbeat, DB clock lease checks, due-job indexes and max-attempt terminalization. Worker --once mode for deterministic tests; continuous loop with bounded poll. SIGTERM stops claiming, kills child if deadline exceeded, leaves fenced lease for recovery; never marks uncompleted job successful. Heartbeat parent independent of CPU-bound parser.

**Acceptance:** two workers never share active valid lease; expired lease reclaimed with higher generation; stale worker cannot heartbeat/fail; retries obey cap; crashes at max attempts terminalized; no open transaction during wait/parse. Idle worker shuts down promptly.

**Validation:** real Postgres concurrent sessions; move DB lease timestamps explicitly in tests; simulated SIGTERM process test. Failure behavior tested before real parser integration.

### MVP-017 — Parse UTF-8 text and Markdown into canonical artifacts

**Goal:** cheap deterministic extraction with real source offsets. **Dependencies:**005,011.

**Files:** parsing/text.py, artifact schemas/serializer, fixtures/tests.

**Implementation:** stdlib UTF-8 handling; normalization 8.3; TXT paragraph blocks, Markdown headings/sections with heading path and source locator; no remote includes/images execution. Canonical-text offsets documented and serialized. `ParsedDocument` has page_count null for text formats, parser identity and options hash. Artifact JSON contains schema_version 1, version/source SHA, generation/extraction IDs, parser/options and blocks/canonical text; storage occurs in 021.

**Acceptance:** deterministic normalized output, Spanish accents preserved, headings correctly nested, no invented page numbers, invalid UTF-8 fails typed error. Block offsets match canonical text after CRLF/NFC changes.

**Validation:** golden fixtures including combining accents, CRLF, Markdown links/code and oversized source; assert text/citation facts rather than exact incidental parser whitespace except defined normalization.

### MVP-018 — Add real PDF/DOCX parsing and bilingual OCR

**Goal:** meet PDF/Office/scanned-document MVP scope. **Dependencies:**004,017.

**Files:** parsing/docling.py, subprocess_parser.py, model artifact config, PDF/DOCX/scanned fixtures.

**Implementation:** pinned Docling adapter with `eng`/`spa` Tesseract CLI OCR, explicit local artifacts path and no remote enrichment. Parse supported local paths only; disable network loading/external resources. Spawn child with timeout/memory/CPU limits; cap pages/text/chunks and DOCX expansion; parent retains heartbeat. Preserve PDF page numbers/bounding boxes and document section path. DOCX uses section references with page null if unknown. Empty successful extraction becomes terminal NO_EXTRACTABLE_TEXT, not READY empty index. Retain OCR warnings/confidence only when supplied by parser; no invented numeric confidence.

**Acceptance:** native PDF text, DOCX paragraphs/table content and scanned Spanish/English fixtures extract expected phrases with actual provenance; encrypted/corrupt/oversized/timed-out files fail predictably while original remains. No implicit artifact fetch at runtime.

**Validation:** adapter tests in worker test image, real OCR marked ml; subprocess killed on timeout and temp files cleaned. Record artifact/package/OS versions. A plain-text fake does not satisfy this issue.

### MVP-019 — Implement token-aware chunking with deterministic provenance

**Goal:** bounded retrievable evidence, not arbitrary byte splits. **Dependencies:**017,018.

**Files:** indexing/chunker.py, tokenizer adapter/config, unit/golden tests.

**Implementation:**8.3 with 512/64, pinned fast tokenizer, canonical character offsets and UUID5 IDs. Include tokenizer special token overhead; preserve section/page range across windows. A table can be linearized as source text without invented values. Reject excess 5000 chunks rather than silently truncating coverage. Token count refers to actual embedding input. Pipeline fingerprint stable for canonical option serialization.

**Acceptance:** same extraction ID/settings/text yields same IDs/hashes/offsets; new extraction ID yields new IDs; no chunk exceeds model limit; long paragraphs make progress; multilingual content/emoji/combining marks offsets correct; empty blocks handled. Changing chunker config changes fingerprint.

**Validation:** unit tokenizer tests with pinned local tokenizer files; golden parser→chunks tests. Unit suite must use a local tiny tokenizer fixture or explicitly mark real-model tokenizer tests, never download during unit run.

### MVP-020 — Prefetch model artifacts and implement BGE-M3 provider

**Goal:** reproducible real vectors for both worker and queries. **Dependencies:**002,004,005.

**Files:** models/manifest.json, cli/models.py, embeddings/bge_m 3.py, embedding profile loader and tests.

**Implementation:** prefetch exact BGE revision 3.3; record SHA-256/license for each selected safetensors/config/tokenizer file plus Docling artifacts from 018; verify before model load. Run SentenceTransformer on local path with trusted remote code off; dense mode only, normalization on; fixed max input preprocessing/no prefixes. Load model once per process, device cpu, bounded inference threads/batch 4; use inference mode. Validate vectors/count/norm/dimensions. Serialize or bound concurrent query calls; query timeout/unavailability maps 503. Tenant profile metadata mirrors same immutable model configuration.

**Acceptance:** real documents/query produce finite normalized 1024 vectors; identical model preprocessing across both paths; model/profile mismatch fails startup/readiness; missing/corrupt artifacts do not trigger downloads; production fake backend rejected. Tokenizer manifest agrees 019.

**Validation:** actual offline-loaded model inference in worker/API ML images and cosine similarity sanity check; record time/RSS. Lock resolution is not enough. If pinned model/library combination fails, create narrow ADR with exact alternative and regenerate lock/manifest before proceeding.

### MVP-021 — Orchestrate worker pipeline and stage private generations

**Goal:** real work from durable source to complete private index rows. **Dependencies:**010,016–020.

**Files:** worker/pipeline.py, indexing_service.stage, stage repositories, artifact storage integration tests.

**Implementation:** claim→download/hash original→parse child→chunk→embed batches→stage DB. Verify source hash against version record. Create generation/extraction for current fenced attempt, store JSON artifact under generation-specific key; stage chunks/vectors in bounded batches (e.g.100) with tenant/document/generation links and both tsvectors. No staged generation is public. Verify lease before each staging batch; stop on lost lease. Failed staging marks generation FAILED under fence when possible; do not delete active generation. No session held over parsing/model work.

**Acceptance:** a queued real file yields correct private counts/vectors/artifact and remains absent from search until publication; parser failure leaves original; lost lease stops staging; retries use fresh generation/extraction IDs; no duplicate ordinal rows. Artifact includes source/parser/options/model identity.

**Validation:** fake deterministic pipeline integration plus real parser/model smoke; inject failure after several staging batches to prove unpublished data cannot leak.

### MVP-022 — Publish fenced complete generations atomically

**Goal:** no partial search or version pointer regression. **Dependencies:**021.

**Files:** publication service/repository, transaction invariant/concurrency tests.

**Implementation:** exact section 5.3 rules and lock order. Inside one transaction lock/validate unexpired job lease, generation receipt/profile/counts/hashes and parent version/document. Mark READY, switch version active generation, advance document search pointer only by monotone version number, update statuses, SUCCEEDED job and audit. Idempotent repeated publication of already committed same generation returns committed result after validation; stale/other-generation publication denied. Keep older ready data until later explicit derived-data policy.

**Acceptance:** kill/failure before commit exposes no new generation; failure after commit recoverable by job reread; v 2 before v 1 completion never regresses; v 2 pending leaves v 1 visible; failed current upload indexing keeps previous search; reindex current version atomically changes generation; reindex historical does not promote.

**Validation:** real concurrent worker barrier tests and injected transaction rollback; wrong token, expired lease, wrong count/profile and wrong-document generation all fail. This issue needs parent review before search work.

### MVP-023 — Expose processing, reindex and active evidence APIs

**Goal:** users can diagnose and retry without touching immutable source. **Dependencies:**014,022.

**Files:** processing/reindex/extraction/chunk routes/services, DTOs, tests.

**Implementation:** section 7 matrix; distinguish current source pointer, searchable pointer, active generation and latest job status. Reindex uses current pipeline fingerprint, new run_key UUID and same original version; terminal/previous successful run may be retried, concurrent active job 409 via DB unique constraint. Only owner/admin can request. Read extraction/chunks from version active READY generation; no attempt UUID or storage key supplied by clients. Paginate evidence/status; error summaries safe.

**Acceptance:** status progresses through queued/processing/retry/failed/ready; reindex succeeds without new source version; old search remains during reindex; Bob cannot inspect/fix Alice jobs; stale generation IDs never exposed via list; historical active evidence readable with version authorization.

**Validation:** API integration cases including reindex race, failed reindex of READY version and private extraction/chunk leakage checks.

### MVP-024 — Implement shared authorized search scope

**Goal:** every retrieval path sees the same allowed published corpus. **Dependencies:**015,022.

**Files:** db/scope.py, scope DTO/resolver, integration/security tests.

**Implementation:**8.4 shared expression/CTE builder; validate requested collections/explicit versions under one REPEATABLE READ transaction, tenant + read predicate, ACTIVE docs/collections, active READY generation, published pointer unless explicit. OR across collections with EXISTS; AND with document type/reference pair. Bind arrays as typed UUID arrays, values parameterized; no string-generated SQL identifiers from client input. Final hydration uses same scope.

**Acceptance:** seeded fixtures with duplicates, shared docs, unindexed/archived collections, other tenants and old/staging generations produce exact eligible chunk set. One unauthorized filter makes whole request 404. Membership updates apply on next request without reindexing. Same chunk appears once.

**Validation:** integration tests against expected ID sets using real DB; injection strings safely treated as values; repeatable-read concurrent detach/archive scenario. This security predicate is parent-reviewed before 025/026.

### MVP-025 — Implement lexical and exact-identifier candidates

**Goal:** filenames/titles/citations/reference IDs are findable. **Dependencies:**024.

**Files:** postgres_search.py keyword query, lexical unit/integration corpus.

**Implementation:** FTS en/es/simple and identifier vector 8.4; literal case-insensitive title/reference matching with bounded normalization, never raw regex SQL. Include original filename exact match through authorized version metadata. Exact-only document hit anchors first actual active chunk. Stable lexical ordering and top 50 after scope. Query punctuation/stopword-only input produces defined empty or exact-only results rather than SQL errors. No total counts over unauthorized rows.

**Acceptance:** Spanish/English terms stem appropriately; legal/code ID and filename/reference exact hit ranks above weaker FTS-only results; owner/collection/version filters identical to scope; no chunks for unindexed doc despite title match.

**Validation:** real FTS integration fixtures including accents/punctuation and reference-only matches; EXPLAIN confirms usable GIN indexes for representative corpus without prescribing a fixed planner plan on tiny fixtures.

### MVP-026 — Implement exact dense retrieval and RRF fusion

**Goal:** semantic/hybrid retrieval with predictable authorized ranking. **Dependencies:**020,024,025.

**Files:** vector candidate query, fusion pure function, search service, tests.

**Implementation:** compute query embedding outside DB transaction then enter authoritative scope transaction. Validate active tenant profile matches provider; exact cosine over VECTOR(1024), top 50 scoped candidates. RRF8.4 rank 1/k 60, absent branch 0, dedup chunk IDs, deterministic UUID tie break. Enforce response score type; default hybrid; no ANN or reranker. Validate query vector dimensions/finite/norm and bounded timeout. Query cache optional/deferred; do not add cross-tenant result caching.

**Acceptance:** exact vector nearest neighbor known from controlled vectors; invalid vector fails; hybrid combines both lists correctly, dedup across collection memberships; semantic/hybrid unavailable 503 without affecting keyword. Real embedding retrieval quality left to 031; deterministic vectors cannot prove semantic quality.

**Validation:** hand-calculated RRF test, Postgres cosine test, profile mismatch and authorization regression; verify no unscoped candidate-limit query exists.

### MVP-027 — Publish search HTTP endpoint and citations

**Goal:** stable product-facing retrieval API. **Dependencies:**026.

**Files:** search route/DTO/hydration, OpenAPI snapshot, API contract/security tests.

**Implementation:** request defaults/limits/filter validation 7.3; result shape includes immutable version/extraction/chunk identity and plain-text snippet, page/section/source locator, score_type and authenticated content URL. Top-k response next_cursor null and publication note; never promise exhaustive counts. Hydrate under same read transaction/scope as candidates. Query text sanitized from logs; no generated legal answers or HTML execution.

**Acceptance:** keyword/semantic/hybrid schemas match snapshot; version link downloads exact source; PDF page cites real page, DOCX null page; duplicates absent; invalid empty collection array 422, mixed unauthorized 404; unavailable embedding 503; no hidden fallback.

**Validation:** API tests through real relational query paths and fake/real embeddings as labelled. Citations are checked against source fixture content and identifiers.

### MVP-028 — Complete audit, health and operational telemetry

**Goal:** observable failures and traceable changes without leaking document text. **Dependencies:**015,023,027.

**Files:** audit application hooks, structured logger, readiness/metrics, operations notes.

**Implementation:** same-transaction audit for metadata/version/collection/job publication mutations; reads/download/search/denials in short separate transactions with request identity/action/outcome and hashed query (tenant-scoped keyed hash if retained). Missing identity logged without inventing a tenant. Never log raw text, bodies, headers/secrets or raw SQL bind values. Add counters/gauges for queued/dead jobs, lease lost, pipeline duration, upload/search failures and latency; no tenant/user/document IDs as metric labels. Readiness bounded DB+S3 and configured model-artifact availability, liveness independent. Model-disabled keyword-only config must be explicit.

**Acceptance:** required actions audited, mutation audit rolls back with mutation; denials recorded without foreign details; public errors safe; model outage visible and keyword behavior documented. Audit DB failure aborts mutation, read audit failure logs operational fault without exposing content.

**Validation:** targeted integration/log-redaction tests; readiness outage and recovery probes; inspect metric cardinality. No external telemetry collector mandatory for MVP.

### MVP-029 — Reconcile abandoned uploads and staging generations

**Goal:** recover orphan state without deleting live or historical originals. **Dependencies:**012,022,028.

**Files:** CLI cleanup/reconcile commands, sweep report schema, integration tests.

**Implementation:** default dry-run and explicit `--apply`; inspect upload_operations with expired lease beyond grace (initial 24h), recheck state under lock, atomically mark ABANDONED so final upload commit cannot race. Confirm object key not referenced by any committed version/extraction before deletion. Committed operation rows retained. Retry of ABANDONED key returns typed conflict requiring new key; do not silently allocate another source version. Separate generation cleanup may remove only expired failed/BUILDING outputs with no active/live job and no active pointer after grace; READY/historical derived data kept by default. Page object listings; no whole bucket destructive mode.

**Acceptance:** object left after metadata failure discovered; dry-run makes no changes; active/renewed upload skipped; race with uploader cannot delete committed original; published/historical generations protected; malformed key outside owned prefix never deleted.

**Validation:** failure-injection integration tests and audit of each apply action; repeat run idempotent. No user-facing irreversible delete or retention-policy feature added.

### MVP-030 — Prove isolation, concurrency and recovery end to end

**Goal:** validate invariants across independent processes. **Dependencies:**023–029.

**Files:** tests/security, integration concurrency suite, e 2e process runner and fixtures.

**Implementation:** launch API and worker as separate processes against isolated Compose resources; deterministic provider for recovery tests, real DB/S3. Cover full acceptance 1.1 plus same subject different tenants, admin containment, TENANT read-only documents, mixed filters, title/count/status/evidence/download leakage. Use barriers/events or explicit DB timestamps, not arbitrary sleep-based races. Kill worker during extraction and staging; expire/reclaim lease; exercise stale publication, response lost after commit, attach/archive, v 1/v 2 completion inversion and reindex while searching.

**Acceptance:** no duplicate version/job/membership, no partial index exposed, no search regression, no forbidden result at any endpoint; original SHA still matches after every recovery. All available routes are in authorization matrix. Teardown preserves unrelated dev stack.

**Validation:** `make verify` with command/exit/log artifacts and deterministic fixture IDs; repeat concurrency suite at least three runs to detect flaky synchronization. Failures fixed in owning issue or narrow new fix commit, not xfailed.

### MVP-031 — Real parser/model quality and resource acceptance

**Goal:** ensure the delivered MVP actually extracts, vectorizes and retrieves. **Dependencies:**018–020,027,030.

**Files:** golden corpus with provenance/license manifest, labelled queries, evaluation runner, docs/evaluation.md.

**Implementation:** at least 8 local documents covering native PDF, English scan, Spanish scan, DOCX with table/sections, TXT and MD; at least 20 labelled queries covering exact identifiers, English/Spanish semantics and several cross-language matches, folder scopes and explicit history. Use real pinned model/OCR without internet after prefetch. Store expected relevant document/version/page facts, not generated authoritative legal claims. Report document Recall@5 and chunk evidence accuracy separately; stage 1 quality threshold Recall@5 >=0.80 on this small pilot corpus, all exact-ID cases passing and zero unauthorized hits. Treat this threshold as pilot acceptance, not broad production quality.

**Acceptance:** real OCR phrases from both languages and real 1024 vectors persist; hybrid/semantic useful beyond token overlap; citations correct; all model/OS artifacts locked. Record cold/warm load, per-file indexing duration, peak RSS, search p 50/p 95 on declared corpus/hardware and API+worker memory budget. Do not invent a throughput SLA.

**Validation:** `make test-ml` and evaluation report with raw metrics/commands. Failure requires parsing/chunk/model tuning with new fingerprint plus rerun; fake tests or skipped weights cannot satisfy stage 1.

### MVP-032 — Lock CI/build and trusted ingress boundary

**Goal:** reproduce the accepted build and protect header identity in pilot use. **Dependencies:**028–031.

**Files:** CI workflow portable to repository provider, scripts/ci.sh, proxy configuration/test, image manifest/SBOM, release checks.

**Implementation:** frozen dependency/image/artifact build; wheel import test and container smoke. Fast/unit/integration each commit; real ML required release gate with pre-provisioned artifacts (scheduled optional). CI checks migration checksums/one head/OpenAPI diff and lock cleanliness. Read-only filesystem/nonroot where practical; parser constrained; secrets injected, no debug logging. Provide a gateway example that obtains identity from authenticated upstream and strips client `X-User-*`/`X-Tenant-*`; direct API ingress blocked in pilot. A dev-only hardcoded identity fixture must be labelled and rejected in production config. Test actual proxy behavior with spoofed headers. Configure private object store and run S3 adapter smoke against selected pilot provider; Moto does not validate provider security/durability.

**Acceptance:** clean checkout builds same logical artifact set; running containers match frozen lock/manifests; unauthenticated spoof-header request denied by configured ingress and cannot reach backend directly; authenticated request uses server-supplied identity. Dependency/image advisory scan and license summary attached; unresolved findings triaged, no unsupported “secure” claim.

**Validation:** CI run, independent image smoke, proxy negative/positive integration tests and provider contract smoke. If real production/government data will be used, also supply upload scanning/quarantine, TLS/encryption and backup restore evidence required by the source design; otherwise mark pilot limited to synthetic/non-sensitive data. Do not silently add a new security subsystem under this issue—split follow-ups when deployment scope requires it.

### MVP-033 — Deliver operations, demo and CLI handoff

**Goal:** Fernando can start and verify the service from Linux using Claude Code, Sonnet coordination and Haiku 5.5 medium implementation workers. **Dependencies:**029–032.

**Files:** README, docs/api.md/operations.md/environment.md/evaluation.md, scripts/demo.sh, docs/progress.md, release evidence manifest.

**Implementation:** provide copyable clean checkout commands for bootstrap/infra/migrate/models/api/worker/test/demo; distinguish unit-only, deterministic integration and real ML. Curl demo creates two users/tenants, private collections, multi-membership, v 1/v 2, waits via processing polling with timeout, searches each mode/scoped/history and downloads/checks original hashes. Document local S3 emulator non-durability and real S3 config. Backup/restore DB plus original objects/model manifest consistency; failure/dead job/reindex/orphan runbooks; migration and forward-fix procedure; resource limits and known unsupported formats/hierarchy. Record actual target versions, test exit codes and artifact IDs, with explicit blocked gates.

**Acceptance:** a new developer follows README on supported Linux and reproduces acceptance 1.1 without editing source; no secrets in examples; demo cleanup only demo resources; all 33 issues either accepted or explicitly blocked, and no blocked required gate is called MVP complete. Parent compares OpenAPI/schema against this document and baseline design.

**Validation:** execute clean start/demo/build/test sequence and a backup/restore drill on synthetic data; attach minimal evidence. Documentation review alone cannot establish a working MVP.

## 11. Claude Code delegation: Sonnet driver, Haiku 5.5 medium implementers

### 11.1 Ownership and operating model

| Role | Model / effort | Responsibility |
|---|---|---|
| Main driver | Sonnet 5.5 (`claude-sonnet-5-5`); **high** effort recommended for coordination/review | Own plan, resolve contracts, prepare task packets, inspect changes, verify evidence, accept issues and create commits |
| Implementation worker | Haiku 5.5 (`claude-haiku-5-5`); **medium** effort required | Implement one bounded issue/subtask, run relevant checks, report evidence and blockers |
| Integration reviewer | Main Sonnet session | Directly review security/concurrency/SQL correctness and run integration/release gates; do not rely on worker self-approval |

These model IDs are documented by Anthropic [C1,C2]. The application itself still uses **BGE-M3** for embeddings; Claude models are development agents, not new DKMS runtime services.

Use **one active implementation worker at a time**. Haiku implements; Sonnet supervises and reviews. Issue dependencies remain those in section 9. Sonnet prepares narrower subtask packets when needed rather than asking Haiku to design missing architecture. Agent teams, recursive delegation and background parallel edits are unnecessary for this backlog.

### 11.2 Repository bootstrap and configuration check

Place this document at `docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md`; keep the source design at `docs/design/DKMS_Technical_Design_v0.2.0.md`. Sonnet owns a small setup checkpoint before MVP-001:

1. Inspect the installed CLI with `claude --version` and `claude --help`; record it in `docs/environment.md`. Use a version supporting the documented model/effort configuration. For the per-invocation effort mechanism described by the docs, use **v2.1.292 or later** [C3]. This is a minimum capability check, not a claim that this authoring environment ran that version.
2. Add the `CLAUDE.md` and project worker definition below. Keep AGENTS.md as the common repository instruction file. Preserve existing instructions when adding Claude-specific setup.
3. Start Sonnet, verify the model, load the named worker through `/agents`, and run a read-only worker smoke task. Observe the active worker with `/tasks`; confirm Haiku 5.5 and medium effort before giving it a write task [C3]. Restart/reload the session if new definitions are not loaded.
4. Record actual model/provider/effort and CLI version. Provider-specific deployment identifiers and organization policies may differ; verify their mapping rather than silently accepting a substituted model. If Haiku 5.5 is unavailable or medium cannot be verified, mark implementation delegation blocked; Sonnet can still inspect the repository and prepare task packets.

Claude Code was not installed in the document authoring workspace. The following configuration is based on official documentation and must be smoke-tested on the target Linux host; no Claude session or agent execution is claimed here.

### 11.3 Main Sonnet session

For an Anthropic-backed installation with the documented IDs available, start from the repository root:

```bash
claude --version
claude --help
# Scope environment cleanup to this invocation; preserve the user's shell settings.
env -u CLAUDE_CODE_EFFORT_LEVEL \
    -u CLAUDE_CODE_SUBAGENT_MODEL \
    -u CLAUDE_CODE_SUBAGENT_MODEL_FORCE \
    claude --model claude-sonnet-5-5 --effort high
```

The CLI documents `--model` and `--effort` [C4]. Use the worker's explicit frontmatter for Haiku medium; a global `CLAUDE_CODE_EFFORT_LEVEL` can override it [C5]. Inspect managed/project settings as well if observed routing differs. Do not assume an alias or prompt text proves the model actually selected. Do not disable normal permissions or sandbox controls as part of setup.

The main session's **high** setting is a project recommendation. Implementation agents must remain **medium**; Sonnet should resolve difficult decisions or split a task instead of silently raising worker effort or switching its model.

### 11.4 Ready-to-copy `CLAUDE.md`

Create at the repository root:

```markdown
@AGENTS.md

# DKMS development with Claude Code

Main driver: Sonnet. Implementation worker: dkms-implementer,
Haiku 5.5 at medium effort. One implementation worker at a time.

Baseline: docs/design/DKMS_Technical_Design_v0.2.0.md
Backlog: docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md
Progress: docs/progress.md

Before assigning work, read backlog sections 2–8 and the complete issue.
Follow section 9 dependencies. Preserve immutable originals, tenant-safe SQL,
flat collections, fenced publication, pinned dependencies and short DB
transactions. Application runtime embeddings remain BGE-M3.

Use the named dkms-implementer worker. Give it exact issue/subtask scope,
relevant contracts, allowed files and acceptance/validation requirements.
No recursive delegation, concurrent code writers or worker self-acceptance.

The Sonnet driver reviews diffs and test evidence, accepts or returns fixes,
updates the accepted progress ledger and creates the issue commit.
Do not label blocked/skipped required tests as passed. Do not claim the MVP
is complete without real OCR/embedding and release-gate evidence.
```

`@AGENTS.md` is the documented import pattern [C6]. Keep that common file present; avoid duplicating the entire backlog into startup instructions. Explicitly pass the relevant task context to each worker instead of depending on conversation inheritance.

### 11.5 Ready-to-copy implementation subagent

Create `.claude/agents/dkms-implementer.md`:

```markdown
---
name: dkms-implementer
description: Implements one explicitly assigned DKMS MVP issue or bounded subtask and returns validation evidence to the Sonnet driver.
model: claude-haiku-5-5
effort: medium
tools: Read, Glob, Grep, Edit, Write, Bash
---

You are the DKMS implementation worker. Implement only the task packet
assigned by the Sonnet driver. Read CLAUDE.md, AGENTS.md, the complete issue,
shared contracts in backlog sections 2–8, and named dependency handoffs.

Respect the provided schema, API DTOs, pinned versions, tenant/owner checks,
immutable originals, flat collections, fenced generations and short DB
transactions. Do not silently redesign or introduce later-stage features.

Make the smallest complete change for the assigned acceptance criteria.
Use existing Make targets. Run meaningful issue-specific checks. PostgreSQL,
pgvector and HTTP S3 tests require their specified services; do not replace
them with SQLite or mocks. Fake embeddings do not prove retrieval quality.
Do not install host packages or download model artifacts implicitly.

Do not spawn agents, accept your own issue, create commits, edit the accepted
progress ledger, deploy, publish or change unrelated files. Do not edit
uv.lock, migrations or shared contracts unless explicitly in task scope.

If a contract is inconsistent or required infrastructure is missing, report
the exact blocker. Continue independent authorized work where useful.
Never report skipped or unrun required checks as successful.

Return: issue/subtask ID; changed files; behavior implemented; actual commands
and exit codes; acceptance evidence; contract changes proposed; blockers;
remaining work. Save long logs to the task packet's specified evidence paths.
```

The documented subagent mechanism uses project Markdown definitions with model/effort frontmatter [C3]. The body above is a DKMS-specific work contract. Its tool list permits implementation/testing while omitting an agent-spawning tool; normal environment permissions still apply.

### 11.6 Sonnet task-packet template

Before invoking `dkms-implementer`, Sonnet fills this in with concrete paths and full issue text. Referencing only the issue number is insufficient for a low-context worker.

```text
Use the dkms-implementer subagent: Claude Haiku 5.5, medium effort.
Assignment: MVP-<NNN> [or MVP-<NNN>a].

Repository instructions: CLAUDE.md and AGENTS.md.
Baseline: docs/design/DKMS_Technical_Design_v0.2.0.md.
Backlog: docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md.
Shared contracts: sections 2–8; read the relevant complete contracts.
Accepted dependencies: <IDs + commits + progress entries>.
Current files to inspect: <exact paths>.
Allowed changes: <paths + explicit shared-file exceptions>.
Evidence/log destination: <task-specific paths>.

Complete issue/subtask:
<paste goal, files, implementation, acceptance and validation requirements>

Implementation decisions already fixed by Sonnet:
<transaction boundary, DTO/schema details and any approved ADR>

Run: <required commands; say which services must be running>.
Do not start the next issue, self-accept, commit, change unrelated files,
replace required integrations with mocks, or alter model/effort.
Return actual test/acceptance evidence and exact blockers.
```

Supply only relevant logs/current files; do not repeatedly paste the entire history. Each new worker receives its own bounded packet. Long output goes to files; summary returns IDs, changed behavior and validation results.

### 11.7 Review, fix and acceptance loop

Sonnet reviews the diff against the baseline and contracts, checks actual validation output, and inspects tenant SQL, pointer ownership, transaction boundaries, lock order, model/profile consistency and provider restrictions. Sonnet alone marks accepted and commits the issue. Worker summaries are evidence pointers, not approval.

High-risk gates **006/008/009/012/013/016/022/024/030** require direct Sonnet code review. For these, Sonnet prepares the precise invariant/algorithm before delegation and inspects implementation after it. For infrastructure/model gates **004/018/020/031/032**, Sonnet checks actual runtime evidence rather than inferring success from package installation.

If incomplete, send one narrow fix packet to the same named worker, still Haiku 5.5 medium. If two focused fix attempts fail on the same invariant, Sonnet diagnoses the cause, resolves the design question and splits the issue before further delegation. Do not hide difficult work under a different model selection or weaken acceptance criteria to obtain green tests.

Recommended splits:004 images/harness;012 upload reservation/atomic acceptance;018 native parsing/bilingual OCR;020 artifact manifest/provider;030 isolation/recovery;032 CI/ingress. Use `<ID>a`, `<ID>b` etc.; the parent issue is accepted only when all original acceptance criteria hold. Avoid splitting one atomic transaction across separate unreviewed implementations.

Suggested `docs/progress.md` entry, written by Sonnet after review:

```text
Issue: MVP-012
Status: ACCEPTED | NEEDS_FIX | BLOCKED
Driver: <actual Sonnet model/provider and effort>
Worker: <actual Haiku 5.5 model/provider>, effort medium
CLI: <actual Claude Code version>
Commit: <actual SHA when accepted>
Dependencies: <accepted IDs/commits>
Files: ...
Contracts changed: none | <ADR + specific diff>
Validation: <exact command, exit code, result, evidence path>
Acceptance: <observable cases satisfied>
Not run / blockers: <reason>
Next: MVP-013
```

### 11.8 Copyable first Sonnet-driver prompt

```text
Start the DKMS Stage 1 implementation in this Linux repository.
You are the Sonnet main driver and reviewer. Read CLAUDE.md, AGENTS.md,
docs/design/DKMS_Technical_Design_v0.2.0.md and
  docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md.

First prepare/verify the section 11 Claude setup. Verify the named
 dkms-implementer worker runs Haiku 5.5 at medium effort. Record the actual
CLI/model/effort. If routing is unavailable, report that precise blocker;
do not silently substitute another model or pretend a worker ran.

Then delegate MVP-001 to dkms-implementer with a complete bounded task packet.
Review its host preflight. Continue through MVP-002, MVP-003, MVP-004 and the
remaining section 9 dependency order, one worker at a time. Split large issues
before assigning them. Keep implementation workers at medium effort.

Own architecture/contract decisions, review every diff and actual validation,
accept each issue only when its required evidence exists, and commit accepted
checkpoints. Keep docs/progress.md current. Ask workers for targeted fixes.
Do not proceed through a failed dependency or relax acceptance criteria.
Missing Docker/model artifacts block the relevant gate, not independent work.

Continue authorized development through all 33 issues. The MVP is complete
only after real OCR/embedding, isolation, recovery and release gates pass.
```

### 11.9 Claude configuration sources and verification limits

- **[C1] Sonnet model ID:** https://platform.claude.com/docs/en/models/sonnet-5-5/overview
- **[C2] Haiku model ID:** https://platform.claude.com/docs/en/models/haiku-5-5/overview
- **[C3] Subagent definitions, model/effort and active-task observation:** https://code.claude.com/docs/en/sub-agents
- **[C4] CLI model/effort options:** https://code.claude.com/docs/en/cli-reference
- **[C5] Effort precedence:** https://code.claude.com/docs/en/model-config
- **[C6] Instruction imports:** https://code.claude.com/docs/en/memory

Checked 2026-11-05. Configuration documentation establishes the intended setup; target-host smoke-test evidence establishes that it actually runs. Application package/image/model pins and prior authoring audit remain the inherited baseline in section 3; they were not rebuilt or revalidated while producing this Claude alternative.

## 12. Release checklist and evidence

The code is MVP complete only when all of the following have real evidence:

- [ ] Claude Code model routing verified: Sonnet driver, named Haiku 5.5 medium worker; actual CLI/model/effort captured.
- [ ] Target Linux preflight captured; clean venv and frozen image builds succeed.
- [ ] uv.lock, image digests, actual PostgreSQL patch/vector version, Debian/OCR artifacts and model file hashes committed.
- [ ] Alembic empty/populated upgrade passes; checksums/one head; runtime roles lack DDL/source mutation rights.
- [ ] Source storage acceptance, replay/concurrency and historical downloads pass against real Postgres and HTTP S3.
- [ ] Flat collection CRUD/membership/archive and all tenant/owner/admin negative tests pass.
- [ ] Worker crash/reclaim/fencing, atomic publication, reindex and out-of-order version tests pass.
- [ ] Real PDF/DOCX/TXT/MD and English/Spanish scanned PDF extraction, chunks and 1024 vectors pass offline after prefetch.
- [ ] Keyword, semantic, hybrid, reference/collection/history search and source citations pass; pilot quality report meets declared threshold.
- [ ] Fake providers cannot be enabled in production; no silent retrieval fallback.
- [ ] CI, model gate, logs/audit/readiness, reconciliation dry-run/apply and demo have actual command results.
- [ ] Pilot storage/provider and trusted ingress boundary validated; real-data prerequisites from source design satisfied before such data is used.
- [ ] Backup/restore on synthetic data and a clean Linux onboarding run are documented.

**No completion claim is made by this planning document.** The local audit and package/registry metadata checks are preparation evidence; application, container and model gates remain implementation work.

## 13. Primary references and provenance

The inherited application-baseline checks and the Claude documentation review are dated 2026-11-05. Application checks were not rerun for this alternative. Keep these URLs in the repository document so future agents can verify pins without interpreting them as permission to upgrade automatically. Claude-specific sources are listed in section 11.9.

| Topic | Primary reference |
|---|---|
| Baseline product design | Supplied `DKMS_Technical_Design_v0.2.0.md`, especially sections 5–10,13,15 |
| uv Docker/frozen dependency guidance | https://docs.astral.sh/uv/guides/integration/docker/ |
| Alembic migration mechanics | https://alembic.sqlalchemy.org/en/latest/tutorial.html |
| PostgreSQL supported/minor-version policy | https://www.postgresql.org/support/versioning/ |
| pgvector release/security baseline | https://www.postgresql.org/about/news/pgvector-087-released-3392/ and https://github.com/pgvector/pgvector |
| FastAPI selected release | https://pypi.org/project/fastapi/0.162.0/ |
| SQLAlchemy 2.0 maintenance baseline | https://www.sqlalchemy.org/download.html and https://pypi.org/project/SQLAlchemy/2.0.57/ |
| Docling selected release/offline options | https://pypi.org/project/docling/2.147.0/ and https://docling-project.github.io/docling/usage/advanced_options/ |
| Sentence Transformers selected release | https://pypi.org/project/sentence-transformers/6.2.0/ |
| BGE-M3 model/distribution and revision metadata | https://huggingface.co/BAAI/bge-m3 and https://huggingface.co/api/models/BAAI/bge-m3 |
| Moto server behavior/limitations | https://docs.getmoto.org/en/latest/docs/server_mode.html and https://pypi.org/project/moto/5.2.5/ |
| Python image metadata inspected | https://hub.docker.com/v2/repositories/library/python/tags/3.12.14-slim-bookworm |
| pgvector image metadata inspected | https://hub.docker.com/v2/repositories/pgvector/pgvector/tags/0.8.7-pg16-bookworm |
| Exact package release metadata | `https://pypi.org/pypi/<package>/<version>/json` for each direct pin in 3.2 |

Package metadata resolution checked the complete direct-pin set in 3.2 (excluding interpreter/uv themselves, which are tools rather than application requirements). Future repository lock generation must preserve the distinction between a satisfiable dependency graph, a runnable built environment and an accepted product.
