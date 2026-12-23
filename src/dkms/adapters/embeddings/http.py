"""Embedding provider that calls the embedder service (ADR 019, docs/contracts.md).

Satisfies the ``EmbeddingProvider`` port, so the indexing and search services do not know whether
the model runs in their process. Import-safe: no torch, usable from the slim API image.

Identity: every response carries the identity of the model that produced it. The provider refuses a
model id or revision other than the configured one, and refuses a response whose identity differs
from the last one seen (the service was redeployed), so the caller retries and the tenant profile
check runs against the new identity. The identity is cached from the first response: reading the
identity properties after a successful call does no I/O, which matters because the profile check
runs inside a database transaction.

Every transport or service failure is :class:`EmbeddingUnavailable` (search answers 503, an
indexing job is retried). No text is ever logged.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import httpx

from dkms.adapters.embeddings.bge_m3 import EMBEDDING_DIMENSIONS, validate_vectors
from dkms.config import Settings
from dkms.domain.embedding_spec import normalize_embedding_text
from dkms.ports.embeddings import EmbeddingError, EmbeddingInputError, EmbeddingUnavailable

logger = logging.getLogger("dkms.embeddings.http")

IDENTITY_PATH: Final = "/v1/identity"
QUERY_PATH: Final = "/v1/embeddings/query"
DOCUMENTS_PATH: Final = "/v1/embeddings/documents"
# The service's per-request limit; larger inputs are sent as several requests.
MAX_TEXTS_PER_REQUEST: Final = 64
LOAD_POLL_SECONDS: Final = 2.0
OUTPUT_INVALID_CODE: Final = "EMBEDDING_OUTPUT_INVALID"


class ServiceModelMismatch(EmbeddingUnavailable):
    """The service runs another model than this process is configured for."""


class ServiceTokenRejected(EmbeddingUnavailable):
    """The service refuses this process's token (401)."""


@dataclass(frozen=True)
class ServiceIdentity:
    backend: str
    model_id: str
    model_revision: str
    dimensions: int
    preprocessing_hash: str


