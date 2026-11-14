# DKMS: Document Knowledge Management System (Stage 1 MVP)

A multi-tenant document service. Stage 1 accepts original files (`.txt`, `.md`, `.pdf`, `.docx`),
stores them immutably in S3-compatible storage, tracks versions and collections in PostgreSQL, and
queues indexing jobs. Authorization is enforced in SQL by tenant, owner and visibility.

**Status:** work is paused after MVP-015 (collection APIs). The worker queue, parsing, embeddings
and search (MVP-016 onward) are not implemented yet. See `docs/progress.md` for the per-issue ledger.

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
| `test-e2e`, `test-ml`, `models-fetch`, `demo`, `verify` | Stubs that fail until their issues land (MVP-020, 030, 031, 033). |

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
(required), `X-User-Roles` (optional). Uploads need an `Idempotency-Key` header. Errors are
`application/problem+json`. Implemented so far: document upload, version append, document and
version reads, streamed download, and collection lifecycle and membership. See `docs/api.md` and
`docs/contracts.md`.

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
