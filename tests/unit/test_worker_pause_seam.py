"""Unit tests for the test-only worker pause seam and tokenizer seam (MVP-030a, ADR 013).

The central claim: the seam is inert unless ``DKMS_ENVIRONMENT=test`` AND both variables are set.
Outside the test environment the hook is ``NoPause`` and never writes or waits on a file, even when
the variables are present.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from dkms.adapters.indexing.fake_tokenizer import FAKE_TOKENIZER_IDENTITY, FakeWordTokenizer
from dkms.config import Settings
from dkms.worker import wiring
from dkms.worker.handlers import RetryableJobError
from dkms.worker.pause_seam import (
    PAUSE_POINTS,
    FilePause,
    NoPause,
    pause_hook_from_settings,
)

BOUND_SECONDS = 30.0


def _settings(
    environment: str, gate: Path | None, step: str | None = "after_extraction"
) -> Settings:
    # The audit key satisfies the production rule; it is inert for every other check here.
    return Settings(
        _env_file=None,
        environment=environment,  # type: ignore[arg-type]
        audit_hash_key=SecretStr("x" * 32),
        worker_test_pause_step=step,  # type: ignore[arg-type]
        worker_test_pause_file=gate,
    )


def _never_stop() -> bool:
    return False


def _always_stop() -> bool:
    return True


@pytest.mark.parametrize("environment", ["development", "production"])
def test_seam_is_inert_outside_the_test_environment(environment: str, tmp_path: Path) -> None:
    gate = tmp_path / "gate"
    settings = _settings(environment, gate)

    assert settings.test_pause_seam() is None
    hook = pause_hook_from_settings(settings)
    assert isinstance(hook, NoPause)
    for point in PAUSE_POINTS:
        # Returns at once even with no gate file, and writes nothing.
        hook.reached(point, _always_stop)
    assert list(tmp_path.iterdir()) == []


def test_seam_is_armed_only_in_the_test_environment(tmp_path: Path) -> None:
    gate = tmp_path / "gate"
    settings = _settings("test", gate)

    assert settings.test_pause_seam() == ("after_extraction", gate)
    assert isinstance(pause_hook_from_settings(settings), FilePause)


def test_no_seam_when_the_variables_are_unset(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="test")
    assert settings.test_pause_seam() is None
    assert isinstance(pause_hook_from_settings(settings), NoPause)


def test_step_and_file_must_be_set_together(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="must be set together"):
        Settings(
            _env_file=None,
            environment="test",
            worker_test_pause_step="before_publish",  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError, match="must be set together"):
        Settings(
            _env_file=None,
            environment="test",
            worker_test_pause_file=tmp_path / "gate",
        )


def test_only_the_three_named_pipeline_points_are_accepted(tmp_path: Path) -> None:
    assert PAUSE_POINTS == ("before_parse", "after_extraction", "before_publish")
    for point in PAUSE_POINTS:
        assert _settings("test", tmp_path / "gate", point).test_pause_seam() is not None
    with pytest.raises(ValidationError):
        _settings("test", tmp_path / "gate", "after_claim")


def test_other_points_are_no_ops_even_when_armed(tmp_path: Path) -> None:
    gate = tmp_path / "gate"
    hook = FilePause("after_extraction", gate)
    hook.reached("before_parse", _always_stop)
    hook.reached("before_publish", _always_stop)
    assert list(tmp_path.iterdir()) == []


def test_armed_point_writes_the_marker_then_blocks_until_the_gate_exists(tmp_path: Path) -> None:
    gate = tmp_path / "gate"
    reached = tmp_path / "gate.reached"
    hook = FilePause("after_extraction", gate, poll_seconds=0.001)
    errors: list[BaseException] = []
    finished = threading.Event()

    def run() -> None:
        try:
            hook.reached("after_extraction", _never_stop)
        except BaseException as exc:  # reported by the assertion below
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + BOUND_SECONDS
    while not reached.exists():
        assert time.monotonic() < deadline, "the seam never wrote its marker"
        time.sleep(0.001)
    assert reached.read_text(encoding="utf-8") == "after_extraction"
    assert not finished.is_set(), "the seam returned before the gate existed"
    gate.write_text("", encoding="utf-8")
    assert finished.wait(BOUND_SECONDS), "the seam did not resume after the gate was created"
    thread.join(BOUND_SECONDS)
    assert errors == []


def test_shutdown_request_interrupts_the_pause_as_a_retryable_failure(tmp_path: Path) -> None:
    hook = FilePause("before_publish", tmp_path / "gate")
    with pytest.raises(RetryableJobError) as raised:
        hook.reached("before_publish", _always_stop)
    assert raised.value.code == "JOB_INTERRUPTED"


def test_gate_path_must_be_absolute() -> None:
    with pytest.raises(ValueError, match="absolute"):
        FilePause("before_parse", Path("relative-gate"))


def test_fake_tokenizer_is_chosen_only_in_the_test_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def loader(settings: Settings) -> Any:
        calls.append(settings.environment)
        return object()

    monkeypatch.setattr(wiring, "load_tokenizer_from_settings", loader)

    tokenizer = wiring.build_tokenizer(
        Settings(_env_file=None, environment="test", embedding_backend="fake")
    )
    assert isinstance(tokenizer, FakeWordTokenizer)
    assert tokenizer.identity == FAKE_TOKENIZER_IDENTITY
    assert calls == []

    # Any other configuration still loads the pinned tokenizer, even with the fake embedder.
    wiring.build_tokenizer(
        Settings(_env_file=None, environment="development", embedding_backend="fake")
    )
    assert calls == ["development"]


def test_fake_word_tokenizer_offsets_are_exact_character_indices() -> None:
    text = "Permit, ñandú 42."
    offsets = FakeWordTokenizer().encode(text).offsets
    assert [text[a:b] for a, b in offsets] == ["Permit", ",", "ñandú", "42", "."]