class HttpEmbeddingProvider:
    """Client of the embedder service."""

    def __init__(
        self,
        *,
        query_url: str,
        document_url: str,
        token: str | None,
        model_id: str,
        model_revision: str,
        query_timeout_seconds: float,
        request_timeout_seconds: float,
        load_timeout_seconds: float,
        transport: httpx.BaseTransport | None = None,
        poll_seconds: float = LOAD_POLL_SECONDS,
        allow_fake: bool = False,
    ) -> None:
        self._query_url = query_url.rstrip("/")
        self._document_url = document_url.rstrip("/")
        self._expected = (model_id, model_revision)
        self._query_timeout = query_timeout_seconds
        self._request_timeout = request_timeout_seconds
        self._load_timeout = load_timeout_seconds
        self._poll_seconds = poll_seconds
        # The fake backend declares the real model's identity, so it is refused by name.
        self._allow_fake = allow_fake
        # httpx logs one INFO line per request.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._identity: ServiceIdentity | None = None
        # Why the worker is not claiming jobs, or None while it is.
        self._unavailable_reason: str | None = None
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        # No kept-alive connections: each request resolves the name again, so several replicas
        # behind one DNS name all get work. No proxy settings from the environment.
        self._client = httpx.Client(
            headers=headers,
            limits=httpx.Limits(max_keepalive_connections=0),
            trust_env=False,
            transport=transport,
        )

    @property
    def model_id(self) -> str:
        return self._current_identity().model_id

    @property
    def model_revision(self) -> str:
        return self._current_identity().model_revision

    @property
    def dimensions(self) -> int:
        return self._current_identity().dimensions

    @property
    def preprocessing_hash(self) -> str:
        return self._current_identity().preprocessing_hash

    def close(self) -> None:
        self._client.close()

    def load(self) -> None:
        """Wait until the document service is ready and runs the configured model.

        Only the worker calls this, and the worker only sends documents.
        """
        deadline = time.monotonic() + self._load_timeout
        while True:
            try:
                self.check(self._document_url, timeout=self._query_timeout)
                return
            except (ServiceModelMismatch, ServiceTokenRejected):
                raise  # a configuration error: waiting does not fix it
            except EmbeddingUnavailable:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(self._poll_seconds)

    def documents_available(self) -> bool:
        """Whether the document service can take work now (the worker asks before claiming).

        The worker asks about once a second, so only changes are logged: one line when claiming
        stops (and another if the reason changes), one when it resumes.
        """
        try:
            self.check(self._document_url, timeout=self._query_timeout, log_failure=False)
        except EmbeddingUnavailable as exc:
            reason = str(exc)  # a status code or an exception type, never request or response text
            if reason != self._unavailable_reason:
                misconfigured = isinstance(exc, ServiceModelMismatch | ServiceTokenRejected)
                level = logging.ERROR if misconfigured else logging.WARNING
                logger.log(level, "no jobs are claimed: %s", reason)
                self._unavailable_reason = reason
            return False
        if self._unavailable_reason is not None:
            logger.info("embedding service is usable again; claiming jobs")
            self._unavailable_reason = None
        return True

    def check(self, url: str | None = None, *, timeout: float, log_failure: bool = True) -> None:
        """One identity round trip. Raises :class:`EmbeddingUnavailable` when not usable."""
        body = self._send(
            "GET", url or self._query_url, IDENTITY_PATH, None, timeout, log_failure=log_failure
        )
        self._identity = self._parse_identity(body, log_failure=log_failure)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        # Normalizing here as well (it is idempotent) keeps long runs of whitespace, common in
        # extracted text, under the service's size limits.
        texts = [normalize_embedding_text(text) for text in texts]
        for start in range(0, len(texts), MAX_TEXTS_PER_REQUEST):
            batch = texts[start : start + MAX_TEXTS_PER_REQUEST]
            body = self._send(
                "POST",
                self._document_url,
                DOCUMENTS_PATH,
                {"texts": batch},
                self._request_timeout,
            )
            vectors.extend(self._vectors(body, len(batch)))
        return vectors

    def embed_query(self, query: str) -> list[float]:
        body = self._send(
            "POST",
            self._query_url,
            QUERY_PATH,
            {"text": normalize_embedding_text(query)},
            self._query_timeout,
        )
        return self._vectors(body, 1)[0]

    def _current_identity(self) -> ServiceIdentity:
        if self._identity is None:
            self.check(timeout=self._query_timeout)
        assert self._identity is not None  # check() sets it or raises
        return self._identity

    def _send(
        self,
        method: str,
        base_url: str,
        path: str,
        payload: Mapping[str, Any] | None,
        timeout: float,
        *,
        log_failure: bool = True,
    ) -> Mapping[str, Any]:
        try:
            response = self._client.request(method, base_url + path, json=payload, timeout=timeout)
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise EmbeddingUnavailable(f"embedding service failed: {type(exc).__name__}") from None
        if not isinstance(body, dict):
            raise EmbeddingUnavailable("embedding service returned an unexpected body")
        if response.status_code == 200:
            return body
        if response.status_code == 422:
            raise EmbeddingInputError("embedding service rejected the input")
        if response.status_code == 502 and body.get("code") == OUTPUT_INVALID_CODE:
            raise EmbeddingError("embedding service produced invalid vectors")
        if log_failure:
            logger.warning("embedding service returned status=%s", response.status_code)
        if response.status_code == 401:
            raise ServiceTokenRejected("embedding service returned 401")
        raise EmbeddingUnavailable(f"embedding service returned {response.status_code}")

    def _parse_identity(
        self, body: Mapping[str, Any], *, log_failure: bool = True
    ) -> ServiceIdentity:
        try:
            identity = ServiceIdentity(
                backend=str(body["backend"]),
                model_id=str(body["model_id"]),
                model_revision=str(body["model_revision"]),
                dimensions=int(body["dimensions"]),
                preprocessing_hash=str(body["preprocessing_hash"]),
            )
        except (KeyError, TypeError, ValueError):
            raise EmbeddingUnavailable("embedding service returned no identity") from None
        if identity.backend == "fake" and not self._allow_fake:
            if log_failure:
                logger.error("embedding service runs the fake backend")
            raise ServiceModelMismatch("embedding service runs the fake backend")
        if (identity.model_id, identity.model_revision) != self._expected:
            if log_failure:
                logger.error("embedding service runs another model than the configured one")
            raise ServiceModelMismatch("embedding service model differs from the configuration")
        if identity.dimensions != EMBEDDING_DIMENSIONS:  # the vector column is fixed
            raise ServiceModelMismatch("embedding service dimensions differ from the database")
        return identity

    def _vectors(self, body: Mapping[str, Any], count: int) -> list[list[float]]:
        reported = body.get("identity")
        if not isinstance(reported, dict):
            raise EmbeddingUnavailable("embedding service returned no identity")
        identity = self._parse_identity(reported)
        previous, self._identity = self._identity, identity
        if previous is not None and previous != identity:
            raise EmbeddingUnavailable("embedding service identity changed; retry")
        return validate_vectors(body.get("vectors"), expected_count=count)


def http_provider_from_settings(settings: Settings) -> HttpEmbeddingProvider:
    """Build the client from configuration. Does no I/O."""
    url = settings.embedding_service_url
    if not url:
        raise ValueError("DKMS_EMBEDDING_SERVICE_URL is not set")
    token = settings.embedding_service_token
    return HttpEmbeddingProvider(
        query_url=url,
        document_url=settings.embedding_service_document_url or url,
        token=None if token is None else token.get_secret_value(),
        model_id=settings.embedding_model_id,
        model_revision=settings.embedding_model_revision,
        query_timeout_seconds=settings.embedding_query_timeout_seconds,
        request_timeout_seconds=settings.embedding_request_timeout_seconds,
        load_timeout_seconds=settings.embedding_load_timeout_seconds,
        allow_fake=settings.environment == "test",
    )
