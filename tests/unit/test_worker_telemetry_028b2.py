"""MVP-028b2 worker telemetry: lease-loss counter, pipeline duration, periodic sampling.

Fakes only (no DB, no sleeps). Metric values are read as deltas because the registry is
process-global. The injected clock drives every duration and sampling decision.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import pytest

from dkms.application import job_gauges
from dkms.application.job_gauges import MetricsSampler
from dkms.application.job_queue import LeaseLost
from dkms.domain.jobs import JobLease
from dkms.telemetry.metrics import LEASE_LOST_TOTAL, flat_snapshot
from dkms.worker.handlers import RetryableJobError, TerminalJobError
from unit.test_worker_scheduler import (  # noqa: F401
    BOUND,
    FakeClock,
    FakeQueue,
    ScriptedHandler,
    _lease,
    _raise,
    _scheduler,
)


def _duration_count(outcome: str) -> float:
    return flat_snapshot().get(f"dkms_pipeline_duration_seconds_{outcome}_count", 0.0)


def _body_returning(lease: JobLease, should_stop: Callable[[], bool]) -> None:
    return None


def test_heartbeat_fence_loss_counts_one_lease_loss_and_a_lease_lost_duration() -> None:
    queue = FakeQueue([_lease()])
    queue.heartbeat_result = lambda count: False
    lost_before = LEASE_LOST_TOTAL.value()
    duration_before = _duration_count("lease_lost")

    def body(lease: JobLease, should_stop: Callable[[], bool]) -> None:
        for _ in range(10_000):
            if should_stop():
                raise RetryableJobError("OBJECT_STORE_UNAVAILABLE")
            threading.Event().wait(0.001)

    assert _scheduler(queue, ScriptedHandler(body), heartbeat_seconds=0.001).run_once() is True
    assert LEASE_LOST_TOTAL.value() - lost_before == 1
    assert _duration_count("lease_lost") - duration_before == 1
    assert queue.fails == []


def test_fail_fenced_out_counts_a_lease_loss_once() -> None:
    queue = FakeQueue([_lease()])
    queue.fail_error = LeaseLost(uuid4())
    lost_before = LEASE_LOST_TOTAL.value()
    duration_before = _duration_count("lease_lost")

    scheduler = _scheduler(queue, ScriptedHandler(_raise(TerminalJobError("CORRUPT_FILE"))))
    assert scheduler.run_once() is True
    assert LEASE_LOST_TOTAL.value() - lost_before == 1
    assert _duration_count("lease_lost") - duration_before == 1


def test_typed_failure_is_observed_as_failure_duration_without_lease_loss() -> None:
    queue = FakeQueue([_lease()])
    lost_before = LEASE_LOST_TOTAL.value()
    failure_before = _duration_count("failure")

    scheduler = _scheduler(queue, ScriptedHandler(_raise(TerminalJobError("CORRUPT_FILE"))))
    assert scheduler.run_once() is True
    assert queue.fails == [("CORRUPT_FILE", False)]
    assert LEASE_LOST_TOTAL.value() == lost_before
    assert _duration_count("failure") - failure_before == 1


def test_published_success_is_observed_as_success_duration() -> None:
    queue = FakeQueue([_lease()])
    queue.succeeded = True
    success_before = _duration_count("success")

    assert _scheduler(queue, ScriptedHandler(_body_returning)).run_once() is True
    assert _duration_count("success") - success_before == 1
    assert queue.fails == []


def test_duration_uses_the_injected_clock() -> None:
    queue = FakeQueue([_lease()])
    queue.succeeded = True
    readings = iter([100.0, 130.0])  # claim time, then completion time
    sum_before = flat_snapshot().get("dkms_pipeline_duration_seconds_success_sum", 0.0)

    scheduler = _scheduler(queue, ScriptedHandler(_body_returning), clock=lambda: next(readings))
    assert scheduler.run_once() is True
    sum_after = flat_snapshot()["dkms_pipeline_duration_seconds_success_sum"]
    assert sum_after - sum_before == pytest.approx(30.0)


def test_a_failing_tick_hook_never_stops_the_worker_loop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = FakeQueue([None, None, None])
    stop = threading.Event()
    ticks: list[int] = []

    def tick() -> None:
        ticks.append(1)
        if len(ticks) == 2:
            stop.set()
        raise RuntimeError("sampler down")

    scheduler = _scheduler(
        queue,
        ScriptedHandler(_body_returning),
        stop=stop,
        poll_seconds=0.001,
        on_tick=tick,
    )
    worker = threading.Thread(target=scheduler.run_forever, daemon=True)
    worker.start()
    worker.join(BOUND)
    assert not worker.is_alive()
    assert len(ticks) == 2


def test_metrics_sampler_runs_at_most_once_per_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    sampled: list[int] = []
    logged: list[dict[str, Any]] = []

    @contextmanager
    def begin() -> Any:
        yield object()

    class Factory:
        def begin(self) -> Any:
            return begin()

    def fake_sample(session: object) -> dict[str, int]:
        sampled.append(1)
        return {"queued": 0, "dead": 0}

    monkeypatch.setattr(job_gauges, "sample_job_gauges", fake_sample)
    monkeypatch.setattr(
        job_gauges.logger, "info", lambda msg, *a, **kw: logged.append(kw.get("extra", {}))
    )
    clock = FakeClock(step=0.0)
    sampler = MetricsSampler(Factory(), clock=clock, interval_seconds=30.0)  # type: ignore[arg-type]

    clock.now = 0.0
    sampler()
    clock.now = 10.0
    sampler()
    clock.now = 31.0
    sampler()
    assert len(sampled) == 2
    assert len(logged) == 2
    assert "metrics" in logged[0]
    assert all(isinstance(value, float) for value in logged[0]["metrics"].values())


def test_flat_snapshot_has_only_scalar_values_and_declared_names() -> None:
    snapshot = flat_snapshot()
    assert "dkms_lease_lost_total" in snapshot
    assert all(isinstance(v, float) for v in snapshot.values())
    assert not any("tenant" in key or "document" in key for key in snapshot)
