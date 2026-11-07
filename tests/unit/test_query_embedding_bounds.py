"""Bounded query embedding (review-fix group 2): in-flight limit, fast 503, timeout relation.

Unit tests only: no database, no network, no model weights. The provider is a blocking double.
A blocked provider call keeps its slot after the requester times out, so these tests cover the
case that used to create one new thread per request.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, cast

import pytest
from pydantic import SecretStr

from dkms.api.services import _build_search_service
from dkms.application.search_service import (
    DEFAULT_EMBEDDING_TIMEOUT_SECONDS,
    DEFAULT_PROVIDER_QUERY_TIMEOUT_SECONDS,
    EMBEDDING_TIMEOUT_MARGIN_SECONDS,
    SearchService,
    service_embedding_timeout,
)
from dkms.config import Settings
from dkms.domain.identity import IdentityContext
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.embeddings import EmbeddingUnavailable

pytestmark = [pytest.mark.security]


def _unit(dim: int = 1024) -> list[float]:
    value = 1.0 / (dim**0.5)
    return [value] * dim


def _identity() -> IdentityContext:
    return IdentityContext(tenant_id="t", user_id="u", roles=frozenset(), request_id="r")


def _command(mode: str) -> SearchCommand:
    return SearchCommand(
        query="q",
        mode=mode,  # type: ignore[arg-type]
        filters=SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=10,
    )


class _BlockingProvider:
    """Blocks every call on ``release`` (or returns a unit vector once released)."""

    model_id = "m"
    model_revision = "r"
    dimensions = 1024
    preprocessing_hash = "0" * 64

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0
        self._count_lock = threading.Lock()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        raise AssertionError("query path must not embed documents")

    def embed_query(self, query: str) -> list[float]:
        with self._count_lock:
            self.calls += 1
        self.release.wait(timeout=30)
        return _unit()


class _SentinelSessionFactory:
    """Reaching the database stage raises this, proving the request got past embedding."""

    class Reached(Exception):
        pass

    def begin(self) -> Any:
        raise self.Reached()


def _run_in_thread(target: Callable[[], object]) -> threading.Thread:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.005)


def test_third_concurrent_request_fails_fast_when_two_slots_are_busy() -> None:
    provider = _BlockingProvider()
    service = SearchService(
        cast(Any, _SentinelSessionFactory()),
        embedder=provider,
        embedding_timeout_seconds=30.0,
        embedding_max_inflight=2,
    )
    errors: list[BaseException] = []

    def blocked_request() -> None:
        # Once released, a blocked request reaches the (sentinel) database stage: that is success.
        try:
            service.search(_identity(), _command("semantic"))
        except _SentinelSessionFactory.Reached:
            return
        except BaseException as exc:
            errors.append(exc)

    first = _run_in_thread(blocked_request)
    second = _run_in_thread(blocked_request)
    _wait_for(lambda: provider.calls == 2 and service.embedding_inflight == 2)

    started = time.monotonic()
    with pytest.raises(EmbeddingUnavailable):
        service.search(_identity(), _command("hybrid"))
    assert time.monotonic() - started < 1.0  # immediate, not a wait for the timeout
    assert provider.calls == 2  # the third request started no provider work
    assert service.embedding_inflight == 2

    provider.release.set()
    first.join(5)
    second.join(5)
    assert errors == []
    assert service.embedding_inflight == 0


def test_repeated_timeouts_do_not_grow_live_threads_beyond_the_bound() -> None:
    provider = _BlockingProvider()
    max_inflight = 2
    service = SearchService(
        cast(Any, None),
        embedder=provider,
        embedding_timeout_seconds=0.05,
        embedding_max_inflight=max_inflight,
    )
    threads_before = threading.active_count()
    try:
        for _ in range(20):
            with pytest.raises(EmbeddingUnavailable):
                service.search(_identity(), _command("semantic"))
        # Only the first `max_inflight` requests reached the provider; the rest failed fast.
        assert provider.calls == max_inflight
        assert service.embedding_inflight == max_inflight
        assert threading.active_count() - threads_before <= max_inflight
    finally:
        provider.release.set()
    _wait_for(lambda: service.embedding_inflight == 0)


def test_slots_free_after_the_blocked_provider_returns_and_a_new_request_succeeds() -> None:
    provider = _BlockingProvider()
    service = SearchService(
        cast(Any, None),
        embedder=provider,
        embedding_timeout_seconds=0.05,
        embedding_max_inflight=1,
    )
    with pytest.raises(EmbeddingUnavailable):
        service._query_vector_for(_command("semantic"))  # times out; the call keeps its slot
    assert service.embedding_inflight == 1
    with pytest.raises(EmbeddingUnavailable):
        service._query_vector_for(_command("semantic"))  # busy, fails fast
    assert provider.calls == 1

    provider.release.set()
    _wait_for(lambda: service.embedding_inflight == 0)

    vector = service._query_vector_for(_command("semantic"))
    assert vector is not None and len(vector) == 1024
    assert service.embedding_inflight == 0


def test_keyword_search_is_unaffected_while_every_embedding_slot_is_busy() -> None:
    provider = _BlockingProvider()
    service = SearchService(
        cast(Any, _SentinelSessionFactory()),
        embedder=provider,
        embedding_timeout_seconds=30.0,
        embedding_max_inflight=1,
    )
    blocked = _run_in_thread(lambda: service._query_vector_for(_command("semantic")))
    _wait_for(lambda: service.embedding_inflight == 1)

    # Keyword never touches the pool or the provider: it reaches the database stage directly.
    with pytest.raises(_SentinelSessionFactory.Reached):
        service.search(_identity(), _command("keyword"))
    assert provider.calls == 1
    assert service.embedding_inflight == 1

    provider.release.set()
    blocked.join(5)


def test_derived_service_timeout_is_greater_than_provider_timeout() -> None:
    for provider_timeout in (0.5, 1.0, 10.0, 300.0):
        derived = service_embedding_timeout(provider_timeout)
        assert derived > provider_timeout
        assert derived - provider_timeout == pytest.approx(EMBEDDING_TIMEOUT_MARGIN_SECONDS)
    assert DEFAULT_EMBEDDING_TIMEOUT_SECONDS > DEFAULT_PROVIDER_QUERY_TIMEOUT_SECONDS
    with pytest.raises(ValueError):
        service_embedding_timeout(0)


def test_search_service_built_from_settings_waits_longer_than_the_provider() -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql+psycopg://u:p@h/d"),
        embedding_backend="fake",
        embedding_query_timeout_seconds=3.0,
        embedding_query_max_inflight=4,
    )

    class _Backend:
        session_factory = None

    service = _build_search_service(settings, lambda: cast(Any, _Backend()))
    assert isinstance(service, SearchService)
    assert service.embedding_timeout_seconds > settings.embedding_query_timeout_seconds
    assert service.embedding_timeout_seconds == pytest.approx(
        3.0 + EMBEDDING_TIMEOUT_MARGIN_SECONDS
    )


def test_max_inflight_must_be_at_least_one() -> None:
    with pytest.raises(ValueError):
        SearchService(cast(Any, None), embedder=None, embedding_max_inflight=0)
    with pytest.raises(ValueError):
        Settings(_env_file=None, embedding_query_max_inflight=0)
    assert Settings(_env_file=None).embedding_query_max_inflight == 2
