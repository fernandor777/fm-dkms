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
| `postgres` | `127.0.0.1:15432` | Named volume `dkms-dev-pgdata` (persistent). `pg_isready` healthcheck. |
| `s3dev` | `127.0.0.1:19000` | Moto in-memory state. **Not durable**: objects are lost when the container restarts. |
| `storage-init` | none | One-shot. Idempotently creates `DKMS_S3_BUCKET` using `infra/storage_init.py` (boto3 from the lock). |
| `api` | `127.0.0.1:18000` | Read-only root filesystem with tmpfs `/tmp`. Connects as the `dkms_runtime` role (`DKMS_DATABASE_URL`). Depends on healthy Postgres and S3 plus completed `storage-init`. Never runs migrations; see the migrations section below. |

The test stack (`compose.test.yaml`) publishes no host ports. PostgreSQL data is on tmpfs,
`s3dev` has no volume and `test` is read-only with tmpfs `/tmp`. `scripts/ci.sh` saves
`docker compose logs` and `ps` to `.ci-logs/<project>/` before running
`down -v --remove-orphans` on that project only. It exits with the `test` service's exit
code. Logs are gitignored.

### Commands

| Command | Behaviour |
|---|---|
| `make build` | Builds the four targets, prints image IDs, runs `uv build`, checks `uv.lock` is unchanged. |
| `make infra-up` | `docker compose up -d --wait`, then an explicit `storage-init` run. |
| `make infra-down` | `docker compose stop`. Keeps the volume and its data. Never `down -v` here. |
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

## ML worker image (MVP-004b)

`make build-ml` builds `dkms/worker:dev` and `dkms/test-ml:dev`. `make build` still builds only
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
  `migrate`, and it never migrates. Before claiming any job it loads the pinned BGE-M3 model from
  `/models` within `DKMS_EMBEDDING_LOAD_TIMEOUT_SECONDS` (default 600, `.env.example`). A missing or
  slow model exits non-zero and claims nothing. Run it with
  `docker compose -p dkms-dev -f compose.yaml --profile ml up worker` after `make build-ml`.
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

## Audit key, readiness and keyword-only mode (MVP-028c)

| Variable | Default | Meaning |
|---|---|---|
| `DKMS_AUDIT_HASH_KEY` | unset | Secret of at least 32 bytes for the keyed `query_hash` in `SEARCH_EXECUTED` audit rows. Required when `DKMS_ENVIRONMENT=production` (startup fails without it). Optional elsewhere: without it search audit rows carry no `query_hash`. Changing it breaks equality with earlier hashes. |
| `DKMS_SEARCH_SEMANTIC_ENABLED` | `true` | `false` runs keyword-only: no query embedder is built and no model is loaded. `semantic` and `hybrid` return 503 `EMBEDDING_UNAVAILABLE`; `keyword` is unaffected. |
| `DKMS_READINESS_TIMEOUT_SECONDS` | `2.0` | Wall-clock bound for each readiness check (`db`, `storage`, `models`). Positive, at most 30. |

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
