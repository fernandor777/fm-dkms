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
