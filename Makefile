# DKMS developer entry points (plan section 4.1).
# Requires uv (installed at ~/.local/bin/uv) and Python 3.12.14 (see .python-version).

SHELL := /bin/bash
export PATH := $(HOME)/.local/bin:$(PATH)
UV ?= uv
UV_RUN := $(UV) run --frozen

.DEFAULT_GOAL := help
.PHONY: help bootstrap check test-unit infra-up infra-down infra-smoke migrate test-integration \
        test-e2e test-gateway test-s3-provider models-fetch models-verify test-ml test-ml-integration build build-ml test-ml-smoke demo verify seed-profiles \
        wheel-smoke container-smoke repo-checks ci-local supply-chain infra-up-ml test-stack-ml

# Persistent dev stack (compose.yaml, project dkms-dev). Dev-only placeholders; override in the shell.
DEV_COMPOSE := docker compose -p dkms-dev -f compose.yaml
DEV_PG_PASSWORD ?= CHANGE_ME
DEV_PG_HOST_PORT ?= 15432
DEV_S3_HOST_PORT ?= 19000
DEV_S3_ACCESS_KEY_ID ?= CHANGE_ME
DEV_S3_SECRET_ACCESS_KEY ?= CHANGE_ME

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

bootstrap: ## Create .venv from the frozen lock (never rewrites uv.lock)
	@command -v $(UV) >/dev/null 2>&1 || { echo "error: uv not found (expected ~/.local/bin/uv, pin 0.13.7)"; exit 1; }
	@command -v python3 >/dev/null 2>&1 || { echo "error: python3 not found"; exit 1; }
	$(UV) sync --frozen --group dev

check: ## Lock consistency, Ruff lint/format, mypy, migration checksums (offline)
	$(UV) lock --check
	$(UV_RUN) ruff check src tests migrations scripts/migration_checksums.py scripts/repo_checks.py scripts/run_checks.py
	$(UV_RUN) ruff format --check src tests migrations scripts/migration_checksums.py scripts/repo_checks.py scripts/run_checks.py
	$(UV_RUN) mypy
	$(UV_RUN) python scripts/migration_checksums.py --check

test-unit: ## Unit and contract tests (no network, Docker, weights or Postgres)
	$(UV_RUN) pytest tests/unit tests/contract

# MVP-032d: one migration head, OpenAPI snapshot, lock cleanliness, checksums. Offline; no Docker.
# Runs in the locked venv (uv run --frozen) because the OpenAPI check imports the application.
repo-checks: ## Repository checks: migration head, OpenAPI snapshot, lock, checksums (MVP-032d)
	$(UV_RUN) python scripts/repo_checks.py

# Quick pre-push gate (MVP-032d): the fast stage in order; make stops at the first failing command.
ci-local: ## Quick pre-push gate: check, repo-checks, test-unit (stops on first failure)
	$(MAKE) check
	$(MAKE) repo-checks
	$(MAKE) test-unit

infra-up: ## Start persistent dev Postgres + S3 emulator, init bucket (MVP-004)
	$(DEV_COMPOSE) up -d --wait
	$(DEV_COMPOSE) run --rm storage-init

infra-up-ml: ## Dev stack with the embedder service, worker and semantic search (needs build-ml, models-fetch)
	DEV_SEMANTIC_ENABLED=true $(DEV_COMPOSE) --profile ml up -d --wait
	$(DEV_COMPOSE) run --rm storage-init

test-stack-ml: ## Semantic search through a throwaway compose.yaml stack with the real model
	python3 scripts/stack_smoke.py

infra-down: ## Stop the persistent dev stack; keeps volumes and data (MVP-004)
	$(DEV_COMPOSE) --profile ml stop

infra-smoke: ## Run Postgres/pgvector/S3 smoke tests against the running dev stack (MVP-004)
	DKMS_TEST_RUN_ID=dev-smoke \
	DKMS_TEST_DATABASE_URL=postgresql://dkms:$(DEV_PG_PASSWORD)@127.0.0.1:$(DEV_PG_HOST_PORT)/dkms \
	DKMS_TEST_S3_ENDPOINT_URL=http://127.0.0.1:$(DEV_S3_HOST_PORT) \
	DKMS_TEST_S3_BUCKET=$${DEV_S3_BUCKET:-dkms-originals} \
	DKMS_TEST_S3_ACCESS_KEY_ID=$(DEV_S3_ACCESS_KEY_ID) \
	DKMS_TEST_S3_SECRET_ACCESS_KEY=$(DEV_S3_SECRET_ACCESS_KEY) \
	$(UV_RUN) pytest -m integration -v tests/integration

