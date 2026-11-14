# DKMS: Document Knowledge Management System (Stage 1 MVP and Stage 1.1)

A multi-tenant document service. Stage 1 accepts original files (`.txt`, `.md`, `.pdf`, `.docx`),
stores them immutably in S3-compatible storage, tracks versions and collections in PostgreSQL, and
queues indexing jobs. Authorization is enforced in SQL by tenant, owner and visibility.

**Status:** Stage 1 (MVP-001 to MVP-032) and Stage 1.1 (S11-011 to S11-017) are implemented.
MVP-033 (the demo workflow) and the live S3 provider smoke are still open, and Stage 1.1 does not
make the system ready for real operational data: TLS, a real auth provider, upload scanning and a
production S3 provider check remain open. See `docs/progress.md` for the per-issue ledger and
`docs/evidence/` for the acceptance evidence.

## Stack

Python 3.12, FastAPI, SQLAlchemy 2 (sync) with psycopg 3, Pydantic 2, Alembic, PostgreSQL 16 with
pgvector, S3 via boto3 (moto emulator for dev and tests). Planned: BGE-M3 embeddings, Docling and
Tesseract (eng, spa) in the worker image, CPU-only torch (ADR 002).

## Prerequisites

- Docker with the Compose plugin (integration tests and the dev stack).
- [uv](https://docs.astral.sh/uv/) 0.13.7, expected at `~/.local/bin/uv`. It installs Python 3.12.14
  itself (`.python-version`).
- `make`.

`scripts/preflight.sh` checks the host; details are in `docs/environment.md`.

## Quick start

```bash
make bootstrap          # create .venv from the frozen uv.lock
make check              # lock check, ruff lint + format, mypy, migration checksums
make test-unit          # unit + contract tests (no Docker, network or database)
make test-integration   # disposable Docker Compose run with real Postgres and S3 emulator
```

Run `make help` to list every target.

## Make targets

| Target | What it does |
|---|---|
| `bootstrap` | Install dependencies from the frozen lock. Never rewrites `uv.lock`. |
| `check` | Offline quality gate: `uv lock --check`, ruff, mypy, migration checksums. |
| `test-unit` | `tests/unit` and `tests/contract`. |
| `test-integration` | `scripts/ci.sh`: a uniquely named `dkms-test-*` Compose project runs `pytest -m integration`, saves logs to `.ci-logs/<project>/` and removes only that project. |
| `infra-up` / `infra-down` | Start or stop the persistent dev stack (project `dkms-dev`: Postgres and S3 emulator). |
| `infra-smoke` | Run the integration tests against the running dev stack. |
| `migrate` | Alembic upgrade to head with the migrator role. |
| `seed-profiles` | Insert the initial embedding profile (idempotent). |
| `build` | Build the frozen Docker images (base, api, test, s3dev) and the wheel/sdist. |
| `build-ml`, `test-ml-smoke` | Opt-in worker and ML images, and their smoke test. |
| `repo-checks`, `ci-local` | Migration head, OpenAPI snapshot, lock and checksum checks; a quick pre-push gate. |
| `test-e2e`, `verify` | Process E2E (API and worker as OS processes, 3 repeats); `verify` = check + unit + integration + E2E x3, fail-closed. |
| `test-gateway`, `test-s3-provider` | Trusted ingress proof (real nginx); S3 adapter contract against a pinned SeaweedFS test server. |
| `models-fetch`, `models-verify`, `test-ml`, `test-ml-integration` | Pinned model artifacts; the real Docling/Tesseract and BGE-M3 gate and retrieval evaluation. |
| `demo` | Still a stub until MVP-033. |

## Running tests

```bash
make test-unit
make test-integration

uv run pytest tests/unit -k authorization       # filter by name
uv run pytest tests/unit/test_x.py -x -q        # one file, stop at first failure
```

Layout: `tests/unit` (domain, policy, validation, routes with fakes), `tests/contract` (schemas,
OpenAPI, ports), `tests/integration` (real Postgres/pgvector and S3 emulator: migrations,
repositories, services, HTTP API), `tests/security` (tenant isolation and abuse cases). Integration
tests carry the `integration` marker.

## Local dev stack

```bash
make infra-up           # Postgres on 127.0.0.1:15432, S3 emulator on 127.0.0.1:19000
make migrate
make seed-profiles
make infra-smoke
make infra-down         # stops containers, keeps data
```

Dev credentials are placeholders (`CHANGE_ME`); override them in the shell (see the top of the
`Makefile`). **Never run `docker compose down -v` on the `dkms-dev` project**: it deletes the
persistent database volume `dkms-dev-pgdata`.

## Configuration

Settings are environment variables prefixed with `DKMS_` (see `src/dkms/config.py`). Production mode
(`DKMS_ENVIRONMENT=production`) rejects fake adapters and debug mode.

`DKMS_DATABASE_URL` (the application DSN, in `.env`) must use the least-privilege `dkms_runtime` role.
The `dkms` role is the migrator and schema owner: its DSN (`DKMS_MIGRATION_DATABASE_URL`) is for
`alembic`, `make migrate` and `make seed-profiles` only. See `docs/environment.md`.

## API

Base path `/v1`. Identity comes from trusted gateway headers: `X-User-Id` and `X-Tenant-Id`
(required) and `X-User-Roles` (optional). Errors are `application/problem+json`. Fields, status codes
and examples are in `docs/api.md`; the wire and storage contracts are in `docs/contracts.md`. The flows
below name the endpoints and the runbooks; they do not repeat the reference.

- **Upload and index.** `POST /v1/documents` takes the original file and its metadata (title, language,
  optional visibility and validity dates) in one multipart request, with an `Idempotency-Key`, and returns
  `202` with the document, version and job IDs. Nothing is parsed in the request: a worker indexes the
  version. Follow it on `GET /v1/documents/{document_id}/processing`. A new revision is added with
  `POST /v1/documents/{document_id}/versions`. A replay with the same key returns the original result
  within the replay window (`DKMS_IDEMPOTENCY_TTL_HOURS`, 48 by default). Originals are immutable.
- **Visibility.** Each document and each collection is `PRIVATE` (default) or `TENANT`. The owner or a
  same-tenant admin changes it with `PATCH` and an `If-Match` revision; the change is visible on the next
  request. `TENANT` grants read only. A deployment can require a role to set `TENANT`
  (`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE`). Runbook: `docs/runbooks/visibility-changes.md`.
- **Validity and relations.** A document can carry `valid_from` and `valid_to`. Directed, typed relations
  (`SUPERSEDES`, `AMENDS`, `REPEALS`, `RELATED`) are managed on `/v1/documents/{document_id}/relations`.
  Relations never grant access. Reads report a `validity_status` judged on a date (`as_of`, default today
  in the tenant time zone), and `GET /v1/documents` and search accept `valid_on` as a filter.
- **Currency and stale results.** `GET /v1/documents/{document_id}` returns a `currency` block: whether the
  version is the latest, the processing state of a newer revision, the validity status, and whether a
  readable document legally supersedes it. Each search result carries the same block, and the search
  response reports `stale_result_count`. Currency and validity never hide a result on their own; only the
  `valid_on` filter removes results, on top of the access and scope rules.
- **Search.** `POST /v1/knowledge/search` runs `keyword`, `semantic` or `hybrid` search over the published
  index, scoped by collections, document types and reference. Exact identifiers (a permit number written
  with or without spaces and dashes) rank first, and unaccented terms match accented text in new chunks.
  `semantic` and `hybrid` need the embedding model: without it they return `503`, and `keyword` still works.
- **Lexical backfill (operator).** Versions indexed before the lexical upgrade keep the Stage 1 matching
  until they are refreshed. `python -m dkms.cli refresh-lexical enqueue` is a dry run unless `--apply` is
  given; `refresh-lexical status` reports the backlog. Runbook: `docs/runbooks/refresh-lexical-backfill.md`.
- **Purge plan (operator).** Before an erasure request for one document, `python -m dkms.cli purge-plan
  --tenant-id <tenant> --document-id <uuid>` lists every row and object the document holds. It is read only
  and deletes nothing. Runbook: `docs/runbooks/purge-plan.md`.
- **Dead jobs (operator).** A worker job that cannot finish goes to `DEAD`, and its version to `FAILED` when
  no READY generation is active. A published version keeps serving search. Runbook:
  `docs/runbooks/dead-jobs.md`.

## Repository layout

```
src/dkms/        domain, ports, application services, adapters (db, storage, identity), api, cli
migrations/      Alembic environment and forward-only SQL migrations (checksums are add-only)
tests/           unit, contract, integration, security
infra/           image lock, Postgres init (roles), storage init
scripts/         preflight, ci.sh, migration checksum tool
docs/            plan, design, ADRs, API and contract docs, progress ledger
```

Operator runbooks are in `docs/runbooks/` (index: `docs/runbooks/README.md`). The read-only
erasure plan of one document is `python -m dkms.cli purge-plan --tenant-id T --document-id UUID`
(runbook `docs/runbooks/purge-plan.md`; it deletes nothing).

## Conventions

- One commit per issue (MVP-NNN), with a code review before each commit.
- Migrations are forward-only. Do not edit an applied migration; add a new one and update
  `checksums.json` through `scripts/migration_checksums.py`.
- The tenant condition is always the outer AND term of every authorization query.
- Project rules for contributors and agents are in `CLAUDE.md` and `AGENTS.md`.
