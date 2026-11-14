"""MVP-016c scheduler behavior with fake queue, handler and clock (no DB, no sleeps).

Waits are Event timeouts that only bound a hang; every ordering is driven by Events set by the
fakes, so the tests do not depend on wall-clock timing.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from dkms.application.job_queue import LeaseLost
from dkms.domain.jobs import JobKind, JobLease
from dkms.worker.handlers import RetryableJobError, TerminalJobError, UnimplementedHandler
from dkms.worker.scheduler import (
    HANDLER_RETURNED_CODE,
    INTERNAL_ERROR_CODE,
    REAP_LIMIT,
    Scheduler,
)

BOUND = 10.0  # hang guard only; never the timing under test


def _lease() -> JobLease:
    return JobLease(
        job_id=uuid4(),
        kind=JobKind.INDEX_VERSION,
        tenant_id="tenant-a",
        document_id=uuid4(),
        version_id=uuid4(),
        worker_id="worker-1",
        claim_generation=1,
        lease_until=datetime(2026, 1, 1, tzinfo=UTC),
        pipeline_fingerprint="a" * 64,
        attempt=1,
    )


class FakeQueue:
    def __init__(self, leases: list[JobLease | None] | None = None) -> None:
        self.leases = list(leases or [])
        self.calls: list[str] = []
        self.reap_limits: list[int] = []
        self.heartbeats = 0
        self.heartbeat_result: Callable[[int], bool] = lambda n: True
        self.fails: list[tuple[str, bool]] = []
        self.fail_error: Exception | None = None
        self.claimed = threading.Event()
        # What the job row says after a normal handler return (True: publication committed).
        self.succeeded = False
        self.succeeded_error: Exception | None = None
        self.succeeded_checks: list[JobLease] = []

    def reap(self, *, limit: int) -> int:
        self.calls.append("reap")
        self.reap_limits.append(limit)
        return 0

    def claim(self, worker_id: str, *, lease_seconds: int) -> JobLease | None:
        self.calls.append("claim")
        self.claimed.set()
        return self.leases.pop(0) if self.leases else None

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool:
        self.calls.append("heartbeat")
        self.heartbeats += 1
        return self.heartbeat_result(self.heartbeats)

    def fail(self, lease: JobLease, *, code: str, retryable: bool) -> None:
        self.calls.append("fail")
        if self.fail_error is not None:
            raise self.fail_error
        self.fails.append((code, retryable))

    def is_succeeded(self, lease: JobLease) -> bool:
        self.calls.append("is_succeeded")
        self.succeeded_checks.append(lease)
        if self.succeeded_error is not None:
            raise self.succeeded_error
        return self.succeeded


class FakeClock:
    """Each read advances time by ``step``; only the scheduler reads it."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


class ScriptedHandler:
    def __init__(self, body: Callable[[JobLease, Callable[[], bool]], None]) -> None:
        self.body = body
        self.cancelled = False

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        self.body(lease, should_stop)

    def cancel(self) -> None:
        self.cancelled = True


def _scheduler(queue: FakeQueue, handler: Any, **overrides: Any) -> Scheduler:
    options: dict[str, Any] = {
        "worker_id": "worker-1",
        "lease_seconds": 120,
        "heartbeat_seconds": 30,
        "supervise_tick_seconds": 0.001,
    }
    options.update(overrides)
    return Scheduler(queue, handler, **options)


def _raise(exc: BaseException) -> Callable[[JobLease, Callable[[], bool]], None]:
    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        raise exc

    return body


def test_reap_runs_before_claim_with_the_configured_limit() -> None:
    queue = FakeQueue([None])
    assert _scheduler(queue, UnimplementedHandler()).run_once() is False
    assert queue.calls == ["reap", "claim"]
    assert queue.reap_limits == [REAP_LIMIT]


def test_idle_cycle_never_invokes_the_handler() -> None:
    queue = FakeQueue([None])
    handler = ScriptedHandler(lambda lease, stop: pytest.fail("handler must not run"))
    assert _scheduler(queue, handler).run_once() is False
    assert queue.fails == []


def test_stop_set_before_a_cycle_claims_nothing() -> None:
    queue = FakeQueue([_lease()])
    scheduler = _scheduler(queue, UnimplementedHandler())
    scheduler.request_stop()
    assert scheduler.run_once() is False
    assert queue.calls == []


