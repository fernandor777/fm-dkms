"""REFRESH_LEXICAL job handler (S11-014e3, ADR-014).

:class:`RefreshLexicalHandler` runs :meth:`RefreshLexicalService.stage` for one leased job, then
publishes the copy with the source generation as the expected active generation. It mirrors the
indexing pipeline handler's failure conventions:

- a lost lease while staging, or while publishing, is ``RetryableJobError("LEASE_LOST")``;
- a publication denial is mapped by :func:`refresh_publication_failure`. A changed active generation
  (``GENERATION_MISMATCH``) is the terminal ``REFRESH_SOURCE_CHANGED``;
- every failure after the copy's generation row exists marks that BUILDING generation FAILED first.
  The ACTIVE generation is never written.

When the version is already current, the service records SUCCEEDED itself and the handler returns
normally. The scheduler accepts that return only because the job is SUCCEEDED for this claim.

The handler is not abandonable: it has no child process to cancel.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from dkms.application.job_queue import LeaseLost
from dkms.application.publication_service import (
    GENERATION_MISMATCH,
    LEASE_LOST,
    PublicationDenied,
    PublicationService,
)
from dkms.application.refresh_lexical_service import (
    REFRESH_SOURCE_CHANGED,
    LeaseProgress,
    RefreshLexicalService,
)
from dkms.domain.jobs import JobLease, JobStep
from dkms.worker.handlers import JobFailure, RetryableJobError, TerminalJobError
from dkms.worker.pause_seam import NoPause, PauseHook

__all__ = ["LEASE_LOST_CODE", "RefreshLexicalHandler", "refresh_publication_failure"]

LEASE_LOST_CODE: Final = LEASE_LOST


def refresh_publication_failure(denial: PublicationDenied) -> JobFailure:
    """Map a publication denial of a refresh to the handler failure contract.

    ``GENERATION_MISMATCH`` means the version's active generation (or the receipt's generation
    state) no longer matches what the refresh read. It is terminal and reported as
    ``REFRESH_SOURCE_CHANGED``. ``LEASE_LOST`` is retryable. Any other denial is terminal with the
    ``PUBLICATION_`` prefix, as for index jobs.
    """
    if denial.code == GENERATION_MISMATCH:
        return TerminalJobError(REFRESH_SOURCE_CHANGED)
    if denial.code == LEASE_LOST:
        return RetryableJobError(LEASE_LOST)
    return TerminalJobError("PUBLICATION_" + denial.code)


class RefreshLexicalHandler:
    """``JobHandler`` for REFRESH_LEXICAL jobs: stage the copy, then publish it with the guard."""

    def __init__(
        self,
        service: RefreshLexicalService,
        job_queue: LeaseProgress,
        *,
        publication: PublicationService,
        pause: PauseHook | None = None,
    ) -> None:
        self._service = service
        self._queue = job_queue
        self._publication = publication
        self._pause: PauseHook = pause if pause is not None else NoPause()

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        try:
            refreshed = self._service.stage(lease, should_stop)
        except LeaseLost:
            raise RetryableJobError(LEASE_LOST_CODE) from None
        if refreshed is None:
            return  # already current: the service recorded SUCCEEDED for this claim
        receipt = refreshed.receipt
        try:
            self._queue.set_step(lease, JobStep.PUBLISH)
            self._pause.reached("before_publish", should_stop)  # test-only seam (ADR 013)
            self._publication.publish(
                lease,
                receipt,
                expected_active_generation_id=refreshed.source_generation_id,
            )
        except PublicationDenied as denial:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise refresh_publication_failure(denial) from None
        except LeaseLost:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise RetryableJobError(LEASE_LOST_CODE) from None
        except BaseException:
            self._service.abandon_generation(lease, receipt.generation_id)
            raise
