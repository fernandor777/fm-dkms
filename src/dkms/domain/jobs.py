"""Durable processing job vocabulary and lease fence (plan sections 5.1, 8.2).

``processing_jobs.step`` is free text in the DB (length-bounded only). The domain fixes the
MVP-021 vocabulary in ``JobStep``; see docs/contracts.md.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from dkms.domain import ValidationError, is_sha256_hex, validate_opaque_id


class JobStatus(StrEnum):
    PENDING = "PENDING"
    LEASED = "LEASED"
    RETRY_WAIT = "RETRY_WAIT"
    SUCCEEDED = "SUCCEEDED"
    DEAD = "DEAD"


class JobStep(StrEnum):
    """Pipeline step label written to ``processing_jobs.step`` (MVP-021a).

    The DB CHECK only bounds the length (1..64), so this closed set is enforced in the domain.
    """

    DOWNLOAD = "DOWNLOAD"
    PARSE = "PARSE"
    CHUNK = "CHUNK"
    EMBED = "EMBED"
    STAGE = "STAGE"
    PUBLISH = "PUBLISH"


# REFRESH_LEXICAL (S11-014a) is claimed only after the index kinds, under a concurrency cap
# (S11-014e2, ADR-014). The worker dispatches each leased job by kind. No docstring here:
# a class docstring would become a "description" in the public OpenAPI schema.
class JobKind(StrEnum):
    INDEX_VERSION = "INDEX_VERSION"
    REINDEX_VERSION = "REINDEX_VERSION"
    REFRESH_LEXICAL = "REFRESH_LEXICAL"


@dataclass(frozen=True)
class JobLease:
    job_id: UUID
    kind: JobKind
    tenant_id: str
    document_id: UUID
    version_id: UUID
    worker_id: str
    claim_generation: int
    lease_until: datetime
    pipeline_fingerprint: str
    attempt: int

    def __post_init__(self) -> None:
        if not isinstance(self.kind, JobKind):
            raise ValidationError("kind must be a JobKind", field="kind")
        validate_opaque_id(self.tenant_id, field="tenant_id")
        validate_opaque_id(self.worker_id, field="worker_id", max_chars=128)
        if self.lease_until.tzinfo is None or self.lease_until.utcoffset() is None:
            raise ValidationError("lease_until must be timezone-aware", field="lease_until")
        if self.claim_generation < 1:
            raise ValidationError("claim_generation must be >= 1", field="claim_generation")
        if self.attempt < 1:
            raise ValidationError("attempt must be >= 1", field="attempt")
        if not is_sha256_hex(self.pipeline_fingerprint):
            raise ValidationError(
                "pipeline_fingerprint must be SHA-256 hex", field="pipeline_fingerprint"
            )
