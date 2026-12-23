"""Embedder service and its HTTP client (ADR 019), in process: no network, no weights."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator, Sequence
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.adapters.embeddings.http import (
    HttpEmbeddingProvider,
    ServiceModelMismatch,
    ServiceTokenRejected,
)
from dkms.config import (
    EMBEDDING_MODEL_ID,
    EMBEDDING_MODEL_REVISION,
    EmbedderSettings,
    Settings,
)
from dkms.embedder.app import _ModelSlot, create_app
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
        _wait_until_ready(client)
        yield client


def _wait_until_ready(client: TestClient) -> None:
    deadline = time.monotonic() + 10
    while client.get("/health/ready").status_code != 200:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _provider(
    service: TestClient,
    *,
    token: str | None = TOKEN,
    revision: str = EMBEDDING_MODEL_REVISION,
    query_url: str = "http://embedder",
    allow_fake: bool = True,
) -> HttpEmbeddingProvider:
    def forward(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "embedder"
        response = service.request(
            request.method,
            request.url.path,
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(response.status_code, content=response.content)

    return HttpEmbeddingProvider(
        query_url=query_url,
        document_url="http://embedder",
        token=token,
        model_id=EMBEDDING_MODEL_ID,
        model_revision=revision,
        query_timeout_seconds=5,
        request_timeout_seconds=5,
        load_timeout_seconds=0.05,
        transport=httpx.MockTransport(forward),
        poll_seconds=0.01,
        allow_fake=allow_fake,
    )


def test_vectors_through_the_service_equal_the_backend(service: TestClient) -> None:
    provider = _provider(service)
    direct = FakeEmbeddingProvider(_settings())
    texts = [f"texto {index}" for index in range(70)]  # more than one request

    assert provider.embed_documents(texts) == direct.embed_documents(texts)
    assert provider.embed_query("cerca") == direct.embed_query("cerca")
    assert provider.preprocessing_hash == direct.preprocessing_hash
    assert provider.embed_documents([]) == []


@pytest.mark.parametrize(("size", "batches"), [(None, [1] * 10), (4, [4, 4, 2])])
def test_documents_reach_the_model_in_the_configured_batches(
    size: int | None, batches: list[int]
) -> None:
    backend = Backend()
    overrides = {} if size is None else {"embedder_document_batch_size": size}
    with TestClient(create_app(_settings(**overrides), backend=backend)) as client:
        _wait_until_ready(client)
        _provider(client).embed_documents([f"t{index}" for index in range(10)])

    assert backend.batches == batches


def test_identity_is_read_without_a_second_request(service: TestClient) -> None:
    provider = _provider(service)
    provider.embed_query("cerca")
    provider.close()  # any further request would fail

    assert provider.model_id == EMBEDDING_MODEL_ID


@pytest.mark.parametrize("token", [None, "wrong"])
def test_a_missing_or_wrong_token_is_refused(service: TestClient, token: str | None) -> None:
    with pytest.raises(EmbeddingUnavailable):
        _provider(service, token=token).embed_query("cerca")


def test_a_wrong_token_fails_the_worker_startup_without_waiting(
    service: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_wait(seconds: float) -> None:
        raise AssertionError("a rejected token must not be polled")

    provider = _provider(service, token="wrong")
    monkeypatch.setattr(time, "sleep", no_wait)

    with pytest.raises(ServiceTokenRejected):
        provider.load()


def test_the_worker_logs_once_when_claiming_stops_and_resumes(
    service: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    identity = service.get("/v1/identity", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    answers = iter((200, 503, 503, 401, 401, 200, 200, 503))

    def respond(request: httpx.Request) -> httpx.Response:
        status = next(answers)
        return httpx.Response(status, json=identity if status == 200 else {})

    provider = HttpEmbeddingProvider(
        query_url="http://embedder",
        document_url="http://embedder",
        token=TOKEN,
        model_id=EMBEDDING_MODEL_ID,
        model_revision=EMBEDDING_MODEL_REVISION,
        query_timeout_seconds=5,
        request_timeout_seconds=5,
        load_timeout_seconds=0.05,
        transport=httpx.MockTransport(respond),
        allow_fake=True,
    )
    caplog.set_level(logging.INFO, logger="dkms.embeddings.http")

    seen = [provider.documents_available() for _ in range(8)]

    assert seen == [True, False, False, False, False, True, True, False]
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "no jobs are claimed: embedding service returned 503"),
        ("ERROR", "no jobs are claimed: embedding service returned 401"),
        ("INFO", "embedding service is usable again; claiming jobs"),
        ("WARNING", "no jobs are claimed: embedding service returned 503"),
    ]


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


def test_a_waiting_query_goes_before_waiting_document_batches() -> None:
    slot = _ModelSlot()
    order: list[str] = []
    release = threading.Event()

    def hold() -> None:
        with slot.document():
            release.wait(5)

    def document() -> None:
        with slot.document():
            order.append("document")

    def query() -> None:
        with slot.query(timeout=5):
            order.append("query")

    def start(target: Any) -> threading.Thread:
        thread = threading.Thread(target=target)
        thread.start()
        time.sleep(0.05)  # let it reach its wait
        return thread

    threads = [start(hold), start(document), start(document), start(query)]
    release.set()
    for thread in threads:
        thread.join(5)

    assert order == ["query", "document", "document"]


def test_a_stream_of_queries_does_not_starve_a_document_batch() -> None:
    slot = _ModelSlot(max_query_run=2)
    stop = threading.Event()
    done = threading.Event()

    def queries() -> None:
        while not stop.is_set():
            with slot.query(timeout=5):
                time.sleep(0.01)

    def document() -> None:
        with slot.document():
            done.set()

    threads = [threading.Thread(target=queries) for _ in range(3)]
    threads.append(threading.Thread(target=document))
    for thread in threads:
        thread.start()
    assert done.wait(2)
    stop.set()
    for thread in threads:
        thread.join(5)


def test_long_waiting_batches_do_not_outrank_a_new_query() -> None:
    slot = _ModelSlot(max_query_run=1)
    order: list[str] = []
    stop = threading.Event()

    def documents() -> None:
        while not stop.is_set():
            with slot.document():
                order.append("document")
                time.sleep(0.05)

    threads = [threading.Thread(target=documents) for _ in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)  # every client has now waited behind several batches
    before = len(order)
    with slot.query(timeout=1):
        passed = len(order) - before
    stop.set()
    for thread in threads:
        thread.join(5)

    assert passed <= 1  # only the batch that was already running


def test_a_query_gives_up_when_the_model_stays_busy() -> None:
    slot = _ModelSlot()
    with slot.document(), pytest.raises(EmbeddingUnavailable), slot.query(timeout=0.01):
        pass


def test_a_failed_load_reports_to_the_supervisor() -> None:
    class Broken(Backend):
        def load(self) -> None:
            raise RuntimeError("no weights")

    failed = threading.Event()
    app = create_app(_settings(), backend=Broken(), on_load_failure=failed.set)
    with TestClient(app) as client:
        assert failed.wait(5)
        assert client.get("/health/ready").status_code == 503


def test_the_fake_backend_is_refused_outside_test(service: TestClient) -> None:
    provider = _provider(service, allow_fake=False)

    with pytest.raises(ServiceModelMismatch):
        provider.embed_query("cerca")


def test_long_whitespace_runs_stay_under_the_limits(service: TestClient) -> None:
    provider = _provider(service)

    assert provider.embed_documents(["a" + " " * 2_000_000 + "b"]) == provider.embed_documents(
        ["a b"]
    )


def test_the_worker_only_needs_the_document_service(service: TestClient) -> None:
    provider = _provider(service, query_url="http://nowhere.invalid")

    provider.load()
    assert provider.documents_available()


def test_a_chunked_body_is_refused(service: TestClient) -> None:
    response = service.post(
        "/v1/embeddings/query",
        content=iter([b'{"text": "a"}']),
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Length": "10",
            "Transfer-Encoding": "chunked",
        },
    )

    assert response.status_code == 411


def test_a_blank_token_is_refused() -> None:
    with pytest.raises(ValueError, match="blank"):
        _settings(embedding_service_token=" ")


def test_the_embedder_needs_no_audit_key_in_production() -> None:
    settings = EmbedderSettings(
        _env_file=None, environment="production", embedding_service_token=TOKEN
    )

    assert settings.audit_hash_key is None
