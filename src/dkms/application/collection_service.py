"""Collection lifecycle and membership service (plan 5.1, 7.1-7.3, MVP-015).

Authorization model (S11-011b). Reads (get by ID, list, members) use ``collection_read_predicate``:
owner, a TENANT-visible collection, or a same-tenant admin. Every mutation (rename, archive,
attach, detach, visibility) uses ``collection_owner_predicate``: owner or same-tenant admin only.
TENANT visibility grants no mutation right. A missing, other-tenant or not-permitted collection
raises the same ``CollectionError`` body (COLLECTION_NOT_FOUND).

Visibility (S11-011c). The owner or an admin may change ``PRIVATE`` <-> ``TENANT`` through PATCH
(one UPDATE, effective at commit). Setting ``TENANT`` (on create or PATCH) also passes the
``TenantSharingPolicy`` gate, which is off by default; a refused change is 403 ``HTTP_ERROR``.
Each real change writes ``COLLECTION_VISIBILITY_CHANGED`` with the old and new value only.

Lock order (fixed, documented in docs/adr/007-collections.md):

1. The collection row, ``SELECT ... FOR UPDATE`` with the owner/admin predicate. Every mutation
   that touches membership or lifecycle takes this lock first: attach, detach, archive, update.
2. The document row, only for attach, ``SELECT ... FOR SHARE`` with ``document_read_predicate``
   (association needs document READ; the collection must be manageable, step 1).

Because archive and attach both take the collection row lock, an attach either commits before the
archive (and the membership survives the archive) or observes ARCHIVED and fails with 409. No
membership row is ever inserted after the archive commits.

Transactions are short: each public method opens one ``Session.begin()`` block, performs only SQL,
and commits. No object storage, parsing or model call happens here. Metadata-only operations never
create processing jobs, chunks, embeddings, versions or objects.

ETag comparison is done by the caller with the locked row's ``row_revision``: ``expected_revision``
is passed in and compared after the lock is taken (the route only parses the header).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import func, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import TextClause

from dkms.adapters.db.models import CollectionRow
from dkms.adapters.db.repositories import AuditRepository
from dkms.adapters.db.repositories.collections import CollectionLifecycleRepository
from dkms.adapters.db.repositories.reads import DocumentPageRow, ReadRepository
from dkms.application.audit_recorder import AuditRecorder
from dkms.application.read_service import DocumentRecord, PageResult, ReadService
from dkms.application.tenant_calendar import TenantCalendar
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain import audit
from dkms.domain.collections import (
    CollectionListScope,
    CollectionStatus,
    CollectionView,
    CollectionVisibility,
    CreateCollectionCommand,
    PatchCollectionCommand,
    validate_context,
    validate_create_collection,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.visibility import (
    SHARING_FORBIDDEN_CODE,
    SHARING_FORBIDDEN_DETAIL,
    SHARING_FORBIDDEN_STATUS,
    TenantSharingPolicy,
    is_tenant_value,
)

__all__ = [
    "COLLECTION_ARCHIVED_ACTION",
    "COLLECTION_ATTACHED_ACTION",
    "COLLECTION_CREATED_ACTION",
    "COLLECTION_DETACHED_ACTION",
    "COLLECTION_UPDATED_ACTION",
    "COLLECTION_VISIBILITY_CHANGED_ACTION",
    "CollectionError",
    "CollectionHooks",
    "CollectionService",
    "MembershipRecord",
]

logger = logging.getLogger("dkms.application.collections")

COLLECTION_CREATED_ACTION: Final = audit.COLLECTION_CREATED
COLLECTION_UPDATED_ACTION: Final = audit.COLLECTION_UPDATED
COLLECTION_ARCHIVED_ACTION: Final = audit.COLLECTION_ARCHIVED
COLLECTION_ATTACHED_ACTION: Final = audit.COLLECTION_DOCUMENT_ATTACHED
COLLECTION_DETACHED_ACTION: Final = audit.COLLECTION_DOCUMENT_DETACHED
COLLECTION_VISIBILITY_CHANGED_ACTION: Final = audit.COLLECTION_VISIBILITY_CHANGED
OUTCOME_SUCCESS: Final = audit.SUCCESS

_NOT_FOUND_COLLECTION: Final = "Collection not found."
_NOT_FOUND_DOCUMENT: Final = "Document not found."
_ARCHIVED: Final = "A requested collection is archived."
_STALE: Final = (
    "The collection changed since it was read. Reload it and retry with its current ETag."
)
_CONTEXT_FIELDS: Final = ("context_type", "context_id", "context_system")


class CollectionError(Exception):
    """Service failure with a stable code, HTTP status and sanitized detail."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def _not_found_collection() -> CollectionError:
    return CollectionError("COLLECTION_NOT_FOUND", 404, _NOT_FOUND_COLLECTION)


