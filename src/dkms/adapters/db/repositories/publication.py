"""Fenced atomic publication SQL (plan 5.2, 5.3, 8.2; MVP-022).

``PublicationRepository(session)`` never begins, commits or rolls back. The application service
(``dkms.application.publication_service``) owns the single transaction and the lock order:

    job (FOR UPDATE, fence) -> document (FOR UPDATE) -> version (FOR UPDATE)
    -> search version (FOR UPDATE, when it is another version)
    -> generation (FOR UPDATE) -> extraction (FOR UPDATE)

Every write names the locked row and repeats its predicates. Validation of counts, profile and
content hashes is set-based SQL that counts violating rows; no chunk is loaded into Python.
"""

from __future__ import annotations

import uuid
from typing import Any, Final, cast

from sqlalchemy import CursorResult, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from dkms.adapters.db.repositories.jobs import JobRepository
from dkms.domain.jobs import JobLease

__all__ = ["PublicationRepository"]

# S11-016b: a purged document is not locked, so publication refuses it (VERSION_STATE). Publication
# is the only step that makes staged output visible. A job for a purged document is refused earlier
# too, at its source load (_LOAD_SOURCE_VERSION_SQL, _READ_REFRESH_SOURCE_SQL) before any staging.
_LOCK_DOCUMENT_SQL: Final = """
SELECT id
FROM documents
WHERE tenant_id = :tenant_id AND id = :document_id AND purge_state IS NULL
FOR UPDATE
"""

_LOCK_VERSION_SQL: Final = """
SELECT id, document_id, version_number, active_index_generation_id, index_status
FROM document_versions
WHERE tenant_id = :tenant_id AND document_id = :document_id AND id = :version_id
FOR UPDATE
"""

_SEARCH_POINTER_SQL: Final = """
SELECT search_version_id
FROM documents
WHERE tenant_id = :tenant_id AND id = :document_id
"""

_READ_VERSION_SQL: Final = """
SELECT id, version_number, active_index_generation_id
FROM document_versions
WHERE tenant_id = :tenant_id AND document_id = :document_id AND id = :version_id
"""

_LOCK_VERSION_NUMBER_SQL: Final = """
SELECT version_number
FROM document_versions
WHERE tenant_id = :tenant_id AND document_id = :document_id AND id = :version_id
FOR UPDATE
"""

_LOCK_GENERATION_SQL: Final = """
SELECT id, document_id, document_version_id, job_id, claim_generation,
       pipeline_fingerprint, embedding_profile_id, status, chunk_count
FROM index_generations
WHERE tenant_id = :tenant_id AND id = :generation_id
FOR UPDATE
"""

_READ_GENERATION_SQL: Final = """
SELECT id, document_id, document_version_id, job_id, claim_generation,
       pipeline_fingerprint, embedding_profile_id, status, chunk_count
FROM index_generations
WHERE tenant_id = :tenant_id AND id = :generation_id
"""

_LOCK_EXTRACTION_SQL: Final = """
SELECT id, index_generation_id, status
FROM extractions
WHERE tenant_id = :tenant_id AND index_generation_id = :generation_id
FOR UPDATE
"""

_READ_JOB_SQL: Final = """
SELECT id, document_id, document_version_id, status, claim_generation, pipeline_fingerprint
FROM processing_jobs
WHERE tenant_id = :tenant_id AND id = :job_id
"""

# Set-based validation of one generation's staged rows. Every count is a count of violating or
# matching rows in SQL; the chunk and embedding rows never leave the database.
_VALIDATE_COUNTS_SQL: Final = """
SELECT
  (SELECT count(*)
     FROM chunks c
    WHERE c.tenant_id = :tenant_id AND c.index_generation_id = :generation_id) AS chunk_count,
  (SELECT count(*)
     FROM chunks c
     JOIN chunk_embeddings e ON e.tenant_id = c.tenant_id AND e.chunk_id = c.id
    WHERE c.tenant_id = :tenant_id AND c.index_generation_id = :generation_id) AS embedding_count,
  (SELECT count(*)
     FROM chunks c
    WHERE c.tenant_id = :tenant_id AND c.index_generation_id = :generation_id
      AND NOT EXISTS (
        SELECT 1
        FROM chunk_embeddings e
        WHERE e.tenant_id = c.tenant_id
          AND e.chunk_id = c.id
          AND e.embedding_profile_id = :profile_id)) AS missing_embedding_count,
  (SELECT count(*)
     FROM chunks c
     JOIN chunk_embeddings e ON e.tenant_id = c.tenant_id AND e.chunk_id = c.id
    WHERE c.tenant_id = :tenant_id AND c.index_generation_id = :generation_id
      AND e.embedding_profile_id <> :profile_id) AS profile_mismatch_count,
  (SELECT count(*)
     FROM chunks c
     JOIN chunk_embeddings e ON e.tenant_id = c.tenant_id AND e.chunk_id = c.id
    WHERE c.tenant_id = :tenant_id AND c.index_generation_id = :generation_id
      AND e.content_hash <> c.content_hash) AS hash_mismatch_count
"""