# Placeholders: these targets must fail until their owning issue lands.

# Runtime role grants are created by infra/postgres-init/01-roles.sql. The init directory only runs on
# an empty data volume, so the roles file is re-applied (idempotently) before each migration.
# Export DEV_RUNTIME_PG_PASSWORD in the shell to override the placeholder.
# --build: the migrate image must carry the current migrations/ (a cached image holds stale SQL).
migrate: ## One-shot Alembic upgrade to head with the migrator role (MVP-006)
	$(DEV_COMPOSE) up -d --wait postgres
	$(DEV_COMPOSE) exec -T postgres psql -X -v ON_ERROR_STOP=1 -U dkms -d dkms -f /docker-entrypoint-initdb.d/01-roles.sql
	$(DEV_COMPOSE) run --rm --build migrate

# Seed the initial BGE-M3 embedding profile for one tenant (MVP-008). Uses the migrator DSN:
# DKMS_MIGRATION_DATABASE_URL if exported, otherwise the persistent dev database. Idempotent.
# Usage: make seed-profiles TENANT=<tenant-id> [MODEL_REVISION=<revision>]
seed-profiles: ## Insert the initial embedding profile for TENANT (idempotent, MVP-008)
	@test -n "$(TENANT)" || { echo "error: set TENANT=<tenant-id>"; exit 1; }
	DKMS_MIGRATION_DATABASE_URL="$${DKMS_MIGRATION_DATABASE_URL:-postgresql+psycopg://dkms:$(DEV_PG_PASSWORD)@127.0.0.1:$(DEV_PG_HOST_PORT)/dkms}" \
	$(UV_RUN) python -m dkms.cli seed-profile --tenant-id "$(TENANT)" $(if $(MODEL_REVISION),--model-revision "$(MODEL_REVISION)",)

test-integration: ## Disposable Compose integration tests (MVP-004)
	scripts/ci.sh

test-gateway: ## Trusted ingress gateway proof: real nginx + spoofed headers (MVP-032b; not part of verify)
	scripts/ci-gateway.sh

test-s3-provider: ## S3 provider contract: real S3 adapter + tests against SeaweedFS (MVP-032f; not part of verify)
	scripts/ci-s3-provider.sh

test-e2e: ## Process E2E: API + worker as OS processes, 3 repeats by default (MVP-030a)
	scripts/ci-e2e.sh

# The only target that may use the network. Downloads only missing or mismatching files of
# models/manifest.json into DKMS_MODELS_DIR (default models/cache), verifying size and SHA-256.
models-fetch: ## Download and hash-verify pinned model artifacts (MVP-020a; network)
	$(UV_RUN) python -m dkms.cli models fetch

# Offline: presence, size and SHA-256 of every manifest file. Never downloads.
models-verify: ## Verify pinned model artifacts offline (MVP-020a)
	$(UV_RUN) python -m dkms.cli models verify

# Fail-closed: the offline real-model tests (tests/ml in the test-ml container, network none), then
# the retrieval evaluation against real PostgreSQL/S3 and the real worker. Never uses fakes.
test-ml: ## Real Docling/Tesseract + BGE-M3 gate: ml tests + retrieval evaluation (MVP-031)
	docker compose -p dkms-ml-$$(date +%s)-$$$$ -f compose.test.yaml --profile ml run --rm --build test-ml pytest -m ml -v tests/ml
	scripts/ci-ml-eval.sh

test-ml-integration: ## Real BGE-M3 worker process through PostgreSQL/S3 publication and reindex
	scripts/ci-ml-integration.sh

build: ## Frozen Docker images (base api test s3dev) + wheel/sdist (MVP-004)
	@before=$$(sha256sum uv.lock | cut -d' ' -f1); \
	for t in base api test s3dev; do \
	  docker build --target $$t -t dkms/$$t:dev . || exit 1; \
	  echo "image dkms/$$t:dev $$(docker image inspect -f '{{.Id}}' dkms/$$t:dev)"; \
	done; \
	after=$$(sha256sum uv.lock | cut -d' ' -f1); \
	test "$$before" = "$$after" || { echo "error: uv.lock changed during image build"; exit 1; }
	$(UV) build --out-dir dist
	git diff --exit-code -- uv.lock
	@echo "build: uv.lock unchanged"