def _not_found_document() -> CollectionError:
    return CollectionError("DOCUMENT_NOT_FOUND", 404, _NOT_FOUND_DOCUMENT)


@dataclass(frozen=True)
class MembershipRecord:
    collection_id: UUID
    document_id: UUID
    added_at: datetime
    created: bool


@dataclass(frozen=True)
class CollectionHooks:
    """Test seam: called once per mutation right after the collection row lock is taken.

    The argument is the operation name (``"update"``, ``"archive"``, ``"attach"``). Production
    code never sets it. Tests use it to hold a transaction open at a known point.
    """

    on_collection_locked: Callable[[str], None] | None = None


def merged_context(
    current: tuple[str | None, str | None, str | None],
    command: PatchCollectionCommand,
) -> tuple[str | None, str | None, str | None]:
    """The context triple after applying a patch to the stored row, validated as a whole.

    Only changed context fields replace stored values. Type and ID must end up both set or both
    null, and a system requires the pair. Raises the domain ``ValidationError`` otherwise.
    """
    values = dict(zip(_CONTEXT_FIELDS, current, strict=True))
    for name in _CONTEXT_FIELDS:
        if name in command.changed_fields:
            values[name] = getattr(command, name)
    merged = (values["context_type"], values["context_id"], values["context_system"])
    validate_context(*merged)
    return merged


