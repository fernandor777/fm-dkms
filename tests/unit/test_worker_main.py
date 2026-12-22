"""MVP-016c worker entry point: worker identity, test-seam gating and config exit codes."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.embeddings.bge_m3 import BgeM3EmbeddingProvider, provider_from_settings
from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.config import Settings
from dkms.domain import validate_opaque_id
from dkms.worker import main as worker_main
from dkms.worker.handlers import BlockingTestHandler
from dkms.worker.main import (
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    EXIT_RUNTIME_ERROR,
    TEST_HANDLER_ENV,
    TEST_SHUTDOWN_ENV,
    SelectedHandler,
    load_embedding_model,
    main,
    make_worker_id,
    select_handler,
    shutdown_deadline,
)
from dkms.worker.pipeline import IndexingPipelineHandler
from dkms.worker.process_hardening import HardeningError
from dkms.worker.scheduler import SHUTDOWN_DEADLINE_SECONDS
from dkms.worker.wiring import PipelineComponents, WiringError

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_worker_id_is_a_valid_opaque_id_without_control_characters() -> None:
    worker_id = make_worker_id()
    validate_opaque_id(worker_id, field="worker_id", max_chars=128)
    assert len(worker_id) <= 128
    assert worker_id != make_worker_id()


@pytest.fixture(autouse=True)
def _stub_pipeline_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seam and config tests never build real collaborators; tests that need one patch it again."""

    def stub(settings: Settings, **kwargs: Any) -> PipelineComponents:
        sentinel = IndexingPipelineHandler.__new__(IndexingPipelineHandler)
        del settings
        embedder = FakeEmbeddingProvider.__new__(FakeEmbeddingProvider)  # never a live model
        return PipelineComponents(handler=sentinel, embedder=embedder)

    monkeypatch.setattr(worker_main, "build_pipeline", stub)


@pytest.fixture(autouse=True)
def _stub_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    """``main()`` runs in the pytest process here; hardening it would be permanent."""
    monkeypatch.setattr(worker_main, "harden_process", lambda: None)


def test_main_stops_before_settings_when_hardening_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> None:
        raise HardeningError("the process is still dumpable")

    def unreachable() -> Settings:
        raise AssertionError("settings were loaded")

    monkeypatch.setattr(worker_main, "harden_process", fail)
    monkeypatch.setattr(worker_main, "Settings", unreachable)
    assert main(["--once"]) == EXIT_RUNTIME_ERROR


def _select(settings: Settings) -> SelectedHandler:
    """select_handler with dummy queue collaborators; only the pipeline path touches them."""
    return select_handler(settings, unit_of_work=Any, queue=Any)  # type: ignore[arg-type]


def _bge_provider(tmp_path: Path) -> BgeM3EmbeddingProvider:
    """The real provider over the pinned manifest. Constructed only; no weights are read."""
    return provider_from_settings(
        Settings(
            _env_file=None,
            embedding_manifest_path=REPO_ROOT / "models" / "manifest.json",
            models_dir=tmp_path,
        )
    )


def test_default_selection_builds_the_real_pipeline_and_no_model_for_fake_embeddings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = IndexingPipelineHandler.__new__(IndexingPipelineHandler)
    seen: dict[str, Any] = {}

    def fake_build(settings: Settings, **kwargs: Any) -> PipelineComponents:
        seen.update(kwargs)
        return PipelineComponents(handler=sentinel, embedder=FakeEmbeddingProvider(settings))

    monkeypatch.setattr(worker_main, "build_pipeline", fake_build)
    selected = _select(
        Settings(_env_file=None, environment="development", embedding_backend="fake")
    )
    assert selected.handler is sentinel
    assert selected.model is None
    assert seen["unit_of_work"] is Any and seen["queue"] is Any