_MARK_EXTRACTION_READY_SQL: Final = """
UPDATE extractions
SET status = 'READY'
WHERE tenant_id = :tenant_id
  AND id = :extraction_id
  AND index_generation_id = :generation_id
  AND status = 'BUILDING'
"""

_MARK_GENERATION_READY_SQL: Final = """
UPDATE index_generations
SET status = 'READY',
    chunk_count = :chunk_count,
    ready_at = clock_timestamp()
WHERE tenant_id = :tenant_id
  AND id = :generation_id
  AND job_id = :job_id
  AND claim_generation = :claim_generation
  AND status = 'BUILDING'
"""

# S11-012c (ADR-014 decision 2): the COMPLETE status row of a generation that has just become READY
# in this transaction. The profile is read from the generation row itself, never from the caller,
# and the READY guard makes the insert fail (zero rows) if the generation is not READY here.
_INSERT_COMPLETE_STATUS_SQL: Final = """
INSERT INTO generation_embedding_status
  (tenant_id, index_generation_id, embedding_profile_id, state, embedding_count, completed_at)
SELECT g.tenant_id, g.id, g.embedding_profile_id, 'COMPLETE', g.chunk_count, clock_timestamp()
FROM index_generations g
WHERE g.tenant_id = :tenant_id
  AND g.id = :generation_id
  AND g.status = 'READY'
"""

_ACTIVATE_VERSION_SQL: Final = """
UPDATE document_versions
SET active_index_generation_id = :generation_id,
    index_status = 'READY',
    error_code = NULL,
    error_summary = NULL
WHERE tenant_id = :tenant_id
  AND document_id = :document_id
  AND id = :version_id
"""

_PROMOTE_DOCUMENT_SQL: Final = """
UPDATE documents
SET search_version_id = :version_id,
    row_revision = row_revision + 1,
    updated_at = clock_timestamp()
WHERE tenant_id = :tenant_id AND id = :document_id
"""

_SUPERSEDE_VERSION_SQL: Final = """
UPDATE document_versions
SET index_status = 'SUPERSEDED'
WHERE tenant_id = :tenant_id
  AND document_id = :document_id
  AND id = :version_id
"""

_SUCCEED_JOB_SQL: Final = """
UPDATE processing_jobs
SET status = 'SUCCEEDED',
    step = 'PUBLISH',
    lease_owner = NULL,
    lease_until = NULL,
    last_error_code = NULL,
    last_error_detail = NULL,
    updated_at = clock_timestamp()
WHERE id = :job_id
  AND tenant_id = :tenant_id
  AND lease_owner = :worker_id
  AND claim_generation = :claim_generation
  AND status = 'LEASED'
  AND lease_until > clock_timestamp()
"""


def _rowcount(result: object) -> int:
    return int(cast(CursorResult[Any], result).rowcount)


