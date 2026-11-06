"""MVP-016a pure queue logic: retry delay bounds and the failure decision (plan 8.2)."""

from __future__ import annotations

import pytest

from dkms.application.job_queue import (
    RETRY_DELAY_CAP_SECONDS,
    LeaseLost,
    decide_failure,
    retry_delay_seconds,
    retry_delay_upper_bound,
)
from dkms.domain import ValidationError
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobStatus


@pytest.mark.parametrize(
    ("attempts", "expected"),
    [(1, 2), (2, 4), (3, 8), (8, 256), (9, 300), (50, 300)],
)
def test_upper_bound_is_min_of_300_and_two_to_the_attempts(attempts: int, expected: int) -> None:
    assert retry_delay_upper_bound(attempts) == expected
    assert RETRY_DELAY_CAP_SECONDS == 300


def test_upper_bound_rejects_unclaimed_attempts() -> None:
    with pytest.raises(ValueError):
        retry_delay_upper_bound(0)


def test_delay_draws_from_injected_uniform_over_zero_to_upper_bound() -> None:
    calls: list[tuple[float, float]] = []

    def fake(a: float, b: float) -> float:
        calls.append((a, b))
        return 1.5

    assert retry_delay_seconds(2, uniform=fake) == 1.5
    assert calls == [(0.0, 4.0)]


def test_delay_is_clamped_to_the_allowed_range() -> None:
    assert retry_delay_seconds(1, uniform=lambda a, b: b + 100.0) == 2.0
    assert retry_delay_seconds(1, uniform=lambda a, b: -5.0) == 0.0


def test_retryable_failure_with_attempts_left_is_retry_wait() -> None:
    decision = decide_failure(
        attempts=1,
        max_attempts=3,
        retryable=True,
        has_active_generation=False,
        uniform=lambda a, b: b,
    )
    assert decision.job_status is JobStatus.RETRY_WAIT
    assert decision.delay_seconds == 2.0
    assert decision.version_status is VersionIndexStatus.RETRY_WAIT


def test_retryable_failure_at_the_attempt_cap_is_dead() -> None:
    decision = decide_failure(
        attempts=3,
        max_attempts=3,
        retryable=True,
        has_active_generation=False,
        uniform=lambda a, b: b,
    )
    assert decision.job_status is JobStatus.DEAD
    assert decision.delay_seconds is None
    assert decision.version_status is VersionIndexStatus.FAILED


def test_terminal_failure_is_dead_even_with_attempts_left() -> None:
    decision = decide_failure(
        attempts=1,
        max_attempts=3,
        retryable=False,
        has_active_generation=False,
        uniform=lambda a, b: b,
    )
    assert decision.job_status is JobStatus.DEAD
    assert decision.version_status is VersionIndexStatus.FAILED


@pytest.mark.parametrize("retryable", [True, False])
def test_active_generation_leaves_the_version_untouched(retryable: bool) -> None:
    decision = decide_failure(
        attempts=1,
        max_attempts=3,
        retryable=retryable,
        has_active_generation=True,
        uniform=lambda a, b: b,
    )
    assert decision.version_status is None


def test_lease_lost_names_the_job() -> None:
    import uuid

    job_id = uuid.uuid4()
    error = LeaseLost(job_id)
    assert error.job_id == job_id
    assert str(job_id) in str(error)


@pytest.mark.parametrize("code", ["parser_timeout", "", "X" * 129, "PARSE\nERROR", "Traceback"])
def test_error_codes_must_be_public_upper_snake_identifiers(code: str) -> None:
    from dkms.application.job_queue import _validate_code

    with pytest.raises(ValidationError):
        _validate_code(code)


def test_valid_error_code_is_accepted() -> None:
    from dkms.application.job_queue import _validate_code

    assert _validate_code("PARSER_TIMEOUT") == "PARSER_TIMEOUT"
