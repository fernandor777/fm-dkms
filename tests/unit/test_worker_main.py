"""MVP-016c worker entry point: worker identity, test-seam gating and config exit codes."""

from __future__ import annotations

import logging

import pytest

from dkms.config import Settings
from dkms.domain import validate_opaque_id
from dkms.worker import main as worker_main
from dkms.worker.handlers import BlockingTestHandler, UnimplementedHandler
from dkms.worker.main import (
    EXIT_CONFIG_ERROR,
    EXIT_OK,
    TEST_HANDLER_ENV,
    TEST_SHUTDOWN_ENV,
    main,
    make_worker_id,
    select_handler,
    shutdown_deadline,
)
from dkms.worker.scheduler import SHUTDOWN_DEADLINE_SECONDS


def test_worker_id_is_a_valid_opaque_id_without_control_characters() -> None:
    worker_id = make_worker_id()
    validate_opaque_id(worker_id, field="worker_id", max_chars=128)
    assert len(worker_id) <= 128
    assert worker_id != make_worker_id()


def test_default_handler_is_the_unimplemented_placeholder() -> None:
    assert isinstance(select_handler(Settings(_env_file=None)), UnimplementedHandler)


def _settings_for(environment: str) -> Settings:
    if environment == "production":
        return Settings(
            _env_file=None,
            environment="production",
            storage_backend="s3",
            parser_backend="docling",
            embedding_backend="bge_m3",
        )
    return Settings(_env_file=None, environment=environment)


def test_test_seam_selects_the_blocking_handler_in_test_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(TEST_HANDLER_ENV, "block")
    assert isinstance(select_handler(_settings_for("test")), BlockingTestHandler)


@pytest.mark.parametrize("environment", ["development", "production"])
def test_test_handler_seam_is_ignored_outside_test_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, environment: str
) -> None:
    monkeypatch.setenv(TEST_HANDLER_ENV, "block")
    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert isinstance(select_handler(_settings_for(environment)), UnimplementedHandler)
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
    assert isinstance(select_handler(settings), UnimplementedHandler)
    assert shutdown_deadline(settings) == SHUTDOWN_DEADLINE_SECONDS


@pytest.mark.parametrize("environment", ["development", "test", "production"])
def test_unset_seams_are_silent_and_unchanged_in_every_environment(
    caplog: pytest.LogCaptureFixture, environment: str
) -> None:
    settings = _settings_for(environment)
    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert isinstance(select_handler(settings), UnimplementedHandler)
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
        select_handler(_settings_for("test"))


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


def test_startup_survives_a_stale_parse_directory_sweep_failure(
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
    monkeypatch.setattr(worker_main, "sweep_stale_parse_dirs", failing_sweep)
    monkeypatch.setattr(worker_main, "_install_signal_handlers", lambda stop: None)
    monkeypatch.setattr(worker_main, "build_engine", lambda settings: FakeEngine())
    monkeypatch.setattr(worker_main, "build_sessionmaker", lambda engine: None)
    monkeypatch.setattr(worker_main, "UnitOfWork", lambda sessionmaker: None)
    monkeypatch.setattr(worker_main, "JobQueue", lambda uow: None)
    monkeypatch.setattr(worker_main, "Scheduler", FakeScheduler)

    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        assert main(["--once"]) == EXIT_OK
    assert calls == ["run_once", "dispose"]
    assert "stale parse directory sweep failed" in caplog.text