def _view(row: CollectionRow) -> CollectionView:
    return CollectionView(
        id=row.id,
        owner_user_id=row.owner_user_id,
        name=row.name,
        description=row.description,
        visibility=CollectionVisibility(row.visibility),
        context_type=row.context_type,
        context_id=row.context_id,
        context_system=row.context_system,
        status=CollectionStatus(row.lifecycle_status),
        row_revision=row.row_revision,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _require_sharing(policy: TenantSharingPolicy, identity: IdentityContext, value: str) -> None:
    """Refuse a change TO ``TENANT`` when the sharing gate is on and the caller lacks a role.

    Clearing to ``PRIVATE`` is never refused. Runs before any SQL, so a refusal opens no
    transaction.
    """
    if is_tenant_value(value) and not policy.permits(identity):
        raise CollectionError(
            SHARING_FORBIDDEN_CODE, SHARING_FORBIDDEN_STATUS, SHARING_FORBIDDEN_DETAIL
        )


class CollectionService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        hooks: CollectionHooks | None = None,
        sharing: TenantSharingPolicy | None = None,
        calendar: TenantCalendar | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._hooks = hooks or CollectionHooks()
        self._recorder = AuditRecorder(session_factory)
        self._sharing = sharing or TenantSharingPolicy()
        self._calendar = calendar if calendar is not None else TenantCalendar.utc()

    # ------------------------------------------------------------------ helpers

    def _audit(
        self,
        session: Session,
        identity: IdentityContext,
        *,
        action: str,
        collection_id: UUID,
        document_id: UUID | None,
        metadata: dict[str, str],
    ) -> None:
        AuditRepository(session).insert(
            event_id=uuid.uuid4(),
            tenant_id=identity.tenant_id,
            actor_user_id=identity.user_id,
            request_id=identity.request_id,
            action=action,
            outcome=OUTCOME_SUCCESS,
            document_id=document_id,
            document_version_id=None,
            collection_id=collection_id,
            metadata=dict(metadata),
        )

    def _locked(
        self, session: Session, identity: IdentityContext, collection_id: UUID, operation: str
    ) -> CollectionRow:
        """Lock the managed collection (step 1 of the lock order) or raise the uniform 404."""
        repo = CollectionLifecycleRepository(session)
        row = repo.get_managed(identity, collection_id, lock=True)
        if row is None:
            raise _not_found_collection()
        if self._hooks.on_collection_locked is not None:
            self._hooks.on_collection_locked(operation)
        return row

    # ------------------------------------------------------------------ mutations

    def create(self, identity: IdentityContext, command: CreateCollectionCommand) -> CollectionView:
        try:
            validate_create_collection(command)
        except DomainValidationError as exc:
            raise CollectionError("VALIDATION_ERROR", 422, exc.message) from None
        _require_sharing(self._sharing, identity, command.visibility)
        with self._session_factory.begin() as session:
            row = CollectionRow(
                id=uuid.uuid4(),
                tenant_id=identity.tenant_id,
                owner_user_id=identity.user_id,
                name=command.name,
                description=command.description,
                visibility=command.visibility,
                parent_id=None,
                context_type=command.context_type,
                context_id=command.context_id,
                context_system=command.context_system,
                lifecycle_status=CollectionStatus.ACTIVE.value,
                row_revision=1,
                created_by=identity.user_id,
            )
            CollectionLifecycleRepository(session).add(row)
            session.refresh(row)
            self._audit(
                session,
                identity,
                action=COLLECTION_CREATED_ACTION,
                collection_id=row.id,
                document_id=None,
                metadata={},
            )
            return _view(row)

    def update(
        self,
        identity: IdentityContext,
        collection_id: UUID,
        *,
        expected_revision: int,
        command: PatchCollectionCommand,
    ) -> CollectionView:
        """Apply a whitelisted patch. An empty patch is a no-op: no revision bump, no audit."""
        with self._session_factory.begin() as session:
            row = self._locked(session, identity, collection_id, "update")
            if row.row_revision != expected_revision:
                raise CollectionError("PRECONDITION_FAILED", 412, _STALE)
            if row.lifecycle_status != CollectionStatus.ACTIVE.value:
                raise CollectionError("COLLECTION_ARCHIVED", 409, _ARCHIVED)
            current = (row.context_type, row.context_id, row.context_system)
            try:
                merged = merged_context(current, command)
            except DomainValidationError as exc:
                raise CollectionError("VALIDATION_ERROR", 422, exc.message) from None
            # Effective change: a field counts only when its value actually differs from the
            # locked row. A patch that changes nothing is an empty patch (no bump, no audit).
            changed: list[str] = []
            if "name" in command.changed_fields:
                if command.name is None:  # the schema and domain reject this; never assign None
                    raise CollectionError("VALIDATION_ERROR", 422, "name cannot be cleared")
                if command.name != row.name:
                    row.name = command.name
                    changed.append("name")
            if "description" in command.changed_fields and command.description != row.description:
                row.description = command.description
                changed.append("description")
            visibility_change: tuple[str, str] | None = None
            if (
                "visibility" in command.changed_fields
                and command.visibility is not None
                and command.visibility != row.visibility
            ):
                _require_sharing(self._sharing, identity, command.visibility)
                visibility_change = (row.visibility, command.visibility)
                row.visibility = command.visibility
                changed.append("visibility")
            if merged != current:
                row.context_type, row.context_id, row.context_system = merged
                changed.extend(
                    name
                    for name, old, new in zip(_CONTEXT_FIELDS, current, merged, strict=True)
                    if old != new
                )
            if not changed:
                return _view(row)
            row.row_revision = row.row_revision + 1
            row.updated_at = func.now()
            session.flush()
            session.refresh(row)
            self._audit(
                session,
                identity,
                action=COLLECTION_UPDATED_ACTION,
                collection_id=row.id,
                document_id=None,
                metadata={"fields": ",".join(changed)},
            )
            if visibility_change is not None:
                old_value, new_value = visibility_change
                self._audit(
                    session,
                    identity,
                    action=COLLECTION_VISIBILITY_CHANGED_ACTION,
                    collection_id=row.id,
                    document_id=None,
                    metadata={"old": old_value, "new": new_value},
                )
            return _view(row)

    def archive(
        self, identity: IdentityContext, collection_id: UUID, *, expected_revision: int
    ) -> int:
        """Archive the collection. Returns the revision the caller may keep as its ETag.

        Already archived with the current revision is a no-op (idempotent). Memberships,
        documents and originals are untouched.
        """
        with self._session_factory.begin() as session:
            row = self._locked(session, identity, collection_id, "archive")
            if row.row_revision != expected_revision:
                raise CollectionError("PRECONDITION_FAILED", 412, _STALE)
            if row.lifecycle_status == CollectionStatus.ARCHIVED.value:
                return row.row_revision
            row.lifecycle_status = CollectionStatus.ARCHIVED.value
            row.row_revision = row.row_revision + 1
            row.updated_at = func.now()
            session.flush()
            session.refresh(row)
            self._audit(
                session,
                identity,
                action=COLLECTION_ARCHIVED_ACTION,
                collection_id=row.id,
                document_id=None,
                metadata={},
            )
            return row.row_revision

    def attach(
        self, identity: IdentityContext, collection_id: UUID, document_id: UUID
    ) -> MembershipRecord:
        """Add one membership. Collection first, then document; ARCHIVED collections refuse."""
        with self._session_factory.begin() as session:
            row = self._locked(session, identity, collection_id, "attach")
            if row.lifecycle_status != CollectionStatus.ACTIVE.value:
                raise CollectionError("COLLECTION_ARCHIVED", 409, _ARCHIVED)
            repo = CollectionLifecycleRepository(session)
            document = repo.lock_document_for_attach(identity, document_id)
            if document is None or document[1] != "ACTIVE":
                raise _not_found_document()
            tenant = identity.tenant_id
            added_at = repo.insert_membership(
                tenant_id=tenant,
                collection_id=collection_id,
                document_id=document_id,
                added_by=identity.user_id,
            )
            if added_at is not None:
                self._audit(
                    session,
                    identity,
                    action=COLLECTION_ATTACHED_ACTION,
                    collection_id=collection_id,
                    document_id=document_id,
                    metadata={},
                )
                return MembershipRecord(collection_id, document_id, added_at, created=True)
            existing = repo.membership_added_at(
                tenant_id=tenant, collection_id=collection_id, document_id=document_id
            )
            if existing is None:  # pragma: no cover - ON CONFLICT implies the row exists
                raise CollectionError("INTERNAL_ERROR", 500, "An internal error occurred.")
            return MembershipRecord(collection_id, document_id, existing, created=False)

    def detach(self, identity: IdentityContext, collection_id: UUID, document_id: UUID) -> bool:
        """Remove one membership. Allowed on ARCHIVED collections. True if a row was deleted.

        Order: the collection is authorized (under the row lock), then the membership row is
        deleted. An existing membership is always removable by the collection manager, even if
        the document has since become unreadable. Only when NO row existed is the document
        required to be readable; otherwise the caller gets the uniform 404 and nothing changes
        (the transaction rolls back). Audit is written only for an actual deletion.
        """
        with self._session_factory.begin() as session:
            self._locked(session, identity, collection_id, "detach")
            repo = CollectionLifecycleRepository(session)
            deleted = repo.delete_membership(
                tenant_id=identity.tenant_id,
                collection_id=collection_id,
                document_id=document_id,
            )
            if not deleted and not ReadRepository(session).is_readable_document(
                identity, document_id
            ):
                raise _not_found_document()
            if deleted:
                self._audit(
                    session,
                    identity,
                    action=COLLECTION_DETACHED_ACTION,
                    collection_id=collection_id,
                    document_id=document_id,
                    metadata={},
                )
            return deleted

    # ------------------------------------------------------------------ reads

    def get(self, identity: IdentityContext, collection_id: UUID) -> CollectionView | None:
        """One readable collection in any status. None when missing or not readable."""
        with self._session_factory.begin() as session:
            row = CollectionLifecycleRepository(session).get_readable(identity, collection_id)
            view = None if row is None else _view(row)
        if view is None:
            self._recorder.record_denied(
                identity, metadata={"action": "collection_read"}, collection_id=collection_id
            )
            return None
        self._recorder.record_read(
            identity, action=audit.COLLECTION_READ, collection_id=collection_id
        )
        return view

    def list_collections(
        self,
        identity: IdentityContext,
        *,
        status: CollectionStatus,
        context: tuple[str, str, str | None] | None,
        after: tuple[datetime, UUID] | None,
        limit: int,
        scope: CollectionListScope = CollectionListScope.ALL,
    ) -> PageResult[CollectionView]:
        """Readable collections, newest first. ``limit`` is 1..100. ``scope`` is mine/shared/all."""
        with self._session_factory.begin() as session:
            rows = CollectionLifecycleRepository(session).page(
                identity,
                status=status.value,
                context=context,
                after=after,
                limit=limit + 1,
                scope=scope,
            )
            page = rows[:limit]
            items = tuple(_view(row) for row in page)
        self._recorder.record_read(
            identity,
            action=audit.COLLECTION_LISTED,
            metadata={"page_size": str(limit), "result_count": str(len(items))},
        )
        return PageResult(items=items, has_more=len(rows) > limit)

    def list_members(
        self,
        identity: IdentityContext,
        collection_id: UUID,
        *,
        after: tuple[datetime, UUID] | None,
        limit: int,
    ) -> PageResult[DocumentRecord]:
        """Member documents the caller may READ, newest first.

        The collection must be readable (owner, TENANT, or admin). Collection access and document
        read access are independent: the document read policy (owner, TENANT, or admin) is applied
        in the same query, and hidden members are simply absent. No count of hidden documents is
        returned. Archived collections stay listable by ID.
        """
        as_of = self._calendar.today()  # list items carry no validity_status on the wire
        with self._session_factory.begin() as session:
            session.execute(_read_only())
            repo = CollectionLifecycleRepository(session)
            if repo.get_readable(identity, collection_id) is None:
                manageable = False
                rows: list[DocumentPageRow] = []
                items: tuple[DocumentRecord, ...] = ()
            else:
                manageable = True
                reads = ReadRepository(session)
                rows = reads.document_page(
                    identity,
                    doc_type=None,
                    reference=None,
                    collection_ids=(collection_id,),
                    after=after,
                    limit=limit + 1,
                )
                page = rows[:limit]
                refs = reads.references_for(
                    tenant_id=identity.tenant_id, document_ids=[r.document.id for r in page]
                )
                items = tuple(
                    ReadService._document_record(
                        row, tuple(refs.get(row.document.id, ())), as_of=as_of
                    )
                    for row in page
                )
        if not manageable:
            # Denial audit runs after the read transaction ends; the caller still gets the 404.
            self._recorder.record_denied(
                identity, metadata={"action": "document_list"}, collection_id=collection_id
            )
            raise _not_found_collection()
        self._recorder.record_read(
            identity,
            action=audit.DOCUMENT_LISTED,
            collection_id=collection_id,
            metadata={"page_size": str(limit), "result_count": str(len(items))},
        )
        return PageResult(items=items, has_more=len(rows) > limit)


def _read_only() -> TextClause:
    return text("SET TRANSACTION READ ONLY")
