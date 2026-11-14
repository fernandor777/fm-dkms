"""documents, document_versions and document_references writes for upload and append."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.orm import Session

from dkms.adapters.db.models import DocumentReferenceRow, DocumentRow, DocumentVersionRow
from dkms.adapters.db.scope import get_readable_document_stmt, get_writable_document_stmt
from dkms.domain.documents import ExternalReference
from dkms.domain.identity import IdentityContext


class DocumentRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def insert_document(
        self,
        *,
        document_id: uuid.UUID,
        tenant_id: str,
        owner_user_id: str,
        title: str,
        description: str | None,
        doc_type: str | None,
        language: str,
        metadata: dict[str, Any],
        visibility: str,
        created_by: str,
        valid_from: date | None = None,
        valid_to: date | None = None,
    ) -> None:
        """Insert an ACTIVE document with no pointers and row_revision 1; flushed immediately."""
        self._session.add(
            DocumentRow(
                id=document_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                title=title,
                description=description,
                doc_type=doc_type,
                language=language,
                metadata_json=metadata,
                visibility=visibility,
                lifecycle_status="ACTIVE",
                current_version_id=None,
                search_version_id=None,
                row_revision=1,
                created_by=created_by,
                created_at=func.clock_timestamp(),
                updated_at=func.clock_timestamp(),
                valid_from=valid_from,
                valid_to=valid_to,
            )
        )
        self._session.flush()

    def insert_version(
        self,
        *,
        version_id: uuid.UUID,
        tenant_id: str,
        document_id: uuid.UUID,
        version_number: int,
        object_key: str,
        sha256: str,
        size_bytes: int,
        mime_type: str,
        original_filename: str,
        source_client: str | None,
        index_status: str,
        created_by: str,
    ) -> None:
        self._session.add(
            DocumentVersionRow(
                id=version_id,
                tenant_id=tenant_id,
                document_id=document_id,
                version_number=version_number,
                object_key=object_key,
                sha256=sha256,
                size_bytes=size_bytes,
                mime_type=mime_type,
                original_filename=original_filename,
                source_client=source_client,
                index_status=index_status,
                active_index_generation_id=None,
                error_code=None,
                error_summary=None,
                created_by=created_by,
                created_at=func.clock_timestamp(),
            )
        )
        self._session.flush()

    def set_current_version(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> None:
        """Move the upload pointer; the metadata revision increments with it (plan 5.3)."""
        stmt = (
            update(DocumentRow)
            .where(DocumentRow.tenant_id == tenant_id, DocumentRow.id == document_id)
            .values(
                current_version_id=version_id,
                row_revision=DocumentRow.row_revision + 1,
                updated_at=func.clock_timestamp(),
            )
            # Keep objects already loaded in this session consistent with the new pointer.
            .execution_options(synchronize_session="fetch")
        )
        result = cast(CursorResult[Any], self._session.execute(stmt))
        if result.rowcount != 1:
            raise RuntimeError("current version pointer update affected an unexpected row count")

    def insert_references(
        self,
        *,
        tenant_id: str,
        document_id: uuid.UUID,
        references: Sequence[ExternalReference],
    ) -> None:
        self._session.add_all(
            DocumentReferenceRow(
                tenant_id=tenant_id,
                document_id=document_id,
                ref_type=reference.ref_type,
                ref_id=reference.ref_id,
                relation_kind=reference.relation_kind,
            )
            for reference in references
        )
        self._session.flush()

    def is_readable(self, identity: IdentityContext, document_id: uuid.UUID) -> bool:
        """Current read authorization (tenant, owner, TENANT visibility or admin)."""
        stmt = get_readable_document_stmt(identity, document_id)
        return self._session.scalars(stmt).first() is not None

    def find_writable(
        self, identity: IdentityContext, document_id: uuid.UUID
    ) -> DocumentRow | None:
        """The document when the caller may write it and it is ACTIVE. No lock is taken."""
        stmt = get_writable_document_stmt(identity, document_id)
        return self._session.scalars(stmt).first()

    def is_writable(self, identity: IdentityContext, document_id: uuid.UUID) -> bool:
        """Current write authorization: same tenant, owner or admin, and ACTIVE (no lock)."""
        return self.find_writable(identity, document_id) is not None

    def lock_writable(
        self, identity: IdentityContext, document_id: uuid.UUID, *, no_key_update: bool = False
    ) -> DocumentRow | None:
        """Lock the document row when the caller may write it and it is ACTIVE.

        ``FOR UPDATE`` by default. ``no_key_update=True`` takes ``FOR NO KEY UPDATE`` (S11-015c
        relations; SQLAlchemy spells it ``with_for_update(key_share=True)``). It excludes other
        writers of the row, as ``FOR UPDATE`` does, but not the ``FOR KEY SHARE`` that a
        foreign-key check takes on the row. Two relations written in opposite directions between
        the same pair of documents therefore cannot deadlock on each other's key locks.

        The predicate is evaluated inside the lock (READ COMMITTED re-evaluates it on the latest
        row version), so a concurrent owner or lifecycle change is seen before the append.
        """
        stmt = (
            get_writable_document_stmt(identity, document_id)
            .with_for_update(key_share=no_key_update)
            .execution_options(populate_existing=True)
        )
        return self._session.scalars(stmt).first()

    def version_belongs_to_document(
        self, *, tenant_id: str, document_id: uuid.UUID, version_id: uuid.UUID
    ) -> bool:
        """True when the version row exists under this tenant and document (no lock taken)."""
        stmt = select(DocumentVersionRow.id).where(
            DocumentVersionRow.tenant_id == tenant_id,
            DocumentVersionRow.document_id == document_id,
            DocumentVersionRow.id == version_id,
        )
        return self._session.scalars(stmt).first() is not None

    def next_version_number(self, *, tenant_id: str, document_id: uuid.UUID) -> int:
        """max(version_number) + 1. Call only while holding the document row lock."""
        stmt = select(func.coalesce(func.max(DocumentVersionRow.version_number), 0) + 1).where(
            DocumentVersionRow.tenant_id == tenant_id,
            DocumentVersionRow.document_id == document_id,
        )
        number: int = self._session.execute(stmt).scalar_one()
        return number
