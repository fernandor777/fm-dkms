"""MVP-027 wiring: the search route with a fake searcher (no DB, no S3, no model weights).

Checks HTTP behavior only: request validation (422) before any service call, the 200 body shape
(results, next_cursor null, index note, plain snippet <=600 characters, the two content links), the
uniform 404 for ScopeNotFound, the 503 for embedding failures with no detail leak, the empty 200,
and that query text is not logged. The fake searcher is a test double, not a retrieval result.
Real SQL, scope, hydration and citations are covered by tests/integration/test_api_search.py.
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from dkms.adapters.db.scope import ScopeNotFound
from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.api.services import ServiceContainer, build_query_embedder
from dkms.application.search_service import CitedChunk, SearchService
from dkms.config import Settings
from dkms.domain.currency import CurrencyBlock, NewerVersionStatus, ValidityStatus
from dkms.domain.search import ScoreType, SearchCommand
from dkms.main import create_app
from dkms.ports.embeddings import EmbeddingInputError, EmbeddingUnavailable, ProfileMismatchError

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
QUERY = "SECRET_QUERY_TEXT_4242 requisitos"


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "environment": "test",
        "database_url": SecretStr("postgresql+psycopg://u:p@h/d"),
    }
    base.update(overrides)
    return Settings(**base)


class FakeSearcher:
    """Test double. ``items`` are returned as given; ``error`` is raised instead."""

    def __init__(self) -> None:
        self.calls: list[SearchCommand] = []
        self.items: list[CitedChunk] = []
        self.error: Exception | None = None

    def search_cited(self, identity: Any, command: SearchCommand) -> list[CitedChunk]:
        self.calls.append(command)
        if self.error is not None:
            raise self.error
        return list(self.items)


def _item(**overrides: Any) -> CitedChunk:
    document_id = uuid4()
    version_id = uuid4()
    values: dict[str, Any] = {
        "rank": 1,
        "score_type": ScoreType.RRF,
        "score": 0.0325,
        "chunk_id": uuid4(),
        "document_id": document_id,
        "version_id": version_id,
        "version_number": 2,
        "extraction_id": uuid4(),
        "title": "Building permit procedure",
        "content": "Requisitos para cercas. " * 80,
        "page_start": None,
        "page_end": None,
        "section_path": ("Capitulo 1", "Seccion 2"),
        "source_locator": {"kind": "text", "char_start": 0, "char_end": 24},
        "currency": CurrencyBlock(
            is_latest_version=True,
            current_version_number=2,
            newer_version_status=None,
            valid_from=None,
            valid_to=None,
            validity_status=ValidityStatus.UNKNOWN,
        ),
    }
    values.update(overrides)
    return CitedChunk(**values)


def _client(searcher: FakeSearcher | None) -> TestClient:
    settings = _settings()
    services = ServiceContainer(settings, search_service=searcher)  # type: ignore[arg-type]
    return TestClient(create_app(settings, services=services), raise_server_exceptions=False)


def _post(client: TestClient, body: Any, headers: dict[str, str] | None = None) -> Any:
    return client.post(
        "/v1/knowledge/search", json=body, headers=HEADERS if headers is None else headers
    )


def test_defaults_and_success_shape() -> None:
    searcher = FakeSearcher()
    item = _item()
    searcher.items = [item]
    response = _post(_client(searcher), {"query": "requisitos"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "query",
        "mode",
        "as_of",
        "results",
        "next_cursor",
        "stale_result_count",
        "index_note",
    }
    assert body["stale_result_count"] == 0
    assert body["mode"] == "hybrid"
    assert body["next_cursor"] is None
    assert "not exhaustive" in body["index_note"]
    command = searcher.calls[0]
    assert command.mode == "hybrid" and command.limit == 10 and command.version_scope == "published"
    result = body["results"][0]
    assert result["version_id"] == str(item.version_id)
    assert result["version_number"] == 2
    assert result["score_type"] == "rrf"
    assert result["page_start"] is None and result["page_end"] is None
    assert result["section_path"] == ["Capitulo 1", "Seccion 2"]
    assert result["source"] == {
        "document_url": f"/v1/documents/{item.document_id}",
        "version_content_url": (
            f"/v1/documents/{item.document_id}/versions/{item.version_id}/content"
        ),
    }
    assert len(result["snippet"]) <= 600
    assert result["snippet"] == item.content[:600]
    # S11-015b: a latest hit has no newer_version_status key at all (omitted, not null).
    assert result["currency"] == {
        "is_latest_version": True,
        "current_version_number": 2,
        "valid_from": None,
        "valid_to": None,
        "validity_status": "UNKNOWN",
    }


def test_non_latest_hit_carries_newer_status_and_is_counted_as_stale() -> None:
    searcher = FakeSearcher()
    latest = _item()
    older = _item(
        currency=CurrencyBlock(
            is_latest_version=False,
            current_version_number=3,
            newer_version_status=NewerVersionStatus.PROCESSING,
            valid_from=date(2024, 3, 1),
            valid_to=None,
            validity_status=ValidityStatus.IN_FORCE,
        ),
        version_number=1,
    )
    searcher.items = [latest, older]
    body = _post(_client(searcher), {"query": "requisitos"}).json()
    assert body["stale_result_count"] == 1
    assert body["results"][0]["currency"]["is_latest_version"] is True
    assert "newer_version_status" not in body["results"][0]["currency"]
    assert body["results"][1]["currency"] == {
        "is_latest_version": False,
        "current_version_number": 3,
        "newer_version_status": "PROCESSING",
        "valid_from": "2024-03-01",
        "valid_to": None,
        "validity_status": "IN_FORCE",
    }


def test_snippet_is_plain_text_and_capped_by_unicode_characters() -> None:
    searcher = FakeSearcher()
    searcher.items = [_item(content="<b>no</b> markup " + "ñ" * 1000)]
    body = _post(_client(searcher), {"query": "x", "mode": "keyword"}).json()
    snippet = body["results"][0]["snippet"]
    assert len(snippet) == 600
    assert snippet.startswith("<b>no</b> markup")  # kept as text, never rendered


def test_empty_result_is_200_with_empty_list() -> None:
    response = _post(_client(FakeSearcher()), {"query": "nada", "mode": "keyword"})
    assert response.status_code == 200
    assert response.json()["results"] == []
    assert response.json()["next_cursor"] is None


@pytest.mark.parametrize(
    "body",
    [
        {"query": "q", "filters": {"collection_ids": []}},
        {"query": "q", "filters": {"version_ids": [str(uuid4())]}},
        {"query": "q", "version_scope": "explicit"},
        {"query": "q", "filters": {"reference_type": "PERMIT"}},
        {"query": "q", "limit": 51},
        {"query": "q", "limit": 0},
        {"query": "q", "mode": "fuzzy"},
        {"query": ""},
        {"query": "q", "tenant_id": "other"},
        {"query": "q", "filters": {"collection_ids": [str(uuid4()), str(uuid4())]}, "x": 1},
    ],
)
def test_invalid_request_is_422_before_any_service_call(body: dict[str, Any]) -> None:
    searcher = FakeSearcher()
    response = _post(_client(searcher), body)
    assert response.status_code == 422, response.text
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert searcher.calls == []


def test_missing_identity_is_401_without_service_call() -> None:
    searcher = FakeSearcher()
    response = _post(_client(searcher), {"query": "q"}, headers={})
    assert response.status_code == 401
    assert searcher.calls == []


def test_scope_not_found_is_uniform_404_without_ids() -> None:
    searcher = FakeSearcher()
    searcher.error = ScopeNotFound()
    collection = str(uuid4())
    response = _post(
        _client(searcher),
        {"query": "q", "filters": {"collection_ids": [collection]}},
    )
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["detail"] == "Search scope not found."
    assert collection not in response.text
    assert "tenant-a" not in response.text


@pytest.mark.parametrize(
    "error",
    [EmbeddingUnavailable("model path /srv/models/bge secret"), ProfileMismatchError("x")],
)
def test_embedding_failure_is_sanitized_503(error: Exception) -> None:
    searcher = FakeSearcher()
    searcher.error = error
    response = _post(_client(searcher), {"query": "q", "mode": "semantic"})
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "EMBEDDING_UNAVAILABLE"
    assert "/srv" not in response.text and "secret" not in response.text
    assert "Traceback" not in response.text


def test_query_text_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    searcher = FakeSearcher()
    searcher.error = EmbeddingUnavailable("unavailable")
    caplog.set_level(logging.DEBUG)
    _post(_client(searcher), {"query": QUERY, "mode": "hybrid"})
    assert QUERY not in caplog.text
    for record in caplog.records:
        assert QUERY not in record.getMessage()


def test_unconfigured_service_is_sanitized_500() -> None:
    settings = _settings()
    services = ServiceContainer(settings)  # no search service and no storage configuration
    client = TestClient(create_app(settings, services=services), raise_server_exceptions=False)
    response = _post(client, {"query": "q", "mode": "keyword"})
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"


def test_fake_backend_builds_labelled_fake_query_embedder() -> None:
    provider = build_query_embedder(_settings(embedding_backend="fake"))
    assert isinstance(provider, FakeEmbeddingProvider)


def test_missing_model_manifest_means_no_query_embedder(tmp_path: Path) -> None:
    settings = _settings(embedding_manifest_path=tmp_path / "absent.json")
    assert build_query_embedder(settings) is None


def test_production_never_gets_the_fake_query_embedder() -> None:
    settings = _settings(
        environment="production",
        embedding_backend="bge_m3",
        audit_hash_key="test-audit-hash-key-0123456789abcdef-x",
    )
    assert not isinstance(build_query_embedder(settings), FakeEmbeddingProvider)


class _ProviderDouble:
    """Query provider double: returns ``vector`` or raises ``error``. Never reached in keyword."""

    model_id = "m"
    model_revision = "r"
    dimensions = 1024
    preprocessing_hash = "0" * 64

    def __init__(
        self, *, vector: list[float] | None = None, error: Exception | None = None
    ) -> None:
        self._vector = vector
        self._error = error

    def embed_documents(self, texts: Any) -> list[list[float]]:
        raise AssertionError("query path must not embed documents")

    def embed_query(self, query: str) -> list[float]:
        if self._error is not None:
            raise self._error
        return cast(list[float], self._vector)


def _client_with_provider(provider: _ProviderDouble) -> TestClient:
    # Real SearchService: semantic/hybrid fail in the embedding step, before any DB session is used.
    service = SearchService(cast(Any, None), embedder=provider)
    settings = _settings()
    services = ServiceContainer(settings, search_service=service)  # type: ignore[arg-type]
    return TestClient(create_app(settings, services=services), raise_server_exceptions=False)


def test_invalid_query_vector_is_503_embedding_unavailable() -> None:
    client = _client_with_provider(_ProviderDouble(vector=[1.0, 0.0]))
    response = _post(client, {"query": QUERY, "mode": "semantic"})
    assert response.status_code == 503, response.text
    assert response.json()["code"] == "EMBEDDING_UNAVAILABLE"
    assert QUERY not in response.text


def test_non_embedding_provider_exception_is_sanitized_503() -> None:
    client = _client_with_provider(_ProviderDouble(error=RuntimeError("boom /secret/path")))
    response = _post(client, {"query": QUERY, "mode": "hybrid"})
    assert response.status_code == 503, response.text
    body = response.json()
    assert body["code"] == "EMBEDDING_UNAVAILABLE"
    assert body["detail"] == (
        "Query embedding is unavailable. Use mode=keyword, which does not need it."
    )
    assert "boom" not in response.text
    assert "/secret/path" not in response.text
    assert QUERY not in response.text


def test_embedding_input_error_is_422_validation_error_with_fixed_detail() -> None:
    client = _client_with_provider(_ProviderDouble(error=EmbeddingInputError("input 0 is empty")))
    response = _post(client, {"query": QUERY, "mode": "semantic"})
    assert response.status_code == 422, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["detail"] == "Query text cannot be embedded. Send a non-empty query."
    assert "input 0" not in response.text
    assert QUERY not in response.text