def test_shutdown_while_idle_returns_promptly() -> None:
    queue = FakeQueue([])
    stop = threading.Event()
    scheduler = _scheduler(queue, UnimplementedHandler(), stop=stop, poll_seconds=3600.0)

    def stop_when_claimed() -> None:
        assert queue.claimed.wait(BOUND)
        stop.set()

    stopper = threading.Thread(target=stop_when_claimed, daemon=True)
    worker = threading.Thread(target=scheduler.run_forever, daemon=True)
    stopper.start()
    worker.start()
    worker.join(BOUND)
    assert not worker.is_alive(), "idle worker did not stop on shutdown"


def test_heartbeat_runs_while_a_blocking_handler_is_busy() -> None:
    queue = FakeQueue([_lease()])
    three_beats = threading.Event()
    beats_while_busy: list[int] = []

    def beat(count: int) -> bool:
        if count >= 3:
            three_beats.set()
        return True

    queue.heartbeat_result = beat

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        assert three_beats.wait(BOUND), "parent heartbeat did not run during the handler"
        beats_while_busy.append(queue.heartbeats)
        raise TerminalJobError("UNSUPPORTED_FORMAT")

    scheduler = _scheduler(queue, ScriptedHandler(body), heartbeat_seconds=0.001)
    assert scheduler.run_once() is True
    assert beats_while_busy and beats_while_busy[0] >= 3
    assert queue.fails == [("UNSUPPORTED_FORMAT", False)]


def test_lease_loss_sets_should_stop_stops_heartbeats_and_suppresses_fail() -> None:
    queue = FakeQueue([_lease()])
    queue.heartbeat_result = lambda count: False
    observed_stop: list[bool] = []

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        for _ in range(10_000):
            if should_stop():
                observed_stop.append(True)
                raise RetryableJobError("OBJECT_STORE_UNAVAILABLE")
            threading.Event().wait(0.001)
        observed_stop.append(False)

    scheduler = _scheduler(queue, ScriptedHandler(body), heartbeat_seconds=0.001)
    assert scheduler.run_once() is True
    assert observed_stop == [True]
    assert queue.heartbeats == 1
    assert "fail" not in queue.calls
    assert queue.fails == []


def test_heartbeat_errors_past_the_lease_set_lost_stop_heartbeats_and_suppress_fail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = FakeQueue([_lease()])
    clock = FakeClock(step=0.0)

    def beat(count: int) -> bool:
        # Every beat raises (DB outage). Each costs 60 s, so the 120 s lease ends by the second.
        clock.now += 60.0
        raise ConnectionError("database unreachable")

    queue.heartbeat_result = beat
    observed_stop: list[bool] = []

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        for _ in range(10_000):
            if should_stop():
                observed_stop.append(True)
                raise RetryableJobError("OBJECT_STORE_UNAVAILABLE")
            threading.Event().wait(0.001)
        observed_stop.append(False)

    caplog.set_level(logging.WARNING, logger="dkms.worker")
    scheduler = _scheduler(
        queue, ScriptedHandler(body), clock=clock, heartbeat_seconds=0.001, lease_seconds=120
    )
    assert scheduler.run_once() is True
    assert observed_stop == [True]
    assert queue.heartbeats == 2
    assert "fail" not in queue.calls
    assert queue.fails == []
    expired = [r for r in caplog.records if "expired locally" in r.getMessage()]
    assert len(expired) == 1, "exactly one local-expiry warning is expected"


def test_heartbeat_errors_within_the_lease_do_not_set_lost() -> None:
    queue = FakeQueue([_lease()])
    clock = FakeClock(step=0.0)
    succeed_now = threading.Event()

    def beat(count: int) -> bool:
        if count <= 2:  # two failures, 30 s each, then a success, all before the 120 s lease ends
            clock.now += 30.0
            raise ConnectionError("database unreachable")
        if count == 3:
            return True
        succeed_now.set()
        return True

    queue.heartbeat_result = beat

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        assert succeed_now.wait(BOUND), "heartbeats did not continue after the failures"
        assert not should_stop(), "a lease within its term must not be marked lost"
        raise TerminalJobError("UNSUPPORTED_FORMAT")

    scheduler = _scheduler(
        queue, ScriptedHandler(body), clock=clock, heartbeat_seconds=0.001, lease_seconds=120
    )
    assert scheduler.run_once() is True
    assert queue.fails == [("UNSUPPORTED_FORMAT", False)]