build-ml: ## Opt-in ML images: worker + embedder + test-ml (CPU torch, OCR packages; MVP-004b)
	@before=$$(sha256sum uv.lock | cut -d' ' -f1); \
	for t in worker embedder test-ml; do \
	  docker build --target $$t -t dkms/$$t:dev . || exit 1; \
	  echo "image dkms/$$t:dev $$(docker image inspect -f '{{.Id}}' dkms/$$t:dev)"; \
	done; \
	after=$$(sha256sum uv.lock | cut -d' ' -f1); \
	test "$$before" = "$$after" || { echo "error: uv.lock changed during image build"; exit 1; }
	@echo "build-ml: uv.lock unchanged by the build"

# In-container smoke for dkms/worker:dev. Not the ML gate (real ML tests: MVP-020/031).
define ML_SMOKE_SCRIPT
set -eu
test ! -S /var/run/docker.sock
echo "uid=$$(id -u)"
tesseract --version 2>&1 | head -1
langs=$$(tesseract --list-langs 2>&1)
for l in eng spa osd; do echo "$$langs" | sed 's#.*/##' | grep -qx "$$l" || { echo "FAIL: tesseract language $$l missing"; exit 1; }; done
python -c "import torch, sys; print(torch.__version__, torch.cuda.is_available()); sys.exit(0 if '+cpu' in torch.__version__ and not torch.cuda.is_available() else 1)"
python -c "import docling, sentence_transformers, torch; print('imports ok')"
python -c "from PIL import Image, ImageDraw, ImageFont; f = ImageFont.load_default(size=48); [ (lambda im, p, t: (ImageDraw.Draw(im).text((20, 20), t, fill='black', font=f), im.save(p)))(Image.new('RGB', (1400, 120), 'white'), p, t) for p, t in [('/tmp/en.png', 'Building permit application'), ('/tmp/es.png', 'Solicitud de permiso de construcción, ñ á é')] ]"
en=$$(tesseract /tmp/en.png - -l eng 2>/dev/null)
es=$$(tesseract /tmp/es.png - -l eng+spa 2>/dev/null)
echo "ocr eng: $$en"
echo "ocr spa: $$es"
echo "$$en" | grep -qi 'permit' || { echo "FAIL: English OCR"; exit 1; }
echo "$$es" | grep -qi 'solicitud' || { echo "FAIL: Spanish OCR"; exit 1; }
echo "$$es" | grep -qi 'permiso' || { echo "FAIL: Spanish OCR"; exit 1; }
echo "ml smoke: ok"
endef
export ML_SMOKE_SCRIPT

test-ml-smoke: ## Worker image smoke: Tesseract langs, CPU torch, offline imports, OCR (MVP-004b; not the ML gate)
	@docker image inspect dkms/worker:dev >/dev/null 2>&1 || { echo "error: run make build-ml first"; exit 1; }
	docker run --rm --network none --read-only --tmpfs /tmp:size=512m --entrypoint sh dkms/worker:dev -c "$$ML_SMOKE_SCRIPT"

# MVP-032c: wheel import smoke in a fresh venv outside the repo (builds into a temp dir, not dist/).
wheel-smoke: ## Build wheel, install locked deps + wheel in a fresh venv, import with python -I (MVP-032c)
	scripts/wheel_smoke.sh

# MVP-032c: inspects already-built images (no build) and the Compose hardening. Exits 2 if
# dkms/api:dev or dkms/s3dev:dev is missing; run `make build` first.
container-smoke: ## Image lock/hardening and Compose hardening smoke on built images (MVP-032c)
	python3 scripts/container_smoke.py

# MVP-032e: SBOM, Grype advisory scan, license summary and image manifest. Not part of check/verify.
# Needs built dkms/{api,s3dev,worker,embedder}:dev and network for the Grype DB download.
supply-chain: ## SBOM + advisory scan + license summary + image manifest (MVP-032e; network; not in check)
	scripts/supply_chain.sh

demo: ## Idempotent demo workflow (MVP-033)
	@echo "demo: not implemented until MVP-033"; exit 1

verify: ## check + unit + integration + process E2E x3, fail-closed with artifacts (MVP-030)
	scripts/verify.sh