class PublicationRepository:
    """SQL for one publication transaction. Never commits; the caller holds the transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    # -- locks and reads (lock order: job, document, version, search version, generation,
    # -- extraction) -------------------------------------------------------------------

    def lock_fenced_job(self, lease: JobLease) -> RowMapping | None:
        """Job row lock with the lease fence (reuses the queue's fenced lock)."""
        return JobRepository(self._session).lock_fenced_job(lease)

    def read_job(self, *, tenant_id: str, job_id: uuid.UUID) -> RowMapping | None:
        """Unlocked job read, used only by the idempotent replay path."""
        return (
            self._session.execute(text(_READ_JOB_SQL), {"tenant_id": tenant_id, "job_id": job_id})
            .mappings()
            .first()
        )

    def lock_document(self, *, tenant_id: str, document_id: uuid.UUID) -> RowMapping | None:
        return (
            self._session.execute(
                text(_LOCK_DOCUMENT_SQL), {"tenant_id": tenant_id, "document_id": document_id}
            )
            .mappings()
            .first()
        )

    def lock_version(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> RowMapping | None:
        return (
            self._session.execute(
                text(_LOCK_VERSION_SQL),
                {"tenant_id": tenant_id, "document_id": document_id, "version_id": version_id},
            )
            .mappings()
            .first()
        )

    def read_version(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> RowMapping | None:
        """Unlocked version read, used only by the idempotent replay path."""
        return (
            self._session.execute(
                text(_READ_VERSION_SQL),
                {"tenant_id": tenant_id, "document_id": document_id, "version_id": version_id},
            )
            .mappings()
            .first()
        )

    def search_version_id(self, *, tenant_id: str, document_id: uuid.UUID) -> uuid.UUID | None:
        """The document's current search pointer. Call only while the document row is locked."""
        value: uuid.UUID | None = self._session.execute(
            text(_SEARCH_POINTER_SQL), {"tenant_id": tenant_id, "document_id": document_id}
        ).scalar_one()
        return value

    def lock_version_number(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> int | None:
        """Lock another version (the current search version) and return its number."""
        value: int | None = self._session.execute(
            text(_LOCK_VERSION_NUMBER_SQL),
            {"tenant_id": tenant_id, "document_id": document_id, "version_id": version_id},
        ).scalar_one_or_none()
        return value

    def lock_generation(self, *, tenant_id: str, generation_id: uuid.UUID) -> RowMapping | None:
        return (
            self._session.execute(
                text(_LOCK_GENERATION_SQL),
                {"tenant_id": tenant_id, "generation_id": generation_id},
            )
            .mappings()
            .first()
        )

    def read_generation(self, *, tenant_id: str, generation_id: uuid.UUID) -> RowMapping | None:
        return (
            self._session.execute(
                text(_READ_GENERATION_SQL),
                {"tenant_id": tenant_id, "generation_id": generation_id},
            )
            .mappings()
            .first()
        )

    def lock_extraction(self, *, tenant_id: str, generation_id: uuid.UUID) -> RowMapping | None:
        return (
            self._session.execute(
                text(_LOCK_EXTRACTION_SQL),
                {"tenant_id": tenant_id, "generation_id": generation_id},
            )
            .mappings()
            .first()
        )

    def validation_counts(
        self, *, tenant_id: str, generation_id: uuid.UUID, profile_id: uuid.UUID
    ) -> RowMapping:
        """Set-based counts for one generation: chunks, embeddings and violating rows."""
        row = (
            self._session.execute(
                text(_VALIDATE_COUNTS_SQL),
                {"tenant_id": tenant_id, "generation_id": generation_id, "profile_id": profile_id},
            )
            .mappings()
            .one()
        )
        return row

    # -- writes (only after every check in the locked transaction passed) -----------------

    def mark_extraction_ready(
        self, *, tenant_id: str, extraction_id: uuid.UUID, generation_id: uuid.UUID
    ) -> int:
        return _rowcount(
            self._session.execute(
                text(_MARK_EXTRACTION_READY_SQL),
                {
                    "tenant_id": tenant_id,
                    "extraction_id": extraction_id,
                    "generation_id": generation_id,
                },
            )
        )

    def mark_generation_ready(
        self,
        *,
        tenant_id: str,
        generation_id: uuid.UUID,
        job_id: uuid.UUID,
        claim_generation: int,
        chunk_count: int,
    ) -> int:
        return _rowcount(
            self._session.execute(
                text(_MARK_GENERATION_READY_SQL),
                {
                    "tenant_id": tenant_id,
                    "generation_id": generation_id,
                    "job_id": job_id,
                    "claim_generation": claim_generation,
                    "chunk_count": chunk_count,
                },
            )
        )

    def insert_complete_status(self, *, tenant_id: str, generation_id: uuid.UUID) -> int:
        """Insert the one COMPLETE row (own profile, chunk count, now). Rows changed: 1 or 0."""
        return _rowcount(
            self._session.execute(
                text(_INSERT_COMPLETE_STATUS_SQL),
                {"tenant_id": tenant_id, "generation_id": generation_id},
            )
        )

    def activate_version(
        self,
        *,
        tenant_id: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        generation_id: uuid.UUID,
    ) -> int:
        return _rowcount(
            self._session.execute(
                text(_ACTIVATE_VERSION_SQL),
                {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "version_id": version_id,
                    "generation_id": generation_id,
                },
            )
        )

    def promote_search_version(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> int:
        return _rowcount(
            self._session.execute(
                text(_PROMOTE_DOCUMENT_SQL),
                {"tenant_id": tenant_id, "document_id": document_id, "version_id": version_id},
            )
        )

    def supersede_version(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> int:
        """Index state only. The version keeps its active generation (never cleared here)."""
        return _rowcount(
            self._session.execute(
                text(_SUPERSEDE_VERSION_SQL),
                {"tenant_id": tenant_id, "document_id": document_id, "version_id": version_id},
            )
        )

    def succeed_job(self, lease: JobLease) -> int:
        """Fenced LEASED -> SUCCEEDED; clears the lease. Returns rows changed (0: lease lost)."""
        return _rowcount(
            self._session.execute(
                text(_SUCCEED_JOB_SQL),
                {
                    "job_id": lease.job_id,
                    "tenant_id": lease.tenant_id,
                    "worker_id": lease.worker_id,
                    "claim_generation": lease.claim_generation,
                },
            )
        )