def test_successful_heartbeat_resets_the_local_lease_timer() -> None:
    queue = FakeQueue([_lease()])
    clock = FakeClock(step=0.0)
    recovered = threading.Event()
    # fail (100 s), succeed at t=100, fail (100 s) at t=100 -> 200 s since the claim but only
    # 100 s since the last success, so the lease must still count as held.
    script = {1: "fail", 2: "ok", 3: "fail"}

    def beat(count: int) -> bool:
        step = script.get(count)
        if step == "fail":
            clock.now += 100.0
            raise ConnectionError("database unreachable")
        if step == "ok":
            return True
        recovered.set()
        return True

    queue.heartbeat_result = beat

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        assert recovered.wait(BOUND), "heartbeats did not continue after the reset"
        assert not should_stop(), "a success must reset the local lease timer"
        raise TerminalJobError("UNSUPPORTED_FORMAT")

    scheduler = _scheduler(
        queue, ScriptedHandler(body), clock=clock, heartbeat_seconds=0.001, lease_seconds=120
    )
    assert scheduler.run_once() is True
    assert queue.fails == [("UNSUPPORTED_FORMAT", False)]


def test_fail_after_lease_loss_is_never_attempted_even_for_a_clean_return() -> None:
    queue = FakeQueue([_lease()])
    queue.heartbeat_result = lambda count: False

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        for _ in range(10_000):
            if should_stop():
                return
            threading.Event().wait(0.001)

    assert _scheduler(queue, ScriptedHandler(body), heartbeat_seconds=0.001).run_once() is True
    assert "fail" not in queue.calls


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RetryableJobError("OBJECT_STORE_UNAVAILABLE"), ("OBJECT_STORE_UNAVAILABLE", True)),
        (TerminalJobError("UNSUPPORTED_FORMAT"), ("UNSUPPORTED_FORMAT", False)),
        (RuntimeError("/srv/secret/path token=abc"), (INTERNAL_ERROR_CODE, True)),
    ],
)
def test_handler_exceptions_map_to_fail_arguments(
    error: BaseException, expected: tuple[str, bool]
) -> None:
    queue = FakeQueue([_lease()])
    assert _scheduler(queue, ScriptedHandler(_raise(error))).run_once() is True
    assert queue.fails == [expected]


def test_unknown_error_detail_stays_out_of_the_code_and_goes_to_the_private_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = FakeQueue([_lease()])
    secret = "postgresql://dkms_runtime:hunter2@db/dkms"
    caplog.set_level(logging.ERROR, logger="dkms.worker")
    _scheduler(queue, ScriptedHandler(_raise(RuntimeError(secret)))).run_once()
    assert queue.fails == [(INTERNAL_ERROR_CODE, True)]
    assert all(secret not in code for code, _ in queue.fails)
    records = [r for r in caplog.records if r.name == "dkms.worker" and r.exc_info]
    assert records, "the stack trace must reach the private log"


def test_clean_return_is_recorded_as_a_retryable_failure_never_a_success() -> None:
    queue = FakeQueue([_lease()])
    assert _scheduler(queue, ScriptedHandler(lambda lease, stop: None)).run_once() is True
    assert queue.fails == [(HANDLER_RETURNED_CODE, True)]
    assert "succeed" not in queue.calls


def test_clean_return_is_accepted_when_the_job_is_already_succeeded() -> None:
    queue = FakeQueue([_lease()])
    queue.succeeded = True
    assert _scheduler(queue, ScriptedHandler(lambda lease, stop: None)).run_once() is True
    assert queue.fails == []
    assert len(queue.succeeded_checks) == 1


def test_clean_return_is_not_accepted_when_the_success_read_fails() -> None:
    queue = FakeQueue([_lease()])
    queue.succeeded_error = RuntimeError("database unreachable")
    assert _scheduler(queue, ScriptedHandler(lambda lease, stop: None)).run_once() is True
    # The lease is left to expire and recovery re-runs the job: nothing is recorded here.
    assert queue.fails == []


def test_lease_lost_on_fail_is_swallowed() -> None:
    queue = FakeQueue([_lease()])
    queue.fail_error = LeaseLost(uuid4())
    assert _scheduler(queue, ScriptedHandler(_raise(TerminalJobError("X1")))).run_once() is True


def test_shutdown_with_inflight_job_past_deadline_abandons_without_fail_or_success() -> None:
    queue = FakeQueue([_lease()])
    stop = threading.Event()
    release = threading.Event()
    started = threading.Event()

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        started.set()
        stop.set()  # the SIGTERM equivalent, raised while the handler is in flight
        release.wait(BOUND)

    handler = ScriptedHandler(body)
    scheduler = _scheduler(
        queue,
        handler,
        stop=stop,
        clock=FakeClock(step=10.0),
        shutdown_deadline_seconds=30.0,
    )
    try:
        assert scheduler.run_once() is True
        assert started.is_set()
        assert handler.cancelled is True
        assert queue.fails == []
        assert "fail" not in queue.calls
    finally:
        release.set()


