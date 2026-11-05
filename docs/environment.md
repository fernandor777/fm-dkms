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
