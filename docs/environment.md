# Host environment (MVP-001)

Recorded from `scripts/preflight.sh` run on the target workstation, 2026-11-05.
Re-run the script after any host change and update this file.

## Actual host report

| Item | Observed | Assessment |
|---|---|---|
| Architecture | x86_64 | PASS (required) |
| OS | Ubuntu 24.04.5 LTS (kernel 6.8.0-147-generic) | Supported development host |
| Python (system) | 3.12.3 at /usr/bin/python3 | Adequate (>=3.12) but not the pin |
| Python (uv-managed) | 3.12.14 at ~/.local/share/uv/python/cpython-3.12-linux-x86_64-gnu/bin/python3.12 | Matches pin 3.12.14; use for project venv |
| uv | 0.13.7 at ~/.local/bin/uv | Matches pin 0.13.7 |
| git | 2.43.0 | PASS |
| Docker Engine (client and server) | 28.3.3, daemon reachable | PASS (required) |
| Docker Compose | v2.39.1 | PASS (required, v2) |
| RAM | 15 GiB total (free -h: 9.6 GiB used, 5.8 GiB available), swap 9.9 GiB (4.8 GiB used) | WARN: below the 16 GiB guideline; full BGE-M3 and OCR stack may be constrained |
| Disk at repo (`df -h .`) | 467 GiB filesystem, 32 GiB available (93% used) | PASS for 30 GiB threshold, but tight; images and models need headroom |
| cgroup memory limit | No readable `memory.max` (v2) or `memory.limit_in_bytes` (v1) | WARN (optional): no cgroup cap visible; treat host RAM as the limit |
| Tesseract | 5.3.4; `eng` present, `spa` absent | WARN (optional): host OCR not Spanish-capable; worker image must provide `eng`+`spa` |
| Proxy / index env vars | All unset (names only reported; no values printed) | No proxy configured |
| registry-1.docker.io | HTTP 401 (reachable) | PASS |
| pypi.org | No response within 5 s (curl rc=28) | WARN (optional): PyPI not reachable from this check; investigate before dependency installs |
| huggingface.co | HTTP 200 | PASS |
| Claude Code CLI | 2.1.318 | Recorded per progress checkpoint |

## Check classification

- **REQUIRED** (script exits 1 if any fail): architecture x86_64; Python >=3.12 available; uv; git; Docker CLI; Docker daemon reachable; Docker Compose v2.
- **OPTIONAL** (WARN only): OS release; RAM >= 16 GiB; disk >= 30 GiB free; cgroup memory limit; host Tesseract and `eng`/`spa`; proxy/index env presence; registry, PyPI and Hugging Face reachability.

## Script behavior verified

| Command | Exit | Result |
|---|---|---|
| `bash scripts/preflight.sh` (this host) | 0 | 0 required failures, 4 warnings; `container-capable` mode |
| `env -i PATH=<dir without docker> bash scripts/preflight.sh` | 1 | docker-cli FAIL with actionable hint; docker-daemon and compose skipped as FAIL; `local unit-only mode` printed |
| `DOCKER_HOST=unix:///nonexistent/docker.sock bash scripts/preflight.sh` | 1 | docker-daemon FAIL, hints for starting the service and docker group; DOCKER_HOST shown only as set |

The script installs nothing, writes no host configuration, and prints only set/unset for proxy, index and `DOCKER_HOST` variables.

## Conclusions

1. **Python 3.12 is adequate.** The uv-managed 3.12.14 matches the pin; create the project venv from it, not from system 3.12.3.
2. **Docker is available** (Engine 28.3.3, Compose v2.39.1), so integration, image build and ML/OCR gates can run on this host. No Docker blocker.
3. **Local unit-only mode is not active on this host.** It applies only when Docker is absent; the script names it explicitly in that case.
4. **An image is needed for OCR and native dependencies.** The worker image must provide Tesseract `eng`+`spa`, libmagic and pinned OS packages (plan 3.3). Host Tesseract lacks `spa` and is not a substitute.
5. **Open items for later issues:** RAM is 15 GiB (below the 16 GiB guideline); disk headroom is 32 GiB; PyPI was unreachable in this check and must be resolved before dependency installs (MVP-002 onward).

## Images and services (MVP-004a)

Container images are built from the repository `Dockerfile` and `compose.yaml`. The
persistent dev stack is `compose.yaml` (Compose project `dkms-dev`). The disposable test
stack is `compose.test.yaml`, run only by `scripts/ci.sh` under a unique project name.

### Pinned base images (plan section 3.3)

| Role | Reference | Observed on 2026-11-05 |
|---|---|---|
| Python base | `python:3.12.14-slim-bookworm@sha256:392307d2…23564e` | Debian 12 (bookworm), Python 3.12.14, uv 0.13.7 installed via pip into a private venv |
| PostgreSQL + pgvector | `pgvector/pgvector:0.8.7-pg16-bookworm@sha256:0dd3149a…8dc4f` | `SHOW server_version` = 16.15 (Debian 16.15-1.pgdg12+2); `vector` extversion 0.8.7 |
| S3 emulator | Built `s3dev` target (moto 5.2.5 from `uv.lock`) | `moto_server` on port 5000 |

