"""processing_jobs inserts (upload path). Upload never takes job locks (plan 5.3)."""

from __future__ import annotations

import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from dkms.adapters.db.models import ProcessingJobRow
from dkms.domain.jobs import JobKind, JobStatus


class JobRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def insert_pending_index_job(
        self,
        *,
        job_id: uuid.UUID,
        tenant_id: str,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        pipeline_fingerprint: str,
        run_key: uuid.UUID,
        max_attempts: int,
    ) -> None:
        """Insert the initial PENDING job. ``run_key`` is the upload operation ID (plan 6)."""
        self._session.add(
            ProcessingJobRow(
                id=job_id,
                tenant_id=tenant_id,
                document_id=document_id,
                document_version_id=version_id,
                kind=JobKind.INDEX_VERSION.value,
                pipeline_fingerprint=pipeline_fingerprint,
                run_key=run_key,
                status=JobStatus.PENDING.value,
                step=None,
                attempts=0,
                max_attempts=max_attempts,
                next_attempt_at=func.clock_timestamp(),
                lease_owner=None,
                lease_until=None,
                claim_generation=0,
                last_error_code=None,
                last_error_detail=None,
            )
        )
        self._session.flush()
