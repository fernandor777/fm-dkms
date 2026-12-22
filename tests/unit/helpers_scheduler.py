"""Shared fakes of the worker scheduler tests (moved in S11-017b, unchanged)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from dkms.domain.jobs import JobKind, JobLease
from dkms.worker.scheduler import (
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
        self.releases: list[str] = []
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

    def release(self, lease: JobLease, *, code: str) -> None:
        self.calls.append("release")
        if self.fail_error is not None:
            raise self.fail_error
        self.releases.append(code)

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