PostgreSQL 16.15 is the current 16.x minor on the postgresql.org versioning page
(checked 2026-11-05). `scripts/lock_images.py` records all observed values in
`infra/images.lock.json`. Do not confuse the Python `pgvector==0.5.1` adapter with the
database extension version.

### Build targets

`docker build --target <t> -t dkms/<t>:dev .` for `base`, `api`, `test` and `s3dev`, or
`make build`. Stages: `base` has uv, the nonroot user `dkms` (uid 10001) and the locked
dependencies without the project. `api` is the runtime (uvicorn on 8000, healthcheck on
`/health/live`). `test` adds the `dev` group and `tests/` and has no Docker socket. `s3dev`
adds the `s3dev` group. Every dependency sync uses `uv sync --frozen`. `make build` fails if
`uv.lock` changes. MVP-004b adds the `worker` and `test-ml` targets after `s3dev`.

### Services and ports

| Service (dev) | Host binding | Notes |
|---|---|---|
| `postgres` | `127.0.0.1:15432` | Named volume `dkms-dev-pgdata` (persistent). The name is the same for every project; a throwaway stack must set `DEV_PG_VOLUME`. `pg_isready` healthcheck. |
| `s3dev` | `127.0.0.1:19000` | Moto in-memory state. **Not durable**: objects are lost when the container restarts. |
| `storage-init` | none | One-shot. Idempotently creates `DKMS_S3_BUCKET` using `infra/storage_init.py` (boto3 from the lock). |
| `embedder` | none | Profile `ml`. Loads BGE-M3 for the API and the worker (ADR 019). Healthy once the model has loaded. |
| `api` | `127.0.0.1:18000` | Read-only root filesystem with tmpfs `/tmp`. Connects as the `dkms_runtime` role (`DKMS_DATABASE_URL`). Depends on healthy Postgres and S3 plus completed `storage-init`. Never runs migrations; see the migrations section below. |

The test stack (`compose.test.yaml`) publishes no host ports. PostgreSQL data is on tmpfs,
`s3dev` has no volume and `test` is read-only with tmpfs `/tmp`. `scripts/ci.sh` saves
`docker compose logs` and `ps` to `.ci-logs/<project>/` before running
`down -v --remove-orphans` on that project only. It exits with the `test` service's exit
code. Logs are gitignored.

Teardown failure: if `down -v` fails in `scripts/ci.sh`, `scripts/ci-ml-integration.sh`, `scripts/ci-ml-eval.sh` or
`scripts/ci-e2e.sh`, the run exits 3 when the suite itself passed (a failing suite keeps its own exit code). The script
prints the leaked project name and the manual cleanup command, and writes `teardown_exit_code.txt` next to `exit_code.txt`.

### Commands

| Command | Behaviour |
|---|---|
| `make build` | Builds the four targets, prints image IDs, runs `uv build`, checks `uv.lock` is unchanged. |
| `make infra-up` | `docker compose up -d --wait`, then an explicit `storage-init` run. Keyword search only. |
| `make infra-up-ml` | The same with profile `ml` (embedder, worker) and semantic search on. Needs `make build-ml` and `make models-fetch`. |
| `make test-stack-ml` | Throwaway `compose.yaml` project with the real model: upload, index, semantic and hybrid search. |
| `make infra-down` | `docker compose --profile ml stop`, so a running worker stops too. Keeps the volume and its data. Never `down -v` here. |
| `make infra-smoke` | Runs `tests/integration` against the dev stack via `127.0.0.1` DSNs. |
| `make test-integration` | `scripts/ci.sh`: disposable project, `pytest -m integration` in the test container. |
| `make test-ml-integration` | Real worker process through BGE-M3 indexing, publication, and reindex against disposable Postgres/S3. |

Integration tests (`tests/integration`, marker `integration`) read `DKMS_TEST_DATABASE_URL`,
`DKMS_TEST_S3_ENDPOINT_URL`, `DKMS_TEST_S3_BUCKET`, `DKMS_TEST_S3_ACCESS_KEY_ID`,
`DKMS_TEST_S3_SECRET_ACCESS_KEY` and optionally `DKMS_TEST_S3_REGION`. They fail, and do
not skip, if any are missing. `make test-unit` does not collect them.

### Credentials and configuration

All credentials in the Compose files are dev-only placeholders (`CHANGE_ME`, or
`dkms-test-only` in the test stack). Compose-only overrides use the `DEV_*` names listed in
`.env.example`. They belong in the shell, not in `.env`, because the application rejects
non-`DKMS_` keys in `.env`. The S3 emulator is a local/test convenience. It does not validate
production IAM, encryption, object locking or durability.

### Second S3 implementation (MVP-032f)

`make test-s3-provider` runs the real S3 adapter against SeaweedFS (pinned `chrislusf/seaweedfs`
4.53) with authentication on and a private bucket. It is a container test server with test-only
credentials and tmpfs storage. It is not a production provider, and the real-provider smoke is
deferred. See `docs/s3-provider-smoke.md` for the results, Moto vs SeaweedFS differences and limits.

## ML worker image (MVP-004b)

`make build-ml` builds `dkms/worker:dev`, `dkms/embedder:dev` and `dkms/test-ml:dev`. `make build` still builds only
the non-ML targets. The worker is `ocr` (base plus pinned Debian packages) plus the locked `ml`
extra. Torch on Linux is CPU-only (`docs/adr/002-cpu-torch.md`).

