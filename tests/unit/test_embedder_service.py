"""Embedder service and its HTTP client (ADR 019), in process: no network, no weights."""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.adapters.embeddings.http import HttpEmbeddingProvider, ServiceModelMismatch
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.embedder.app import create_app
from dkms.embedder.backends import build_backend
from dkms.ports.embeddings import EmbeddingError, EmbeddingInputError, EmbeddingUnavailable

TOKEN = "unit-test-token"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "embedder_backend": "fake",
        "embedding_service_token": TOKEN,
    }
    return Settings(_env_file=None, **(values | overrides))


class Backend(FakeEmbeddingProvider):
    """The fake backend, recording document batches and failing on request."""

    def __init__(self) -> None:
        super().__init__(_settings())
        self.batches: list[int] = []
        self.failure: Exception | None = None
        self.output: list[float] | None = None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if self.failure is not None:
            raise self.failure
        self.batches.append(len(texts))
        return super().embed_documents(texts)

    def embed_query(self, query: str) -> list[float]:
        if self.failure is not None:
            raise self.failure
        return self.output if self.output is not None else super().embed_query(query)


@pytest.fixture
def backend() -> Backend:
    return Backend()


@pytest.fixture
def service(backend: Backend) -> Iterator[TestClient]:
    with TestClient(create_app(_settings(), backend=backend)) as client:
        deadline = time.monotonic() + 10
        while client.get("/health/ready").status_code != 200:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        yield client


def _provider(
    service: TestClient, *, token: str | None = TOKEN, revision: str = EMBEDDING_MODEL_REVISION
) -> HttpEmbeddingProvider:
    def forward(request: httpx.Request) -> httpx.Response:
        response = service.request(
            request.method,
            request.url.path,
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(response.status_code, content=response.content)

    return HttpEmbeddingProvider(
        query_url="http://embedder",
        document_url="http://embedder",
        token=token,
        model_id=EMBEDDING_MODEL_ID,
        model_revision=revision,
        query_timeout_seconds=5,
        request_timeout_seconds=5,
        load_timeout_seconds=0.05,
        transport=httpx.MockTransport(forward),
        poll_seconds=0.01,
    )


def test_vectors_through_the_service_equal_the_backend(service: TestClient) -> None:
    provider = _provider(service)
    direct = FakeEmbeddingProvider(_settings())
    texts = [f"texto {index}" for index in range(70)]  # more than one request

    assert provider.embed_documents(texts) == direct.embed_documents(texts)
    assert provider.embed_query("cerca") == direct.embed_query("cerca")
    assert provider.preprocessing_hash == direct.preprocessing_hash
    assert provider.embed_documents([]) == []


def test_documents_are_embedded_in_small_batches(service: TestClient, backend: Backend) -> None:
    _provider(service).embed_documents([f"t{index}" for index in range(10)])

    assert backend.batches == [4, 4, 2]


def test_identity_is_read_without_a_second_request(service: TestClient) -> None:
    provider = _provider(service)
    provider.embed_query("cerca")
    provider.close()  # any further request would fail

    assert provider.model_id == EMBEDDING_MODEL_ID


@pytest.mark.parametrize("token", [None, "wrong"])
def test_a_missing_or_wrong_token_is_refused(service: TestClient, token: str | None) -> None:
    with pytest.raises(EmbeddingUnavailable):
        _provider(service, token=token).embed_query("cerca")


def test_another_model_revision_is_refused(service: TestClient) -> None:
    with pytest.raises(ServiceModelMismatch):
        _provider(service, revision="other").load()


def test_blank_text_is_an_input_error(service: TestClient) -> None:
    with pytest.raises(EmbeddingInputError):
        _provider(service).embed_query("   ")


def test_invalid_input_is_not_echoed(service: TestClient) -> None:
    response = service.post(
        "/v1/embeddings/query",
        json={"text": "private words", "extra": 1},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    assert response.status_code == 422
    assert "private words" not in response.text


def test_a_backend_failure_is_unavailable(service: TestClient, backend: Backend) -> None:
    backend.failure = RuntimeError("out of memory")

    with pytest.raises(EmbeddingUnavailable):
        _provider(service).embed_documents(["cerca"])


def test_a_backend_with_wrong_vectors_is_rejected(service: TestClient, backend: Backend) -> None:
    backend.output = [1.0, 0.0]  # not 1024 dimensions

    with pytest.raises(EmbeddingError) as caught:
        _provider(service).embed_query("cerca")
    assert not isinstance(caught.value, EmbeddingUnavailable)


def test_an_unreachable_service_is_unavailable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    provider = HttpEmbeddingProvider(
        query_url="http://embedder",
        document_url="http://embedder",
        token=None,
        model_id=EMBEDDING_MODEL_ID,
        model_revision=EMBEDDING_MODEL_REVISION,
        query_timeout_seconds=1,
        request_timeout_seconds=1,
        load_timeout_seconds=0.05,
        transport=httpx.MockTransport(refuse),
        poll_seconds=0.01,
    )

    with pytest.raises(EmbeddingUnavailable):
        provider.load()
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_query("cerca")


def test_unknown_backend_names_the_known_ones() -> None:
    with pytest.raises(ValueError, match="bge_m3, fake"):
        build_backend(_settings(embedder_backend="nope"))


def test_production_needs_a_token() -> None:
    with pytest.raises(ValueError, match="TOKEN"):
        _settings(
            environment="production",
            embedder_backend="bge_m3",
            embedding_backend="http",
            embedding_service_url="http://embedder",
            embedding_service_token=None,
            audit_hash_key="k" * 32,
        )


def test_the_http_backend_needs_a_url() -> None:
    with pytest.raises(ValueError, match="SERVICE_URL"):
        _settings(embedding_backend="http")
