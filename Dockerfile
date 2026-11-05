# DKMS container images (MVP-004a). Targets: base, api, s3dev, test.
# MVP-004b adds `worker` (ml extra + pinned OCR/libmagic packages) and `test-ml`
# after `s3dev`; the `base` stage is shared, so they only add stages below it.
#
# Lock discipline: every dependency sync uses `uv sync --frozen`, which reads
# uv.lock and never rewrites it. Builds must not change uv.lock (checked by
# `make build`).

ARG PYTHON_IMAGE=python:3.12.14-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e
ARG UV_VERSION=0.13.7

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
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
USER dkms
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=5 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2).status == 200 else 1)"]
CMD ["uvicorn", "--factory", "dkms.main:create_app", "--host", "0.0.0.0", "--port", "8000"]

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
COPY tests ./tests
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --no-default-groups --group dev
ENV PYTEST_ADDOPTS="-p no:cacheprovider"
USER dkms
CMD ["pytest", "-m", "integration", "-v"]