- OCR packages come from the Debian snapshot in `ARG DEBIAN_SNAPSHOT=20260918T000000Z`
  (bookworm main and bookworm-security). Pinned: `tesseract-ocr=5.3.0-2`,
  `libtesseract5` 5.3.0-2 (transitive), `tesseract-ocr-eng/spa/osd=1:4.1.0-2`, `libmagic1=1:5.44-3`.
  Traineddata SHA-256 (from the `.deb` files, verified against the snapshot index):
  `eng` `7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2`,
  `spa` `6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464`,
  `osd` `9cf5d576fcc47564f11265841e5ca839001e7e6f38ff7f7aacf46d15a96b00ff`.
- Snapshot.debian.org returns 503/504 intermittently. The `ocr` stage mounts apt caches so a
  failed fetch resumes instead of starting over. Rerun `make build-ml` after a snapshot outage.
- Runtime: nonroot uid 10001, `HOME=/tmp`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`,
  `TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata`, read-only root filesystem with a bounded
  512 MiB tmpfs at `/tmp`, and `./models-cache` mounted read-only at `/models` (gitignored).
  No model weights are downloaded by the image.
- The `worker` service is in Compose profile `ml`, so `make infra-up` does not start it.
  `test-ml` is in profile `ml` in `compose.test.yaml`, so `make test-integration` does not run it.
- `make test-ml-integration` starts a separate actual `dkms/worker:dev` container and an ML test
  runner on an internal-only disposable network. It requires verified model artifacts under
  `models/`, uses CPU inference, and never downloads model files at runtime.
- The `worker` service runs `python -m dkms.worker` (MVP-021c) as the `dkms_runtime` role, with the
  same S3 emulator as the API. It depends on healthy Postgres and S3, completed `storage-init` and
  `migrate`, and it never migrates. Before claiming any job it waits for the `embedder` service
  (ADR 019) for `DKMS_EMBEDDING_LOAD_TIMEOUT_SECONDS` (default 600) and exits non-zero if it does not
  answer, and at once if the service rejects its token or runs another model. Later it claims
  nothing while the service is down or unusable. The `embedder` loads the pinned BGE-M3
  model from `/models` and exits non-zero if it cannot. Start both with `make infra-up-ml` after
  `make build-ml`.
- `make test-ml-smoke` runs the container smoke (Tesseract languages, CPU torch, offline imports,
  OCR of an English and a Spanish PNG). It is not the ML gate. Real ML tests arrive in MVP-020/031.
  `pytest -m ml` collects the real-model tests (BGE-M3, Docling, chunker) from MVP-020 onward.

## Migrations and runtime roles (MVP-006)

| Variable | Used by | Purpose |
|---|---|---|
| `DKMS_DATABASE_URL` | API and worker processes (host runs and `api` service) | Application DSN. Must use the `dkms_runtime` role, for example `postgresql+psycopg://dkms_runtime:<DEV_RUNTIME_PG_PASSWORD>@localhost:15432/dkms` on the dev stack. Never the `dkms` role. Goes in `.env` (see `.env.example`). |
| `DKMS_MIGRATION_DATABASE_URL` | `alembic` (`migrations/env.py`), `make seed-profiles` (`dkms.cli`), `migrate` service, tests | Migrator/owner DSN (role `dkms`), `postgresql+psycopg://`. Migrations and seeding only. Never use it to run the API or worker. Export it in the shell; do not put it in `.env` (Settings rejects it there). The runtime DSN is never read by migrations. |
| `DKMS_RUNTIME_DB_PASSWORD` | `postgres` container → `infra/postgres-init/01-roles.sql` | Password for the `dkms_runtime` login role. Dev default `CHANGE_ME`; test `dkms-test-only`. |
| `DEV_RUNTIME_PG_PASSWORD` | `compose.yaml` (shell only) | Dev override for the runtime role password. Export it in the shell; do not put it in `.env`. |
| `DKMS_TEST_RUNTIME_DATABASE_URL` | `tests/integration` | Login DSN of `dkms_runtime` on the `dkms` database. Its password is reused for throwaway databases. |

Commands:

- `make migrate`: starts Postgres, re-applies the roles file (idempotent), then runs
  `alembic upgrade head` in the one-shot `migrate` service. The `api` service never migrates.
- `alembic -c alembic.ini upgrade head --sql` (with `DKMS_MIGRATION_DATABASE_URL` set to any
  `postgresql+psycopg://` DSN): prints the migration SQL without connecting.
- `python scripts/migration_checksums.py --check` (run by `make check`).
- `make test-integration`: runs `migrate` to head on the disposable stack before `pytest`. The
  migration tests create and drop their own `dkms_t_*` databases.

Existing dev volumes: the roles file only runs on an empty data directory, so `make migrate` applies
it explicitly. `make infra-up` also starts the one-shot `migrate` service because it has no profile
(like `storage-init`). The migration is idempotent and the roles step is not repeated there.
Run `make migrate` once after upgrading a dev volume created before MVP-006.

Ordering and credentials (MVP-006 review round 2):