def test_shutdown_within_deadline_lets_a_cooperative_handler_finish_and_record_failure() -> None:
    queue = FakeQueue([_lease()])
    stop = threading.Event()

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        stop.set()
        raise RetryableJobError("SHUTDOWN_REQUESTED")

    scheduler = _scheduler(
        queue,
        ScriptedHandler(body),
        stop=stop,
        clock=FakeClock(step=0.0),
        shutdown_deadline_seconds=30.0,
    )
    assert scheduler.run_once() is True
    assert queue.fails == [("SHUTDOWN_REQUESTED", True)]


@pytest.mark.parametrize(
    "overrides",
    [
        {"heartbeat_seconds": 120},
        {"heartbeat_seconds": 0},
        {"lease_seconds": 0},
        {"shutdown_deadline_seconds": 0},
    ],
)
def test_constructor_rejects_inconsistent_intervals(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _scheduler(FakeQueue(), UnimplementedHandler(), **overrides)


def test_shutdown_abandon_at_the_deadline_stops_run_forever_without_another_claim() -> None:
    # Pre-fix this passes only because the stop event that starts the deadline also ends the
    # loop; the lease-lost case below is the one that keeps claiming without the fix.
    first, second = _lease(), _lease()
    queue = FakeQueue([first, second])
    stop = threading.Event()
    release = threading.Event()
    handled: list[JobLease] = []

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        handled.append(lease)
        stop.set()  # the SIGTERM equivalent, raised while the handler is in flight
        release.wait(BOUND)

    handler = ScriptedHandler(body)
    scheduler = _scheduler(
        queue,
        handler,
        stop=stop,
        clock=FakeClock(step=10.0),
        shutdown_deadline_seconds=30.0,
    )
    worker = threading.Thread(target=scheduler.run_forever, daemon=True)
    try:
        worker.start()
        worker.join(BOUND)
        assert not worker.is_alive(), "run_forever did not return after the abandon"
        assert handler.cancelled is True
        assert handled == [first]
        assert queue.calls.count("claim") == 1
        assert queue.fails == []
    finally:
        release.set()
        scheduler.request_stop()
        worker.join(BOUND)


def test_lease_lost_then_abandon_at_the_deadline_stops_run_forever_without_another_claim(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first, second = _lease(), _lease()
    queue = FakeQueue([first, second])
    queue.heartbeat_result = lambda count: False
    release = threading.Event()
    handled: list[JobLease] = []

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        handled.append(lease)
        release.wait(BOUND)  # ignores should_stop: the handler outlives the deadline

    handler = ScriptedHandler(body)
    scheduler = _scheduler(
        queue,
        handler,
        clock=FakeClock(step=10.0),
        shutdown_deadline_seconds=30.0,
        heartbeat_seconds=0.001,
        poll_seconds=0.001,
    )
    caplog.set_level(logging.WARNING, logger="dkms.worker")
    worker = threading.Thread(target=scheduler.run_forever, daemon=True)
    try:
        worker.start()
        worker.join(BOUND)
        assert not worker.is_alive(), "run_forever kept claiming after an abandon"
        assert handler.cancelled is True
        assert handled == [first]
        assert queue.calls.count("claim") == 1
        assert "fail" not in queue.calls
        abandoned = [r for r in caplog.records if "abandoned" in r.getMessage()]
        assert len(abandoned) == 1, "exactly one abandon warning is expected"
        assert "exits without claiming" in abandoned[0].getMessage()
    finally:
        release.set()
        scheduler.request_stop()
        worker.join(BOUND)


def test_job_finishing_normally_does_not_stop_the_loop() -> None:
    first, second = _lease(), _lease()
    queue = FakeQueue([first, second])
    both_done = threading.Event()
    handled: list[JobLease] = []

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        handled.append(lease)
        if len(handled) == 2:
            both_done.set()
        raise TerminalJobError("UNSUPPORTED_FORMAT")

    handler = ScriptedHandler(body)
    scheduler = _scheduler(queue, handler, poll_seconds=0.001)
    worker = threading.Thread(target=scheduler.run_forever, daemon=True)
    try:
        worker.start()
        assert both_done.wait(BOUND), "the loop did not claim the second job"
        # The failure is recorded just after the handler returns, so wait for it.
        for _ in range(int(BOUND / 0.001)):
            if len(queue.fails) == 2:
                break
            threading.Event().wait(0.001)
        assert handled == [first, second]
        assert queue.fails == [("UNSUPPORTED_FORMAT", False)] * 2
        assert handler.cancelled is False
    finally:
        scheduler.request_stop()
        worker.join(BOUND)
    assert not worker.is_alive()
