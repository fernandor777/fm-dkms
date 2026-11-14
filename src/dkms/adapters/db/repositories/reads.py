"""Authorized read queries for documents, versions, references and collections (plan 7.1-7.2).

Every query applies the policy in SQL through ``dkms.adapters.db.scope``: the tenant condition is
always a top-level term and owner/TENANT/admin is a disjunction inside it. Nothing is fetched and
then filtered in Python. Cursor keyset conditions are ``OR``-expanded so that equal timestamps
(or equal version numbers) are ordered by ID and never skipped.

Repositories never begin, commit or roll back; the read service owns the transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import Row, and_, exists, or_, select
from sqlalchemy.orm import Session

from dkms.adapters.db.currency import (
    LABEL_LEGALLY_SUPERSEDED,
    CurrentVersion,
    join_current_version,
    legally_superseded_column,
)
from dkms.adapters.db.models import (
    CollectionRow,
    DocumentReferenceRow,
    DocumentRow,
    DocumentVersionRow,
    ProcessingJobRow,
)
from dkms.adapters.db.scope import (
    collection_membership_exists,
    collection_read_predicate,
    document_read_predicate,
    get_readable_document_stmt,
    readable_documents_stmt,
    readable_version_stmt,
    valid_on_predicate,
)
from dkms.domain.documents import ExternalReference
from dkms.domain.identity import IdentityContext
from dkms.domain.jobs import JobStatus

__all__ = ["DocumentPageRow", "ReadRepository", "VersionPageRow"]

_ACTIVE_JOB_STATUSES = (
    JobStatus.PENDING.value,
    JobStatus.LEASED.value,
    JobStatus.RETRY_WAIT.value,
)


@dataclass(frozen=True)
class DocumentPageRow:
    """A document plus the processing summary of its CURRENT version (both NULL if none).

    ``current_version_number`` (S11-015b) is the number of the current version, NULL if none.
    ``legally_superseded`` (S11-015d) is set by ``document_detail`` only. The list query does not
    compute it (list items carry no currency block), so it stays False there.
    """

    document: DocumentRow
    current_index_status: str | None
    active_job_status: str | None
    current_version_number: int | None
    legally_superseded: bool = False


@dataclass(frozen=True)
class VersionPageRow:
    version: DocumentVersionRow
    is_current: bool
    is_search: bool


def _current_index_status() -> Any:
    return (
        select(DocumentVersionRow.index_status)
        .where(
            DocumentVersionRow.tenant_id == DocumentRow.tenant_id,
            DocumentVersionRow.id == DocumentRow.current_version_id,
        )
        .correlate(DocumentRow)
        .scalar_subquery()
    )


def _active_job_status() -> Any:
    return (
        select(ProcessingJobRow.status)
        .where(
            ProcessingJobRow.tenant_id == DocumentRow.tenant_id,
            ProcessingJobRow.document_version_id == DocumentRow.current_version_id,
            ProcessingJobRow.status.in_(_ACTIVE_JOB_STATUSES),
        )
        .order_by(ProcessingJobRow.created_at.desc(), ProcessingJobRow.id.desc())
        .limit(1)
        .correlate(DocumentRow)
        .scalar_subquery()
    )


def _document_page_row(row: Row[Any], *, legally_superseded: bool = False) -> DocumentPageRow:
    return DocumentPageRow(
        document=row[0],
        current_index_status=row[1],
        active_job_status=row[2],
        current_version_number=row[3],
        legally_superseded=legally_superseded,
    )


class ReadRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    # ----------------------------------------------------------------- documents

    def document_page(
        self,
        identity: IdentityContext,
        *,
        doc_type: str | None,
        reference: tuple[str, str] | None,
        collection_ids: Sequence[uuid.UUID],
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
        valid_on: date | None = None,
    ) -> list[DocumentPageRow]:
        """ACTIVE readable documents, newest first, at most ``limit`` rows.

        The caller passes ``limit + 1`` to learn whether another page exists. ``valid_on``
        (S11-015e) keeps documents that are IN_FORCE or UNKNOWN on that date (a filter term).
        """
        stmt = join_current_version(readable_documents_stmt(identity)).add_columns(
            _current_index_status().label("current_index_status"),
            _active_job_status().label("active_job_status"),
            CurrentVersion.version_number.label("current_version_number"),
        )
        if doc_type is not None:
            stmt = stmt.where(DocumentRow.doc_type == doc_type)
        if reference is not None:
            ref_type, ref_id = reference
            stmt = stmt.where(
                exists().where(
                    DocumentReferenceRow.tenant_id == DocumentRow.tenant_id,
                    DocumentReferenceRow.document_id == DocumentRow.id,
                    DocumentReferenceRow.ref_type == ref_type,
                    DocumentReferenceRow.ref_id == ref_id,
                )
            )
        if valid_on is not None:
            stmt = stmt.where(valid_on_predicate(valid_on))
        if collection_ids:
            # OR across the requested collections; EXISTS yields one row per document. The
            # collection must be readable by the caller (scope.py); the document predicate above
            # still applies to the document row, so a readable collection never widens access.
            stmt = stmt.where(
                collection_membership_exists(identity, collection_ids, active_only=False)
            )
        if after is not None:
            after_at, after_id = after
            stmt = stmt.where(
                or_(
                    DocumentRow.created_at < after_at,
                    and_(DocumentRow.created_at == after_at, DocumentRow.id < after_id),
                )
            )
        stmt = stmt.order_by(DocumentRow.created_at.desc(), DocumentRow.id.desc()).limit(limit)
        return [_document_page_row(row) for row in self._session.execute(stmt)]

    def document_detail(
        self, identity: IdentityContext, document_id: uuid.UUID
    ) -> DocumentPageRow | None:
        """One readable document by ID, archived included (plan 7.1 decision in MVP-009).

        The legally_superseded EXISTS (S11-015d) is a SELECT column only: it adds no WHERE term.
        """
        stmt = join_current_version(get_readable_document_stmt(identity, document_id)).add_columns(
            _current_index_status().label("current_index_status"),
            _active_job_status().label("active_job_status"),
            CurrentVersion.version_number.label("current_version_number"),
            legally_superseded_column(identity),
        )
        row = self._session.execute(stmt).first()
        if row is None:
            return None
        superseded = bool(row._mapping[LABEL_LEGALLY_SUPERSEDED])
        return _document_page_row(row, legally_superseded=superseded)

    def references_for(
        self, *, tenant_id: str, document_ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, list[ExternalReference]]:
        ids = list(document_ids)
        result: dict[uuid.UUID, list[ExternalReference]] = {doc_id: [] for doc_id in ids}
        if not ids:
            return result
        stmt = (
            select(DocumentReferenceRow)
            .where(
                DocumentReferenceRow.tenant_id == tenant_id,
                DocumentReferenceRow.document_id.in_(ids),
            )
            .order_by(
                DocumentReferenceRow.document_id,
                DocumentReferenceRow.ref_type,
                DocumentReferenceRow.ref_id,
                DocumentReferenceRow.relation_kind,
            )
        )
        for ref in self._session.scalars(stmt):
            result[ref.document_id].append(
                ExternalReference(
                    ref_type=ref.ref_type,
                    ref_id=ref.ref_id,
                    relation_kind=ref.relation_kind,
                )
            )
        return result

    def is_readable_document(self, identity: IdentityContext, document_id: uuid.UUID) -> bool:
        """Read authorization for the document (any lifecycle status)."""
        stmt = get_readable_document_stmt(identity, document_id)
        return self._session.scalars(stmt).first() is not None

    # ------------------------------------------------------------------ versions

    def version_page(
        self,
        identity: IdentityContext,
        document_id: uuid.UUID,
        *,
        after: tuple[int, uuid.UUID] | None,
        limit: int,
    ) -> list[VersionPageRow]:
        """Versions of one document, newest version first. Authorized in the same SQL join."""
        is_current = (DocumentRow.current_version_id == DocumentVersionRow.id).is_(True)
        is_search = (DocumentRow.search_version_id == DocumentVersionRow.id).is_(True)
        stmt = (
            select(DocumentVersionRow, is_current.label("is_current"), is_search.label("is_search"))
            .join(
                DocumentRow,
                and_(
                    DocumentRow.id == DocumentVersionRow.document_id,
                    DocumentRow.tenant_id == DocumentVersionRow.tenant_id,
                ),
            )
            .where(
                DocumentVersionRow.tenant_id == identity.tenant_id,
                DocumentVersionRow.document_id == document_id,
                document_read_predicate(identity),
            )
        )
        if after is not None:
            after_number, after_id = after
            stmt = stmt.where(
                or_(
                    DocumentVersionRow.version_number < after_number,
                    and_(
                        DocumentVersionRow.version_number == after_number,
                        DocumentVersionRow.id < after_id,
                    ),
                )
            )
        stmt = stmt.order_by(
            DocumentVersionRow.version_number.desc(), DocumentVersionRow.id.desc()
        ).limit(limit)
        return [
            VersionPageRow(version=row[0], is_current=bool(row[1]), is_search=bool(row[2]))
            for row in self._session.execute(stmt)
        ]

    def readable_version(
        self, identity: IdentityContext, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> DocumentVersionRow | None:
        """The version only when it belongs to ``document_id``, the tenant and is readable."""
        return self._session.scalars(
            readable_version_stmt(identity, document_id, version_id)
        ).first()

    # --------------------------------------------------------------- collections

    def readable_collection_statuses(
        self, identity: IdentityContext, collection_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """Collections the caller may READ (owner, TENANT or same-tenant admin) mapped to status.

        Used to validate a document-list collection filter. Mutation rights are not checked here.
        """
        if not collection_ids:
            return {}
        stmt = select(CollectionRow.id, CollectionRow.lifecycle_status).where(
            CollectionRow.id.in_(list(collection_ids)),
            collection_read_predicate(identity),
        )
        return {row.id: row.lifecycle_status for row in self._session.execute(stmt)}
