"""Job handler contract for the worker shell (MVP-016c, plan 8.2).

A handler performs the work of one leased job. Only publication marks a job ``SUCCEEDED`` (MVP-022,
inside the publication transaction). A handler that returns normally is accepted only when the job
is already ``SUCCEEDED`` for this claim; otherwise it is recorded as a retryable
``HANDLER_RETURNED`` failure.

Failure contract: raise :class:`RetryableJobError` or :class:`TerminalJobError` with a typed
upper-snake code. Any other exception is recorded as retryable ``INTERNAL_ERROR``; its stack trace
goes only to the private log. Codes are the only failure detail that reaches ``processing_jobs``.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from typing import ClassVar, Final, Protocol, runtime_checkable

from dkms.domain.jobs import JobLease

__all__ = [
    "AbandonableJobHandler",
    "BlockingTestHandler",
    "JobFailure",
    "JobHandler",
    "RetryableJobError",
    "TerminalJobError",
    "UnimplementedHandler",
]

PIPELINE_NOT_IMPLEMENTED_CODE: Final = "PIPELINE_NOT_IMPLEMENTED"
_ERROR_CODE: Final = re.compile(r"[A-Z][A-Z0-9_]{0,127}")

logger = logging.getLogger("dkms.worker.handlers")


class JobFailure(Exception):
    """Typed handler failure. ``code`` is the only public detail; it is never a message."""

    retryable: ClassVar[bool] = False

    def __init__(self, code: str) -> None:
        if _ERROR_CODE.fullmatch(code) is None:
            raise ValueError("error code must be an upper-case typed identifier")
        super().__init__(code)
        self.code = code


class RetryableJobError(JobFailure):
    """Transient failure (object store or model outage, recoverable DB disconnect)."""

    retryable: ClassVar[bool] = True


class TerminalJobError(JobFailure):
    """Permanent failure (unsupported, encrypted or corrupt input, exceeded limits)."""

    retryable: ClassVar[bool] = False


class JobHandler(Protocol):
    """Runs one leased job. ``should_stop()`` turns True on shutdown or after a lease loss.

    The handler must not hold a DB transaction and must not record success itself; a successful
    publication (MVP-022) marks the job SUCCEEDED in its own transaction, and a normal return is
    accepted only after the scheduler confirms that state. A handler that can be interrupted
    should poll ``should_stop`` and return or raise. The scheduler never waits past the shutdown
    deadline for a handler.
    """

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None: ...


@runtime_checkable
class AbandonableJobHandler(Protocol):
    """Optional hook: ``cancel()`` is called once when the shutdown deadline passes.

    MVP-018 uses it to kill the OCR child process. It must return promptly and must not record
    job state; the scheduler leaves the fenced lease for recovery. Cancellation is permanent: the
    worker process exits after cancel() (the scheduler stops claiming), so a cancelled handler
    never runs another job.
    """

    def cancel(self) -> None: ...


class UnimplementedHandler:
    """Placeholder until the pipeline (MVP-021) exists: fails every job visibly, never succeeds."""

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        raise TerminalJobError(PIPELINE_NOT_IMPLEMENTED_CODE)


class BlockingTestHandler:
    """Test-only seam (``DKMS_WORKER_TEST_HANDLER=block``, honored only in ``test`` environment).

    It ignores ``should_stop`` and blocks until the process is killed, so a subprocess test can
    verify that a past-deadline shutdown leaves the lease untouched.
    """

    def __init__(self) -> None:
        self._never = threading.Event()

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        logger.info("test handler blocking on job %s", lease.job_id)
        self._never.wait()

    def cancel(self) -> None:
        return None
