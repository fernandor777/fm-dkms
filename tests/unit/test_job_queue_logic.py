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
    [(1, 30), (2, 120), (3, 480), (4, 900), (5, 900), (50, 900)],
)
def test_upper_bound_grows_by_four_from_30_seconds_up_to_900(attempts: int, expected: int) -> None:
    assert retry_delay_upper_bound(attempts) == expected
    assert RETRY_DELAY_CAP_SECONDS == 900


def test_upper_bound_rejects_unclaimed_attempts() -> None:
    with pytest.raises(ValueError):
        retry_delay_upper_bound(0)


def test_delay_draws_from_injected_uniform_over_the_upper_half() -> None:
    calls: list[tuple[float, float]] = []

    def fake(a: float, b: float) -> float:
        calls.append((a, b))
        return 75.0

    assert retry_delay_seconds(2, uniform=fake) == 75.0
    assert calls == [(60.0, 120.0)]


def test_delay_is_clamped_to_the_allowed_range() -> None:
    assert retry_delay_seconds(1, uniform=lambda a, b: b + 100.0) == 30.0
    assert retry_delay_seconds(1, uniform=lambda a, b: -5.0) == 15.0


def test_default_attempts_wait_at_least_twelve_minutes_before_dead() -> None:
    """Review02 finding 2: a short outage must not use up every attempt."""
    max_attempts = 5
    retries = range(1, max_attempts)
    shortest = sum(retry_delay_seconds(n, uniform=lambda a, b: a) for n in retries)
    longest = sum(retry_delay_seconds(n, uniform=lambda a, b: b) for n in retries)
    assert shortest >= 12 * 60
    assert (shortest, longest) == (765.0, 1530.0)


def test_retryable_failure_with_attempts_left_is_retry_wait() -> None:
    decision = decide_failure(
        attempts=1,
        max_attempts=3,
        retryable=True,
        has_active_generation=False,
        uniform=lambda a, b: b,
    )
    assert decision.job_status is JobStatus.RETRY_WAIT
    assert decision.delay_seconds == 30.0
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


def test_dead_letter_codes_are_public_and_legacy_lease_expired_still_validates() -> None:
    """ADR-014 decision 4: WORKER_CRASH_LOOP is written; LEASE_EXPIRED stays readable."""
    from dkms.application.job_queue import (
        LEASE_EXPIRED_CODE,
        WORKER_CRASH_LOOP_CODE,
        _validate_code,
    )

    assert WORKER_CRASH_LOOP_CODE == "WORKER_CRASH_LOOP"
    assert LEASE_EXPIRED_CODE == "LEASE_EXPIRED"
    assert _validate_code(WORKER_CRASH_LOOP_CODE) == "WORKER_CRASH_LOOP"
    assert _validate_code(LEASE_EXPIRED_CODE) == "LEASE_EXPIRED"


def test_legacy_lease_expired_job_row_is_readable_through_the_job_view() -> None:
    """A historical row carrying LEASE_EXPIRED is not rewritten and still serialises (API read)."""
    from datetime import UTC, datetime
    from uuid import uuid4

    from dkms.api.schemas.processing import JobView
    from dkms.domain.jobs import JobKind

    now = datetime(2026, 11, 10, tzinfo=UTC)
    view = JobView(
        id=uuid4(),
        document_version_id=uuid4(),
        kind=JobKind.INDEX_VERSION,
        status=JobStatus.DEAD,
        step=None,
        attempts=1,
        max_attempts=1,
        last_error_code="LEASE_EXPIRED",
        last_error_detail=None,
        next_attempt_at=None,
        updated_at=now,
    )
    assert view.last_error_code == "LEASE_EXPIRED"
