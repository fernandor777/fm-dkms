"""Indexing pipeline job handler (MVP-021b).

:class:`IndexingPipelineHandler` runs :meth:`IndexingService.stage` for one leased job and then
hands the receipt to an injected ``publish`` callable. It never marks a job SUCCEEDED.

The default ``publish`` raises ``RetryableJobError("PUBLICATION_PENDING")``. Nothing becomes
searchable and the job is never reported successful until MVP-022 supplies the publication step.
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
    """Default publish until MVP-022: the staged generation is never made searchable here."""
    raise RetryableJobError(PUBLICATION_PENDING_CODE)


class IndexingPipelineHandler:
    """``JobHandler`` for INDEX_VERSION and REINDEX_VERSION jobs (stage, then publish)."""

    def __init__(
        self,
        service: IndexingService,
        job_queue: LeaseProgress,
        *,
        publish: PublishFn = publication_pending,
    ) -> None:
        self._service = service
        self._queue = job_queue
        self._publish = publish

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        try:
            receipt = self._service.stage(lease, should_stop)
        except LeaseLost:
            raise RetryableJobError(LEASE_LOST_CODE) from None
        try:
            self._queue.set_step(lease, JobStep.PUBLISH)
            self._publish(lease, receipt)
        except LeaseLost:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise RetryableJobError(LEASE_LOST_CODE) from None
        except BaseException:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise

    def cancel(self) -> None:
        self._service.cancel()