- `api` depends on `migrate` completing successfully, so `make infra-up` (which starts every
  profile-free service) applies migrations before the API starts. If migration fails, `infra-up`
  reports it. On a volume created before MVP-006, run `make migrate` first: it re-applies the roles
  file that migration 0001 requires. `make infra-up` alone fails with the missing-role message.
- `DEV_RUNTIME_PG_PASSWORD` must be the same value in the shell for every `make` command and for
  the Postgres container that created the role. The role password is set when the roles file runs
  (on volume creation, and again on each `make migrate`). Changing the shell value later without
  running `make migrate` leaves the api (`DKMS_DATABASE_URL`) and the role out of sync.
- Concurrent `alembic upgrade` runs against one database serialize on a PostgreSQL advisory lock,
  so starting two migrations is safe; the second finds the database at head.

## Indexing state and profile seeding (MVP-008)

- **pgvector bootstrap.** Migration 0003 runs `CREATE EXTENSION IF NOT EXISTS vector` as the
  migrator. The `pgvector/pgvector` image provides the extension (0.8.7 pinned in
  `infra/images.lock.json`). If the migrator lacks the privilege on another server, a privileged
  role must run `CREATE EXTENSION vector` in the `dkms` database first. The migration refuses an
  installed version below 0.8.0.
- **Seed a tenant's embedding profile.** Run it after the tenant exists in your environment, with the
  migrator DSN:

  ```
  # Migrator DSN (role dkms), shell only, for seeding. Never for the API.
  DKMS_MIGRATION_DATABASE_URL=postgresql+psycopg://dkms:<password>@<host>:5432/dkms \
    python -m dkms.cli seed-profile --tenant-id <tenant> [--model-revision <revision>]
  make seed-profiles TENANT=<tenant> [MODEL_REVISION=<revision>]
  ```

  Output is `inserted` or `unchanged`. Exit codes: 0 success or no-op, 1 conflict or database error,
  2 usage or configuration error. The default revision is `DKMS_EMBEDDING_MODEL_REVISION` from
  Settings. The command makes no network or model calls. `make seed-profiles` uses the dev DSN when
  `DKMS_MIGRATION_DATABASE_URL` is not exported.

## TENANT sharing gate (S11-011c)

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_TENANT_VISIBILITY_REQUIRES_ROLE` | `false` | `false`: any owner may set `TENANT` visibility on a document or a collection (create, upload or PATCH). `true`: setting `TENANT` requires a role in `DKMS_TENANT_SHARING_ROLES`; otherwise 403 `HTTP_ERROR`. Clearing to `PRIVATE` is never refused. |
| `DKMS_TENANT_SHARING_ROLES` | `DKMS_ADMIN` | Comma list of roles allowed to share under the gate. Each name must be a known role (`DKMS_ADMIN` is the only one today); an unknown name fails startup. Blanks around names are ignored. Must name at least one role when the gate is `true`. |

The gate changes who may set `TENANT`. It never grants read or write: `TENANT` readers still need the
read predicates, and owner or admin still governs writes. Changes take effect on the next request.

## Tenant time zone and validity date (S11-015e)

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_TENANT_TIMEZONE` | `UTC` | One IANA time zone name (for example `America/Mexico_City` or `Europe/Madrid`) for the whole deployment. It sets "today" when a request gives no `as_of`: the `validity_status` of search hits and of `GET /v1/documents/{id}` is judged on that calendar date. Validated at startup with the IANA database (`zoneinfo`): an unknown, empty or malformed name fails startup. `UTC` is accepted without reading the tz database. |

This is ONE zone for the deployment. There is no per-tenant zone table yet: a deployment that serves tenants in
different zones must pick one value, and the statuses for a day near midnight follow it. Non-Linux hosts and slim
images need the IANA database (system `tzdata`) for any name other than `UTC`; without it startup fails with the
same message. The clock is injected in the application layer (`dkms.application.tenant_calendar`); production reads
the system clock, and tests inject a fixed instant.

## Identifier patterns (S11-014b)

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_IDENTIFIER_PATTERNS` | `PERMIT_CASE,ARTICLE_REF,BOE_ID,CADASTRAL_REF,GENERIC_CODE` | Comma list of the identifier kinds extracted from text and queries (`domain/identifiers.py`). Each name must be one of those five; `TITLE` and `DOCUMENT_REF` are not extracted from text, and an unknown name fails startup. Blanks around names are ignored. Must name at least one kind. |
| `DKMS_SEARCH_IDENTIFIER_WEIGHT` | `2.0` | RRF weight `w_id` of the identifier branch (S11-014d, design 7.6) in keyword and hybrid search. Must be finite and greater than zero (startup fails otherwise). Larger values put identifier matches ahead of lexical and vector matches; `1.0` makes them tie with a rank-1 lexical hit. |

The pattern-set version (`identifiers-v1`) and a fingerprint of the patterns are part of
`pipeline_fingerprint` from S11-014c. Changing this list or a pattern means running `REFRESH_LEXICAL`
jobs for the affected generations.

## REFRESH_LEXICAL claims (S11-014e2)

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_REFRESH_LEXICAL_MAX_LEASED` | `1` | Maximum number of live (unexpired) `REFRESH_LEXICAL` leases across all workers and the whole database. Integer, `0` or greater (startup fails otherwise). `0` disables refresh claims: refresh jobs stay PENDING and index jobs are unaffected. Index jobs (`INDEX_VERSION`, `REINDEX_VERSION`) are always claimed first and are never capped. |

