# DKMS developer entry points (plan section 4.1).
# Requires uv (installed at ~/.local/bin/uv) and Python 3.12.14 (see .python-version).

SHELL := /bin/bash
export PATH := $(HOME)/.local/bin:$(PATH)
UV ?= uv
UV_RUN := $(UV) run --frozen

.DEFAULT_GOAL := help
.PHONY: help bootstrap check test-unit infra-up migrate test-integration test-e2e \
        models-fetch test-ml build demo verify

help: ## List targets
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

bootstrap: ## Create .venv from the frozen lock (never rewrites uv.lock)
	@command -v $(UV) >/dev/null 2>&1 || { echo "error: uv not found (expected ~/.local/bin/uv, pin 0.13.7)"; exit 1; }
	@command -v python3 >/dev/null 2>&1 || { echo "error: python3 not found"; exit 1; }
	$(UV) sync --frozen --group dev

check: ## Lock consistency, Ruff lint/format, mypy (offline)
	$(UV) lock --check
	$(UV_RUN) ruff check src tests
	$(UV_RUN) ruff format --check src tests
	$(UV_RUN) mypy

test-unit: ## Unit and contract tests (no network, Docker, weights or Postgres)
	$(UV_RUN) pytest tests/unit tests/contract

# Placeholders: these targets must fail until their owning issue lands.
infra-up: ## Persistent local Postgres + S3 emulator (MVP-004)
	@echo "infra-up: not implemented until MVP-004"; exit 1

migrate: ## One-shot Alembic upgrade (MVP-006)
	@echo "migrate: not implemented until MVP-006"; exit 1

test-integration: ## Disposable Compose integration tests (MVP-004)
	@echo "test-integration: not implemented until MVP-004"; exit 1

test-e2e: ## Separate API + worker process E2E (MVP-030)
	@echo "test-e2e: not implemented until MVP-030"; exit 1

models-fetch: ## Download and hash-verify pinned model artifacts (MVP-020)
	@echo "models-fetch: not implemented until MVP-020"; exit 1

test-ml: ## Real Docling/Tesseract + BGE-M3 gate (MVP-031)
	@echo "test-ml: not implemented until MVP-031"; exit 1

build: ## Frozen Docker image + wheel build (MVP-004)
	@echo "build: not implemented until MVP-004"; exit 1

demo: ## Idempotent demo workflow (MVP-033)
	@echo "demo: not implemented until MVP-033"; exit 1

verify: ## Fast checks + integration + process E2E (MVP-030)
	@echo "verify: not implemented until MVP-030"; exit 1
