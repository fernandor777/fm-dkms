"""ServiceContainer ownership of the shared upload backend (MVP-013 review fixes).

No connection is ever made: the engine is a counting stand-in and the S3 client is lazy.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

import dkms.adapters.db.session as session_module
from dkms.api.services import ServiceContainer
from dkms.application import version_service as version_module
from dkms.config import Settings


class _Engine:
    """Stand-in engine: counts dispose calls and never connects."""

    def __init__(self) -> None:
        self.disposed = 0

    def dispose(self) -> None:
        self.disposed += 1


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "database_url": SecretStr("postgresql+psycopg://u:p@127.0.0.1:1/dkms"),
        "s3_endpoint_url": "http://127.0.0.1:9",
        "s3_bucket": "dkms-unit",
        "s3_access_key_id": SecretStr("unit-key"),
        "s3_secret_access_key": SecretStr("unit-secret"),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def engines(monkeypatch: pytest.MonkeyPatch) -> list[_Engine]:
    """Every ``build_engine`` call returns a new counting engine; the list records them."""
    built: list[_Engine] = []

    def build(settings: Settings) -> _Engine:
        engine = _Engine()
        built.append(engine)
        return engine

    monkeypatch.setattr(session_module, "build_engine", build)
    return built


def test_documents_and_versions_share_one_engine_per_container(engines: list[_Engine]) -> None:
    container = ServiceContainer(_settings())
    documents = container.documents()
    versions = container.versions()

    assert len(engines) == 1, "one engine serves both services"
    assert documents is not versions


def test_two_containers_with_the_same_settings_do_not_share_pools(engines: list[_Engine]) -> None:
    settings = _settings()
    first, second = ServiceContainer(settings), ServiceContainer(settings)
    first.documents()
    second.documents()

    assert len(engines) == 2
    first.close()
    assert engines[0].disposed == 1
    assert engines[1].disposed == 0, "closing one container must not dispose the other's pool"


def test_failed_versions_construction_after_documents_keeps_the_engine_open(
    engines: list[_Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    container = ServiceContainer(_settings())
    documents = container.documents()

    def boom(self: object, *args: object, **kwargs: object) -> None:
        raise RuntimeError("version service construction failed")

    with monkeypatch.context() as patch:
        patch.setattr(version_module.VersionService, "__init__", boom)
        with pytest.raises(RuntimeError, match="version service construction failed"):
            container.versions()

    assert engines[0].disposed == 0, "a service already uses this engine"
    assert container.documents() is documents, "documents() stays usable"


def test_failed_first_construction_disposes_the_engine_it_built(
    engines: list[_Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    container = ServiceContainer(_settings())

    def boom(self: object, *args: object, **kwargs: object) -> None:
        raise RuntimeError("version service construction failed")

    with monkeypatch.context() as patch:
        patch.setattr(version_module.VersionService, "__init__", boom)
        with pytest.raises(RuntimeError):
            container.versions()

    assert engines[0].disposed == 1, "no service was built from the engine: it is released"


def test_close_disposes_the_engine_and_is_idempotent(engines: list[_Engine]) -> None:
    container = ServiceContainer(_settings())
    container.documents()
    container.close()
    container.close()

    assert engines[0].disposed == 1


def test_close_without_any_built_backend_does_nothing(engines: list[_Engine]) -> None:
    ServiceContainer(_settings()).close()
    assert engines == []


def test_application_shutdown_closes_the_container(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from dkms.main import create_app

    settings = _settings()
    container = ServiceContainer(settings)
    closed: list[str] = []
    monkeypatch.setattr(container, "close", lambda: closed.append("closed"))

    with TestClient(create_app(settings, services=container)):
        assert closed == [], "nothing is closed while the application runs"
    assert closed == ["closed"]
