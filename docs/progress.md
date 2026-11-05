# Progress ledger

Setup checkpoint (plan section 11.2)
- Claude Code CLI: 2.1.318
- Driver: Sonnet 5.5 (claude-sonnet-5-5)
- Workers: Agent tool with model=haiku (Haiku 5.5), effort=medium, requested explicitly by the user.
  Note: the harness agent tool exposes only the alias `haiku`; exact ID mapping is not verifiable from inside the session.
- Host observations: Docker server 28.3.3 present; Python 3.12.3 (plan pins 3.12.14); `uv` NOT installed (MVP-001/002 must address).

Issue: MVP-001
Status: ACCEPTED
Driver: Sonnet 5.5 (claude-sonnet-5-5)
Worker: Agent-tool alias `haiku` (Haiku 5.5), effort medium
CLI: Claude Code 2.1.318
Files: scripts/preflight.sh, docs/environment.md
Contracts changed: none
Validation: `bash scripts/preflight.sh` exit 0 (0 required failures, 4 warnings: RAM 15 GiB <16, no cgroup limit file, host tesseract lacks spa, PyPI 5s probe flaky); docker-hidden PATH and bad DOCKER_HOST runs exit 1 (driver re-ran after review fixes).
Not run / blockers: none. uv 0.13.7 and Python 3.12.14 were installed by the driver (uv in ~/.local/uv-venv, symlinked to ~/.local/bin).
Next: MVP-002

Issue: MVP-002
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: pyproject.toml, uv.lock, .python-version, .gitignore, src/dkms/__init__.py, docs/adr/001-runtime-lock.md
Contracts changed: none (sdist include list added in pyproject; CPU-torch switch only proposed in ADR, PyPI baseline kept)
Validation: driver re-ran `uv lock --check` exit 0 (189 packages, 890 hashes). Worker: frozen sync, base import check, `python -m build`, ml --dry-run all exit 0; no resolver warnings.
Not run / blockers: ML runtime import/inference not proven (MVP-020/031). PyPI torch pulls ~2.45 GB CUDA wheels; CPU wheel 2.15.0+cpu (209 MB) exists on the PyTorch CPU index; decide in MVP-004/020.
Next: MVP-003

Issue: MVP-003
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: src/dkms/{config,main}.py, src/dkms/api/*, src/dkms/adapters/db/session.py, Makefile, .env.example, tests/{conftest.py,unit/*,contract/*}
Contracts changed: extra ErrorCodes VALIDATION_ERROR, UNAUTHENTICATED, NOT_FOUND, HTTP_ERROR, INTERNAL_ERROR (beyond section 7.3 list) accepted by driver.
Validation: driver re-ran `make check` exit 0 and `make test-unit` 31 passed. Placeholder make targets exit nonzero.
Driver fix: worker's `ruff format .` had reformatted the plan/design markdown; reverted, Makefile now restricts ruff to `src tests`.
Not run / blockers: none. Readiness arrives in MVP-028.
Next: MVP-004 (split a: images/lock, b: compose harness)

Issue: MVP-004a (images/harness for base, api, s3dev, test; parent MVP-004 NOT yet accepted until 004b)
Status: ACCEPTED (subtask)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: Dockerfile, .dockerignore, compose.yaml, compose.test.yaml, scripts/{ci.sh,lock_images.py}, infra/{storage_init.py,images.lock.json}, tests/integration/*, Makefile, docs/environment.md
Validation: driver re-ran `make test-integration` exit 0 (6 passed, teardown 0), `git diff --exit-code uv.lock` 0. Worker: all four targets build; PG 16.15 (latest 16.x per postgresql.org 2026-11-05), pgvector 0.8.7; two concurrent test projects isolated; dev volume survives.
Not run / blockers: worker/test-ml targets, Tesseract eng+spa, OCR apt snapshot pins, CPU-vs-CUDA torch decision (004b). S3 emulator non-durable.
Next: MVP-004b