The cap is enforced at claim time under a database advisory lock, so concurrent workers never exceed it. An expired lease does not count, so its job can be reclaimed. Raising the value is safe for correctness; it only allows more refresh work in parallel. A claimed refresh job copies the version's active generation without parsing or embedding (S11-014e3). A source that cannot be copied fails terminally with `REFRESH_SOURCE_INVALID`, and a source that changed before publication with `REFRESH_SOURCE_CHANGED`. The operator backfill that enqueues these jobs is `python -m dkms.cli refresh-lexical` (S11-014e4, runbook `docs/runbooks/refresh-lexical-backfill.md`); run it with the same `DKMS_IDENTIFIER_PATTERNS` as the workers.

## Audit key, readiness and keyword-only mode (MVP-028c)

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_AUDIT_HASH_KEY` | unset | Secret of at least 32 bytes for the keyed `query_hash` in `SEARCH_EXECUTED` audit rows. Required when `DKMS_ENVIRONMENT=production` (startup fails without it). Optional elsewhere: without it search audit rows carry no `query_hash`. Changing it breaks equality with earlier hashes. |
| `DKMS_SEARCH_SEMANTIC_ENABLED` | `true` | `false` runs keyword-only: no query embedder is built and no model is loaded. `semantic` and `hybrid` return 503 `EMBEDDING_UNAVAILABLE`; `keyword` is unaffected. |
| `DKMS_READINESS_TIMEOUT_SECONDS` | `2.0` | Wall-clock bound for each readiness check (`db`, `storage`, `models`). Positive, at most 30. |
| `DKMS_DEV_IDENTITY` | `false` | DEV-ONLY fixture. When `true`, a request with none of `X-User-Id`, `X-Tenant-Id`, `X-User-Roles` is authenticated as user `dev-user` in tenant `dev-tenant` with no admin role. Rejected when `DKMS_ENVIRONMENT=production`. |

`DKMS_DEV_IDENTITY` is for local development and tests only and defaults to `false`. Setting it to
`true` outside production logs a startup WARNING and a WARNING per fixture use. It is never a
substitute for the trusted ingress: a request with any identity header is parsed strictly as before,
and partial or spoofed headers are still rejected. The fixture user and tenant ids are `dev-user`
and `dev-tenant`; they are fixed, well-known values and never a real credential.

Operations notes:

- **Liveness and readiness are different probes.** `GET /health/live` returns 200 whenever the process
  serves HTTP, and it does not depend on any backend. Use it to restart a stuck process. Use
  `GET /health/ready` to decide whether to send traffic. It is unauthenticated, lives outside `/v1`, and
  answers 200 or 503 within about `DKMS_READINESS_TIMEOUT_SECONDS` per check.
- **Reading a 503.** The body names each check: `db` (`SELECT 1` through the API engine), `storage` (bucket
  HEAD), `models` (pinned embedding files present with the pinned sizes). Values are `ok`, `timeout`,
  `unavailable`, `missing` or `disabled`. The body never contains hostnames, DSNs, bucket names or paths.
  Check the API and worker logs for the exception class name recorded at `WARNING`.
- **Keyword-only deployments.** Set `DKMS_SEARCH_SEMANTIC_ENABLED=false` on the API when the query
  embedder must stay off (for example, while the BGE-M3 artifacts are being replaced). Readiness then
  reports `models: disabled` and stays 200 with healthy database and storage. Clients that send
  `semantic` or `hybrid` get 503 `EMBEDDING_UNAVAILABLE` and should retry with `keyword`. The setting
  does not change the worker: indexing still needs the configured embedding backend and artifacts.
- **Model artifacts.** The `models` check verifies presence and size only. It never hashes files, so it
  stays inside the timeout. Full checksum verification is done when artifacts are installed or loaded.
- **Logs.** Logs are JSON. Search audit and logs never include query text. The worker emits a periodic
  `metrics_snapshot` log line. No metrics endpoint exists yet (see ADR 011).

## Reconcile sweep (MVP-029d)

`python -m dkms.cli reconcile` recovers orphan state left by interrupted uploads and generation
builds. It never deletes a live or historical original, and it never deletes a database row.
Report schema: `docs/contracts.md`, "Reconcile report schema (MVP-029)".

Commands (run from the repository root, or inside the API image; see below):

```bash
python -m dkms.cli reconcile uploads                  # dry run: prints the plan, changes nothing
python -m dkms.cli reconcile uploads --apply          # performs the actions
python -m dkms.cli reconcile generations              # dry run
python -m dkms.cli reconcile generations --apply
```

| Option | Default | Meaning |
|---|---|---|
| `--apply` | off | Without it the sweep is a dry run. Nothing changes. |
| `--grace-hours N` | `24` | Hours a lease must be expired (uploads) or a generation must be old (generations) before it is a candidate. Greater than 0, finite, at most 87600. Accepts decimals such as `0.5`. |
| `--limit N` | unlimited | Maximum number of candidates scanned per phase, so at most `2 * N` rows per run (uploads: ABANDONED then IN_PROGRESS; generations: FAILED then BUILDING). At least 1. Settled rows (ABANDONED leftovers, FAILED generations with no output) still cost one object-store check per run until a future retirement marker exists (not part of this change). |
| `--page-size N` | `100` | Candidates read per database page, `1` to `1000`. |

**Always dry-run first.** Read the JSON on stdout, check `mode` is `dry-run` and the planned actions
are what you expect, then run the same command with `--apply`. Run `--apply` again afterwards: a
repeat over an unchanged state reports `"actions": []` and exits 0.

Configuration and credentials:

- The sweep uses the **runtime** role: `DKMS_DATABASE_URL` (`dkms_runtime`). It never reads
  `DKMS_MIGRATION_DATABASE_URL`. The runtime role has exactly the grants the sweep needs: update of
  `upload_operations.status`, of `index_generations` and `extractions` status, and insert into
  `audit_events`.
- Originals and derived objects go through the worker's object-store factory and use `DKMS_S3_*`.
  Listing is always scoped to a known prefix. No bucket-wide mode exists.
- Missing or invalid configuration exits **2** and prints one line to stderr without any secret: no
  `DKMS_DATABASE_URL`, a driver other than `postgresql+psycopg`, an unknown storage backend, or invalid
  settings.
- A database or storage outage exits **1**. Only the exception class name is printed.
- A finished run with any row error exits **1** as well. The report is still printed on stdout.
- Success exits **0**. Stdout carries only the JSON report; progress and logs go to stderr.

What each action does:

| Command | Action | Result when applied | Audit action (actor `system:reconcile`) |
|---|---|---|---|
| `uploads` | Upload reservation `IN_PROGRESS` with a lease expired beyond grace becomes `ABANDONED`. The row lock is taken and the state rechecked first. | `abandoned` | `UPLOAD_ABANDONED` |
| `uploads` | Orphan original of an abandoned row is deleted, only when its key is the exact builder output for that tenant, document and version, and no committed version or extraction references it. | `original_deleted` or `abandoned_no_object` | `ORIGINAL_ORPHAN_DELETED` |
| `generations` | `BUILDING` generation older than grace whose job lease is not live and that is not the active pointer becomes `FAILED`, with its extraction. | `failed` | `GENERATION_ABANDONED` |
| `generations` | Derived objects of a `FAILED` generation that is not active are deleted, under its own derived prefix only. | `output_deleted` | `GENERATION_OUTPUT_DELETED` |

Each applied action writes its audit row in the same transaction as its database change, or in its
own transaction after an object delete. The audit row's `request_id` is `reconcile-<id>`, and the
actor is `system:reconcile`.

**What is never deleted:**

- Committed originals: an object is deleted only if no committed version or extraction stores its key.
  Committed `upload_operations` rows are kept.
- `READY` generations, historical generations, and the active pointer target. Only `FAILED` or
  expired `BUILDING` generations are candidates, and only their derived objects are removed.
- Database rows of any kind: `upload_operations` (including `ABANDONED` ones), `index_generations`,
  `extractions`, documents and audit rows. The sweep never deletes a row. It updates only the status
  columns listed above, and it inserts audit rows.
- Anything outside the owned prefixes. A malformed or foreign key is skipped with
  `malformed_key` or `key_outside_prefix`.

**Idempotency.** Every candidate is rechecked under its lock. An applied abandon cannot be undone
by a late uploader: the late upload's fence fails once the row is `ABANDONED`, so no version can ever
reference that key. A repeat run finds no expired `IN_PROGRESS` row and no leftover object, so it
reports zero actions. An interrupted apply is finished by the next run.

**`ABANDONED` key and the client.** An abandoned upload key is terminal (ADR 012). A client that
retries with the same `Idempotency-Key` gets `409 UPLOAD_KEY_ABANDONED` with no `Retry-After`. It must
send a **new** `Idempotency-Key`. Nothing is re-allocated silently, and no document or version ID from
the abandoned attempt is reused. Tell the client team when a sweep abandons rows for a given tenant.

**No user-facing delete and no retention policy.** This sweep is an operator tool. Nothing in the API,
the UI or the CLI lets a user delete originals or derived data irreversibly, and no retention policy
exists. The only deletions are the orphan cases above.

**Compose dev stack.** The sweep runs in the API image, which already has the runtime DSN and the S3
settings for the dev stack. Start the stack first (`make infra-up`), then:

```bash
docker compose -p dkms-dev -f compose.yaml run --rm --no-deps api python -m dkms.cli reconcile uploads
docker compose -p dkms-dev -f compose.yaml run --rm --no-deps api python -m dkms.cli reconcile uploads --apply
```

`--no-deps` keeps the command from restarting `migrate` or `storage-init`. Do not run `down -v` on
the dev project to clean up after a sweep: the data is persistent by design.

Verification: integration tests `tests/integration/test_reconcile_cli.py` (dry run, apply, second
apply, both kinds) and the unit tests in `tests/unit/test_cli_reconcile.py`. The uploads and generations
sweeps also have their own integration suites (`test_reconcile_uploads.py`, `test_reconcile_generations.py`).

## Purge plan (S11-016d)

`python -m dkms.cli purge-plan --tenant-id T --document-id UUID` prints the read-only plan of one document:
every database row and object key it holds, the verdict per inventory place, the orphans and the missing keys.
It deletes nothing and has no `--apply` flag. Runbook: `docs/runbooks/purge-plan.md`. Report schema:
`docs/contracts.md`, "Purge plan (S11-016d)".

```bash
python -m dkms.cli purge-plan --tenant-id <tenant> --document-id <document-uuid> > plan.json
```

- The runtime DSN (`DKMS_DATABASE_URL`) only. The migrator DSN is never read. The database work runs in one
  `REPEATABLE READ, READ ONLY` transaction.
- The object store is the worker's (`DKMS_STORAGE_BACKEND=s3`, `DKMS_S3_*`). The plan lists both roots of the
  document. `DKMS_S3_*` must name the bucket that holds the document.
- Exit codes: 0 plan produced (also under legal hold), 1 document not found in the tenant or an operational
  failure (no plan is printed), 2 usage or configuration error.
- Versions: the plan lists noncurrent versions and deletion markers when the store answers `ListObjectVersions`.
  Otherwise it reports `versions.status: not enumerated`. The production bucket's versioning state is not
  recorded in this repository yet (F-10); record it here before a purge relies on the plan.

## Release gate: `make verify` (MVP-030)

`make verify` runs `scripts/verify.sh`: `make check`, `make test-unit`, `make test-integration`, then `make test-e2e`
(`scripts/ci-e2e.sh`, three repetitions of the process E2E suite against separate API and worker processes with
real PostgreSQL and S3). It stops at the first failing step, marks later steps `NOT RUN` and exits non-zero. Every step
writes `<step>.log` and `<step>.exit` plus a `summary.txt` (command, exit code, log path) under
`.ci-logs/verify-<epoch>-<pid>/`. The gate reads `DKMS_E2E_REPEAT` (default 3), refuses any value below 3 or
non-integer with exit 2 before running a step, passes the validated value to the e2e step and records it as
`e2e_repeat=<n>` at the top of `summary.txt`. `make test-e2e` alone may still be run with fewer repeats (for example
`DKMS_E2E_REPEAT=1`) for local debugging; such runs are not release-gate evidence. Each Compose project is named `dkms-test-*` or `dkms-e2e-*` and is torn down
(`down -v`) without touching the persistent `dkms-dev` stack. The E2E suite uses the `text_only` parser and the fake
embedding provider; real OCR and BGE-M3 quality are MVP-031 evidence, not part of this gate.

## Logs, temporary files and HTTP caching (S11-016c)

Operator-visible changes from the data-inventory leak fixes (`docs/data-inventory.md` section 9, ADR-014
addendum). No setting was added.

- **API and worker logs.** Every log line is JSON on stderr, uvicorn's included. The uvicorn access lines
  used to go to stdout; they now go to stderr. A log collector must read stderr. Each access line has the
  client address, method, path, HTTP version and status. **The query string is never logged.** Driver error
  text (bind values, PostgreSQL `DETAIL`) and traceback text are never written. The server runs with
  `--log-config /app/src/dkms/telemetry/uvicorn_log_config.json` (image CMD).
- **Gateway logs (nginx).** The access line is `remote address, time, method and path (no query), status,
  bytes, rid (request ID, the same value the API receives), auth (upstream status)`. The `user=` and
  `tenant=` fields are gone. The error log is at `crit`: connection and upstream error lines, which used to
  carry the query string, are not written. Use the access log `status` and `auth=` fields to see failures.
  Retention of both logs is not configured (see ADR-015, S11-016e).
- **PostgreSQL server log.** `log_error_verbosity=terse` in `compose.yaml` and `compose.test.yaml`. The
  server log omits `DETAIL` (key values) for errors. The client still receives `DETAIL`. `STATEMENT` lines are
  still written; they show literal values only for statements sent without bind parameters.
  The repository has no production compose file; a production PostgreSQL must get the same setting.
- **Temporary directories after a crash.** The worker removes `dkms-parse-*` and `dkms-stage-*` directories
  at start, and the API removes `dkms-upload-*` at start. Only directories older than one hour are removed.
  A normal run removes its own directory as before. The sweep runs once, at start, and keeps every
  directory younger than one hour. An older directory of a live process would also go, as the parse sweep
  already allowed before this change; run one worker or API process per temporary filesystem.
- **HTTP cache.** Every JSON response under `/v1` (success, problem and 500) carries
  `Cache-Control: private, no-store`. The original download keeps its header. Nothing else changed.

## Trusted ingress gateway (MVP-032b)

`make test-gateway` (`scripts/ci-gateway.sh`) starts a disposable project `dkms-gw-<ts>-<pid>` from
`compose.test.yaml` with profile `gateway`: the real API (`api-gw`, no `DKMS_DEV_IDENTITY`), a test-only
auth stub, an nginx gateway (`infra/gateway/`, image pinned by digest) and a second gateway whose auth
upstream is a closed port. The `test-gateway` runner sits on the `edge` network only. After the tests the
script greps the `api-gw` log: no `GWMARK-DENIED` request may appear and at least one `GWMARK-ALLOWED`
must. Logs go to `.ci-logs/<project>/`; teardown removes only that project (exit 3 if teardown fails after
a green run). The target is not part of `make verify`. Design, guarantees and limits: `docs/gateway.md`.

## Image and container hardening (MVP-032c)

Three commands check what was built and how it runs. None of them is a security certification.

- `make wheel-smoke` (`scripts/wheel_smoke.sh`): builds the `dkms` wheel into a temp directory (not `dist/`,
  not the working tree), creates a fresh venv outside the repository, installs the locked runtime
  dependencies (`uv export --frozen --no-dev --no-emit-project --no-hashes | uv pip install -r -`) and then the
  wheel with `--no-deps`. It imports `dkms` and `dkms.main` with `python -I` from an empty directory, builds
  `create_app` from a minimal `Settings` (`DKMS_ENVIRONMENT=test`) and checks that the modules load from the
  venv site-packages, not the repository, and that the installed and app versions equal `pyproject.toml`.
  `uv.lock` is hashed before and after; the script fails if it changes. It needs network or a warm uv
  cache for the build backend and locked wheels.
- `make container-smoke` (`scripts/container_smoke.py`, stdlib only): inspects the already-built images and
  does not build anything. It exits 2 with a message if `dkms/api:dev` or `dkms/s3dev:dev` is missing;
  `dkms/worker:dev` is checked when present and reported as `not present, not checked` otherwise.
- Compose hardening is checked statically from `docker compose ... config --format json`, for `compose.yaml`
  (profile `ml`) and `compose.test.yaml` (profiles `gateway`, `ml`, `ml-integration`, `ml-eval`).

### What runs read-only, non-root and with capabilities dropped

Every runtime service in `compose.yaml` (`api`, `worker`, `migrate`, `storage-init`, `s3dev`) and every service in
`compose.test.yaml` has `read_only: true`, `cap_drop: [ALL]` and `security_opt: ["no-new-privileges:true"]`. `postgres`
is excluded in both files because it needs its own capabilities for its entrypoint. `/tmp` is a `tmpfs` where the
service needs it. The images run as `dkms` (uid 10001).

For each image, `make container-smoke` runs a container with `--network none --read-only --cap-drop ALL
--security-opt no-new-privileges` and checks:

- the configured user and the uid inside the container are not root;
- writing to `/app` fails with a read-only error, and `/tmp` is writable only with `--tmpfs`;
- the image environment has no non-empty variable whose name contains `PASSWORD`, `SECRET`, `TOKEN`, `KEY` or
  `DSN`, and `DKMS_DEBUG` is not enabled. The one allowlisted name is `GPG_KEY`, the public release-signing
  key fingerprint from the official Python image;
- `dkms/api:dev` defines a `HEALTHCHECK`;
- the Python version equals `.python-version`;
- the distributions installed in the image (`importlib.metadata`, run inside the container) equal the set from
  `uv export --frozen` for that image, matched by normalised name and version, with `dkms` added for the images
  that install the project. The `s3dev` set uses `--group s3dev` and the `worker` set uses `--extra ml`. Any extra,
  missing or mismatched distribution is a failure that names it. `pip`, `setuptools` and `wheel` are tolerated only
  when present and are listed in the output.

The same command also checks that the `Dockerfile` `PYTHON_IMAGE` and `UV_VERSION` equal `infra/images.lock.json`,
and that `uv.lock` matches `uv_lock_sha256` in that file. `scripts/lock_images.py` writes that hash from the
current `uv.lock`, so a mismatch means the lock file must be re-inspected after a lock change. The check fails
rather than being informational. `make container-smoke` does not rebuild images: run `make build` (and `make
build-ml` for the worker) first.

### Limits

- The document parser (Docling) is bounded only by the existing limits (`DKMS_MAX_PDF_PAGES`,
  `DKMS_MAX_EXTRACTED_CHARS`, the upload size limit and the parser timeout and memory limit). It is not
  sandboxed beyond container isolation. A hostile file can still consume the bounded resources.
- The worker has no network in the ML test runs (`network_mode: none` or an internal network). The dev Compose
  file does not restrict egress, so the worker can reach any network it is given in that mode.
- Secrets are injected at run time. The dev Compose file uses `CHANGE_ME` placeholders; the test Compose file
  uses `dkms-test-only`. Neither is a real secret, and neither is stored in an image.
- The container checks run on the images present on this host, on Linux amd64. They do not scan images for
  vulnerabilities and do not produce a licence summary; those remain open MVP-032 items.
- These checks show configuration and runtime state at the time they run. They are not a security review, and this
  section makes no claim that the system is secure.

## CI and repository checks (MVP-032d)

The CI stages, exit codes, artifacts and caching rules are in `docs/ci.md`. Run `make ci-local`
before pushing; it runs `make check`, `make repo-checks` and `make test-unit` in order.

`scripts/run_checks.py` runs a chosen set of checks and writes a PASS / FAIL / NOT RUN report to
`.ci-logs/checks-<UTC>/`. `--list` shows them; `--only`, `--with` and `--without` take comma
separated names; `--fail-fast` stops at the first failure. It does not replace `make verify`.

## Supply-chain evidence (MVP-032e)

SBOMs (Syft, CycloneDX JSON), a Grype advisory scan, a license summary and an image manifest for
the dkms api, s3dev and worker images plus the pinned gateway and pgvector images are in
`docs/supply-chain/`. Regenerate with `make supply-chain` (needs built `dkms/*:dev` images and
network for the Grype DB). The results are point-in-time, depend on the recorded Grype DB date and
are not a security assurance. See `docs/supply-chain/README.md` for files, commands and limits.
