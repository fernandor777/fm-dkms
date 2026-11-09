"""Application factory for the DKMS API (MVP-003).

Run with: ``uvicorn --factory dkms.main:create_app``

``create_app`` performs no database, S3, network, model or ML imports and opens
no connections. Settings are stored on ``app.state.settings``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from dkms.api.errors import install_problem_handlers, install_request_id_middleware
from dkms.api.services import ServiceContainer
from dkms.api.upload.limits import BodyLimitMiddleware, upload_max_body_bytes
from dkms.api.v1 import health as health_api
from dkms.api.v1 import router as v1_router
from dkms.config import Settings
from dkms.telemetry.logging import configure_logging, is_configured

logger = logging.getLogger("dkms.main")


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Dispose the shared database engine when the application shuts down."""
    yield
    services = getattr(app.state, "services", None)
    if isinstance(services, ServiceContainer):
        services.close()


def create_app(
    settings: Settings | None = None,
    *,
    services: ServiceContainer | None = None,
) -> FastAPI:
    """Build the FastAPI application. Pass ``settings`` explicitly in tests.

    ``services`` injects a prepared :class:`ServiceContainer` (tests). Without it, a container
    is created that builds the database engine and object store only on first use.
    """
    resolved = settings if settings is not None else Settings()
    if not is_configured():
        configure_logging(level="INFO", json=True)

    # Interactive docs and OpenAPI are disabled in production.
    expose_docs = resolved.environment != "production"
    app = FastAPI(
        title="DKMS",
        version="0.1.0",
        docs_url="/docs" if expose_docs else None,
        redoc_url=None,
        lifespan=_lifespan,
        openapi_url="/openapi.json" if expose_docs else None,
        # Starlette debug mode renders tracebacks; it is intentionally never enabled.
        debug=False,
    )
    if resolved.dev_identity:
        logger.warning(
            "DEV-ONLY identity fixture is enabled: requests without identity headers are "
            "authenticated as a fixed user (DKMS_DEV_IDENTITY=true)"
        )
    app.state.settings = resolved
    app.state.services = services if services is not None else ServiceContainer(resolved)
    app.state.readiness_gate = health_api.ReadinessGate()

    # Added before the request-ID middleware so that the ID is set in scope first (outermost).
    app.add_middleware(
        BodyLimitMiddleware,
        max_body_bytes=upload_max_body_bytes(resolved),
    )
    install_request_id_middleware(app)
    install_problem_handlers(app)

    app.include_router(health_api.router)
    app.include_router(v1_router)
    return app
