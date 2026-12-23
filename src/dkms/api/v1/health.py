"""Health probes (plan sections 7.1 and 8.4, MVP-028c).

``GET /health/live`` is dependency-free: it never touches the database, object store or models.

``GET /health/ready`` is unauthenticated and outside ``/v1``. Its three checks run concurrently,
each bounded by ``Settings.readiness_timeout_seconds``:

- ``db``: ``SELECT 1`` through the container's shared engine (short transaction, no model I/O).
- ``storage``: ``ObjectStore.ping()`` (bucket HEAD with the adapter's own timeouts).
- ``models``: presence and size of the pinned embedding artifacts listed in the manifest. No
  hashing, no weight load, no network. ``disabled`` when keyword-only mode is configured
  (``search_semantic_enabled=false``) or the fake embedding backend is used. With the embedder
  service (``embedding_backend=http``, ADR 019) it asks the service instead, and the result is
  reported but does not affect readiness: keyword search, reads and uploads work without it.

Result vocabulary: ``ok | timeout | unavailable | missing | disabled``. 200 with status ``ok`` when
every check is ``ok`` or ``disabled``; otherwise 503 with status ``unavailable``. Bodies never carry
exception text, DSNs, endpoints, bucket names, object keys or filesystem paths.

A worker thread cannot be cancelled, so a timed-out probe may keep running. ``ReadinessGate`` allows
one such abandoned probe per check: while it is still running, later calls report ``timeout``
without starting another thread.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Final, Literal

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from dkms.api.services import ServiceContainer
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

_LIVE_BODY: Final = {"status": "ok"}

OK: Final = "ok"
TIMEOUT: Final = "timeout"
UNAVAILABLE: Final = "unavailable"
MISSING: Final = "missing"
DISABLED: Final = "disabled"

CHECK_NAMES: Final = ("db", "storage", "models")
_PASSING: Final = frozenset({OK, DISABLED})

CheckResult = Literal["ok", "timeout", "unavailable", "missing", "disabled"]


class ReadinessBody(BaseModel):
    """Body of GET /health/ready (200 when status is ok, 503 when unavailable)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    status: Literal["ok", "unavailable"]
    """ok, or unavailable if any check failed."""
    checks: dict[str, CheckResult]
    """Result of each check."""


class ReadinessGate:
    """Names of checks whose probe thread is still running after an earlier timeout."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy: set[str] = set()

    def acquire(self, name: str) -> bool:
        with self._lock:
            if name in self._busy:
                return False
            self._busy.add(name)
            return True

    def release(self, name: str) -> None:
        with self._lock:
            self._busy.discard(name)


_FALLBACK_GATE: Final = ReadinessGate()


@router.get("/health/live")
def live() -> dict[str, str]:
    """Liveness: 200 while the process serves HTTP. Touches no dependency and needs no identity."""
    return {"status": "ok"}


def _service_status(settings: Settings) -> str:
    """One identity round trip to the embedder service (the query pool)."""
    from dkms.adapters.embeddings.http import http_provider_from_settings
    from dkms.ports.embeddings import EmbeddingUnavailable

    provider = http_provider_from_settings(settings)
    try:
        provider.check(timeout=settings.readiness_timeout_seconds)
    except EmbeddingUnavailable:
        return UNAVAILABLE
    finally:
        provider.close()
    return OK


def models_status(settings: Settings) -> str:
    """Presence and size of the pinned embedding artifacts. Never hashes, loads or downloads."""
    if not settings.search_semantic_enabled or settings.embedding_backend == "fake":
        return DISABLED
    if settings.embedding_backend == "http":
        return _service_status(settings)
    from dkms.model_artifacts.manifest import ManifestError, default_model_dir, load_manifest

    if (
        settings.embedding_model_id != EMBEDDING_MODEL_ID
        or settings.embedding_model_revision != EMBEDDING_MODEL_REVISION
    ):
        return UNAVAILABLE
    manifest_path: Path = settings.embedding_manifest_path
    if not manifest_path.is_file():
        return MISSING
    try:
        manifest = load_manifest(manifest_path)
    except ManifestError:
        return UNAVAILABLE
    dest = default_model_dir(settings.models_dir, manifest)
    status = OK
    for expected in manifest.files:
        target = dest / expected.path
        if not target.exists() and not target.is_symlink():
            return MISSING
        if not target.is_file() or target.stat().st_size != expected.size_bytes:
            status = UNAVAILABLE
    return status


def _execute(name: str, probe: Callable[[], str], gate: ReadinessGate) -> str:
    """Worker-thread body: never raises; only the exception class name is logged."""
    try:
        return probe()
    except Exception as exc:
        logger.warning("readiness check failed check=%s error=%s", name, type(exc).__name__)
        return UNAVAILABLE
    finally:
        gate.release(name)


async def _bounded(name: str, probe: Callable[[], str], timeout: float, gate: ReadinessGate) -> str:
    if not gate.acquire(name):
        return TIMEOUT
    try:
        with anyio.fail_after(timeout):
            return await anyio.to_thread.run_sync(
                _execute, name, probe, gate, abandon_on_cancel=True
            )
    except TimeoutError:
        logger.warning("readiness check timed out check=%s", name)
        return TIMEOUT


async def _evaluate(
    probes: dict[str, Callable[[], str]], timeout: float, gate: ReadinessGate
) -> dict[str, str]:
    results: dict[str, str] = {}

    async def run(name: str) -> None:
        results[name] = await _bounded(name, probes[name], timeout, gate)

    async with anyio.create_task_group() as group:
        for name in CHECK_NAMES:
            group.start_soon(run, name)
    return {name: results[name] for name in CHECK_NAMES}


@router.get(
    "/health/ready",
    response_model=ReadinessBody,
    responses={503: {"model": ReadinessBody, "description": "At least one check is not ok"}},
    summary="Readiness: bounded database, object storage and model-artifact checks",
)
async def ready(request: Request) -> JSONResponse:
    """Readiness: checks the database, object storage and the embedding model. 503 if a required
    check fails; an unavailable embedder service is reported but does not fail it. Needs no
    identity.
    """
    settings: Settings = request.app.state.settings
    services: ServiceContainer = request.app.state.services
    gate: ReadinessGate = getattr(request.app.state, "readiness_gate", None) or _FALLBACK_GATE

    def db_probe() -> str:
        services.probe_database()
        return OK

    def storage_probe() -> str:
        services.probe_storage()
        return OK

    probes: dict[str, Callable[[], str]] = {
        "db": db_probe,
        "storage": storage_probe,
        "models": lambda: models_status(settings),
    }
    checks = await _evaluate(probes, settings.readiness_timeout_seconds, gate)
    optional = {"models"} if settings.embedding_backend == "http" else set()
    passing = all(value in _PASSING for name, value in checks.items() if name not in optional)
    body = {"status": OK if passing else UNAVAILABLE, "checks": checks}
    return JSONResponse(body, status_code=200 if passing else 503)
