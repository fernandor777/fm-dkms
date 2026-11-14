"""REFRESH_LEXICAL backfill: enqueue jobs for stale active generations (S11-014e4, ADR-014).

A READY generation is stale when its ``lexical_fingerprint`` is NULL or differs from
``compute_lexical_fingerprint(settings)`` of the running process. This service finds the stale
ACTIVE generations, decides for each version whether a refresh may be enqueued, and inserts one
PENDING ``REFRESH_LEXICAL`` job per eligible version. The worker then runs the copy handler
(S11-014e3). The version's state, its active pointer and its generations are never changed here.

Eligibility (one definition, in ``adapters/db/repositories/refresh_backfill.py``). A version is
enqueued when all of these hold, and the first failing check is its skip reason:

1. ``no_complete_embedding``: the source has no ``generation_embedding_status`` row in COMPLETE.
2. ``extraction_not_ready``: the source has no extraction in state READY.
3. ``active_job_exists``: the version has a PENDING, LEASED or RETRY_WAIT job of any kind. A pending
   REINDEX_VERSION or INDEX_VERSION blocks the refresh, and a pending refresh blocks a reindex.
4. ``dead_refresh_exists``: the newest REFRESH_LEXICAL job of the version is DEAD. Skipped unless
   ``retry_dead`` is set.

Run keys (idempotency). ``run_key = uuid5(REFRESH_RUN_KEY_NAMESPACE, "<source generation id>:
<lexical fingerprint>")``. The unique index ``uq_processing_jobs_run`` and the one-active index
then make a second run a no-op. With ``retry_dead``, a version whose newest refresh job is DEAD
gets a fresh ``uuid4`` run key, because the DEAD job already holds the derived key. The job's
``pipeline_fingerprint`` is the SOURCE generation's: the refresh preflight refuses any other value.

Waves. The candidates are read in keyset pages of ``page_size``, ordered by the source generation
``(created_at, id)``. Each page is one short transaction: the classification and, in apply mode, the
inserts and one audit row per tenant. ``limit`` bounds the eligible versions of one run (the jobs
enqueued in apply mode). The dry run is read-only (``SET TRANSACTION READ ONLY``) and writes
nothing.

Logging carries counts only. No title, content, identifier, tenant, document, version or job ID is
logged or reported.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository
from dkms.adapters.db.repositories.refresh_backfill import RefreshBackfillRepository
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.identity import SYSTEM_RECONCILE_USER_ID

__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_PAGE_SIZE",
    "MAX_LIMIT",
    "MAX_PAGE_SIZE",
    "REFRESH_RUN_KEY_NAMESPACE",
    "SKIP_ACTIVE_JOB_EXISTS",
    "SKIP_DEAD_REFRESH_EXISTS",
    "SKIP_EXTRACTION_NOT_READY",
    "SKIP_INSERT_CONFLICT",
    "SKIP_NO_COMPLETE_EMBEDDING",
    "EnqueueReport",
    "RefreshBackfillService",
    "StatusReport",
    "new_retry_run_key",
    "refresh_run_key",
    "skip_reason",
]

# Fixed namespace of the run keys. Changing it changes every run key, so a rerun would enqueue
# again; the one-active index still prevents a duplicate active job. Do not change it.
REFRESH_RUN_KEY_NAMESPACE: Final = UUID("1631a83b-eb3e-4c5a-92da-6e67805642ee")

DEFAULT_LIMIT: Final = 100
MAX_LIMIT: Final = 10_000
DEFAULT_PAGE_SIZE: Final = 100
MAX_PAGE_SIZE: Final = 1_000
REPORT_SCHEMA_VERSION: Final = 1

MODE_APPLY: Final = "apply"
MODE_DRY_RUN: Final = "dry-run"

SKIP_NO_COMPLETE_EMBEDDING: Final = "no_complete_embedding"
SKIP_EXTRACTION_NOT_READY: Final = "extraction_not_ready"
SKIP_ACTIVE_JOB_EXISTS: Final = "active_job_exists"
SKIP_DEAD_REFRESH_EXISTS: Final = "dead_refresh_exists"
# Apply mode only: the guarded insert returned no row (a concurrent run or job took the version).
SKIP_INSERT_CONFLICT: Final = "insert_conflict"

_DEAD: Final = "DEAD"
_REQUEST_ID_PREFIX: Final = "refresh-lexical-"
_OUTCOME_SUCCESS: Final = audit.SUCCESS
_STATUS_KEYS: Final = ("PENDING", "LEASED", "RETRY_WAIT", "DEAD")


def refresh_run_key(source_generation_id: UUID, current_fingerprint: str) -> UUID:
    """The deterministic run key of a refresh of one source generation to one lexical identity."""
    return uuid.uuid5(REFRESH_RUN_KEY_NAMESPACE, f"{source_generation_id}:{current_fingerprint}")


def new_retry_run_key() -> UUID:
    """A fresh run key, used only to re-enqueue a version whose newest refresh job is DEAD."""
    return uuid.uuid4()


def skip_reason(
    *,
    embedding_complete: bool,
    extraction_ready: bool,
    active_job_exists: bool,
    last_refresh_status: str | None,
    retry_dead: bool,
) -> str | None:
    """The first failing eligibility check, or None when the version is eligible. Pure."""
    if not embedding_complete:
        return SKIP_NO_COMPLETE_EMBEDDING
    if not extraction_ready:
        return SKIP_EXTRACTION_NOT_READY
    if active_job_exists:
        return SKIP_ACTIVE_JOB_EXISTS
    if last_refresh_status == _DEAD and not retry_dead:
        return SKIP_DEAD_REFRESH_EXISTS
    return None


@dataclass(frozen=True)
class EnqueueReport:
    mode: str
    limit: int
    retry_dead: bool
    limit_reached: bool
    scanned: int
    eligible: int
    enqueued: int
    would_enqueue: int
    waves: int
    skipped: Mapping[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": REPORT_SCHEMA_VERSION,
            "command": "enqueue",
            "mode": self.mode,
            "limit": self.limit,
            "retry_dead": self.retry_dead,
            "limit_reached": self.limit_reached,
            "counts": {
                "scanned": self.scanned,
                "eligible": self.eligible,
                "enqueued": self.enqueued,
                "would_enqueue": self.would_enqueue,
                "waves": self.waves,
                "skipped": {key: self.skipped[key] for key in sorted(self.skipped)},
            },
        }

    def to_json(self) -> str:
        return _dump(self.to_dict())


@dataclass(frozen=True)
class StatusReport:
    current: int
    stale: int
    refresh_jobs: Mapping[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": REPORT_SCHEMA_VERSION,
            "command": "status",
            "active_generations": {
                "current": self.current,
                "stale": self.stale,
                "total": self.current + self.stale,
            },
            "refresh_jobs": {key.lower(): self.refresh_jobs.get(key, 0) for key in _STATUS_KEYS},
        }

    def to_json(self) -> str:
        return _dump(self.to_dict())


def _dump(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False)


@dataclass
class _Wave:
    """Counts of one committed transaction (one page)."""

    fetched: int = 0
    scanned: int = 0
    eligible: int = 0
    enqueued: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    last: tuple[datetime, UUID] | None = None


@dataclass
class _Totals:
    scanned: int = 0
    eligible: int = 0
    enqueued: int = 0
    waves: int = 0
    skipped: Counter[str] = field(default_factory=Counter)

    def add(self, wave: _Wave) -> None:
        self.scanned += wave.scanned
        self.eligible += wave.eligible
        self.enqueued += wave.enqueued
        self.skipped.update(wave.skipped)
        self.waves += 1


class RefreshBackfillService:
    """Enqueues and reports REFRESH_LEXICAL work. One instance per CLI run; holds no transaction.

    ``tenant_id`` (optional) restricts every query and insert to one tenant. ``limit`` bounds the
    eligible versions of one ``enqueue`` call; ``page_size`` bounds each wave.
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        *,
        limit: int = DEFAULT_LIMIT,
        page_size: int = DEFAULT_PAGE_SIZE,
        tenant_id: str | None = None,
        retry_dead: bool = False,
        request_id: str | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        self._sessions = session_factory
        self._uow = UnitOfWork(session_factory)
        self._limit = limit
        self._page_size = page_size
        self._tenant_id = tenant_id
        self._retry_dead = retry_dead
        self._request_id = request_id or f"{_REQUEST_ID_PREFIX}{uuid.uuid4().hex}"
        self._progress = progress or (lambda _line: None)
        self._current = compute_lexical_fingerprint(settings)
        self._max_attempts = settings.worker_max_attempts

    # -- enqueue -----------------------------------------------------------------------------

    def enqueue(self, *, apply: bool) -> EnqueueReport:
        """Classify stale versions in waves; insert and audit each wave only when ``apply``."""
        totals = _Totals()
        after: tuple[datetime, UUID] | None = None
        while True:
            wave = self._wave(apply=apply, after=after, budget=self._limit - totals.eligible)
            if wave.fetched == 0:
                break
            totals.add(wave)
            self._progress(
                f"refresh-lexical enqueue: wave {totals.waves} scanned={wave.scanned} "
                f"eligible={wave.eligible} enqueued={wave.enqueued}"
            )
            if totals.eligible >= self._limit:
                break
            if wave.fetched < self._page_size or wave.last is None:
                break
            after = wave.last
        limit_reached = totals.eligible >= self._limit
        return EnqueueReport(
            mode=MODE_APPLY if apply else MODE_DRY_RUN,
            limit=self._limit,
            retry_dead=self._retry_dead,
            limit_reached=limit_reached,
            scanned=totals.scanned,
            eligible=totals.eligible,
            enqueued=totals.enqueued,
            would_enqueue=0 if apply else totals.eligible,
            waves=totals.waves,
            skipped=dict(totals.skipped),
        )

    def _wave(self, *, apply: bool, after: tuple[datetime, UUID] | None, budget: int) -> _Wave:
        """One page in one short transaction. Read-only unless ``apply``."""
        wave = _Wave()
        with self._transaction(read_only=not apply) as session:
            repo = RefreshBackfillRepository(session)
            page = repo.candidate_page(
                current_fingerprint=self._current,
                tenant_id=self._tenant_id,
                after=after,
                page_size=self._page_size,
            )
            wave.fetched = len(page)
            chosen: list[RowMapping] = []
            for row in page:
                reason = skip_reason(
                    embedding_complete=bool(row["embedding_complete"]),
                    extraction_ready=bool(row["extraction_ready"]),
                    active_job_exists=bool(row["active_job_exists"]),
                    last_refresh_status=row["last_refresh_status"],
                    retry_dead=self._retry_dead,
                )
                if reason is not None:
                    wave.scanned += 1
                    wave.skipped[reason] += 1
                    continue
                if len(chosen) >= budget:
                    # An eligible row that the budget does not cover: not examined, not counted.
                    break
                wave.scanned += 1
                chosen.append(row)
            wave.eligible = len(chosen)
            if apply:
                self._insert_wave(session, repo, chosen, wave)
            if page:
                wave.last = (page[-1]["generation_created_at"], page[-1]["source_generation_id"])
        return wave

    def _insert_wave(
        self,
        session: Session,
        repo: RefreshBackfillRepository,
        chosen: list[RowMapping],
        wave: _Wave,
    ) -> None:
        """Insert the chosen versions and one audit row per tenant, in the same transaction."""
        per_tenant: Counter[str] = Counter()
        for row in chosen:
            source_generation_id: UUID = row["source_generation_id"]
            # A retry of a DEAD refresh needs a fresh key: the DEAD job holds the derived one.
            retry = self._retry_dead and row["last_refresh_status"] == _DEAD
            inserted_tenant = repo.insert_refresh_job(
                job_id=uuid.uuid4(),
                tenant_id=str(row["tenant_id"]),
                version_id=row["version_id"],
                source_generation_id=source_generation_id,
                current_fingerprint=self._current,
                run_key=new_retry_run_key()
                if retry
                else refresh_run_key(source_generation_id, self._current),
                max_attempts=self._max_attempts,
            )
            if inserted_tenant is None:
                wave.skipped[SKIP_INSERT_CONFLICT] += 1
                continue
            per_tenant[inserted_tenant] += 1
            wave.enqueued += 1
        audit_repo = AuditRepository(session)
        for tenant, count in sorted(per_tenant.items()):
            audit_repo.insert(
                event_id=uuid.uuid4(),
                tenant_id=tenant,
                actor_user_id=SYSTEM_RECONCILE_USER_ID,
                request_id=self._request_id,
                action=audit.REFRESH_LEXICAL_ENQUEUED,
                outcome=_OUTCOME_SUCCESS,
                document_id=None,
                document_version_id=None,
                collection_id=None,
                metadata={"enqueued": count, "retry_dead": self._retry_dead},
            )

    # -- status ------------------------------------------------------------------------------

    def status(self) -> StatusReport:
        """Counts only, in one read-only transaction (no tenant filter: aggregates)."""
        with self._transaction(read_only=True) as session:
            repo = RefreshBackfillRepository(session)
            current, stale = repo.count_active_generations(current_fingerprint=self._current)
            jobs = repo.count_refresh_jobs()
        return StatusReport(current=current, stale=stale, refresh_jobs=jobs)

    # -- transactions ------------------------------------------------------------------------

    @contextmanager
    def _transaction(self, *, read_only: bool) -> Iterator[Session]:
        if not read_only:
            with self._uow.transaction() as session:
                yield session
            return
        with self._sessions.begin() as session:
            session.execute(text("SET TRANSACTION READ ONLY"))
            yield session
