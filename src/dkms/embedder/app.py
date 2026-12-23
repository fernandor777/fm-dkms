"""Embedder service application (ADR 019).

Run with: ``uvicorn --factory dkms.embedder.app:create_app``. Internal only: it has no database or
object storage and must not be published. The wire contract is in docs/contracts.md.

The model loads in the background at startup; ``/health/ready`` is 200 once it has. Queries go
ahead of document batches: documents are embedded a few at a time and each batch waits while a
query is pending. Nothing that was sent for embedding is logged or echoed in an error.
"""

from __future__ import annotations

import hmac
import logging
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Final

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from dkms.adapters.embeddings.bge_m3 import BATCH_SIZE, validate_vectors
from dkms.adapters.embeddings.http import (
    DOCUMENTS_PATH,
    IDENTITY_PATH,
    MAX_TEXTS_PER_REQUEST,
    OUTPUT_INVALID_CODE,
    QUERY_PATH,
)
from dkms.config import Settings
from dkms.embedder.backends import EmbeddingBackend, build_backend
from dkms.ports.embeddings import EmbeddingError, EmbeddingInputError, EmbeddingUnavailable
from dkms.telemetry.logging import configure_logging, is_configured

logger = logging.getLogger("dkms.embedder")

MAX_TEXT_CHARS: Final = 100_000
MAX_BODY_BYTES: Final = 8 * 1024 * 1024
# A document batch waits this long at most for pending queries, so queries cannot starve indexing.
MAX_YIELD_SECONDS: Final = 5.0


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(max_length=MAX_TEXT_CHARS)


class DocumentsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    texts: list[Annotated[str, Field(max_length=MAX_TEXT_CHARS)]] = Field(
        min_length=1, max_length=MAX_TEXTS_PER_REQUEST
    )


class Identity(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    model_id: str
    model_revision: str
    dimensions: int
    preprocessing_hash: str


class Embeddings(BaseModel):
    identity: Identity
    vectors: list[list[float]]


class _QueriesFirst:
    """Counts pending queries; document batches wait for the count to reach zero."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._pending = 0

    @contextmanager
    def query(self) -> Iterator[None]:
        with self._condition:
            self._pending += 1
        try:
            yield
        finally:
            with self._condition:
                self._pending -= 1
                self._condition.notify_all()

    def wait_for_queries(self) -> None:
        with self._condition:
            self._condition.wait_for(lambda: self._pending == 0, timeout=MAX_YIELD_SECONDS)


class _Guard:
    """Token and size check for ``/v1``, before any of the body is read."""

    def __init__(self, app: ASGIApp, *, token: str | None) -> None:
        self._app = app
        self._expected = None if token is None else f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/v1/"):
            headers = dict(scope["headers"])
            refusal: tuple[int, str] | None = None
            if self._expected is not None and not hmac.compare_digest(
                headers.get(b"authorization", b""), self._expected
            ):
                refusal = (401, "UNAUTHENTICATED")
            elif scope["method"] == "POST":
                length = headers.get(b"content-length", b"")
                if not length.isdigit():
                    refusal = (411, "LENGTH_REQUIRED")
                elif int(length) > MAX_BODY_BYTES:
                    refusal = (413, "PAYLOAD_TOO_LARGE")
            if refusal is not None:
                await _error(*refusal)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"code": code}, status_code=status)


def create_app(
    settings: Settings | None = None, *, backend: EmbeddingBackend | None = None
) -> FastAPI:
    """Build the service. ``backend`` injects a prepared backend (tests)."""
    resolved = settings if settings is not None else Settings()
    if not is_configured():
        configure_logging(level="INFO", json=True)
    token = resolved.embedding_service_token
    if token is None and resolved.environment == "production":
        raise ValueError("DKMS_EMBEDDING_SERVICE_TOKEN is required in production")
    provider = backend if backend is not None else build_backend(resolved)
    loaded = threading.Event()
    priority = _QueriesFirst()

    def load() -> None:
        try:
            provider.load()
        except Exception as exc:  # stays not ready; only the class name is logged
            logger.error("embedding backend failed to load error=%s", type(exc).__name__)
            return
        loaded.set()
        logger.info("embedding backend ready model_id=%s", provider.model_id)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        threading.Thread(target=load, name="embedding-load", daemon=True).start()
        yield

    app = FastAPI(
        title="DKMS embedder", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.add_middleware(_Guard, token=None if token is None else token.get_secret_value())

    @app.exception_handler(RequestValidationError)
    def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(422, "EMBEDDING_INPUT_INVALID")  # the default handler echoes the input

    @app.exception_handler(EmbeddingError)
    def embedding_failed(request: Request, exc: EmbeddingError) -> JSONResponse:
        if isinstance(exc, EmbeddingInputError):
            return _error(422, "EMBEDDING_INPUT_INVALID")
        if isinstance(exc, EmbeddingUnavailable):
            return _error(503, "EMBEDDING_UNAVAILABLE")
        return _error(502, OUTPUT_INVALID_CODE)

    def require_ready() -> None:
        if not loaded.is_set():
            raise EmbeddingUnavailable("embedding backend is not ready")

    def identity() -> Identity:
        return Identity(
            model_id=provider.model_id,
            model_revision=provider.model_revision,
            dimensions=provider.dimensions,
            preprocessing_hash=provider.preprocessing_hash,
        )

    def unavailable_on_failure(exc: Exception) -> EmbeddingUnavailable:
        logger.warning("embedding call failed error=%s", type(exc).__name__)
        return EmbeddingUnavailable("embedding call failed")

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        ok = loaded.is_set()
        return JSONResponse(
            {"status": "ok" if ok else "unavailable"}, status_code=200 if ok else 503
        )

    @app.get(IDENTITY_PATH)
    def get_identity() -> Identity:
        require_ready()
        return identity()

    @app.post(QUERY_PATH)
    def embed_query(body: QueryRequest) -> Embeddings:
        require_ready()
        with priority.query():
            try:
                vector = provider.embed_query(body.text)
            except EmbeddingError:
                raise
            except Exception as exc:  # torch, out of memory, a remote API
                raise unavailable_on_failure(exc) from None
        return Embeddings(identity=identity(), vectors=validate_vectors([vector], 1))

    @app.post(DOCUMENTS_PATH)
    def embed_documents(body: DocumentsRequest) -> Embeddings:
        require_ready()
        vectors: list[list[float]] = []
        for start in range(0, len(body.texts), BATCH_SIZE):
            priority.wait_for_queries()
            try:
                vectors.extend(provider.embed_documents(body.texts[start : start + BATCH_SIZE]))
            except EmbeddingError:
                raise
            except Exception as exc:
                raise unavailable_on_failure(exc) from None
        return Embeddings(identity=identity(), vectors=validate_vectors(vectors, len(body.texts)))

    return app
