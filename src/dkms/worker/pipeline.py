"""Indexing pipeline job handler (MVP-021b).

:class:`IndexingPipelineHandler` runs :meth:`IndexingService.stage` for one leased job and then
hands the receipt to an injected ``publish`` callable. It never marks a job SUCCEEDED.

``publish`` is required. The worker passes the fenced publication step (MVP-022), which is the only
place a job becomes SUCCEEDED. ``publication_pending`` remains for tests that check the
not-published path; it raises ``RetryableJobError("PUBLICATION_PENDING")``.
Because a retry claims a fresh generation, the generation of a failed publication attempt is
marked FAILED here (in its own short transaction) before the failure is re-raised, so that no
BUILDING output of an abandoned attempt is left behind by this handler.

``cancel()`` is forwarded to the parsing child through the service, as the scheduler's
shutdown hook requires (:class:`dkms.worker.handlers.AbandonableJobHandler`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from dkms.application.indexing_service import IndexingService, LeaseProgress
from dkms.application.job_queue import LeaseLost
from dkms.domain.indexing import GenerationReceipt
from dkms.domain.jobs import JobLease, JobStep
from dkms.worker.handlers import RetryableJobError
from dkms.worker.pause_seam import NoPause, PauseHook

__all__ = [
    "LEASE_LOST_CODE",
    "PUBLICATION_PENDING_CODE",
    "IndexingPipelineHandler",
    "PublishFn",
    "publication_pending",
]

PUBLICATION_PENDING_CODE: Final = "PUBLICATION_PENDING"
LEASE_LOST_CODE: Final = "LEASE_LOST"

PublishFn = Callable[[JobLease, GenerationReceipt], None]


def publication_pending(lease: JobLease, receipt: GenerationReceipt) -> None:
    """Explicit not-published path (tests only): the staged generation is never made searchable."""
    raise RetryableJobError(PUBLICATION_PENDING_CODE)


class IndexingPipelineHandler:
    """``JobHandler`` for INDEX_VERSION and REINDEX_VERSION jobs (stage, then publish)."""

    def __init__(
        self,
        service: IndexingService,
        job_queue: LeaseProgress,
        *,
        publish: PublishFn,
        pause: PauseHook | None = None,
    ) -> None:
        self._service = service
        self._queue = job_queue
        self._publish = publish
        self._pause: PauseHook = pause if pause is not None else NoPause()

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        try:
            receipt = self._service.stage(lease, should_stop)
        except LeaseLost:
            raise RetryableJobError(LEASE_LOST_CODE) from None
        try:
            self._queue.set_step(lease, JobStep.PUBLISH)
            self._pause.reached("before_publish", should_stop)  # test-only seam (ADR 013)
            self._publish(lease, receipt)
        except LeaseLost:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise RetryableJobError(LEASE_LOST_CODE) from None
        except BaseException:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise

    def cancel(self) -> None:
        self._service.cancel()
