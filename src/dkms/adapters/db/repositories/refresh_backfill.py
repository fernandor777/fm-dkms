"""Queries for the REFRESH_LEXICAL backfill (S11-014e4, ADR-014 addendum S11-014e4).

The backfill is an operator capability run through the runtime role (``DKMS_DATABASE_URL``). It is
cross-tenant unless a tenant filter is given. The statements below are the single eligibility
definition: the classification SELECT (``candidate_page``) and the guarded INSERT
(``insert_refresh_job``) share the same predicates, so a version that stops being eligible between
the two statements is not enqueued.

Repositories never begin, commit or roll back. The service owns each short transaction.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

__all__ = ["RefreshBackfillRepository"]

# The active generation of a version, READY, read with the same tenant, document and version
# predicates as the refresh source read (repositories/indexing.py, _READ_REFRESH_SOURCE_SQL).
# S11-016b: the documents join carries the purge gate, so a purged document is never a candidate,
# never enqueued and never counted (status). The backfill reads no document content.
_ACTIVE_READY_JOIN: Final = """
FROM document_versions v
JOIN index_generations g
  ON g.tenant_id = v.tenant_id
 AND g.document_id = v.document_id
 AND g.document_version_id = v.id
 AND g.id = v.active_index_generation_id
JOIN documents d
  ON d.tenant_id = v.tenant_id
 AND d.id = v.document_id
 AND d.purge_state IS NULL
"""

_EXTRACTION_READY: Final = """EXISTS (
    SELECT 1
    FROM extractions e
    WHERE e.tenant_id = g.tenant_id
      AND e.index_generation_id = g.id
      AND e.status = 'READY'
)"""

_EMBEDDING_COMPLETE: Final = """EXISTS (
    SELECT 1
    FROM generation_embedding_status s
    WHERE s.tenant_id = g.tenant_id
      AND s.index_generation_id = g.id
      AND s.state = 'COMPLETE'
)"""

# One active job of any kind blocks a refresh. The partial unique index
# uq_processing_jobs_one_active_per_version covers the same statuses; this predicate makes the
# skip explicit before the insert is attempted.
_ACTIVE_JOB: Final = """EXISTS (
    SELECT 1
    FROM processing_jobs j
    WHERE j.tenant_id = v.tenant_id
      AND j.document_version_id = v.id
      AND j.status IN ('PENDING', 'LEASED', 'RETRY_WAIT')
)"""

# One page of stale active generations after the keyset cursor, in (created_at, id) order of the
# source generation. ``last_refresh_status`` is the status of the newest REFRESH_LEXICAL job of the
# version (NULL when it has none). ``current_fingerprint`` is the lexical identity of this process.
CANDIDATE_PAGE_SQL: Final = f"""
SELECT g.created_at AS generation_created_at,
       g.id AS source_generation_id,
       v.tenant_id AS tenant_id,
       v.id AS version_id,
       {_ACTIVE_JOB} AS active_job_exists,
       (
         SELECT r.status
         FROM processing_jobs r
         WHERE r.tenant_id = v.tenant_id
           AND r.document_version_id = v.id
           AND r.kind = 'REFRESH_LEXICAL'
         ORDER BY r.created_at DESC, r.id DESC
         LIMIT 1
       ) AS last_refresh_status,
       {_EXTRACTION_READY} AS extraction_ready,
       {_EMBEDDING_COMPLETE} AS embedding_complete
{_ACTIVE_READY_JOIN}
WHERE g.status = 'READY'
  AND g.lexical_fingerprint IS DISTINCT FROM CAST(:current_fingerprint AS char(64))
  AND (CAST(:tenant_id AS text) IS NULL OR v.tenant_id = CAST(:tenant_id AS text))
  AND (
    CAST(:after_created_at AS timestamptz) IS NULL
    OR (g.created_at, g.id)
       > (CAST(:after_created_at AS timestamptz), CAST(:after_generation_id AS uuid))
  )
