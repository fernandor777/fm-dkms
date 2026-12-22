# DKMS: Document Knowledge Management System

DKMS is a multi-tenant document knowledge service, built for the CityHall GeoAI / GeoPermit use
case. It stores each uploaded original (`.txt`, `.md`, `.pdf`, `.docx`) unchanged in S3-compatible
object storage, tracks versions, collections and legal validity in PostgreSQL, and indexes every
version for hybrid search: lexical (Spanish and English full text with accent folding, plus exact
identifier matching) and semantic (BGE-M3 dense vectors stored with pgvector). Every read and write
is authorized by tenant, owner and visibility, and the rule is written as SQL predicates, not left
to application code. DKMS does not authenticate users itself: it trusts identity headers set by a
gateway in front of it.

Licensed under the Apache License 2.0; see [LICENSE](LICENSE).

## Contents

- [Status](#status)
- [Features](#features)
- [Architecture](#architecture)
- [Security and data model](#security-and-data-model)
- [Stack](#stack)
- [Prerequisites](#prerequisites)
- [Quick start](#quick-start)
- [Make targets](#make-targets)
- [Running tests](#running-tests)
- [Local dev stack and configuration](#local-dev-stack-and-configuration)
- [Using the API](#using-the-api)
- [Operations](#operations)
- [Evaluation and quality gates](#evaluation-and-quality-gates)
- [Documentation map](#documentation-map)
- [Repository layout](#repository-layout)
- [Development conventions](#development-conventions)
- [Roadmap and known limits](#roadmap-and-known-limits)
- [License](#license)

## Status

- Stage 1 (MVP-001 to MVP-032) and Stage 1.1 (S11-011 to S11-017) are implemented.
- DKMS is **not ready for real operational data**. Open before any real data:
  - TLS and encrypted object storage (the gateway example is plain HTTP; the test S3 server has no
    encryption at rest).
  - A real authentication provider (the gateway example uses a test-only token table).
  - Upload scanning and quarantine.
  - An S3 smoke test against a production provider (only a SeaweedFS test server has been run).
  - A backup and restore demonstration (the procedure is written, not run).
  - MVP-033 (operations and the demo workflow). `make demo` is still a stub.
- Erasure policy is not decided: [ADR 015](docs/adr/015-erasure-readiness.md) is PROPOSED, and no
  purge runs in the current code.
- Retrieval quality has been measured only on the project's own evaluation corpus
  ([docs/evaluation.md](docs/evaluation.md)). Latency and performance targets have not been measured.
- The per-issue ledger is [docs/progress.md](docs/progress.md). Acceptance evidence is in
  [docs/evidence/](docs/evidence/).

## Features

**Ingestion and immutable versions**

- Upload an original and its metadata (title, language, optional visibility and validity dates)
  in one multipart request. The file type must be on the allowlist, and size, PDF page and DOCX
  expansion limits apply (`DKMS_MAX_UPLOAD_BYTES` defaults to 25 MiB).
- Each original is written once to S3-compatible storage with a conditional create, so an existing
  object is never overwritten. A new revision is appended as a new version with its own original, so
  it never replaces an earlier one.
- PDF and DOCX files are parsed with Docling; scanned regions go through Tesseract OCR (`eng` and
  `spa`). `.txt` and `.md` files use a text parser. Parsing runs in the worker, never in the request.
- A version can be reindexed through the API (`POST /v1/documents/{document_id}/versions/{version_id}/reindex`).

**Collections**

- Flat collections (no nesting). A document can belong to several collections, and search can be
  scoped to collections. See [ADR 007](docs/adr/007-collections.md).

**Authorization and visibility**

- Each document and each collection is `PRIVATE` (default) or `TENANT`. `TENANT` grants read only.
- Only the owner, or a same-tenant admin, can change visibility or write. Visibility changes are
  visible on the next request.
- An optional gate (`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`) restricts who may set `TENANT`.
- The tenant is always the outer condition of every authorization query. Tenant and user come only
  from the request identity, never from the request body.

**Hybrid search**

- Three modes: `keyword`, `semantic` and `hybrid`. Hybrid combines the branches with reciprocal
  rank fusion (RRF).
- Lexical: Spanish, English and simple text search configurations with `unaccent`, so a query
  without accents matches accented text in new chunks.
- Identifiers: permit numbers and similar codes match whether or not they are written with spaces,
  dashes or slashes. Exact identifier hits rank first, and partial identifier input has a trigram
  fallback.
- Semantic: BGE-M3 dense vectors (1024 dimensions) with exact cosine search in pgvector. No ANN
  index is used.
- Keyword-only operation is available by configuration (`DKMS_SEARCH_SEMANTIC_ENABLED=false`).
  Without the embedding model, semantic and hybrid requests return `503`, and keyword search still
  works.

**Currency and validity**

- Every search hit and `GET /v1/documents/{document_id}` carry a `currency` block: whether the
  version is the latest, the processing state of a newer revision, the validity dates, whether a
  readable document legally supersedes it, and a `validity_status` judged on a date.
- Search responses report `stale_result_count`. Currency never hides a result on its own; only the
  `valid_on` filter removes results.
- Typed, directed document relations (`SUPERSEDES`, `AMENDS`, `REPEALS`, `RELATED`). Relations
  never grant access.

**Reliability and idempotency**

- `POST` uploads and version appends take an `Idempotency-Key`. A replay with the same key and body
  returns the original result within the replay window (48 hours by default); the same key with a
  different body is rejected.
- Upload `Content-Digest` is checked against the uploaded bytes.
- Workers claim jobs with a lease and heartbeat. Every later write is fenced by the lease owner and
  claim generation, so a worker that lost its lease cannot publish.
- Retries are bounded (`DKMS_WORKER_MAX_ATTEMPTS`, default 5). A job that cannot finish becomes
  `DEAD`. A version whose latest indexing failed becomes `FAILED` only when no ready generation is
  active, so a published version keeps serving search.
- Publication is atomic: one short transaction makes a fully built generation ready and moves the
  search pointer.

**Erasure readiness (no purge runs yet)**

- `purge_state` hides a document from every caller, including same-tenant admins.
- `legal_hold` is stored and reported by the purge plan. It has no read effect.
- A read-only CLI, `python -m dkms.cli purge-plan --tenant-id <tenant> --document-id <uuid>`, lists
  the database rows and object keys that hold one document's data and reports what it cannot list.
  It deletes, redacts and writes nothing.

**Operator tools**

- `python -m dkms.cli refresh-lexical`: enqueue lexical backfill (a dry run unless `--apply` is
  given) and report its status.
- `python -m dkms.cli purge-plan` (see above), `reconcile` and `seed-profile`.
- Runbooks for dead jobs, visibility changes, the lexical backfill, the purge plan and backup
  retention are in [docs/runbooks/](docs/runbooks/README.md).

**Observability**

- Structured JSON logs with key and value redaction. Access logs carry no query strings.
- Append-only audit events for uploads, reads, searches and dead jobs.
- An in-process metrics registry with bounded label sets. DKMS exposes no metrics HTTP endpoint.
- `GET /health/live` (no dependencies) and `GET /health/ready` (database, storage and model-artifact
  checks, bounded by a timeout). Neither leaks connection strings, bucket names or paths.

## Architecture

```
 client
   |
   v
 [trusted gateway]   optional; example in infra/gateway (nginx)
   |  X-User-Id, X-Tenant-Id, X-User-Roles
   v
 [API: FastAPI on uvicorn]
   |                         \
   | SQL (runtime role)       \ S3 API (boto3)
   v                           v
 [PostgreSQL 16 + pgvector]   [S3-compatible object storage]
   ^                           ^
   | leases, generations,      | originals, extraction JSON
   | chunks, vectors           |
   |                           |
 [worker: python -m dkms.worker]  (loads BGE-M3 at startup)
   |
   | one child process per parse
   v
 [parse child: Docling (PDF, DOCX), Tesseract OCR, text parser]
```

### Components

- **API** (`dkms.main:create_app`, `src/dkms/api/`): routes under `/v1` plus the health probes.
  It reads identity from the trusted headers and does not authenticate. It never parses documents
  and never runs migrations.
- **Worker** (`python -m dkms.worker`, `src/dkms/worker/`): processes one job at a time
  (`DKMS_WORKER_CONCURRENCY` is fixed at 1). It parses, chunks, embeds and publishes. It loads the
  pinned BGE-M3 weights before it claims any job.
- **PostgreSQL 16 with pgvector** (`migrations/`): metadata, authorization inputs, the job queue,
  generations, chunks, identifiers, vectors and the audit log. Alembic migrations are checksummed;
  0001 to 0004 are forward-only and 0005 to 0011 are reversible with documented limits
  ([ADR 003](docs/adr/003-migrations.md)). The `dkms` role owns the schema; the API and worker
  connect as `dkms_runtime`.
- **S3-compatible storage** (`src/dkms/adapters/storage/`): immutable originals under
  `originals/<sha256(tenant)>/<document>/<version>` and derived extraction JSON under `derived/`.
  Keys contain no user-supplied text.
- **Trusted gateway** (optional, `infra/gateway/`): an nginx example that authenticates a bearer
  token against an upstream and sets the identity headers. It is a reference, not a production
  gateway.
- **CLI** (`python -m dkms.cli`, `src/dkms/cli/`): `seed-profile`, `models`, `reconcile`,
  `refresh-lexical` and `purge-plan`.

### Upload and indexing flow

1. **Upload.** `POST /v1/documents` receives the file, metadata and `Idempotency-Key` in one
   multipart request. The file is validated (allowlist, size, PDF pages, DOCX package limits).
2. **Idempotency.** The key reserves an operation row before any write. A replay returns the stored
   result; the same key with a different request is a conflict.
3. **Store original.** The original is written to S3 with no database transaction open.
4. **Version.** One final transaction creates the document, version 1, its references and
   collection memberships, a `PENDING` index job and an audit event, then returns `202`.
5. **Job queue.** The worker claims the job. Failed attempts are retried up to the attempt limit,
   then the job becomes `DEAD`.
6. **Worker lease and fencing.** The worker holds a lease, renews it by heartbeat and fences every
   write by lease owner and claim generation. The lease is taken from the database clock.
7. **Parse.** The worker streams the original to a private temporary directory and parses it in an
   isolated child process: its own process group, a scrubbed environment, resource limits and a
   timeout. PDF and DOCX use Docling with Tesseract OCR; text and Markdown use the text parser. The
   canonical text and structure are stored as extraction JSON.
8. **Chunk.** A token-aware chunker splits the canonical text into chunks with character offsets
   ([ADR 010](docs/adr/010-chunker.md)).
9. **Embed.** Each chunk gets a BGE-M3 vector and lexical and identifier rows. Embedding runs with no
   transaction open, and results are staged in short fenced transactions.
10. **Publish generation.** One short fenced transaction makes the built generation ready and
    active, moves the search pointer when the version is the newest, and marks the job succeeded.

### Search flow

1. **Query.** `POST /v1/knowledge/search` takes `keyword`, `semantic` or `hybrid` mode, the query,
   filters (collections, document types, reference, `valid_on`) and a limit.
2. **Embed.** For semantic and hybrid modes the query is embedded before any database transaction,
   with a bounded wait. Failure returns `503`.
3. **Scope predicate.** One read-only, repeatable-read transaction applies the scope predicate
   (tenant, not purged, owner, `TENANT` or admin, ready generation, published or explicit version,
   collections and references) to every branch before any `LIMIT`.
4. **Lexical branches.** Full-text matching over the Spanish, English and simple configurations.
   New chunks match the accent-folded vector; chunks indexed before the lexical upgrade keep the
   Stage 1 matching until they are refreshed.
5. **Identifier branch.** Query identifiers are normalized and matched exactly against the chunk
   identifier table, with a trigram fallback for partial input.
6. **Semantic branch.** Exact cosine similarity between the query vector and the tenant's active
   embedding profile.
7. **RRF fusion.** The branches are fused by reciprocal rank fusion with `k = 60` and an identifier
   weight of 2.0 by default. Chunks are de-duplicated and ranked outside the transaction.
8. **Currency block.** Each hit carries its currency block, and the response reports
   `stale_result_count`.

The design baseline is [docs/design/DKMS_Technical_Design_v0.3.0.md](docs/design/DKMS_Technical_Design_v0.3.0.md).
Wire and storage contracts are in [docs/contracts.md](docs/contracts.md). Decision records are in
[docs/adr/](docs/adr/), numbered 001 to 018.

## Security and data model

- **One authorization predicate.** [`src/dkms/adapters/db/scope.py`](src/dkms/adapters/db/scope.py)
  is the only module in `src/` that writes authorization predicates over owner, visibility and purge
  state. The read predicate is: same tenant AND not purged AND (owner OR `TENANT` OR same-tenant
  admin). The tenant comparison is always an outer AND term. Writes need owner or admin; `TENANT`
  grants no write. A Python mirror in `src/dkms/domain/authorization.py` is checked against the SQL
  by a truth-table test.
- **Tenant isolation.** The caller identity is the only source of tenant and user values. Object keys
  hash the tenant identifier. Security and isolation tests live in `tests/security/`.
- **Runtime database role.** The API and worker run as `dkms_runtime`: `LOGIN` with `NOSUPERUSER`,
  `NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION` and `NOBYPASSRLS`, and no `CREATE` on schema
  `public`. Only the migrator role `dkms` owns the schema.
- **Trusted identity only.** DKMS trusts `X-User-Id`, `X-Tenant-Id` and `X-User-Roles` from the
  gateway. Anyone who can reach the API port can send them, so the API must sit behind the gateway.
  The dev identity fixture (`DKMS_DEV_IDENTITY`) is rejected in production.
- **Production guards.** With `DKMS_ENVIRONMENT=production`, fake adapters, debug mode and dev identity
  are refused at startup, and an audit hash key is required. Any audit hash key must be at least 32 bytes.
- **Log redaction.** A logging filter drops sensitive keys and scrubs values; tracebacks are reduced
  to the exception class name. Secrets are `SecretStr` values, and `Settings.redacted()` gives a
  log-safe view.
- **No-store responses.** Every JSON response under `/v1`, success or error, carries
  `Cache-Control: private, no-store`. Original downloads carry the same header.
- **Data inventory and erasure.** [docs/data-inventory.md](docs/data-inventory.md) lists where document
  content and metadata are stored, with findings and their status. [ADR 015](docs/adr/015-erasure-readiness.md)
  (PROPOSED) records the erasure and purge decisions that are still open.

## Stack

| Area | Component | Version or pin | Notes |
|---|---|---|---|
| Language | Python | 3.12.14 (`.python-version`; `requires-python` `>=3.12,<3.13`) | Runtime image `python:3.12.14-slim-bookworm`, pinned by digest |
| API | FastAPI, Pydantic, pydantic-settings, uvicorn, python-multipart | 0.162.0, 2.14.3, 2.16.2, 0.54.0, 0.0.33 | Modular monolith, one app factory |
| Persistence | SQLAlchemy (sync), psycopg (binary), Alembic | 2.0.57, 3.3.8, 1.20.1 | Migrations are checksummed; 0001 to 0004 forward-only, 0005 to 0011 reversible with limits |
| Database | PostgreSQL 16 with pgvector | Image `pgvector/pgvector:0.8.7-pg16-bookworm`, pinned by digest; Python `pgvector` 0.5.1 | Extensions `unaccent` and `pg_trgm` (migration 0008) |
| Object storage | boto3 | 1.43.125 | Dev stack and integration tests use the moto server (`moto[server,s3]` 5.2.5). The S3 provider contract test uses a pinned SeaweedFS 4.53 test server, which is not a production provider |
| Embeddings | BAAI/bge-m3 via sentence-transformers | Revision `5617a9f61b028005a4858fdac845db406aefb181`; sentence-transformers 6.2.0, transformers 5.22.1, torch 2.15.0 (CPU build), torchvision 0.29.2 | 1024-dimension dense vectors. Opt-in `ml` extra, in the worker image only ([ADR 002](docs/adr/002-cpu-torch.md), [ADR 008](docs/adr/008-bge-m3-weights.md)) |
| Parsing | Docling | 2.147.0 | PDF and DOCX; runs in the isolated parse child ([ADR 009](docs/adr/009-docling-parsing.md)) |
| OCR | Tesseract | 5.3.0 with `eng`, `spa` and `osd` (Debian bookworm snapshot, exact package pins) | Worker image only |
| Gateway example | nginx (unprivileged) | 1.28-alpine, pinned by digest | Test profile; the reference for a trusted ingress |
| Build and tooling | uv, hatchling, Docker Compose | uv 0.13.7 (`uv.lock` frozen), hatchling 1.33.0 | Dev tools: pytest 9.2.0, ruff 0.17.4, mypy 2.4.1 |

## Prerequisites

- **Host.** x86_64 Linux (the recorded workstation runs Ubuntu 24.04). `scripts/preflight.sh` checks
  the host and installs nothing. Required: x86_64, Python 3.12 or later, `uv`, `git`, the Docker
  CLI, a reachable Docker daemon and Docker Compose v2. Warnings only: RAM below 16 GiB, less than
  30 GiB free disk, a host Tesseract without `spa`. Details:
  [docs/environment.md](docs/environment.md).
- **Docker Engine and Docker Compose v2.** Needed by the integration, E2E, gateway, S3 provider and
  ML targets, and by the dev stack. The recorded host runs Engine 28.3.3 and Compose v2.39.1.
- **uv 0.13.7**, the `UV_VERSION` pin in the [Dockerfile](Dockerfile). The Makefile puts
  `~/.local/bin` first on `PATH`, so `uv` can live there or anywhere else on `PATH`.
- **Python 3.12.14**, pinned by [.python-version](.python-version) (`requires-python` is
  `>=3.12,<3.13`). Use the uv-managed 3.12.14 for `.venv`, not the system Python 3.12.
- **make** and **git**.
- **Network.** `make bootstrap` needs the package index. `make models-fetch` and `make supply-chain`
  need the network. Image builds pull base images and locked packages, so they need registry and
  package access unless the layers are cached.

## Quick start

```bash
make bootstrap          # create .venv from the frozen uv.lock
make check              # lock check, ruff lint + format, mypy, migration checksums
make test-unit          # unit + contract tests (no Docker, network or database)
make test-integration   # disposable Docker Compose run with real Postgres and S3 emulator
```

Run `make help` to list the targets. Its list is incomplete (see [Make targets](#make-targets)).

### Run the API on the dev stack

```bash
make infra-up                        # Postgres, S3 emulator, bucket, migrations, API on 127.0.0.1:18000
make seed-profiles TENANT=tenant-a   # the tenant's BGE-M3 embedding profile (idempotent)
```

- On a dev volume created before MVP-006, run `make migrate` before `make infra-up`. It re-applies
  the roles file that the first migration needs.
- An indexing job for a tenant with no active embedding profile fails with
  `EMBEDDING_PROFILE_MISSING`, so seed each tenant before it uploads.
- Uploads are accepted and queued, but nothing is indexed until the worker runs. `make infra-up`
  does not start the worker (Compose profile `ml`). It needs the worker image and the pinned model
  files:

  ```bash
  make build-ml                        # worker image: CPU torch, Tesseract eng and spa
  make models-fetch                    # network: download the pinned files into models/cache
  make models-verify                   # offline check of those files
  docker compose -p dkms-dev -f compose.yaml --profile ml up worker   # add -d to detach
  ```

- Stop with `make infra-down`, which keeps the data. Never run `docker compose down -v` on
  `dkms-dev`.
- The exact steps are in [docs/environment.md](docs/environment.md). The walk through the API is in
  [Using the API](#using-the-api).

## Make targets

Every target below is in the [Makefile](Makefile). `make` with no target runs `help`.

| Target | What it does |
|---|---|
| `bootstrap` | Create `.venv` with `uv sync --frozen --group dev`. Never rewrites `uv.lock`. |
| `check` | Offline quality gate: `uv lock --check`, ruff lint and format, mypy, migration checksums. |
| `test-unit` | `tests/unit` and `tests/contract`. No network, Docker, model weights or PostgreSQL. |
| `repo-checks` | Offline repository checks: one migration head, OpenAPI snapshot, lock and image lock, checksums. |
| `ci-local` | Quick pre-push gate: `check`, then `repo-checks`, then `test-unit`. Stops at the first failure. |
| `infra-up` | Start the persistent dev stack (project `dkms-dev`), create the bucket, run migrations and start the API. |
| `infra-down` | Stop the dev stack. Keeps the containers' data. Never `down -v` here. |
| `infra-smoke` | Run the integration tests against the running dev stack through its `127.0.0.1` ports. |
| `migrate` | Start Postgres, re-apply the roles file, then `alembic upgrade head` with the migrator role. |
| `seed-profiles` | Insert the BGE-M3 embedding profile for `TENANT=<tenant-id>`. Optional `MODEL_REVISION=`. Idempotent. |
| `test-integration` | `pytest -m integration` in a disposable `dkms-test-*` Compose project, on real PostgreSQL, pgvector and the S3 emulator. Logs go to `.ci-logs/<project>/`. |
| `test-e2e` | Process E2E: the API and the worker run as separate OS processes. Three repeats by default (`DKMS_E2E_REPEAT`). |
| `test-gateway` | Trusted-ingress proof: real nginx in front of the API, with spoofed headers. Not part of `verify`. |
| `test-s3-provider` | S3 adapter contract against a pinned SeaweedFS test server. Not a production provider. Not part of `verify`. |
| `models-fetch` | Download the pinned model files that are missing or wrong, and verify their SHA-256. Network. |
| `models-verify` | Verify the pinned model files offline (presence, size, SHA-256). Never downloads. |
| `test-ml` | Tests in `tests/ml` with the network disabled, then the retrieval evaluation. Needs `models/`. |
| `test-ml-integration` | A real `dkms/worker:dev` container with BGE-M3, through PostgreSQL and S3 publication and reindex. Needs `models/`. |
| `build` | Build the frozen images `dkms/{base,api,test,s3dev}:dev`, and the wheel and sdist in `dist/`. Fails if `uv.lock` changes. |
| `build-ml` | Build the opt-in images `dkms/worker:dev` and `dkms/test-ml:dev` (CPU torch and OCR packages). |
| `test-ml-smoke` | Smoke test of `dkms/worker:dev`: Tesseract languages, CPU torch, offline imports, OCR. Not the ML gate. |
| `wheel-smoke` | Build the wheel, install it with the locked dependencies in a fresh venv outside the repo, and import it with `python -I`. |
| `container-smoke` | Inspect the built images (user, read-only root, no secret names in the environment, package set) and check the Compose hardening. Run `make build` first. |
| `supply-chain` | SBOMs, Grype advisory scan, license summary and image manifest. Needs network and built images. Not part of `check`. |
| `demo` | A stub until MVP-033: it prints "not implemented" and exits 1. |
| `verify` | Release gate: `check`, `test-unit`, `test-integration`, then `test-e2e` three times. Fails closed and writes artifacts to `.ci-logs/verify-*`. It does not run the ML gate. |

`make help` does not list `test-e2e` and `test-s3-provider`, because its pattern does not match
names that contain digits. Both are in the table above.

## Running tests

```bash
make test-unit
make test-integration

uv run --frozen pytest tests/unit -k authorization                # filter by name
uv run --frozen pytest tests/unit/test_authorization_policy.py -x -q   # one file, stop at first failure
```

Each tier below is a separate command. A tier that cannot run is reported as not run. It is never
reported as passed.

| Tier | Command | What it needs | Docker | Network | Models |
|---|---|---|---|---|---|
| unit | `make test-unit` (`tests/unit`, `tests/contract`) | The host `.venv` from `make bootstrap` | no | no | no |
| integration | `make test-integration` (`pytest -m integration` on `tests/integration` and `tests/security`) | Real PostgreSQL 16 with pgvector and an S3 emulator (moto), in a disposable project | yes | the test containers use internal networks; image builds need registry and package access | no |
| e2e | `make test-e2e` (`pytest -m e2e tests/e2e`, 3 runs) | Real PostgreSQL and S3 emulator; API and worker as separate processes; `text_only` parser and fake embeddings | yes | internal networks | no |
| gateway | `make test-gateway` (`pytest -m gateway tests/gateway`) | Real nginx (pinned image) in front of the API; a test-only auth stub | yes | internal networks | no |
| s3-provider | `make test-s3-provider` (`tests/integration/test_s3_adapter.py`, `tests/s3_provider`) | SeaweedFS 4.53 test server (pinned image); not a production provider | yes | internal networks | no |
| ml | `make test-ml` (`pytest -m ml tests/ml`, then `scripts/ci-ml-eval.sh`) | Pre-provisioned `models/` (`make models-fetch`, then `make models-verify`); about 8 GiB of free RAM | yes | none: the test container has `network_mode: none` | yes, read-only |
| ml-integration | `make test-ml-integration` | Real `dkms/worker:dev` with BGE-M3, PostgreSQL and S3 on an internal network | yes | internal network only | yes, read-only |
| verify | `make verify` (`check`, `test-unit`, `test-integration`, `test-e2e` x3) | Everything in unit, integration and e2e. Fails closed. No ML, gateway or S3 provider tier. | yes | internal networks | no |

The release gate is not one of these commands alone. A release needs a green `make models-verify`,
`make test-ml` and `make test-ml-integration` on pre-provisioned model artifacts (see
[docs/ci.md](docs/ci.md)). `make verify` does not replace it. The integration tests fail, and do not
skip, when their `DKMS_TEST_*` variables are missing.

Layout: `tests/unit` (domain, policy, validation, routes with fakes), `tests/contract` (schemas,
OpenAPI, ports), `tests/integration` (real Postgres/pgvector and the S3 emulator: migrations,
repositories, services, HTTP API), `tests/security` (tenant isolation and abuse cases), `tests/e2e`,
`tests/gateway`, `tests/s3_provider` and `tests/ml`. Markers are declared in `pyproject.toml`.

## Local dev stack and configuration

### Dev stack

The dev stack is [compose.yaml](compose.yaml), Compose project `dkms-dev`. Its data survives a stop.

| Service | Host address | Notes |
|---|---|---|
| `postgres` | `127.0.0.1:15432` | PostgreSQL 16 with pgvector. Data is in the named volume `dkms-dev-pgdata`. |
| `s3dev` | `127.0.0.1:19000` | S3 emulator (moto). Not durable: its objects are lost when the container is recreated. |
| `api` | `127.0.0.1:18000` | The API, as the `dkms_runtime` role. Read-only root filesystem. |
| `migrate`, `storage-init` | none | One-shot services that `make infra-up` runs. The API starts after `migrate` completes. |
| `worker` | none | Compose profile `ml` only (see [Quick start](#quick-start)). |

The host ports and the dev credentials are set in the shell, not in `.env`: `DEV_PG_HOST_PORT`,
`DEV_S3_HOST_PORT`, `DEV_API_HOST_PORT`, `DEV_PG_PASSWORD`, `DEV_RUNTIME_PG_PASSWORD`,
`DEV_S3_BUCKET`, `DEV_S3_ACCESS_KEY_ID` and `DEV_S3_SECRET_ACCESS_KEY`. The defaults are the
placeholder `CHANGE_ME`. Do not use them outside a dev stack.

- `make infra-up` starts the services and runs the migrations. `make infra-down` stops them and
  keeps the data.
- **Never run `docker compose down -v` on the `dkms-dev` project.** It deletes the persistent
  database volume `dkms-dev-pgdata`.
- `make infra-smoke` runs the integration tests against the running stack.
- `make migrate` and `make seed-profiles TENANT=<tenant-id>` are described in [Quick
  start](#quick-start) and [Migrations](#migrations).

### Configuration

Settings are environment variables with the prefix `DKMS_`, read from the environment and from a
`.env` file in the working directory. The names and defaults are in
[src/dkms/config.py](src/dkms/config.py). Unknown keys in `.env` fail at startup. `.env.example`
lists the names. `.env` is gitignored.

Two database URLs must not be confused:

- `DKMS_DATABASE_URL` is the application DSN. It uses the least-privilege `dkms_runtime` role, and
  the API and the worker read it. It goes in `.env`.
- `DKMS_MIGRATION_DATABASE_URL` is the migrator DSN for the `dkms` owner role. Only Alembic
  (`migrations/env.py`) and `python -m dkms.cli seed-profile` read it. Export it in the shell. Never
  put it in `.env`, and never use it to run the API or the worker. It is not a `Settings` field, so
  it is not in the table below. See [docs/environment.md](docs/environment.md).

With `DKMS_ENVIRONMENT=production`, the application refuses to start if a fake adapter is selected,
if `DKMS_DEBUG` or `DKMS_DEV_IDENTITY` is `true`, or if `DKMS_AUDIT_HASH_KEY` is missing or shorter
than 32 bytes.

The most important settings, with the defaults from `src/dkms/config.py`. The complete list and the
operational detail are in [docs/environment.md](docs/environment.md) and `.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_ENVIRONMENT` | `development` | `development`, `test` or `production`. Production applies the guards above. |
| `DKMS_DEBUG` | `false` | Debug mode. Must be `false` in production. |
| `DKMS_DATABASE_URL` | unset | Application DSN (secret), for the `dkms_runtime` role. |
| `DKMS_S3_ENDPOINT_URL` | unset | Endpoint of the S3-compatible store that holds originals and derived objects. |
| `DKMS_S3_BUCKET` | unset | Bucket name for those objects. |
| `DKMS_S3_REGION` | `us-east-1` | Region used by the S3 client. |
| `DKMS_S3_ACCESS_KEY_ID`, `DKMS_S3_SECRET_ACCESS_KEY` | unset | S3 credentials (secrets, masked in logs). |
| `DKMS_MAX_UPLOAD_BYTES` | `26214400` (25 MiB) | Largest accepted upload file. |
| `DKMS_MAX_PDF_PAGES` | `200` | Page limit for PDF uploads. |
| `DKMS_MAX_EXTRACTED_CHARS` | `1000000` | Limit on extracted text per version. |
| `DKMS_IDEMPOTENCY_TTL_HOURS` | `48` | Replay window of an `Idempotency-Key` on uploads and appends. |
| `DKMS_TENANT_VISIBILITY_REQUIRES_ROLE` | `false` | When `true`, setting `TENANT` visibility requires a role from `DKMS_TENANT_SHARING_ROLES`. |
| `DKMS_TENANT_SHARING_ROLES` | `DKMS_ADMIN` | Comma list of the roles that may share under that gate. |
| `DKMS_TENANT_TIMEZONE` | `UTC` | One IANA time zone for the deployment. It decides "today" for `validity_status` when a request gives no date. |
| `DKMS_IDENTIFIER_PATTERNS` | `PERMIT_CASE,ARTICLE_REF,BOE_ID,CADASTRAL_REF,GENERIC_CODE` | Identifier kinds extracted from text and queries. Changing it needs `REFRESH_LEXICAL` jobs. |
| `DKMS_SEARCH_SEMANTIC_ENABLED` | `true` | `false` runs keyword search only. No model is loaded, and `semantic` and `hybrid` return 503. |
| `DKMS_SEARCH_IDENTIFIER_WEIGHT` | `2.0` | RRF weight of the identifier branch in keyword and hybrid search. Must be greater than zero. |
| `DKMS_AUDIT_HASH_KEY` | unset | Secret of at least 32 bytes for the keyed `query_hash` in search audit rows. Required in production. |
| `DKMS_DEV_IDENTITY` | `false` | Dev-only fixture: a request with no identity headers acts as `dev-user` in `dev-tenant`. Rejected in production. |
| `DKMS_READINESS_TIMEOUT_SECONDS` | `2.0` | Time bound for each readiness check (`db`, `storage`, `models`). At most 30. |
| `DKMS_WORKER_LEASE_SECONDS` | `300` | Job lease length. The heartbeat and the parser timeout must be shorter than it. |
| `DKMS_WORKER_HEARTBEAT_SECONDS` | `30` | Interval of the lease renewal. Must be less than the lease. |
| `DKMS_WORKER_MAX_ATTEMPTS` | `5` | Attempts before a job becomes `DEAD`. |
| `DKMS_WORKER_CONCURRENCY` | `1` | Jobs at a time. Only `1` is accepted. |
| `DKMS_PARSER_TIMEOUT_SECONDS` | `240` | Wall-clock timeout of the isolated parse process. Must be less than the lease. |
| `DKMS_PARSER_MEMORY_LIMIT_MB` | `6144` | Address-space cap of the parse process, in MiB. |
| `DKMS_EMBEDDING_BACKEND` | `bge_m3` | `bge_m3` (the pinned model) or `fake` (local contract checks only; refused in production). |
| `DKMS_PARSER_BACKEND` | `docling` | `docling`, `text_only` or `fake`. |
| `DKMS_MODELS_DIR` | `models/cache` | Directory of the fetched model files. |
| `DKMS_EMBEDDING_MANIFEST_PATH` | `models/manifest.json` | Manifest of the pinned model files. |
| `DKMS_EMBEDDING_LOAD_TIMEOUT_SECONDS` | `600.0` | Worker startup: longest wait for the BGE-M3 load. A slower load makes the worker exit without claiming a job. |
| `DKMS_EMBEDDING_QUERY_TIMEOUT_SECONDS` | `10.0` | Longest wait for the model before a semantic or hybrid query returns 503. |
| `DKMS_EMBEDDING_QUERY_MAX_INFLIGHT` | `2` | Query embeddings in flight per API process. A request beyond it returns 503 at once. |
| `DKMS_REFRESH_LEXICAL_MAX_LEASED` | `1` | Live `REFRESH_LEXICAL` leases across all workers. `0` disables refresh claims. |

## Using the API

This is a short tour with `curl`. The full contract is in [docs/api.md](docs/api.md), and the
machine-readable OpenAPI document is [docs/openapi.json](docs/openapi.json). The wire and storage
rules are in [docs/contracts.md](docs/contracts.md).

The conventions are these. Paths start with `/v1`, except the health probes. JSON is snake_case. IDs
are UUID strings, timestamps are ISO 8601 UTC, and dates are `YYYY-MM-DD`.

- **Identity** comes from headers that a gateway sets: `X-User-Id` and `X-Tenant-Id` (required, each
  exactly once) and `X-User-Roles` (optional, comma separated). `DKMS_ADMIN` is the only role that
  grants access across owners. Missing or invalid identity returns `401 UNAUTHENTICATED`.
- **Errors** are `application/problem+json`, with `type`, `title`, `status`, `detail`, `code` and
  `request_id`. The same `request_id` is in the `X-Request-ID` response header.
- **Caching.** Every JSON response under `/v1` carries `Cache-Control: private, no-store`.
- **Concurrency.** `PATCH` on a document or collection needs `If-Match` with the `row_revision` from
  a previous read, quoted, for example `If-Match: "3"`. A missing header returns `428`, and a stale
  or malformed one returns `412`.

The examples send the identity headers themselves, which the dev stack accepts from any caller. The
API trusts whatever those headers say. In a real deployment the gateway sets them, strips any copy
from the client, and the API port is reachable only through the gateway. See
[docs/gateway.md](docs/gateway.md).

```bash
BASE=http://127.0.0.1:18000                                   # dev stack API (DEV_API_HOST_PORT)
ALICE=(-H 'X-User-Id: user-alice' -H 'X-Tenant-Id: tenant-a')
```

Copy the IDs from each response into shell variables (for example `DOC_ID=...`) before the next
step.

### Health probes

No identity headers are needed. The probes are outside `/v1`.

```bash
curl -sS "$BASE/health/live"                          # {"status":"ok"} while the process serves HTTP
curl -sS -w '\n%{http_code}\n' "$BASE/health/ready"   # 200, or 503 naming the failing checks
```

`/health/ready` reports `db`, `storage` and `models`, each `ok`, `timeout`, `unavailable`, `missing`
or `disabled`. The body never contains a DSN, bucket name or path.

### Upload a document

`POST /v1/documents` takes one multipart request with exactly two parts: `file` (`.txt`, `.md`,
`.pdf` or `.docx`) and `metadata` (a JSON form field). The `Idempotency-Key` header is required: 1
to 128 printable ASCII characters, no spaces. Use one key per logical upload.

```bash
curl -sS -X POST "$BASE/v1/documents" "${ALICE[@]}" \
  -H 'Idempotency-Key: permit-guide-0001' \
  -F 'file=@guide.txt;type=text/plain' \
  -F 'metadata={"title":"Guia de permisos","language":"es"};type=application/json'
```

The response is `202 Accepted` with `document_id`, `version_id`, `version_number` (1), `job_id`,
`index_status` (`QUEUED`) and `links`, and a `Location` header. Nothing is parsed in the request.
The worker indexes the version later.

- `language` is `en`, `es` or `und`. Optional metadata fields are `description`, `doc_type`,
  `visibility` (`PRIVATE` by default, or `TENANT`), `valid_from`, `valid_to`, `references`,
  `metadata`, `collection_ids` (up to 20) and `source_client`.
- A replay with the same key and the same request returns the original result, with the header
  `Idempotent-Replayed: true`. The same key with a different request returns `409
  IDEMPOTENCY_KEY_REUSED`.
- The optional `Content-Digest` header (RFC 9530, `sha-256`) is checked against the body.
- Check the progress with `GET /v1/documents/$DOC_ID/processing`. It lists the versions and their
  `index_status` (for example `QUEUED`, `PROCESSING`, `READY`, `FAILED`) and the jobs.

### Get a document

```bash
curl -sS "${ALICE[@]}" "$BASE/v1/documents/$DOC_ID"
```

The body is the document with `row_revision`, `processing`, `valid_from`, `valid_to` and a
`currency` block for the current version. The response has no `ETag` header: use `row_revision` for
`If-Match`. A missing document, another tenant's document and a document you cannot read all return
`404 DOCUMENT_NOT_FOUND`.

### Append a version

A new revision is a new version with its own original. Earlier versions and their originals are not
changed. The `metadata` part names the version that must be current.

```bash
curl -sS -X POST "$BASE/v1/documents/$DOC_ID/versions" "${ALICE[@]}" \
  -H 'Idempotency-Key: permit-guide-0002' \
  -F 'file=@guide-v2.txt;type=text/plain' \
  -F 'metadata={"expected_current_version_id":"'"$VERSION_ID"'"};type=application/json'
```

`expected_current_version_id` must be the current version. Otherwise the request returns `409
VERSION_CONFLICT` and nothing is written. Until the new version is indexed, the document keeps
serving its previous searchable version.

### Search

`POST /v1/knowledge/search` takes a JSON body. `mode` is `keyword`, `semantic` or `hybrid` (the
default). `semantic` and `hybrid` need the embedding model. Without it they return `503
EMBEDDING_UNAVAILABLE`, and `keyword` still works.

```bash
curl -sS -X POST "$BASE/v1/knowledge/search" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -d '{"query":"requisitos para cercas","mode":"keyword","limit":5}'
```

Filters go in `filters`. They are `collection_ids` (each one must be an active collection you
manage), `document_types`, `reference_type` with `reference_id` (both or neither), `version_ids`
(only with `"version_scope":"explicit"`) and `valid_on`. `valid_on` drops documents that are
`EXPIRED` or `NOT_YET_IN_FORCE` on that date before ranking. `as_of` only sets the date the statuses
are judged on, and it does not filter.

```bash
curl -sS -X POST "$BASE/v1/knowledge/search" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -d '{"query":"GP 2026/0142","mode":"keyword","limit":5,
       "filters":{"collection_ids":["'"$COLLECTION_ID"'"],"valid_on":"2026-11-14"}}'
```

The response is a bounded top-k list. `next_cursor` is always `null`. The example below is trimmed,
and its values are illustrative. The shape follows the `SearchResponse` schema.

```json
{
  "query": "requisitos para cercas",
  "mode": "keyword",
  "results": [
    {
      "document_id": "2f6c1c0e-8c2a-4a57-9f3e-1d2b3c4d5e6f",
      "version_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
      "version_number": 1,
      "extraction_id": "b3e1f2a4-5c6d-4e7f-8a9b-0c1d2e3f4a5b",
      "chunk_id": "c4f2a3b5-6d7e-4f8a-9b0c-1d2e3f4a5b6c",
      "title": "Guia de permisos",
      "snippet": "Requisitos para cercas: altura maxima de 2 metros.",
      "page_start": null,
      "page_end": null,
      "section_path": [],
      "source_locator": {"block_ordinals": [0]},
      "score": 0.0607,
      "score_type": "keyword_rank",
      "source": {
        "document_url": "/v1/documents/2f6c1c0e-8c2a-4a57-9f3e-1d2b3c4d5e6f",
        "version_content_url": "/v1/documents/2f6c1c0e-8c2a-4a57-9f3e-1d2b3c4d5e6f/versions/7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d/content"
      },
      "currency": {
        "is_latest_version": false,
        "current_version_number": 2,
        "newer_version_status": "QUEUED",
        "valid_from": null,
        "valid_to": null,
        "validity_status": "UNKNOWN"
      }
    }
  ],
  "next_cursor": null,
  "stale_result_count": 1,
  "index_note": null,
  "as_of": "2026-11-14"
}
```

- **Currency block.** Every result has `currency`. `is_latest_version` is false here, so
  `current_version_number` is 2 and `newer_version_status` (`QUEUED`, `PROCESSING`, `RETRY_WAIT` or
  `FAILED`) describes the newer revision. `newer_version_status` is omitted when the hit is the
  latest.
- **Validity.** `validity_status` is `IN_FORCE`, `NOT_YET_IN_FORCE`, `EXPIRED` or `UNKNOWN`, judged
  on the response's `as_of`. `UNKNOWN` means that no validity date is recorded.
- **Legal supersession.** `legally_superseded` appears only when it is `true`: a `SUPERSEDES` or
  `REPEALS` relation targets the document, and the source document is readable by the caller.
- `stale_result_count` counts the results that are not the latest version or that are legally
  superseded. Currency never hides a result. Only `valid_on` removes results.
- Keyword and hybrid modes rank exact identifiers first. In keyword mode the score is the lexical
  rank, so use the order of the results, not the score. See [docs/api.md](docs/api.md) for the
  scoring rules.

### Collections

Collections are flat and `PRIVATE` by default. Only the owner or a same-tenant admin can manage one.

```bash
curl -sS -X POST "$BASE/v1/collections" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Permisos 2026","description":"Expedientes de permisos de obra"}'

curl -sS "$BASE/v1/collections?scope=mine&limit=20" "${ALICE[@]}"

curl -sS -X POST "$BASE/v1/collections/$COLLECTION_ID/documents" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -d '{"document_id":"'"$DOC_ID"'"}'

curl -sS "$BASE/v1/collections/$COLLECTION_ID/documents" "${ALICE[@]}"
```

- Creating a collection returns `201`, a `Location` header and `ETag: "1"`.
- Attaching a document returns `201` the first time and `200` with `"created": false` on a replay.
  The document must be yours (or you must be an admin) and `ACTIVE`. A `TENANT` document cannot be
  attached by someone else.
- `scope` is `all` (the default), `mine` or `shared`.

### Visibility change

Each document and collection is `PRIVATE` (the default) or `TENANT`. `TENANT` grants read only. The
owner or a same-tenant admin changes it with `PATCH`. The change is visible on the next request.

```bash
REV=3   # row_revision from GET /v1/documents/$DOC_ID
curl -sS -X PATCH "$BASE/v1/documents/$DOC_ID" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -H "If-Match: \"$REV\"" \
  -d '{"visibility":"TENANT"}'
```

The response is `200` with the new `ETag`. Setting `TENANT` returns `403` when the deployment sets
`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE=true` and the caller lacks a sharing role. Other users get
`404`, including a `TENANT` reader who tries to change it.

### Validity dates

A document can carry `valid_from` and `valid_to`, which describe the instrument: when it enters into
force and when it stops. Both are optional, and `null` clears a date.

```bash
REV=4   # the revision after the visibility change
curl -sS -X PATCH "$BASE/v1/documents/$DOC_ID" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -H "If-Match: \"$REV\"" \
  -d '{"valid_from":"2026-01-01","valid_to":null}'
```

A range where `valid_to` is before `valid_from` returns `422 VALIDATION_ERROR`, and nothing changes.

### Relations

A relation is directed and typed: `SUPERSEDES`, `AMENDS`, `REPEALS` or `RELATED`. The document in
the path is the source, so here the new document supersedes the old one. Relations never grant
access.

```bash
curl -sS -X POST "$BASE/v1/documents/$NEW_DOC_ID/relations" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -d '{"target_document_id":"'"$OLD_DOC_ID"'","relation_type":"SUPERSEDES","effective_date":"2026-11-01"}'

curl -sS "$BASE/v1/documents/$OLD_DOC_ID/relations" "${ALICE[@]}"

curl -sS -X DELETE \
  "$BASE/v1/documents/$NEW_DOC_ID/relations?target_document_id=$OLD_DOC_ID&relation_type=SUPERSEDES" \
  "${ALICE[@]}" -o /dev/null -w '%{http_code}\n'
```

Creating a relation returns `201`, and deleting one returns `204`. The list is `{"items": [...]}`,
and each item has `direction` (`OUTGOING` or `INCOMING`) and the other document's ID. The caller
must be able to write the source and read the target. A relation whose other end the caller cannot
read is not listed.

### Reindex a version

A reindex rebuilds the index of an existing version with the current pipeline. It creates no new
version.

```bash
curl -sS -X POST "$BASE/v1/documents/$DOC_ID/versions/$VERSION_ID/reindex" "${ALICE[@]}" \
  -H 'Content-Type: application/json' \
  -d '{}'
```

The response is `202` with `job_id`, `kind` `REINDEX_VERSION` and `status` `PENDING`, and a
`Location` header for the processing view. The request takes no `Idempotency-Key`. Only the owner or
a same-tenant admin can reindex. A second reindex of a version that already has an active job
returns `409 REINDEX_ALREADY_RUNNING`.

### Download the original

```bash
curl -sS -o original-v1.bin "${ALICE[@]}" \
  "$BASE/v1/documents/$DOC_ID/versions/$VERSION_ID/content"
```

The response streams the exact original bytes as an attachment. It carries `ETag: "<sha256>"`,
`X-Content-Type-Options: nosniff` and `Cache-Control: private, no-store`. A download does not wait
for indexing.

For the full field list, every status code and the rules for each endpoint, read
[docs/api.md](docs/api.md) and [docs/openapi.json](docs/openapi.json).

## Operations

### Command-line tools

The operator commands are `python -m dkms.cli <command>`. From the repository root, run them with
`uv run --frozen python -m dkms.cli ...`. In the dev stack, run them in the API image, for example
`docker compose -p dkms-dev -f compose.yaml run --rm --no-deps api python -m dkms.cli reconcile
uploads`. Exit codes are 0 for success or no-op, 1 for a conflict, a database or verification error,
and 2 for a usage or configuration error.

| Command | What it does | Database and mode |
|---|---|---|
| `seed-profile --tenant-id T [--model-revision R]` | Insert the initial BGE-M3 embedding profile for one tenant. Reports `inserted` or `unchanged`. | Migrator DSN from `DKMS_MIGRATION_DATABASE_URL`. No model or network calls. |
| `models fetch [--manifest P] [--dest D] [--docling-dest D]` | Download the pinned model files that are missing or wrong, and verify their SHA-256. | Network. |
| `models verify [--manifest P] [--dest D] [--docling-dest D]` | Verify the model files offline. Never downloads. | None. |
| `reconcile uploads [--apply] [--grace-hours N] [--limit N] [--page-size N]` | Abandon expired upload reservations and delete orphan originals. | Runtime DSN. A dry run unless `--apply`. |
| `reconcile generations [--apply] [--grace-hours N] [--limit N] [--page-size N]` | Fail stale `BUILDING` generations and delete the outputs of `FAILED` ones. | Runtime DSN. A dry run unless `--apply`. |
| `refresh-lexical enqueue [--apply] [--limit N] [--tenant-id T] [--retry-dead] [--page-size N]` | Enqueue `REFRESH_LEXICAL` jobs for stale lexical generations. | Runtime DSN. A dry run unless `--apply`. |
| `refresh-lexical status` | Count the current and stale active generations and the refresh jobs. | Runtime DSN. Read only. |
| `purge-plan --tenant-id T --document-id UUID` | Plan of every row and object of one document, with the verdict for each place. | Runtime DSN, one read-only transaction. There is no `--apply`. |

- `reconcile` prints a JSON report on stdout and never deletes a database row. Run it as a dry run
  first, read the plan, then run it with `--apply`. A repeat over an unchanged state reports no
  actions. Details: [docs/environment.md](docs/environment.md), "Reconcile sweep".
- `refresh-lexical` runs with the same `DKMS_IDENTIFIER_PATTERNS` as the workers. Runbook:
  [refresh-lexical-backfill.md](docs/runbooks/refresh-lexical-backfill.md).
- `purge-plan` deletes nothing, and exits 1 when the document is not found in the tenant. Runbook:
  [purge-plan.md](docs/runbooks/purge-plan.md).

### Migrations

- Migrations use Alembic only. Revisions are in `migrations/versions/`, and their explicit SQL is in
  `migrations/sql/`. There is one head, and autogenerate is disabled.
- `make migrate` runs `alembic upgrade head` as the migrator role in the dev stack. Outside the dev
  stack, export `DKMS_MIGRATION_DATABASE_URL` and run `alembic -c alembic.ini upgrade head`, or use
  `alembic -c alembic.ini current` to see the revision. `alembic -c alembic.ini upgrade head --sql`
  prints the SQL without connecting.
- The API and the worker never migrate. They connect only as `dkms_runtime`.

Rules for changing the schema:

- **Never edit an applied migration.** Add a new revision. Revisions are recorded in
  `migrations/checksums.json`. `scripts/migration_checksums.py --write` adds new files after review,
  and it refuses to change a recorded digest. `--check` runs in `make check`.
- **Revisions 0001 to 0004 are forward-only.** Their `downgrade()` raises. Recovery is a tested
  restore or a forward fix ([ADR 003](docs/adr/003-migrations.md)).
- **Revisions 0005 to 0011 are reversible, with documented limits** ([ADR
  014](docs/adr/014-stage11-as-built-mapping.md), decision 6):
  - 0008 refuses while any `REFRESH_LEXICAL` job exists.
  - 0007 refuses while any collection has `TENANT` visibility.
  - 0006 refuses while a superseded key epoch exists.
  - 0010 and 0011 drop user-entered values (validity dates, relations, `purge_state` and
    `legal_hold`). The system cannot rebuild those values.
  - A downgrade below 0011 requires the API and the worker to be stopped. The current code cannot
    search without the `documents.purge_state` column.
- **Rehearse first.** Run an upgrade or downgrade on a copy of the database, never on production.
  Follow [migration-rehearsal.md](docs/runbooks/migration-rehearsal.md).

### Runbooks

The operator runbooks are in [docs/runbooks/](docs/runbooks/README.md).

| File | What it covers |
|---|---|
| [refresh-lexical-backfill.md](docs/runbooks/refresh-lexical-backfill.md) | Enqueue and monitor the `REFRESH_LEXICAL` backfill after a lexical change. |
| [purge-plan.md](docs/runbooks/purge-plan.md) | The read-only purge plan of one document, before an erasure request. It deletes nothing. |
| [migration-rehearsal.md](docs/runbooks/migration-rehearsal.md) | Rehearsing an upgrade, the search comparison and the downgrade refusals on a copy of a Stage 1 database. |
| [dead-jobs.md](docs/runbooks/dead-jobs.md) | Finding a `DEAD` job or a `FAILED` version, reading its error code, fixing the cause and reindexing. |
| [visibility-changes.md](docs/runbooks/visibility-changes.md) | Who may change visibility, `If-Match`, the sharing gate and the audit events. |
| [backup-retention.md](docs/runbooks/backup-retention.md) | **PROPOSAL, not a procedure.** Suggested retention windows for backups, logs and audit data. The records owner must decide them, and nothing here is configured. |

The `reconcile` sweep has no runbook. Its procedure is in
[docs/environment.md](docs/environment.md).

### Observability

- **Logs.** Each log line is one JSON object on stderr, including the uvicorn access lines. Access
  lines have no query string. Logs and search audit rows carry no query text, and sensitive keys and
  values are redacted. Collect stderr, not stdout.
- **Health.** `GET /health/live` only shows that the process serves HTTP, so use it to restart a
  stuck process. `GET /health/ready` checks the database, storage and models, so use it to decide
  whether to send traffic.
- **Metrics.** The process has an in-process metrics registry with bounded labels. The worker writes
  a periodic `metrics_snapshot` log line. There is no metrics HTTP endpoint yet ([ADR
  011](docs/adr/011-metrics-and-readiness.md)).
- **Audit.** The `audit_events` table is append-only. It records uploads, reads, searches,
  visibility and relation changes, and dead jobs.
- **Retention.** The repository configures no log or backup retention. The windows are a proposal in
  [backup-retention.md](docs/runbooks/backup-retention.md).

## Evaluation and quality gates

Retrieval quality of Stage 1 and Stage 1.1 is checked against a golden corpus. The corpus and the
queries were written by the same authors, so the results are not evidence of production quality
([docs/evaluation.md](docs/evaluation.md), "Limits").

- **Corpus and queries.** `eval/corpus/` holds 35 synthetic documents, built by
  `eval/corpus/build.py`, with their SHA-256 values in `manifest.json`. `eval/queries.json` holds 80
  labelled queries.
- **Runner and metrics.** `eval/runner.py` uploads through the HTTP API, waits for the real worker
  to publish, and runs every query through `POST /v1/knowledge/search`. `eval/metrics.py` computes
  the metrics. `eval/stage_1_1.py` holds the Stage 1.1 gates. `eval/baseline_stage1.json` holds the
  Stage 1 reference.
- **Gates** ([docs/evaluation.md](docs/evaluation.md)):
  - `recall_at_10_not_below_stage_1`: Recall@10 is not below the Stage 1 value for the same queries.
  - `exact_id_accuracy` of at least 0.95, and `accent_recall_at_10` of at least 0.95.
  - `english_regression` and `identifier_negative_clean`: zero violations.
  - The MVP-031 acceptance thresholds still apply: Document Recall@5 of at least 0.80, zero
    unauthorized hits, and 1024-dimension vectors.
- **Without models.** The keyword gates on the text and Markdown documents run in `make
  test-integration` (`tests/integration/test_eval_lexical_s11_014f.py`). They never call the
  embedder.

### Running the ML gate

```bash
make models-fetch     # network, once: pinned weights into models/cache
make models-verify    # offline check of the files
make test-ml          # tests/ml with the network disabled, then the retrieval evaluation
```

`make test-ml` needs Docker and about 8 GiB of free RAM. It is fail-closed: a missing artifact, a
failing ML test or a failed threshold gives a non-zero exit. Skipped tests do not count as passed.
The reports go to `.ci-logs/<project>/eval-reports/`. `scripts/ci-ml-eval.sh` runs only the
evaluation. `make test-ml-integration` is a separate command.

### Results and limits

- In the accepted real-model run, the current code reaches Recall@10 of **1.00** on 74 scored
  queries. The Stage 1 code reached **0.783784** on the same corpus and queries
  ([docs/evaluation.md](docs/evaluation.md),
  [docs/evidence/s11-017-real-baseline.md](docs/evidence/s11-017-real-baseline.md)).
- One ML test failed once in two `make test-ml` invocations. Its cause is not identified, and it is
  an open flake, not a passed check ([docs/evaluation.md](docs/evaluation.md), "Limits").
- Latency and resource figures come from one host and are not gates. No throughput SLA is claimed.

## Documentation map

| Topic | Path | Use it for |
|---|---|---|
| Baseline design (v0.3.0) | [docs/design/DKMS_Technical_Design_v0.3.0.md](docs/design/DKMS_Technical_Design_v0.3.0.md) | Architecture and the Stage 1.1 design. The v0.2.0 file is kept for history. |
| Stage 1 backlog | [docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md](docs/plan/DKMS_Stage1_MVP_Implementation_Issues_Claude_Code.md) | Stage 1 issues. Sections 2 to 8 are the shared contracts, and section 9 holds the dependencies. |
| Stage 1.1 backlog | [docs/plan/DKMS_Stage1.1_Implementation_Issues.md](docs/plan/DKMS_Stage1.1_Implementation_Issues.md) | Stage 1.1 tickets, open evidence and open decisions. |
| Progress ledger | [docs/progress.md](docs/progress.md) | Per-issue acceptance, open items and what is not claimed. |
| Shared contracts | [docs/contracts.md](docs/contracts.md) | Wire, storage, job and report contracts. |
| API reference | [docs/api.md](docs/api.md) | Endpoints, fields, status codes and rules. |
| OpenAPI snapshot | [docs/openapi.json](docs/openapi.json) | The machine-readable contract, checked by `make repo-checks`. |
| Data inventory | [docs/data-inventory.md](docs/data-inventory.md) | Where document content and metadata are stored, with findings. |
| Environment | [docs/environment.md](docs/environment.md) | Host, images, services, settings and operations details. |
| CI | [docs/ci.md](docs/ci.md) | CI stages, exit codes, artifacts and the release gate. |
| Gateway | [docs/gateway.md](docs/gateway.md) | The trusted-ingress example and what it proves. |
| Evaluation | [docs/evaluation.md](docs/evaluation.md) | The golden corpus, gates and the accepted run. The raw report is [docs/evaluation-report.json](docs/evaluation-report.json). |
| S3 provider | [docs/s3-provider-smoke.md](docs/s3-provider-smoke.md) | The SeaweedFS contract run and its limits. Not a production provider. |
| Decision records | [docs/adr/](docs/adr/) | ADRs 001 to 015, listed below. |
| Runbooks | [docs/runbooks/README.md](docs/runbooks/README.md) | Operator procedures. |
| Evidence | [docs/evidence/](docs/evidence/) | Acceptance and rehearsal records, listed below. |
| Supply chain | [docs/supply-chain/README.md](docs/supply-chain/README.md) | SBOMs, advisory scan, license summary and image manifest. Point-in-time results. |
| Review | [docs/reviews/MVP-021-024-review.md](docs/reviews/MVP-021-024-review.md) | A read-only review of MVP-021 to MVP-024. |
| Agent and contributor rules | [AGENTS.md](AGENTS.md), [CLAUDE.md](CLAUDE.md) | Rules for every agent and contributor. |

Decision records:

| No. | File | Title | Status |
|---|---|---|---|
| 001 | [001-runtime-lock.md](docs/adr/001-runtime-lock.md) | Runtime dependency lock and artifact policy | proposed |
| 002 | [002-cpu-torch.md](docs/adr/002-cpu-torch.md) | CPU-only torch and torchvision for the ML extra on Linux | accepted |
| 003 | [003-migrations.md](docs/adr/003-migrations.md) | Database migrations (Alembic only, roles, checksums) | proposed |
| 004 | [004-upload-acceptance.md](docs/adr/004-upload-acceptance.md) | Initial upload acceptance protocol | proposed |
| 005 | [005-version-append.md](docs/adr/005-version-append.md) | Immutable version append protocol | accepted |
| 006 | [006-read-apis.md](docs/adr/006-read-apis.md) | Authorized read APIs and original download | accepted |
| 007 | [007-collections.md](docs/adr/007-collections.md) | Collection lifecycle, membership and ETag rules | proposed |
| 008 | [008-bge-m3-weights.md](docs/adr/008-bge-m3-weights.md) | BGE-M3 weights from the pinned revision's pytorch_model.bin | accepted |
| 009 | [009-docling-parsing.md](docs/adr/009-docling-parsing.md) | Docling native PDF and DOCX parsing with pinned local artifacts | accepted |
| 010 | [010-chunker.md](docs/adr/010-chunker.md) | Token-aware chunker and its pipeline identity | accepted |
| 011 | [011-metrics-and-readiness.md](docs/adr/011-metrics-and-readiness.md) | Metrics, readiness, keyword-only mode and audit policy | accepted |
| 012 | [012-abandoned-upload-retry.md](docs/adr/012-abandoned-upload-retry.md) | ABANDONED upload keys are terminal | proposed |
| 013 | [013-e2e-worker-pause-seam.md](docs/adr/013-e2e-worker-pause-seam.md) | Test-only worker pause seam and test tokenizer | proposed |
| 014 | [014-stage11-as-built-mapping.md](docs/adr/014-stage11-as-built-mapping.md) | Stage 1.1 as-built mapping and migration policy | accepted |
| 015 | [015-erasure-readiness.md](docs/adr/015-erasure-readiness.md) | Erasure readiness, purge-execution obstacles and the crypto-shredding decision point | PROPOSED |

Evidence records (all in [docs/evidence/](docs/evidence/)):

| File | What it records |
|---|---|
| [s11-015-acceptance.md](docs/evidence/s11-015-acceptance.md) | Coverage of the DKMS-015 acceptance criteria (currency and validity). |
| [s11-016-acceptance.md](docs/evidence/s11-016-acceptance.md) | Coverage of the DKMS-016 acceptance criteria (erasure readiness). |
| [s11-017-matrix.md](docs/evidence/s11-017-matrix.md) | The requirement matrix for design sections 15.3 and 15.3.1. |
| [s11-017-rehearsal.md](docs/evidence/s11-017-rehearsal.md) | The migration rehearsal. It used synthetic data and fake embeddings, not a copy of a real database. |
| [s11-017-openapi-diff.md](docs/evidence/s11-017-openapi-diff.md) | OpenAPI compatibility from Stage 1 to Stage 1.1. |
| [s11-017-stage1-client.md](docs/evidence/s11-017-stage1-client.md) | A partial behavioural check of a Stage 1 client. |
| [s11-017-flakes.md](docs/evidence/s11-017-flakes.md) | The record of known flaky tests. |
| [s11-017-real-baseline.md](docs/evidence/s11-017-real-baseline.md) | The real-model Stage 1 baseline on the golden corpus. |

## Repository layout

```
src/dkms/        application, domain, ports, adapters (db, storage, identity, parsing, embeddings,
                 indexing), api (v1, schemas, upload), worker, cli, telemetry, config.py
migrations/      Alembic environment, revisions (versions/), explicit SQL (sql/), checksums.json
tests/           unit, contract, integration, security, e2e, gateway, s3_provider, ml, fixtures
eval/            golden corpus, queries, runner, metrics and the Stage 1.1 gates
infra/           image lock, Postgres init (roles), gateway example, SeaweedFS config, storage init
scripts/         preflight, CI and verify scripts, migration checksums, repo checks, supply chain
docs/            design, plans, progress ledger, ADRs, API and contract docs, runbooks, evidence
models/          manifest.json (tracked); cache/ holds the fetched model files (gitignored)
```

The root holds the `Makefile`, `compose.yaml` (dev stack), `compose.test.yaml` (test stacks),
`Dockerfile`, `alembic.ini`, `pyproject.toml`, `uv.lock`, `.python-version`, `.env.example`,
`LICENSE`, `AGENTS.md` and `CLAUDE.md`. `.github/` holds the reference CI workflow, and `.claude/`
holds the agent definitions. `.venv/`, `dist/` and `.ci-logs/` are build and run output, and they
are gitignored.

The read-only erasure plan of one document is `python -m dkms.cli purge-plan`. It is described in
[Command-line tools](#command-line-tools).

## Development conventions

- One commit per issue (`MVP-NNN` or `S11-NNN`). Each commit is reviewed before it is made.
- **Delegation and ledger.** The work is split into issues. A driver agent gives each issue to an
  implementation worker with a task packet, reviews the diff and the test evidence, records the
  result in [docs/progress.md](docs/progress.md), and makes the commit. Workers do not commit, do
  not accept their own work and do not edit the ledger. The rules are in [AGENTS.md](AGENTS.md) and
  [CLAUDE.md](CLAUDE.md).
- **Migrations.** Revisions 0001 to 0004 are forward-only. Revisions 0005 to 0011 are reversible,
  with the limits in [Migrations](#migrations). Never edit an applied migration. Add a new revision,
  and record its checksum with `scripts/migration_checksums.py --write`. `make check` runs
  `--check`.
- **Tests run on PostgreSQL.** There are no SQLite substitutes for PostgreSQL. Integration tests run
  on PostgreSQL with pgvector and on an HTTP S3 server.
- **ADRs.** A change to the schema, the API, a version or a model needs a decision record in
  `docs/adr/`. Do not change them silently.
- **Repositories never commit.**
- **No database transaction across I/O.** A transaction is never held across object storage, parsing
  or embedding. Work is staged in short transactions, and each publication is fenced.
- **Originals are immutable.** An original is written once, with a conditional create. A new
  revision is a new version.
- **The tenant condition is always the outer AND term** of every authorization query.
- **Never mark a blocked or skipped required check as passed.**

## Roadmap and known limits

This section is short on purpose. The complete open list is in [docs/progress.md](docs/progress.md)
(entry S11-017d and its addenda). The backlog sections are in the Stage 1.1 plan:
[docs/plan/DKMS_Stage1.1_Implementation_Issues.md](docs/plan/DKMS_Stage1.1_Implementation_Issues.md)

- **Not ready for real operational data.** Still open: TLS and encrypted object storage; a real
  authentication provider (the gateway example uses a test-only token table); upload scanning and
  quarantine; an S3 smoke test against a production provider (only the SeaweedFS test server has
  run); a backup and restore demonstration; and MVP-033, the demo workflow (`make demo` is a stub).
- **Erasure and retention are undecided.** [ADR 015](docs/adr/015-erasure-readiness.md) is PROPOSED.
  No purge runs. `legal_hold` is stored but has no read effect. The retention windows, the
  crypto-shredding decision and the purge options need decisions from the user (backlog S11-019a to
  S11-019g).
- **Evidence not yet run.** `make test-ml-integration` (S11-018a). The Stage 1 integration, e2e and
  security suites against a database at 0004 that was upgraded to 0011 (S11-018b). A real `pg_dump`
  and restore rehearsal with real embeddings (S11-018c).
- **An open flake.** One ML test (`test_memory_cap_below_the_working_set_is_a_typed_resource_limit`)
  failed once in two `make test-ml` runs. In a later loop of 30 runs of that test alone, it did not
  fail. The cause is unknown and the flake stays open.
- **Search quality threshold.** The Stage 1 Recall@5 threshold of 0.80 was set for 29 queries. On
  the 74 extended queries, the Stage 1 code measures 0.784. A decision on the threshold is needed
  (S11-019j).
- **Performance targets are not measured.** Latency figures exist from single runs on one host
  ([docs/evaluation.md](docs/evaluation.md)). The p95 overhead check and the other latency checks
  are user-led backlog items.
- **Accepted residuals** (S11-019i), among them: document `GET` has no `ETag` (use `row_revision`),
  the `Content-Digest` header is not declared in OpenAPI, and nothing at runtime guards against
  `DKMS_IDENTIFIER_PATTERNS` drifting between the API and the worker.

## License

Licensed under the Apache License 2.0. See [LICENSE](LICENSE).
