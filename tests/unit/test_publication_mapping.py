"""MVP-022 unit tests: denial codes, worker failure mapping and the publish contract (no DB)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from dkms.adapters.db.repositories.publication import PublicationRepository
from dkms.application.publication_service import (
    PUBLICATION_DENIAL_CODES,
    PublicationDenied,
    PublicationService,
)
from dkms.domain.indexing import GenerationReceipt
from dkms.domain.jobs import JobKind, JobLease
from dkms.worker.handlers import RetryableJobError, TerminalJobError
from dkms.worker.pipeline import IndexingPipelineHandler
from dkms.worker.wiring import publication_failure, publish_adapter

FINGERPRINT = "a" * 64


def _lease() -> JobLease:
    return JobLease(
        job_id=uuid4(),
        kind=JobKind.INDEX_VERSION,
        tenant_id="tenant-a",
        document_id=uuid4(),
        version_id=uuid4(),
        worker_id="worker-1",
        claim_generation=1,
        lease_until=datetime(2030, 1, 1, tzinfo=UTC),
        pipeline_fingerprint=FINGERPRINT,
        attempt=1,
    )


def _receipt() -> GenerationReceipt:
    return GenerationReceipt(
        generation_id=uuid4(),
        extraction_id=uuid4(),
        embedding_profile_id=uuid4(),
        expected_chunk_count=3,
        pipeline_fingerprint=FINGERPRINT,
    )


def test_every_denial_code_is_known_and_unknown_codes_are_refused() -> None:
    assert {
        "LEASE_LOST",
        "GENERATION_MISMATCH",
        "COUNT_MISMATCH",
        "PROFILE_MISMATCH",
        "HASH_MISMATCH",
        "FINGERPRINT_MISMATCH",
        "VERSION_STATE",
        "INTEGRITY",
    } == PUBLICATION_DENIAL_CODES
    with pytest.raises(ValueError):
        PublicationDenied("RAW SQL ERROR")


def test_lease_lost_is_retryable_with_the_plain_code() -> None:
    mapped = publication_failure(PublicationDenied("LEASE_LOST"))
    assert isinstance(mapped, RetryableJobError)
    assert mapped.code == "LEASE_LOST"


@pytest.mark.parametrize(
    "code",
    sorted(PUBLICATION_DENIAL_CODES - {"LEASE_LOST"}),
)
def test_every_other_denial_is_terminal_with_the_publication_prefix(code: str) -> None:
    mapped = publication_failure(PublicationDenied(code))
    assert isinstance(mapped, TerminalJobError)
    assert mapped.code == f"PUBLICATION_{code}"


def test_publish_adapter_translates_a_denial_and_passes_success_through() -> None:
    class DenyingService:
        def publish(self, lease: JobLease, receipt: GenerationReceipt) -> None:
            raise PublicationDenied("COUNT_MISMATCH")

    publish = publish_adapter(DenyingService())  # type: ignore[arg-type]
    with pytest.raises(TerminalJobError) as exc:
        publish(_lease(), _receipt())
    assert exc.value.code == "PUBLICATION_COUNT_MISMATCH"

    class AcceptingService:
        def publish(self, lease: JobLease, receipt: GenerationReceipt) -> None:
            return None

    assert publish_adapter(AcceptingService())(_lease(), _receipt()) is None  # type: ignore[arg-type]


class _FakeUnitOfWork:
    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield None


def test_a_database_integrity_error_surfaces_as_integrity_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def violated(self: PublicationRepository, lease: JobLease) -> Any:
        raise IntegrityError("UPDATE documents", {}, Exception("raw trigger text"))

    monkeypatch.setattr(PublicationRepository, "lock_fenced_job", violated)
    service = PublicationService(_FakeUnitOfWork())  # type: ignore[arg-type]
    with pytest.raises(PublicationDenied) as exc:
        service.publish(_lease(), _receipt())
    assert exc.value.code == "INTEGRITY"
    assert exc.value.__cause__ is not None  # the raw error stays chained for the private log only
    assert str(exc.value) == "INTEGRITY"


def test_the_handler_has_no_default_publish_so_success_is_never_implicit() -> None:
    with pytest.raises(TypeError):
        IndexingPipelineHandler(object(), object())  # type: ignore[call-arg]
