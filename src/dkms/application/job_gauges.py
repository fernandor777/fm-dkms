"""Job-state gauges and the periodic metrics snapshot log (MVP-028b2).

``sample_job_gauges`` reads aggregate job counts (no tenant, document or job identifiers) and sets
``dkms_jobs{state=queued|dead}``. ``MetricsSampler`` runs that sample and one ``metrics_snapshot``
log line at most every ``interval_seconds``, timed by an injected clock. It is called from the
worker loop; the API does not sample.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Final

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import JobRepository
from dkms.telemetry.metrics import JOBS_GAUGE, flat_snapshot

__all__ = ["DEFAULT_SAMPLE_INTERVAL_SECONDS", "MetricsSampler", "sample_job_gauges"]

DEFAULT_SAMPLE_INTERVAL_SECONDS: Final = 30.0
_QUEUED_STATES: Final = ("PENDING", "RETRY_WAIT")

logger = logging.getLogger("dkms.metrics")


def sample_job_gauges(session: Session) -> dict[str, int]:
    """Set ``dkms_jobs`` from a COUNT on ``processing_jobs``. Returns the sampled values."""
    counts = JobRepository(session).count_by_state()
    queued = sum(counts.get(state, 0) for state in _QUEUED_STATES)
    dead = counts.get("DEAD", 0)
    JOBS_GAUGE.set(float(queued), {"state": "queued"})
    JOBS_GAUGE.set(float(dead), {"state": "dead"})
    return {"queued": queued, "dead": dead}


class MetricsSampler:
    """Callable for the worker loop: samples and logs at most once per interval."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        clock: Callable[[], float] = time.monotonic,
        interval_seconds: float = DEFAULT_SAMPLE_INTERVAL_SECONDS,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self._sessions = session_factory
        self._clock = clock
        self._interval = interval_seconds
        self._last: float | None = None

    def __call__(self) -> None:
        now = self._clock()
        if self._last is not None and now - self._last < self._interval:
            return
        # Recorded before the query: a failing sample is retried at the next interval, not per loop.
        self._last = now
        with self._sessions.begin() as session:
            sample_job_gauges(session)
        logger.info("metrics_snapshot", extra={"metrics": flat_snapshot()})
