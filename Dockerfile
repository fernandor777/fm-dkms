# DKMS container images (MVP-004a). Targets: base, api, s3dev, test.
# MVP-006: api, test and worker also ship alembic.ini and migrations/ (SQL is read at runtime
# by revision 0001 through a path relative to migrations/).
# MVP-004b adds `worker` (ml extra + pinned OCR/libmagic packages) and `test-ml`
# after `s3dev`; the `base` stage is shared, so they only add stages below it.
#
# Lock discipline: every dependency sync uses `uv sync --frozen`, which reads
# uv.lock and never rewrites it. Builds must not change uv.lock (checked by
# `make build`).

ARG PYTHON_IMAGE=python:3.12.14-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e
ARG UV_VERSION=0.13.7
# Dated Debian snapshot for OCR OS packages (bookworm main + bookworm-security). Verified to
# exist on snapshot.debian.org; the same timestamp as the python base image's apt sources.
ARG DEBIAN_SNAPSHOT=20260918T000000Z

# uv installed from PyPI into a private venv; copied into later stages.
FROM ${PYTHON_IMAGE} AS uv-tool
ARG UV_VERSION
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
RUN python -m venv /opt/uv \
 && /opt/uv/bin/pip install "uv==${UV_VERSION}" \
 && /opt/uv/bin/uv --version | grep -q "^uv ${UV_VERSION} "

# Shared base: uv, nonroot user, locked dependencies (project NOT installed).
FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    TMPDIR=/tmp \
    PATH=/app/.venv/bin:/opt/uv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
COPY --from=uv-tool /opt/uv /opt/uv
RUN groupadd --system --gid 10001 dkms \
 && useradd --system --uid 10001 --gid dkms --home-dir /nonexistent --shell /usr/sbin/nologin dkms
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# API runtime: project installed non-editable from the locked environment.
FROM base AS api
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
# The pipeline fingerprint reads the pinned tokenizer digest from the manifest (MVP-019). Only the
# manifest is copied; weights and caches stay out of the image.
COPY models/manifest.json ./models/manifest.json
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
USER dkms
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2).status == 200 else 1)"]
# S11-016c: uvicorn logs go through the DKMS JSON handler with redaction, and the access log has no
# query string (src/dkms/telemetry/uvicorn_log_config.json). The file ships in src/, so it is at the
# same path in the api, worker and test images.
CMD ["uvicorn", "--factory", "dkms.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--log-config", "/app/src/dkms/telemetry/uvicorn_log_config.json"]

# Local HTTP S3 emulator (test/local only, NOT durable storage). Moto from the lock.
FROM base AS s3dev
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --group s3dev --no-install-project
USER dkms
EXPOSE 5000
HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=10 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5000/moto-api/', timeout=2).status == 200 else 1)"]
CMD ["moto_server", "-H", "0.0.0.0", "-p", "5000"]

# Test runner: dev group + tests. No Docker socket, no published ports.
FROM base AS test
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
COPY models/manifest.json ./models/manifest.json
COPY tests ./tests
COPY eval ./eval
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --no-default-groups --group dev
ENV PYTEST_ADDOPTS="-p no:cacheprovider"
USER dkms
CMD ["pytest", "-m", "integration", "-v"]

# OCR OS packages (worker and test-ml only). Debian bookworm is read from a dated snapshot
# (ARG DEBIAN_SNAPSHOT), not from the mutable mirror, and every package is pinned to the exact
# version recorded in infra/images.lock.json. Transitive dependencies resolve from the same
# snapshot. Keyring verification stays on; only the Valid-Until check is relaxed because
# snapshot release files expire.
FROM base AS ocr
ARG DEBIAN_SNAPSHOT
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/sources.list.d/debian.sources \
 && printf '%s\n' \
      'Types: deb' \
      "URIs: https://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/" \
      'Suites: bookworm' \
      'Components: main' \
      'Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg' \
      '' \
      'Types: deb' \
      "URIs: https://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}/" \
      'Suites: bookworm-security' \
      'Components: main' \
      'Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg' \
      > /etc/apt/sources.list.d/debian-snapshot.sources \
 && printf '%s\n' 'Acquire::Check-Valid-Until "false";' 'Acquire::Retries "10";' \
      'Acquire::https::Timeout "60";' 'Acquire::http::Timeout "60";' \
      > /etc/apt/apt.conf.d/99snapshot \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr=5.3.0-2 \
      tesseract-ocr-eng=1:4.1.0-2 \
      tesseract-ocr-spa=1:4.1.0-2 \
      tesseract-ocr-osd=1:4.1.0-2 \
      libmagic1=1:5.44-3 \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/partial

# Worker: locked `ml` extra (CPU-only torch, see docs/adr/002-cpu-torch.md) on top of OCR packages.
# Runtime is offline and read-only: model weights come only from the read-only /models mount
# (no download is ever triggered from this image), and /tmp is the only writable location.
# The worker entrypoint is `python -m dkms.worker` (MVP-021c); compose sets the command explicitly.
FROM ocr AS worker
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --extra ml
ENV HOME=/tmp \
    HF_HOME=/models/huggingface \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    DOCLING_ARTIFACTS_PATH=/models/docling \
    TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata \
    MPLCONFIGDIR=/tmp/matplotlib
USER dkms
CMD ["python", "-m", "dkms.worker"]

# Embedder service (ADR 019): the `ml` extra without the OCR packages. Weights come from the
# read-only /models mount; only the manifest is in the image.
FROM base AS embedder
COPY src ./src
COPY models/manifest.json ./models/manifest.json
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --extra ml
ENV HOME=/tmp \
    HF_HOME=/models/huggingface \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1
USER dkms
EXPOSE 8100
HEALTHCHECK --interval=10s --timeout=3s --start-period=600s --start-interval=3s --retries=5 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8100/health/ready', timeout=2).status == 200 else 1)"]
CMD ["uvicorn", "--factory", "dkms.embedder.app:create_app", "--host", "0.0.0.0", "--port", "8100", "--log-config", "/app/src/dkms/telemetry/uvicorn_log_config.json"]

# ML test runner: worker image + dev group + tests. Only `pytest -m ml`; real ML tests arrive
# in MVP-020/031. Built on the worker stage so the ML wheels are installed once.
FROM worker AS test-ml
USER root
COPY tests ./tests
COPY eval ./eval
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --no-default-groups --extra ml --group dev
ENV PYTEST_ADDOPTS="-p no:cacheprovider"
USER dkms
CMD ["pytest", "-m", "ml", "-v"]
