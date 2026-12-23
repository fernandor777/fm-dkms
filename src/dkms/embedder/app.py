"""Embedder service application (ADR 019).

Run with: ``uvicorn --factory dkms.embedder.app:create_app``. Internal only: it has no database or
object storage and must not be published. The wire contract is in docs/contracts.md.

The model loads in the background at startup; ``/health/ready`` is 200 once it has. If it cannot
load, the process exits non-zero so that its supervisor restarts it. Documents are embedded a few at
a time and a waiting query gets the model between two batches. Nothing that was sent for embedding
is logged or echoed in an error.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
from collections.abc import AsyncIterator, Callable, Iterator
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
from dkms.config import EmbedderSettings, Settings
from dkms.embedder.backends import EmbeddingBackend, build_backend
from dkms.ports.embeddings import EmbeddingError, EmbeddingInputError, EmbeddingUnavailable
from dkms.telemetry.logging import configure_logging, is_configured

logger = logging.getLogger("dkms.embedder")

MAX_TEXT_CHARS: Final = 1_000_000
MAX_BODY_BYTES: Final = 8 * 1024 * 1024
# Queries that may go ahead of a waiting document batch before the batch gets its turn.
MAX_QUERY_RUN: Final = 8
# Document requests admitted at once (running or waiting). More get 503, so requests abandoned by a
# timed-out client cannot pile up.
MAX_DOCUMENT_REQUESTS: Final = 8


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

    backend: str
    model_id: str
    model_revision: str
    dimensions: int
    preprocessing_hash: str


class Embeddings(BaseModel):
    identity: Identity
    vectors: list[list[float]]


class _ModelSlot:
    """One model call at a time, and a waiting query gets the next turn.

    Priority is decided when the slot is granted, so document batches that were already waiting do
    not go ahead of a query. So that a stream of queries cannot starve indexing, a waiting batch
    goes first after ``MAX_QUERY_RUN`` queries in a row have passed it. How long a batch has waited
    does not matter: with several indexing clients every batch waits behind other batches.
    """

    def __init__(self, *, max_query_run: int = MAX_QUERY_RUN) -> None:
        self._condition = threading.Condition()
        self._busy = False
        self._queries = 0
        self._documents = 0
        self._query_run = 0
        self._max_run = max_query_run

    def _documents_turn(self) -> bool:
        return self._documents > 0 and self._query_run >= self._max_run

    @contextmanager
    def query(self, *, timeout: float) -> Iterator[None]:
        with self._condition:
            self._queries += 1
            try:
                if not self._condition.wait_for(
                    lambda: not self._busy and not self._documents_turn(), timeout=timeout
                ):
                    raise EmbeddingUnavailable("embedding model is busy; query timed out")
                self._busy = True
                self._query_run = self._query_run + 1 if self._documents else 0
            finally:
                self._queries -= 1
                self._condition.notify_all()
        with self._release():
            yield

    @contextmanager
    def document(self) -> Iterator[None]:
        with self._condition:
            self._documents += 1
            try:
                self._condition.wait_for(
                    lambda: not self._busy and (self._queries == 0 or self._documents_turn())
                )
                self._busy = True
                self._query_run = 0
            finally:
                self._documents -= 1
                self._condition.notify_all()
        with self._release():
            yield

    @contextmanager
    def _release(self) -> Iterator[None]:
        try:
            yield
        finally:
            with self._condition:
                self._busy = False
                self._condition.notify_all()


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
                # A chunked body would ignore Content-Length, so the limit would not hold.
                if b"transfer-encoding" in headers or not length.isdigit():
                    refusal = (411, "LENGTH_REQUIRED")
                elif int(length) > MAX_BODY_BYTES:
                    refusal = (413, "PAYLOAD_TOO_LARGE")
            if refusal is not None:
                await _error(*refusal)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"code": code}, status_code=status)


def _exit_process() -> None:
    os._exit(1)  # from the load thread; nothing is open yet that needs a clean shutdown


def create_app(
    settings: Settings | None = None,
    *,
    backend: EmbeddingBackend | None = None,
    on_load_failure: Callable[[], None] = _exit_process,
) -> FastAPI:
    """Build the service. ``backend`` and ``on_load_failure`` are injected by tests."""
    resolved = settings if settings is not None else EmbedderSettings()
    if not is_configured():
        configure_logging(level="INFO", json=True)
    token = resolved.embedding_service_token
    if token is None and resolved.environment == "production":
        raise ValueError("DKMS_EMBEDDING_SERVICE_TOKEN is required in production")
    provider = backend if backend is not None else build_backend(resolved)
    loaded = threading.Event()
    slot = _ModelSlot()
    documents_admitted = threading.BoundedSemaphore(MAX_DOCUMENT_REQUESTS)

    def load() -> None:
        try:
            provider.load()
        except Exception as exc:  # only the class name is logged
            logger.error("embedding backend failed to load error=%s", type(exc).__name__)
            on_load_failure()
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
            backend=provider.backend_name,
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
        with slot.query(timeout=resolved.embedding_query_timeout_seconds):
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
        if not documents_admitted.acquire(blocking=False):
            raise EmbeddingUnavailable("too many document requests")
        try:
            vectors: list[list[float]] = []
            for start in range(0, len(body.texts), BATCH_SIZE):
                with slot.document():
                    try:
                        vectors.extend(
                            provider.embed_documents(body.texts[start : start + BATCH_SIZE])
                        )
                    except EmbeddingError:
                        raise
                    except Exception as exc:
                        raise unavailable_on_failure(exc) from None
        finally:
            documents_admitted.release()
        return Embeddings(identity=identity(), vectors=validate_vectors(vectors, len(body.texts)))

    return app