def test_bge_selection_returns_the_provider_that_must_load_before_claiming(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = _bge_provider(tmp_path)
    sentinel = IndexingPipelineHandler.__new__(IndexingPipelineHandler)
    monkeypatch.setattr(
        worker_main,
        "build_pipeline",
        lambda settings, **kwargs: PipelineComponents(handler=sentinel, embedder=provider),
    )
    selected = _select(Settings(_env_file=None, environment="development"))
    assert selected.model is provider
    assert selected.handler is sentinel
    assert not provider.is_loaded  # selection loads nothing


def test_wiring_errors_propagate_from_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(settings: Settings, **kwargs: Any) -> PipelineComponents:
        raise WiringError("object storage configuration is invalid")

    monkeypatch.setattr(worker_main, "build_pipeline", refuse)
    with pytest.raises(WiringError, match="object storage"):
        _select(Settings(_env_file=None))


class _StubModel:
    model_id = "stub/model"

    def __init__(self, behaviour: str, gate: threading.Event | None = None) -> None:
        self._behaviour = behaviour
        self._gate = gate
        self.calls = 0

    def load(self) -> None:
        self.calls += 1
        if self._behaviour == "fail":
            raise RuntimeError("weights path /secret/location is unreadable")
        if self._behaviour == "hang" and self._gate is not None:
            self._gate.wait(timeout=10)


def test_successful_startup_load_returns_true(caplog: pytest.LogCaptureFixture) -> None:
    model = _StubModel("ok")
    with caplog.at_level(logging.INFO, logger="dkms.worker"):
        assert load_embedding_model(model, 5.0) is True  # type: ignore[arg-type]
    assert model.calls == 1
    assert "embedding model loaded model_id=stub/model" in caplog.text


def test_failed_startup_load_logs_only_the_exception_type(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="dkms.worker"):
        assert load_embedding_model(_StubModel("fail"), 5.0) is False  # type: ignore[arg-type]
    assert "RuntimeError" in caplog.text
    assert "/secret/location" not in caplog.text


def test_startup_load_timeout_returns_false_without_waiting_for_the_load(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = threading.Event()
    try:
        with caplog.at_level(logging.ERROR, logger="dkms.worker"):
            assert load_embedding_model(_StubModel("hang", gate), 0.05) is False  # type: ignore[arg-type]
        assert "did not load within" in caplog.text
    finally:
        gate.set()


class _RecordingScheduler:
    instances: list[_RecordingScheduler] = []

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.run_calls = 0
        _RecordingScheduler.instances.append(self)

    def run_once(self) -> None:
        self.run_calls += 1


class _FakeEngine:
    def __init__(self) -> None:
        self.disposed = 0

    def dispose(self) -> None:
        self.disposed += 1


def _install_main_fakes(
    monkeypatch: pytest.MonkeyPatch, selected: SelectedHandler | Exception
) -> _FakeEngine:
    engine = _FakeEngine()
    _RecordingScheduler.instances = []

    def select(settings: Settings, **kwargs: Any) -> SelectedHandler:
        if isinstance(selected, Exception):
            raise selected
        return selected

    monkeypatch.setenv("DKMS_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/dkms")
    monkeypatch.setattr(worker_main, "_install_signal_handlers", lambda stop: None)
    monkeypatch.setattr(worker_main, "build_engine", lambda settings: engine)
    monkeypatch.setattr(worker_main, "build_sessionmaker", lambda engine: None)
    monkeypatch.setattr(worker_main, "UnitOfWork", lambda sessionmaker: None)
    monkeypatch.setattr(worker_main, "JobQueue", lambda uow, **kwargs: None)
    monkeypatch.setattr(worker_main, "select_handler", select)
    monkeypatch.setattr(worker_main, "sweep_stale_temp_dirs", lambda *a, **k: 0)
    monkeypatch.setattr(worker_main, "Scheduler", _RecordingScheduler)
    return engine


def test_startup_load_failure_exits_non_zero_and_never_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _install_main_fakes(
        monkeypatch,
        SelectedHandler(handler=BlockingTestHandler(), model=_StubModel("fail")),  # type: ignore[arg-type]
    )
    assert main(["--once"]) == EXIT_RUNTIME_ERROR
    assert (
        _RecordingScheduler.instances == []
    )  # the scheduler is never built, so nothing is claimed
    assert engine.disposed == 1


def test_startup_load_timeout_exits_non_zero_and_never_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = threading.Event()
    engine = _install_main_fakes(
        monkeypatch,
        SelectedHandler(handler=BlockingTestHandler(), model=_StubModel("hang", gate)),  # type: ignore[arg-type]
    )
    monkeypatch.setenv("DKMS_EMBEDDING_LOAD_TIMEOUT_SECONDS", "0.05")
    try:
        assert main(["--once"]) == EXIT_RUNTIME_ERROR
    finally:
        gate.set()
    assert _RecordingScheduler.instances == []
    assert engine.disposed == 1


def test_successful_startup_load_runs_one_claim_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    model = _StubModel("ok")
    engine = _install_main_fakes(
        monkeypatch,
        SelectedHandler(handler=BlockingTestHandler(), model=model),  # type: ignore[arg-type]
    )
    assert main(["--once"]) == EXIT_OK
    assert model.calls == 1
    assert [s.run_calls for s in _RecordingScheduler.instances] == [1]
    assert engine.disposed == 1


def test_wiring_error_at_startup_is_a_configuration_exit_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = _install_main_fakes(
        monkeypatch, WiringError("object storage configuration is invalid")
    )
    assert main(["--once"]) == EXIT_CONFIG_ERROR
    err = capsys.readouterr().err
    assert "object storage configuration is invalid" in err
    assert "127.0.0.1" not in err and "u:p" not in err
    assert engine.disposed == 1


def test_embedding_load_timeout_defaults_to_ten_minutes() -> None:
    assert Settings(_env_file=None).embedding_load_timeout_seconds == 600.0


def _settings_for(environment: str) -> Settings:
    if environment == "production":
        return Settings(
            _env_file=None,
            environment="production",
            audit_hash_key="test-audit-hash-key-0123456789abcdef-x",
            storage_backend="s3",
            parser_backend="docling",
            embedding_backend="bge_m3",
        )
    return Settings(_env_file=None, environment=environment)


def test_test_seam_selects_the_blocking_handler_in_test_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_HANDLER_ENV, "block")
    selected = _select(_settings_for("test"))
    assert isinstance(selected.handler, BlockingTestHandler)
    assert selected.model is None


@pytest.mark.parametrize("environment", ["development", "production"])
def test_test_handler_seam_is_ignored_outside_test_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, environment: str
) -> None:
    monkeypatch.setenv(TEST_HANDLER_ENV, "block")
    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert not isinstance(_select(_settings_for(environment)).handler, BlockingTestHandler)
    assert f"{TEST_HANDLER_ENV} is ignored when DKMS_ENVIRONMENT={environment}" in caplog.text


