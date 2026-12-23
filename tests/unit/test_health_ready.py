"""MVP-028c readiness unit tests: result mapping, timeouts, disabled mode, no exception text.

Services are replaced by ``FakeServices`` on ``app.state`` (the route reads it per request), so no
database, bucket or model is touched. Blocking probes are released by Events, never by sleeps.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import dkms.adapters.embeddings.bge_m3 as bge_module
from dkms.api import services as services_module
from dkms.api.v1 import health
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.main import create_app
from dkms.model_artifacts.manifest import (
    ManifestFile,
    ModelIdentity,
    ModelManifest,
    dump_manifest,
)

SECRET_DSN = "postgresql+psycopg://dkms_runtime:hunter2@db-internal.example:5432/dkms"
SECRET_BUCKET = "cityhall-secret-bucket"


class FakeServices:
    """Stands in for ServiceContainer: each probe is a callable (default: healthy)."""

    def __init__(
        self,
        db: Callable[[], None] | None = None,
        storage: Callable[[], None] | None = None,
    ) -> None:
        self._db = db or (lambda: None)
        self._storage = storage or (lambda: None)

    def probe_database(self) -> None:
        self._db()

    def probe_storage(self) -> None:
        self._storage()


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "search_semantic_enabled": False,  # models check is disabled unless overridden
        "readiness_timeout_seconds": 1.0,
    }
    values.update(overrides)
    return Settings(**values)


def _app(services: FakeServices, settings: Settings | None = None) -> FastAPI:
    app = create_app(settings or _settings())
    app.state.services = services
    return app


def _ready(app: FastAPI) -> Any:
    return TestClient(app).get("/health/ready")


def _raise(message: str) -> Callable[[], None]:
    def probe() -> None:
        raise RuntimeError(message)

    return probe


# ----------------------------------------------------------------- settings


def test_new_settings_defaults_and_bounds() -> None:
    settings = _settings(search_semantic_enabled=True)
    assert settings.search_semantic_enabled is True
    assert settings.readiness_timeout_seconds == 1.0
    assert _settings().search_semantic_enabled is False
    assert Settings(_env_file=None).readiness_timeout_seconds == 2.0
    assert Settings(_env_file=None).search_semantic_enabled is True
    for bad in (0, -1, 30.5):
        with pytest.raises(ValueError):
            Settings(_env_file=None, readiness_timeout_seconds=bad)


def test_search_semantic_flag_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_SEARCH_SEMANTIC_ENABLED", "false")
    monkeypatch.setenv("DKMS_READINESS_TIMEOUT_SECONDS", "3.5")
    settings = Settings(_env_file=None)
    assert settings.search_semantic_enabled is False
    assert settings.readiness_timeout_seconds == 3.5


# ----------------------------------------------------------------- mapping


def test_all_checks_ok_returns_200_with_exact_body() -> None:
    response = _ready(_app(FakeServices()))
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"db": "ok", "storage": "ok", "models": "disabled"},
    }


def test_db_failure_is_unavailable_and_503() -> None:
    response = _ready(_app(FakeServices(db=_raise(SECRET_DSN))))
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"
    assert response.json()["checks"] == {
        "db": "unavailable",
        "storage": "ok",
        "models": "disabled",
    }


def test_storage_failure_is_unavailable_and_503() -> None:
    response = _ready(_app(FakeServices(storage=_raise(SECRET_BUCKET))))
    assert response.status_code == 503
    assert response.json()["checks"]["storage"] == "unavailable"
    assert response.json()["checks"]["db"] == "ok"


def test_no_exception_text_dsn_bucket_or_path_in_responses(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app(FakeServices(db=_raise(SECRET_DSN), storage=_raise(SECRET_BUCKET)))
    response = _ready(app)
    assert response.status_code == 503
    for forbidden in ("hunter2", "db-internal", SECRET_BUCKET, "RuntimeError", "/"):
        assert forbidden not in response.text
    # Logs carry the exception class name only.
    assert "hunter2" not in caplog.text
    assert SECRET_BUCKET not in caplog.text


def test_unconfigured_services_report_db_and_storage_unavailable() -> None:
    from dkms.api.services import ServiceContainer

    app = create_app(_settings(), services=ServiceContainer(_settings()))
    response = TestClient(app).get("/health/ready")
    assert response.status_code == 503
    checks = response.json()["checks"]
    assert checks["db"] == "unavailable"
    assert checks["storage"] == "unavailable"


def test_liveness_stays_200_when_every_dependency_fails() -> None:
    app = _app(FakeServices(db=_raise(SECRET_DSN), storage=_raise(SECRET_BUCKET)))
    client = TestClient(app)
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").status_code == 503


def test_readiness_is_outside_v1_and_unauthenticated() -> None:
    client = TestClient(_app(FakeServices()))
    assert client.get("/v1/health/ready").status_code == 404
    assert client.get("/health/ready").status_code == 200  # no identity headers required


# ----------------------------------------------------------------- timeouts


def test_slow_probe_is_timeout_within_the_bound() -> None:
    release = threading.Event()
    try:
        app = _app(
            FakeServices(db=lambda: release.wait(10)),
            _settings(readiness_timeout_seconds=0.2),
        )
        started = time.monotonic()
        response = _ready(app)
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert response.status_code == 503
    assert response.json()["checks"]["db"] == "timeout"
    assert response.json()["checks"]["storage"] == "ok"
    assert elapsed < 5.0


def test_checks_run_concurrently_not_back_to_back() -> None:
    delay = 0.5
    app = _app(
        FakeServices(db=lambda: time.sleep(delay), storage=lambda: time.sleep(delay)),
        _settings(readiness_timeout_seconds=1.5),
    )
    started = time.monotonic()
    response = _ready(app)
    elapsed = time.monotonic() - started
    assert response.status_code == 200
    assert elapsed < 2 * delay  # sequential execution would take at least 2 * delay


def test_abandoned_probe_is_not_restarted_while_running() -> None:
    release = threading.Event()
    calls: list[int] = []

    def slow_db() -> None:
        calls.append(1)
        release.wait(10)

    try:
        app = _app(FakeServices(db=slow_db), _settings(readiness_timeout_seconds=0.2))
        first = _ready(app)
        second = _ready(app)
    finally:
        release.set()
    assert first.json()["checks"]["db"] == "timeout"
    assert second.json()["checks"]["db"] == "timeout"
    assert len(calls) == 1  # the second request did not start another probe thread


def test_recovery_after_abandoned_probe_finishes() -> None:
    release = threading.Event()
    app = _app(FakeServices(db=lambda: release.wait(10)), _settings(readiness_timeout_seconds=0.2))
    assert _ready(app).json()["checks"]["db"] == "timeout"
    release.set()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        response = _ready(app)
        if response.status_code == 200:
            break
        time.sleep(0.01)
    assert response.status_code == 200
    assert response.json()["checks"]["db"] == "ok"


# ----------------------------------------------------------------- models


def test_an_unavailable_embedder_service_is_reported_but_keeps_the_api_ready() -> None:
    settings = _settings(
        search_semantic_enabled=True,
        embedding_backend="http",
        embedding_service_url="http://127.0.0.1:9",  # nothing listens
    )

    response = _ready(_app(FakeServices(), settings))

    assert response.status_code == 200
    assert response.json()["checks"]["models"] == "unavailable"


def _manifest_fixture(tmp_path: Path, *, payload: bytes = b"weights") -> tuple[Settings, Path]:
    """A manifest and one pinned file under models_dir, laid out like default_model_dir()."""
    digest = hashlib.sha256(payload).hexdigest()
    manifest = ModelManifest(
        model=ModelIdentity(
            id=EMBEDDING_MODEL_ID,
            revision=EMBEDDING_MODEL_REVISION,
            license="MIT",
            license_source="https://example.invalid/license",
            source_host="huggingface.co",
        ),
        files=(ManifestFile(path="model.bin", size_bytes=len(payload), sha256=digest),),
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(dump_manifest(manifest), encoding="utf-8")
    models_dir = tmp_path / "cache"
    dest = models_dir / EMBEDDING_MODEL_ID.replace("/", "--") / EMBEDDING_MODEL_REVISION
    dest.mkdir(parents=True)
    (dest / "model.bin").write_bytes(payload)
    settings = _settings(
        search_semantic_enabled=True,
        embedding_manifest_path=manifest_path,
        models_dir=models_dir,
    )
    return settings, dest


def test_models_ok_when_pinned_files_present_and_sizes_match(tmp_path: Path) -> None:
    settings, _ = _manifest_fixture(tmp_path)
    assert health.models_status(settings) == "ok"


def test_models_check_never_hashes_or_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dkms.model_artifacts.manifest as manifest_module

    settings, _ = _manifest_fixture(tmp_path)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("readiness must not hash or load model artifacts")

    monkeypatch.setattr(manifest_module, "sha256_file", forbidden)
    monkeypatch.setattr(bge_module, "provider_from_settings", forbidden)
    assert health.models_status(settings) == "ok"


def test_models_missing_when_manifest_absent(tmp_path: Path) -> None:
    settings = _settings(
        search_semantic_enabled=True,
        embedding_manifest_path=tmp_path / "absent.json",
        models_dir=tmp_path,
    )
    assert health.models_status(settings) == "missing"


def test_models_missing_when_weight_file_absent(tmp_path: Path) -> None:
    settings, dest = _manifest_fixture(tmp_path)
    (dest / "model.bin").unlink()
    assert health.models_status(settings) == "missing"


def test_models_unavailable_on_size_mismatch(tmp_path: Path) -> None:
    settings, dest = _manifest_fixture(tmp_path)
    (dest / "model.bin").write_bytes(b"truncated")
    assert health.models_status(settings) == "unavailable"


def test_models_unavailable_on_unpinned_identity(tmp_path: Path) -> None:
    settings, _ = _manifest_fixture(tmp_path)
    changed = settings.model_copy(update={"embedding_model_revision": "0" * 40})
    assert health.models_status(changed) == "unavailable"


def test_models_unavailable_on_invalid_manifest(tmp_path: Path) -> None:
    settings, _ = _manifest_fixture(tmp_path)
    settings.embedding_manifest_path.write_text("{not json", encoding="utf-8")
    assert health.models_status(settings) == "unavailable"


def test_missing_model_fails_readiness_with_models_missing(tmp_path: Path) -> None:
    settings = _settings(
        search_semantic_enabled=True,
        embedding_manifest_path=tmp_path / "absent.json",
        models_dir=tmp_path,
    )
    response = _ready(_app(FakeServices(), settings))
    assert response.status_code == 503
    assert response.json()["checks"]["models"] == "missing"


# ----------------------------------------------------------------- disabled mode


def test_keyword_only_models_are_disabled_and_do_not_fail_readiness() -> None:
    response = _ready(_app(FakeServices(), _settings(search_semantic_enabled=False)))
    assert response.status_code == 200
    assert response.json()["checks"]["models"] == "disabled"


def test_fake_embedding_backend_reports_models_disabled() -> None:
    settings = _settings(search_semantic_enabled=True, embedding_backend="fake")
    assert health.models_status(settings) == "disabled"


def test_keyword_only_builds_no_query_embedder(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("keyword-only mode must not build the BGE-M3 provider")

    monkeypatch.setattr(bge_module, "provider_from_settings", forbidden)
    assert services_module.build_query_embedder(_settings(search_semantic_enabled=False)) is None


def test_keyword_only_semantic_search_maps_to_embedding_unavailable() -> None:
    """The search service receives no provider and raises EmbeddingUnavailable without loading."""
    from dkms.application.search_service import SearchService
    from dkms.ports.embeddings import EmbeddingUnavailable

    service = SearchService(
        session_factory=_NoSessionFactory(),  # type: ignore[arg-type]
        embedder=services_module.build_query_embedder(_settings(search_semantic_enabled=False)),
    )
    with pytest.raises(EmbeddingUnavailable):
        service._query_vector_for(_FakeCommand("semantic"))  # type: ignore[arg-type]


class _NoSessionFactory:
    def __call__(self) -> None:  # pragma: no cover - must not be reached
        raise AssertionError("no database access in this test")


class _FakeCommand:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.query = "permiso"