ORDER BY g.created_at, g.id
LIMIT :page_size
"""

# The guarded insert of one REFRESH_LEXICAL job. The job takes the SOURCE generation's
# pipeline_fingerprint: the refresh preflight refuses a mismatch (ADR-014 S11-014e3 addendum). The
# predicates repeat the classification, so a race between the two statements is decided here. The
# ON CONFLICT DO NOTHING without a target absorbs every unique violation: the one-active-job index,
# and the run-key index for a run key that already exists. Zero returned rows means "not inserted".
INSERT_REFRESH_JOB_SQL: Final = f"""
INSERT INTO processing_jobs (
    id, tenant_id, document_id, document_version_id, kind, pipeline_fingerprint, run_key,
    status, attempts, max_attempts, next_attempt_at, claim_generation
)
SELECT CAST(:job_id AS uuid),
       v.tenant_id,
       v.document_id,
       v.id,
       'REFRESH_LEXICAL',
       g.pipeline_fingerprint,
       CAST(:run_key AS uuid),
       'PENDING',
       0,
       CAST(:max_attempts AS integer),
       clock_timestamp(),
       0
{_ACTIVE_READY_JOIN}
WHERE v.tenant_id = :tenant_id
  AND v.id = :version_id
  AND g.id = :source_generation_id
  AND g.status = 'READY'
  AND g.lexical_fingerprint IS DISTINCT FROM CAST(:current_fingerprint AS char(64))
  AND {_EXTRACTION_READY}
  AND {_EMBEDDING_COMPLETE}
  AND NOT {_ACTIVE_JOB}
ON CONFLICT DO NOTHING
RETURNING tenant_id
"""

# Status: active READY generations by lexical state. Stale is NULL or a different value.
COUNT_ACTIVE_GENERATIONS_SQL: Final = f"""
SELECT count(*) FILTER (
         WHERE g.lexical_fingerprint = CAST(:current_fingerprint AS char(64))
       ) AS current_count,
       count(*) FILTER (
         WHERE g.lexical_fingerprint IS DISTINCT FROM CAST(:current_fingerprint AS char(64))
       ) AS stale_count
{_ACTIVE_READY_JOIN}
WHERE g.status = 'READY'
"""

# Status: REFRESH_LEXICAL jobs by queue state. Aggregate only.
COUNT_REFRESH_JOBS_SQL: Final = """
SELECT status, count(*) AS job_count
FROM processing_jobs
WHERE kind = 'REFRESH_LEXICAL'
  AND status IN ('PENDING', 'LEASED', 'RETRY_WAIT', 'DEAD')
GROUP BY status
"""


class RefreshBackfillRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def candidate_page(
        self,
        *,
        current_fingerprint: str,
        tenant_id: str | None,
        after: tuple[datetime, uuid.UUID] | None,
        page_size: int,
    ) -> list[RowMapping]:
        """One keyset page of stale active generations (read only; no lock is taken)."""
        params: dict[str, Any] = {
            "current_fingerprint": current_fingerprint,
            "tenant_id": tenant_id,
            "after_created_at": after[0] if after is not None else None,
            "after_generation_id": after[1] if after is not None else None,
            "page_size": page_size,
        }
        return list(self._session.execute(text(CANDIDATE_PAGE_SQL), params).mappings().all())

    def insert_refresh_job(
        self,
        *,
        job_id: uuid.UUID,
        tenant_id: str,
        version_id: uuid.UUID,
        source_generation_id: uuid.UUID,
        current_fingerprint: str,
        run_key: uuid.UUID,
        max_attempts: int,
    ) -> str | None:
        """Insert one PENDING REFRESH_LEXICAL job if still eligible. Returns the tenant, or None."""
        row = (
            self._session.execute(
                text(INSERT_REFRESH_JOB_SQL),
                {
                    "job_id": job_id,
                    "run_key": run_key,
                    "max_attempts": max_attempts,
                    "tenant_id": tenant_id,
                    "version_id": version_id,
                    "source_generation_id": source_generation_id,
                    "current_fingerprint": current_fingerprint,
                },
            )
            .mappings()
            .first()
        )
        return None if row is None else str(row["tenant_id"])

    def count_active_generations(self, *, current_fingerprint: str) -> tuple[int, int]:
        """(current, stale) counts of active READY generations. Aggregate only."""
        row = (
            self._session.execute(
                text(COUNT_ACTIVE_GENERATIONS_SQL), {"current_fingerprint": current_fingerprint}
            )
            .mappings()
            .one()
        )
        return int(row["current_count"]), int(row["stale_count"])

    def count_refresh_jobs(self) -> dict[str, int]:
        """REFRESH_LEXICAL job counts by status (PENDING, LEASED, RETRY_WAIT, DEAD)."""
        rows = self._session.execute(text(COUNT_REFRESH_JOBS_SQL)).all()
        return {str(status): int(count) for status, count in rows}