@pytest.mark.parametrize("environment", ["development", "production"])
def test_shutdown_seam_is_ignored_outside_test_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, environment: str
) -> None:
    monkeypatch.setenv(TEST_SHUTDOWN_ENV, "1")
    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert shutdown_deadline(_settings_for(environment)) == SHUTDOWN_DEADLINE_SECONDS
    assert f"{TEST_SHUTDOWN_ENV} is ignored when DKMS_ENVIRONMENT={environment}" in caplog.text


@pytest.mark.parametrize("environment", ["development", "production"])
def test_unknown_or_invalid_seam_values_are_not_errors_outside_test(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    monkeypatch.setenv(TEST_HANDLER_ENV, "surprise")
    monkeypatch.setenv(TEST_SHUTDOWN_ENV, "not-a-number")
    settings = _settings_for(environment)
    assert not isinstance(_select(settings).handler, BlockingTestHandler)
    assert shutdown_deadline(settings) == SHUTDOWN_DEADLINE_SECONDS


@pytest.mark.parametrize("environment", ["development", "test", "production"])
def test_unset_seams_are_silent_and_unchanged_in_every_environment(
    caplog: pytest.LogCaptureFixture, environment: str
) -> None:
    settings = _settings_for(environment)
    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert shutdown_deadline(settings) == SHUTDOWN_DEADLINE_SECONDS
    assert caplog.text == ""


def test_shutdown_deadline_defaults_to_thirty_seconds_and_accepts_the_test_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert shutdown_deadline(_settings_for("test")) == 30.0
    monkeypatch.setenv(TEST_SHUTDOWN_ENV, "1.5")
    assert shutdown_deadline(_settings_for("test")) == 1.5


def test_unknown_test_seam_value_is_a_configuration_error_in_test_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_HANDLER_ENV, "surprise")
    with pytest.raises(Exception, match=TEST_HANDLER_ENV):
        _select(_settings_for("test"))


def test_invalid_shutdown_seam_value_is_a_configuration_error_in_test_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_SHUTDOWN_ENV, "-1")
    with pytest.raises(Exception, match=TEST_SHUTDOWN_ENV):
        shutdown_deadline(_settings_for("test"))


def test_missing_database_url_exits_with_configuration_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--once"]) == EXIT_CONFIG_ERROR
    assert "DKMS_DATABASE_URL" in capsys.readouterr().err


def test_wrong_driver_exits_with_configuration_code_without_echoing_the_dsn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DKMS_DATABASE_URL", "postgresql://user:hunter2@db/dkms")
    assert main(["--once"]) == EXIT_CONFIG_ERROR
    err = capsys.readouterr().err
    assert "hunter2" not in err


# S11-016c (F-07): the startup sweep covers the worker prefixes, and a failure never stops startup.
def test_startup_survives_a_stale_temp_directory_sweep_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The sweep is best effort: a failure is logged and the worker still runs its claim cycle."""
    calls: list[str] = []

    def failing_sweep(*args: object, **kwargs: object) -> int:
        raise OSError("temp directory unreadable")

    class FakeEngine:
        def dispose(self) -> None:
            calls.append("dispose")

    class FakeScheduler:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def run_once(self) -> None:
            calls.append("run_once")

    monkeypatch.setenv("DKMS_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/dkms")
    monkeypatch.setattr(worker_main, "sweep_stale_temp_dirs", failing_sweep)
    monkeypatch.setattr(worker_main, "_install_signal_handlers", lambda stop: None)
    monkeypatch.setattr(worker_main, "build_engine", lambda settings: FakeEngine())
    monkeypatch.setattr(worker_main, "build_sessionmaker", lambda engine: None)
    monkeypatch.setattr(worker_main, "UnitOfWork", lambda sessionmaker: None)
    monkeypatch.setattr(worker_main, "JobQueue", lambda uow, **kwargs: None)
    monkeypatch.setattr(worker_main, "Scheduler", FakeScheduler)
    monkeypatch.setattr(
        worker_main,
        "select_handler",
        lambda settings, **kwargs: SelectedHandler(handler=BlockingTestHandler(), model=None),
    )

    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert main(["--once"]) == EXIT_OK
    assert calls == ["run_once", "dispose"]
    assert "stale temporary directory sweep failed; continuing" in caplog.text
