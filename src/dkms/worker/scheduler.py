"""Single-job scheduler for the worker process (MVP-016c, plan 8.2).

Per cycle: reap expired jobs at the cap, claim at most one job, run the handler in its own thread
while a parent thread heartbeats the lease, then record the outcome through the fenced queue.
No DB transaction is open while the handler runs: every queue call owns one short transaction.

Lease rules:
- A failed heartbeat (fence mismatch) sets ``lost``: ``should_stop()`` turns True, heartbeats stop
  and ``fail`` is never called afterwards.
- A heartbeat that raises (for example a DB outage) is retried at the next interval. The lease is
  considered extended at the claim, or at the last successful heartbeat, timed from just before
  the call that succeeded (conservative). When a failing heartbeat finds ``lease_seconds`` elapsed
  since then, the lease counts as expired locally: ``lost`` is set as for a fence mismatch, one
  warning is logged and heartbeats stop. A successful heartbeat resets the timer.
- ``LeaseLost`` from ``fail`` is swallowed and logged. Other errors from ``fail`` are logged; the
  lease then expires and the reaper or a later claim recovers the job.

Shutdown rules: a stop request (or a lost lease) starts the shutdown deadline. A handler still
running at the deadline gets ``cancel()`` if it implements :class:`AbandonableJobHandler`. The job
is then abandoned: the fenced lease is left untouched (no failure, no success) for recovery. An
abandoned job stops the loop: ``run_forever`` returns and claims nothing more, because the
abandoned handler may still be running and its cancel is permanent. The process then exits.

A handler that reports an interruption after a stop request, within the deadline, releases the
job: it is due at once and the claim does not count as an attempt (ADR-017).

Time and waiting are injected (``clock``, ``stop``); the only waits are Event timeouts.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Protocol

from dkms.application.job_queue import LeaseLost
from dkms.domain.jobs import JobLease
from dkms.telemetry.metrics import LEASE_LOST_TOTAL, PIPELINE_DURATION_SECONDS
from dkms.worker.handlers import AbandonableJobHandler, JobFailure, JobHandler

__all__ = [
    "HANDLER_RETURNED_CODE",
    "IDLE_POLL_SECONDS",
    "INTERNAL_ERROR_CODE",
    "SHUTDOWN_DEADLINE_SECONDS",
    "JobQueuePort",
    "Scheduler",
]

INTERNAL_ERROR_CODE: Final = "INTERNAL_ERROR"
HANDLER_RETURNED_CODE: Final = "HANDLER_RETURNED"
SHUTDOWN_DEADLINE_SECONDS: Final = 30.0
IDLE_POLL_SECONDS: Final = 1.0
REAP_LIMIT: Final = 10
# Codes a handler raises when should_stop() turns True.
_INTERRUPTED_CODES: Final = frozenset({"JOB_INTERRUPTED", "PARSE_INTERRUPTED"})
_SUPERVISE_TICK_SECONDS: Final = 0.1
_HEARTBEAT_JOIN_SECONDS: Final = 5.0

logger = logging.getLogger("dkms.worker")


class JobQueuePort(Protocol):
    """The queue operations the scheduler uses; :class:`JobQueue` satisfies it."""

    def reap(self, *, limit: int) -> int: ...

    def claim(self, worker_id: str, *, lease_seconds: int) -> JobLease | None: ...

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool: ...

    def fail(self, lease: JobLease, *, code: str, retryable: bool) -> None: ...

    def is_succeeded(self, lease: JobLease) -> bool: ...

    def release(self, lease: JobLease, *, code: str) -> None: ...


@dataclass
class _Outcome:
    error: BaseException | None = None
    returned: bool = False


class Scheduler:
    def __init__(
        self,
        queue: JobQueuePort,
        handler: JobHandler,
        *,
        worker_id: str,
        lease_seconds: int,
        heartbeat_seconds: float,
        stop: threading.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
        shutdown_deadline_seconds: float = SHUTDOWN_DEADLINE_SECONDS,
        poll_seconds: float = IDLE_POLL_SECONDS,
        reap_limit: int = REAP_LIMIT,
        supervise_tick_seconds: float = _SUPERVISE_TICK_SECONDS,
        on_tick: Callable[[], None] | None = None,
        can_claim: Callable[[], bool] | None = None,
    ) -> None:
        if lease_seconds <= 0 or heartbeat_seconds <= 0:
            raise ValueError("lease and heartbeat intervals must be positive")
        if heartbeat_seconds >= lease_seconds:
            raise ValueError("heartbeat interval must be shorter than the lease")
        if shutdown_deadline_seconds <= 0 or poll_seconds <= 0 or supervise_tick_seconds <= 0:
            raise ValueError("shutdown, poll and supervision intervals must be positive")
        if reap_limit < 1:
            raise ValueError("reap_limit must be positive")
        self._queue = queue
        self._handler = handler
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._stop = stop if stop is not None else threading.Event()
        self._clock = clock
        self._shutdown_deadline_seconds = shutdown_deadline_seconds
        self._poll_seconds = poll_seconds
        self._reap_limit = reap_limit
        self._supervise_tick_seconds = supervise_tick_seconds
        self._on_tick = on_tick
        # False while a dependency of the handler is down: nothing is claimed, so no attempt is
        # used up (ADR 019).
        self._can_claim = can_claim

    def request_stop(self) -> None:
        """Stop claiming new jobs; an in-flight job gets until the shutdown deadline."""
        self._stop.set()

    def run_once(self) -> bool:
        """Reap, then claim at most one job and run it. True when a job was claimed."""
        if self._stop.is_set():
            return False
        self._reap()
        if self._can_claim is not None and not self._can_claim():
            return False
        claimed_at = self._clock()
        lease = self._queue.claim(self._worker_id, lease_seconds=self._lease_seconds)
        if lease is None:
            return False
        logger.info("claimed job %s kind=%s attempt %d", lease.job_id, lease.kind, lease.attempt)
        if self._execute(lease, claimed_at):
            # The abandoned handler may still run in its daemon thread, and its parser stays
            # cancelled. This process must not claim again; the orchestrator restarts it.
            self._stop.set()
        return True

    def run_forever(self) -> None:
        """Loop until stop is requested. Idle waits use ``stop.wait`` so shutdown is prompt."""
        while not self._stop.is_set():
            self._tick()
            try:
                claimed = self.run_once()
            except Exception:
                logger.exception("worker cycle failed; retrying after the idle poll")
                claimed = False
            if not claimed:
                self._stop.wait(self._poll_seconds)
        logger.info("worker loop stopped")

    def _tick(self) -> None:
        """Periodic hook (metrics sampling). A failing hook never stops the worker loop."""
        if self._on_tick is None:
            return
        try:
            self._on_tick()
        except Exception:
            logger.warning("periodic worker hook failed; continuing", exc_info=True)

    @staticmethod
    def _observe_duration(claimed_at: float, clock_now: float, outcome: str) -> None:
        try:
            PIPELINE_DURATION_SECONDS.observe(
                max(0.0, clock_now - claimed_at), {"outcome": outcome}
            )
        except ValueError:  # never let a metric fault change job handling
            logger.debug("pipeline duration not recorded")

    def _reap(self) -> None:
        try:
            reaped = self._queue.reap(limit=self._reap_limit)
        except Exception:
            logger.exception("reap failed; claiming anyway")
            return
        if reaped:
            logger.warning("terminalized %d expired job(s) at the attempt cap", reaped)

    def _execute(self, lease: JobLease, claimed_at: float) -> bool:
        """Run one leased job. True when the job was abandoned at the shutdown deadline."""
        lost = threading.Event()
        halt = threading.Event()
        done = threading.Event()
        outcome = _Outcome()

        def should_stop() -> bool:
            return self._stop.is_set() or lost.is_set()

        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(lease, lost, halt, claimed_at),
            name="dkms-heartbeat",
            daemon=True,
        )
        runner = threading.Thread(
            target=self._run_handler,
            args=(lease, should_stop, outcome, done),
            name="dkms-handler",
            daemon=True,
        )
        heartbeat.start()
        runner.start()

        deadline: float | None = None
        while not done.wait(self._supervise_tick_seconds):
            if deadline is None and (self._stop.is_set() or lost.is_set()):
                deadline = self._clock() + self._shutdown_deadline_seconds
                logger.info(
                    "job %s: waiting for the handler until the shutdown deadline", lease.job_id
                )
            if deadline is not None and self._clock() >= deadline:
                halt.set()
                self._abandon(lease, lease_lost=lost.is_set())
                if lost.is_set():
                    LEASE_LOST_TOTAL.inc()
                    self._observe_duration(claimed_at, self._clock(), "lease_lost")
                else:
                    self._observe_duration(claimed_at, self._clock(), "failure")
                return True

        halt.set()
        heartbeat.join(timeout=_HEARTBEAT_JOIN_SECONDS)
        if lost.is_set():
            logger.warning("job %s: lease lost; no failure recorded (fenced)", lease.job_id)
            LEASE_LOST_TOTAL.inc()
            self._observe_duration(claimed_at, self._clock(), "lease_lost")
            return False
        label = self._record(lease, outcome)
        if label == "lease_lost":
            LEASE_LOST_TOTAL.inc()
        self._observe_duration(claimed_at, self._clock(), label)
        return False

    def _heartbeat_loop(
        self, lease: JobLease, lost: threading.Event, halt: threading.Event, claimed_at: float
    ) -> None:
        # Start of the last call that extended the lease (the claim, then each successful beat).
        extended_at = claimed_at
        while not halt.wait(self._heartbeat_seconds):
            sent_at = self._clock()
            try:
                alive = self._queue.heartbeat(lease, lease_seconds=self._lease_seconds)
            except Exception:
                now = self._clock()
                if now - extended_at >= self._lease_seconds:
                    lost.set()
                    logger.warning(
                        "job %s: heartbeats failed for %.0f s, so the lease expired locally; "
                        "treating it as lost",
                        lease.job_id,
                        now - extended_at,
                    )
                    return
                logger.exception(
                    "job %s: heartbeat failed; retrying at the next interval", lease.job_id
                )
                continue
            extended_at = sent_at
            if not alive:
                lost.set()
                logger.warning("job %s: heartbeat fence mismatch; lease lost", lease.job_id)
                return

    def _run_handler(
        self,
        lease: JobLease,
        should_stop: Callable[[], bool],
        outcome: _Outcome,
        done: threading.Event,
    ) -> None:
        try:
            self._handler.handle(lease, should_stop)
            outcome.returned = True
        except Exception as exc:
            outcome.error = exc
        finally:
            done.set()

    def _record(self, lease: JobLease, outcome: _Outcome) -> str:
        """Record the handler outcome through the fence. Returns the duration label (MVP-028b2).

        ``success`` only when publication already marked the job SUCCEEDED; ``lease_lost`` when the
        failure write was fenced out; otherwise ``failure``.
        """
        if outcome.error is None:
            if outcome.returned:
                # A normal return is accepted only when publication already marked the job
                # SUCCEEDED for this claim (MVP-022). Any other return is a failure. A failed
                # read is not a failure: the lease is left to expire and recovery re-runs it.
                try:
                    succeeded = self._queue.is_succeeded(lease)
                except Exception:
                    logger.exception(
                        "job %s: could not confirm success; lease expiry will recover it",
                        lease.job_id,
                    )
                    return "failure"
                if succeeded:
                    logger.info("job %s: succeeded (published)", lease.job_id)
                    return "success"
            code = HANDLER_RETURNED_CODE if outcome.returned else INTERNAL_ERROR_CODE
            logger.error(
                "job %s: handler finished without a failure code or a published job",
                lease.job_id,
            )
            return self._fail(lease, code=code, retryable=True)
        if isinstance(outcome.error, JobFailure):
            logger.warning(
                "job %s: typed failure code=%s retryable=%s",
                lease.job_id,
                outcome.error.code,
                outcome.error.retryable,
            )
            if self._stop.is_set() and outcome.error.code in _INTERRUPTED_CODES:
                return self._release(lease, code=outcome.error.code)
            return self._fail(lease, code=outcome.error.code, retryable=outcome.error.retryable)
        logger.error(
            "job %s: unexpected handler error; recording %s",
            lease.job_id,
            INTERNAL_ERROR_CODE,
            exc_info=outcome.error,
        )
        return self._fail(lease, code=INTERNAL_ERROR_CODE, retryable=True)

    def _fail(self, lease: JobLease, *, code: str, retryable: bool) -> str:
        """Record a failure through the fence. Returns ``lease_lost`` or ``failure``."""
        return self._write(lease, lambda: self._queue.fail(lease, code=code, retryable=retryable))

    def _release(self, lease: JobLease, *, code: str) -> str:
        """Hand back an interrupted job through the fence. Same labels as :meth:`_fail`."""
        return self._write(lease, lambda: self._queue.release(lease, code=code))

    def _write(self, lease: JobLease, write: Callable[[], None]) -> str:
        try:
            write()
        except LeaseLost:
            logger.warning(
                "job %s: lease lost before the failure was recorded; ignored", lease.job_id
            )
            return "lease_lost"
        except Exception:
            logger.exception(
                "job %s: could not record the failure; lease expiry will recover it", lease.job_id
            )
        return "failure"

    def _abandon(self, lease: JobLease, *, lease_lost: bool) -> None:
        handler = self._handler
        if isinstance(handler, AbandonableJobHandler):
            try:
                handler.cancel()
            except Exception:
                logger.exception("job %s: handler cancel hook failed", lease.job_id)
        reason = "lease lost" if lease_lost else "shutdown deadline reached"
        logger.warning(
            "job %s abandoned (%s): fenced lease left for recovery; no failure or success "
            "recorded; the worker exits without claiming another job",
            lease.job_id,
            reason,
        )
