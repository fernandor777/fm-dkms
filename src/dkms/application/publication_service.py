"""Fenced atomic publication of a staged generation (plan 5.2, 5.3, 8.2; MVP-022).

``PublicationService.publish(lease, receipt)`` makes one staged BUILDING generation READY and
active, and moves the document search pointer when the version is newer. It runs in exactly one
short transaction (``UnitOfWork.transaction``) with no object IO, parsing or model call inside.

Lock order, always: job -> document -> version (-> current search version, when it is another
version) -> generation -> extraction. Two publications of one document serialize on the document
row, so the version and pointer checks never race.

Pointer rule (documents.search_version_id; ``cand`` = this version_number, ``cur`` = the search
version's number, NULL when there is none):

- no search version, or ``cand > cur``: the search pointer moves to this version (``row_revision``
  plus one), the previous search version becomes SUPERSEDED. ``promoted`` is True.
- ``cand == cur``: a reindex of the searchable version. The active generation is replaced, the
  pointer is unchanged and ``row_revision`` is not bumped. ``promoted`` is False.
- ``cand < cur``: a historical version. Its active generation becomes readable, the version is
  SUPERSEDED, and the pointer is unchanged. ``promoted`` is False.

``documents.current_version_id`` is never changed here. A denied publication raises
:class:`PublicationDenied` and writes nothing: the transaction rolls back.

REFRESH_LEXICAL (S11-014e3) publishes a copy of the active generation through the same rules,
with ``expected_active_generation_id`` naming the source generation. The check runs under the
version lock, so a changed active generation is denied (``GENERATION_MISMATCH``) and the source is
untouched.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dkms.adapters.db.repositories.audit import AuditRepository
from dkms.adapters.db.repositories.publication import PublicationRepository
from dkms.application.unit_of_work import UnitOfWork
from dkms.domain import audit
from dkms.domain.identity import SYSTEM_WORKER_USER_ID
from dkms.domain.indexing import GenerationReceipt, PublicationResult
from dkms.domain.jobs import JobLease

__all__ = [
    "AUDIT_ACTION_PUBLISHED",
    "COUNT_MISMATCH",
    "FINGERPRINT_MISMATCH",
    "GENERATION_MISMATCH",
    "HASH_MISMATCH",
    "INTEGRITY",
    "LEASE_LOST",
    "PROFILE_MISMATCH",
    "PUBLICATION_DENIAL_CODES",
    "VERSION_STATE",
    "PublicationDenied",
    "PublicationService",
]

LEASE_LOST: Final = "LEASE_LOST"
GENERATION_MISMATCH: Final = "GENERATION_MISMATCH"
COUNT_MISMATCH: Final = "COUNT_MISMATCH"
PROFILE_MISMATCH: Final = "PROFILE_MISMATCH"
HASH_MISMATCH: Final = "HASH_MISMATCH"
FINGERPRINT_MISMATCH: Final = "FINGERPRINT_MISMATCH"
VERSION_STATE: Final = "VERSION_STATE"
INTEGRITY: Final = "INTEGRITY"

PUBLICATION_DENIAL_CODES: Final = frozenset(
    {
        LEASE_LOST,
        GENERATION_MISMATCH,
        COUNT_MISMATCH,
        PROFILE_MISMATCH,
        HASH_MISMATCH,
        FINGERPRINT_MISMATCH,
        VERSION_STATE,
        INTEGRITY,
    }
)

AUDIT_ACTION_PUBLISHED: Final = audit.INDEX_PUBLISHED
_AUDIT_OUTCOME: Final = audit.SUCCESS


class PublicationDenied(Exception):
    """A publication was refused. ``code`` is one of :data:`PUBLICATION_DENIAL_CODES`."""

    def __init__(self, code: str) -> None:
        if code not in PUBLICATION_DENIAL_CODES:
            raise ValueError("unknown publication denial code")
        super().__init__(code)
        self.code = code


class PublicationService:
    """Publishes a staged generation in one fenced transaction."""

    def __init__(self, unit_of_work: UnitOfWork) -> None:
        self._uow = unit_of_work

    def publish(
        self,
        lease: JobLease,
        receipt: GenerationReceipt,
        *,
        expected_active_generation_id: uuid.UUID | None = None,
    ) -> PublicationResult:
        """Publish one staged generation. ``expected_active_generation_id`` (S11-014e3) is the
        check-and-swap guard of a REFRESH_LEXICAL copy: when given, the version's active
        generation, read under the version lock, must equal it, or the publication is denied with
        ``GENERATION_MISMATCH`` and nothing is written. ``None`` skips the check (index jobs).
        """
        try:
            with self._uow.transaction() as session:
                return self._publish(session, lease, receipt, expected_active_generation_id)
        except IntegrityError as exc:
            # Deferred trigger and constraint violations surface at COMMIT. The transaction is
            # already rolled back; the raw SQL error never leaves this module.
            raise PublicationDenied(INTEGRITY) from exc

    # -- transaction body -----------------------------------------------------------------

    def _publish(
        self,
        session: Session,
        lease: JobLease,
        receipt: GenerationReceipt,
        expected_active_generation_id: uuid.UUID | None,
    ) -> PublicationResult:
        repo = PublicationRepository(session)
        tenant = lease.tenant_id

        job = repo.lock_fenced_job(lease)
        if job is None:
            return self._replay(repo, lease, receipt)
        if job["document_version_id"] != lease.version_id:
            raise PublicationDenied(GENERATION_MISMATCH)

        if repo.lock_document(tenant_id=tenant, document_id=lease.document_id) is None:
            raise PublicationDenied(VERSION_STATE)
        version = repo.lock_version(
            tenant_id=tenant, document_id=lease.document_id, version_id=lease.version_id
        )
        if version is None:
            raise PublicationDenied(VERSION_STATE)
        if (
            expected_active_generation_id is not None
            and version["active_index_generation_id"] != expected_active_generation_id
        ):
            # The version's active generation changed since the refresh read its source.
            raise PublicationDenied(GENERATION_MISMATCH)

        generation = repo.lock_generation(tenant_id=tenant, generation_id=receipt.generation_id)
        if (
            generation is None
            or generation["job_id"] != lease.job_id
            or generation["claim_generation"] != lease.claim_generation
            or generation["document_id"] != lease.document_id
            or generation["document_version_id"] != lease.version_id
            or generation["status"] != "BUILDING"
        ):
            raise PublicationDenied(GENERATION_MISMATCH)

        if not (
            lease.pipeline_fingerprint
            == receipt.pipeline_fingerprint
            == generation["pipeline_fingerprint"]
        ):
            raise PublicationDenied(FINGERPRINT_MISMATCH)
        if generation["embedding_profile_id"] != receipt.embedding_profile_id:
            raise PublicationDenied(PROFILE_MISMATCH)

        extraction = repo.lock_extraction(tenant_id=tenant, generation_id=generation["id"])
        if (
            extraction is None
            or extraction["id"] != receipt.extraction_id
            or extraction["status"] != "BUILDING"
        ):
            raise PublicationDenied(GENERATION_MISMATCH)

        self._check_staged_rows(
            repo,
            tenant=tenant,
            generation_id=generation["id"],
            profile_id=receipt.embedding_profile_id,
            expected_chunks=receipt.expected_chunk_count,
        )

        search_id = repo.search_version_id(tenant_id=tenant, document_id=lease.document_id)
        cand = int(version["version_number"])
        cur: int | None = None
        if search_id is not None:
            if search_id == lease.version_id:
                cur = cand
            else:
                cur_number = repo.lock_version_number(
                    tenant_id=tenant, document_id=lease.document_id, version_id=search_id
                )
                if cur_number is None:
                    raise PublicationDenied(VERSION_STATE)
                cur = int(cur_number)

        # Writes. The extraction is marked READY first, while its generation is still BUILDING:
        # the extraction guard only blocks changes once the generation is READY.
        if (
            repo.mark_extraction_ready(
                tenant_id=tenant,
                extraction_id=extraction["id"],
                generation_id=generation["id"],
            )
            != 1
        ):
            raise PublicationDenied(GENERATION_MISMATCH)
        if (
            repo.mark_generation_ready(
                tenant_id=tenant,
                generation_id=generation["id"],
                job_id=lease.job_id,
                claim_generation=lease.claim_generation,
                chunk_count=receipt.expected_chunk_count,
            )
            != 1
        ):
            raise PublicationDenied(GENERATION_MISMATCH)
        # S11-012c (ADR-014 decision 2): COMPLETE status row, generation's own profile, this
        # transaction. A failed insert raises and rolls back everything; zero rows is a denial.
        if repo.insert_complete_status(tenant_id=tenant, generation_id=generation["id"]) != 1:
            raise PublicationDenied(GENERATION_MISMATCH)
        if (
            repo.activate_version(
                tenant_id=tenant,
                document_id=lease.document_id,
                version_id=lease.version_id,
                generation_id=generation["id"],
            )
            != 1
        ):
            raise PublicationDenied(VERSION_STATE)

        promoted = False
        if cur is None or cand > cur:
            if (
                repo.promote_search_version(
                    tenant_id=tenant, document_id=lease.document_id, version_id=lease.version_id
                )
                != 1
            ):
                raise PublicationDenied(VERSION_STATE)
            if search_id is not None and search_id != lease.version_id:
                repo.supersede_version(
                    tenant_id=tenant, document_id=lease.document_id, version_id=search_id
                )
            promoted = True
        elif cand == cur:
            promoted = False  # reindex of the searchable version: pointer unchanged
        else:
            repo.supersede_version(
                tenant_id=tenant, document_id=lease.document_id, version_id=lease.version_id
            )

        if repo.succeed_job(lease) != 1:
            raise PublicationDenied(LEASE_LOST)

        AuditRepository(session).insert(
            event_id=uuid.uuid4(),
            tenant_id=tenant,
            actor_user_id=SYSTEM_WORKER_USER_ID,
            request_id=f"job:{lease.job_id}",
            action=AUDIT_ACTION_PUBLISHED,
            outcome=_AUDIT_OUTCOME,
            document_id=lease.document_id,
            document_version_id=lease.version_id,
            collection_id=None,
            metadata={
                "generation_id": str(generation["id"]),
                "job_id": str(lease.job_id),
                "claim_generation": lease.claim_generation,
                "promoted": promoted,
                "chunk_count": receipt.expected_chunk_count,
            },
        )
        return PublicationResult(
            version_id=lease.version_id, generation_id=generation["id"], promoted=promoted
        )

    # -- helpers -----------------------------------------------------------------------------

    @staticmethod
    def _check_staged_rows(
        repo: PublicationRepository,
        *,
        tenant: str,
        generation_id: uuid.UUID,
        profile_id: uuid.UUID,
        expected_chunks: int,
    ) -> None:
        counts = repo.validation_counts(
            tenant_id=tenant, generation_id=generation_id, profile_id=profile_id
        )
        chunks = int(counts["chunk_count"])
        if chunks != expected_chunks or chunks == 0:
            raise PublicationDenied(COUNT_MISMATCH)
        if int(counts["profile_mismatch_count"]) != 0:
            raise PublicationDenied(PROFILE_MISMATCH)
        if int(counts["embedding_count"]) != chunks or int(counts["missing_embedding_count"]) != 0:
            raise PublicationDenied(COUNT_MISMATCH)
        if int(counts["hash_mismatch_count"]) != 0:
            raise PublicationDenied(HASH_MISMATCH)

    def _replay(
        self, repo: PublicationRepository, lease: JobLease, receipt: GenerationReceipt
    ) -> PublicationResult:
        """The fence no longer matches. Return the committed result of this exact claim, or deny.

        Read-only. It succeeds only when the job is SUCCEEDED for this claim_generation and the
        receipt's generation is the READY generation that the version still serves.
        """
        tenant = lease.tenant_id
        job = repo.read_job(tenant_id=tenant, job_id=lease.job_id)
        if (
            job is None
            or job["status"] != "SUCCEEDED"
            or job["claim_generation"] != lease.claim_generation
        ):
            raise PublicationDenied(LEASE_LOST)

        generation = repo.read_generation(tenant_id=tenant, generation_id=receipt.generation_id)
        if (
            generation is None
            or generation["job_id"] != lease.job_id
            or generation["claim_generation"] != lease.claim_generation
            or generation["document_id"] != lease.document_id
            or generation["document_version_id"] != lease.version_id
            or generation["status"] != "READY"
        ):
            raise PublicationDenied(GENERATION_MISMATCH)
        if not (
            lease.pipeline_fingerprint
            == receipt.pipeline_fingerprint
            == generation["pipeline_fingerprint"]
        ):
            raise PublicationDenied(FINGERPRINT_MISMATCH)
        if generation["embedding_profile_id"] != receipt.embedding_profile_id:
            raise PublicationDenied(PROFILE_MISMATCH)

        version = repo.read_version(
            tenant_id=tenant, document_id=lease.document_id, version_id=lease.version_id
        )
        if version is None:
            raise PublicationDenied(VERSION_STATE)
        if version["active_index_generation_id"] != generation["id"]:
            raise PublicationDenied(GENERATION_MISMATCH)

        self._check_staged_rows(
            repo,
            tenant=tenant,
            generation_id=generation["id"],
            profile_id=receipt.embedding_profile_id,
            expected_chunks=receipt.expected_chunk_count,
        )
        search_id = repo.search_version_id(tenant_id=tenant, document_id=lease.document_id)
        return PublicationResult(
            version_id=lease.version_id,
            generation_id=generation["id"],
            promoted=search_id == lease.version_id,
        )
