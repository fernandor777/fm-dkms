"""SQLAlchemy authorization scope builders (plan sections 2, 8.4; MVP-009; S11-011b).

This module is the ONLY place in ``src/`` that writes an authorization predicate over
``owner_user_id`` or ``visibility``. ``dkms.domain.authorization`` is a pure Python reference
mirror, checked against these builders by a truth-table test. Structure (fixed, tested):

    tenant_id = :tenant AND purge_state IS NULL
                AND (owner_user_id = :user OR visibility = 'TENANT' OR <admin>)

The tenant comparison is always a top-level AND term outside the owner/admin/TENANT
disjunction. ``<admin>`` is a Python-evaluated ``true()``/``false()`` from ``identity.is_admin``,
never a SQL column. SQLAlchemy may simplify a constant term, so the admin read predicate can
compile to the tenant comparison alone; that is equivalent.

Purge gate (S11-016b, migration 0011): ``purge_state IS NULL`` is the second top-level AND term of
every DOCUMENT predicate, read and write, for every identity including a same-tenant admin. A
document with a purge state is absent to every caller. ``legal_hold`` is not a term here: it has no
read effect.

Collections (S11-011b): ``collection_read_predicate`` is the same shape over ``collections``
(visibility PRIVATE or TENANT). ``collection_owner_predicate`` is unchanged and still governs
every MUTATION (rename, archive, membership, visibility): TENANT grants no mutation right.
Lifecycle is a separate state gate, as for documents: ``collection_search_predicate`` adds
``lifecycle_status = 'ACTIVE'``; reads by ID and listings of archived collections do not.

Callers pass only an ``IdentityContext``. Tenant and user values never come from request input.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import (
    CTE,
    Exists,
    Select,
    Text,
    and_,
    any_,
    exists,
    false,
    literal,
    or_,
    select,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.util import AliasedClass
from sqlalchemy.sql.elements import ColumnElement

from dkms.adapters.db.models import (
    ChunkIdentifierRow,
    ChunkRow,
    CollectionDocumentRow,
    CollectionRow,
    DocumentReferenceRow,
    DocumentRow,
    DocumentVersionRow,
    IndexGenerationRow,
)
from dkms.domain import ValidationError
from dkms.domain.collections import CollectionListScope, CollectionStatus, CollectionVisibility
from dkms.domain.documents import DocumentLifecycleStatus, DocumentVisibility
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import GenerationStatus
from dkms.domain.search import SearchCommand, validate_search_command

__all__ = [
    "ScopeNotFound",
    "SearchScope",
    "collection_listing_predicate",
    "collection_membership_exists",
    "collection_mine_predicate",
    "collection_owner_predicate",
    "collection_read_predicate",
    "collection_search_predicate",
    "collection_shared_predicate",
    "document_read_predicate",
    "document_write_predicate",
    "eligible_chunk_ids_subquery",
    "eligible_chunks_stmt",
    "eligible_identifier_chunks_stmt",
    "get_owned_collection_stmt",
    "get_readable_collection_stmt",
    "get_readable_document_stmt",
    "get_writable_document_stmt",
    "hydrate_chunks_stmt",
    "readable_documents_stmt",
    "readable_version_stmt",
    "resolve_scope",
    "search_read_transaction",
    "valid_on_predicate",
]


def _admin_term(identity: IdentityContext) -> ColumnElement[bool]:
    return true() if identity.is_admin else false()


def _not_purged(document: type[DocumentRow] | AliasedClass[DocumentRow]) -> ColumnElement[bool]:
    """The purge gate (S11-016b): a document with any purge_state is never visible or writable."""
    return document.purge_state.is_(None)


def document_read_predicate(
    identity: IdentityContext,
    document: type[DocumentRow] | AliasedClass[DocumentRow] = DocumentRow,
) -> ColumnElement[bool]:
    """Same tenant AND not purged AND (owner OR visibility TENANT OR same-tenant admin).

    ``document`` is the documents entity the terms are written against. It is the table by default.
    A statement that reads the documents table a second time (the legally_superseded EXISTS in
    ``adapters/db/currency.py`` reads the SOURCE document of a relation through an alias) passes
    ``aliased(DocumentRow)``. The alias changes only the table name in the SQL: the terms, and so
    the authorization decision, are the same for every entity. The purge gate applies to the
    admin too.
    """
    return and_(
        document.tenant_id == identity.tenant_id,
        _not_purged(document),
        or_(
            document.owner_user_id == identity.user_id,
            document.visibility == DocumentVisibility.TENANT.value,
            _admin_term(identity),
        ),
    )


def document_write_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND not purged AND (owner OR same-tenant admin). TENANT grants no write."""
    return and_(
        DocumentRow.tenant_id == identity.tenant_id,
        _not_purged(DocumentRow),
        or_(
            DocumentRow.owner_user_id == identity.user_id,
            _admin_term(identity),
        ),
    )


def collection_owner_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND (owner OR same-tenant admin): collection MUTATION rights only.

    Rename, archive, membership change and visibility change use this predicate. TENANT
    visibility grants no mutation right.
    """
    return and_(
        CollectionRow.tenant_id == identity.tenant_id,
        or_(
            CollectionRow.owner_user_id == identity.user_id,
            _admin_term(identity),
        ),
    )


def _collection_tenant_visible() -> ColumnElement[bool]:
    """The one term that makes a collection readable by the whole tenant (TENANT visibility)."""
    return CollectionRow.visibility == _COLLECTION_TENANT_VISIBILITY


def collection_read_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND (owner OR visibility TENANT OR same-tenant admin). Authorization only.

    No lifecycle term: an archived collection stays readable by ID for its owner, as before.
    Search and other ordinary browsing add ``lifecycle_status = 'ACTIVE'`` (see
    ``collection_search_predicate``). A collection read grants no document read: the document
    predicate is always evaluated independently on the document row.
    """
    return and_(
        CollectionRow.tenant_id == identity.tenant_id,
        or_(
            CollectionRow.owner_user_id == identity.user_id,
            _collection_tenant_visible(),
            _admin_term(identity),
        ),
    )


def collection_search_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """``collection_read_predicate`` AND ``lifecycle_status = 'ACTIVE'``.

    The collection term of search scope validation and of the collection-filtered EXISTS (§7.5).
    """
    return and_(
        collection_read_predicate(identity),
        CollectionRow.lifecycle_status == CollectionStatus.ACTIVE.value,
    )


def collection_mine_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND owned by the caller (S11-011c listing scope ``mine``). No admin term.

    Owned collections are always readable, so this is a subset of ``collection_read_predicate``.
    """
    return and_(
        CollectionRow.tenant_id == identity.tenant_id,
        CollectionRow.owner_user_id == identity.user_id,
    )


def collection_shared_predicate(identity: IdentityContext) -> ColumnElement[bool]:
    """Same tenant AND owned by someone else AND TENANT-visible (listing scope ``shared``).

    Never includes a PRIVATE collection of another user, not even for an admin. It is a subset of
    ``collection_read_predicate`` and grants no mutation right.
    """
    return and_(
        CollectionRow.tenant_id == identity.tenant_id,
        CollectionRow.owner_user_id != identity.user_id,
        _collection_tenant_visible(),
    )


def collection_listing_predicate(
    identity: IdentityContext, scope: CollectionListScope
) -> ColumnElement[bool]:
    """The authorization term of ``GET /v1/collections`` for one scope. Read-only, no lifecycle."""
    if scope is CollectionListScope.MINE:
        return collection_mine_predicate(identity)
    if scope is CollectionListScope.SHARED:
        return collection_shared_predicate(identity)
    return collection_read_predicate(identity)


def readable_documents_stmt(
    identity: IdentityContext,
    *,
    lifecycle_status: DocumentLifecycleStatus = DocumentLifecycleStatus.ACTIVE,
) -> Select[tuple[DocumentRow]]:
    return select(DocumentRow).where(
        document_read_predicate(identity),
        DocumentRow.lifecycle_status == lifecycle_status.value,
    )


def get_readable_document_stmt(
    identity: IdentityContext,
    document_id: uuid.UUID,
    *,
    lifecycle_status: DocumentLifecycleStatus | None = None,
) -> Select[tuple[DocumentRow]]:
    """Read one document by ID. Archived documents are returned unless a status filter is given.

    Returning archived documents by default is deliberate: metadata and history stay readable
    after archive (plan 7.1). Pass ``lifecycle_status=ACTIVE`` to exclude them.
    """
    stmt = select(DocumentRow).where(
        DocumentRow.id == document_id,
        document_read_predicate(identity),
    )
    if lifecycle_status is not None:
        stmt = stmt.where(DocumentRow.lifecycle_status == lifecycle_status.value)
    return stmt


def get_writable_document_stmt(
    identity: IdentityContext,
    document_id: uuid.UUID,
    *,
    include_archived: bool = False,
) -> Select[tuple[DocumentRow]]:
    """Write authorization by ID. Archived documents are excluded unless ``include_archived``.

    Lifecycle is a state gate, not part of the pure authorization policy: a writer of an
    archived document is still a writer, but mutations on ARCHIVED rows are refused by default.
    """
    stmt = select(DocumentRow).where(
        DocumentRow.id == document_id,
        document_write_predicate(identity),
    )
    if not include_archived:
        stmt = stmt.where(DocumentRow.lifecycle_status == DocumentLifecycleStatus.ACTIVE.value)
    return stmt


def get_owned_collection_stmt(
    identity: IdentityContext, collection_id: uuid.UUID
) -> Select[tuple[CollectionRow]]:
    return select(CollectionRow).where(
        CollectionRow.id == collection_id,
        collection_owner_predicate(identity),
    )


def get_readable_collection_stmt(
    identity: IdentityContext, collection_id: uuid.UUID
) -> Select[tuple[CollectionRow]]:
    """One collection by ID when the caller may read it (any lifecycle status)."""
    return select(CollectionRow).where(
        CollectionRow.id == collection_id,
        collection_read_predicate(identity),
    )


def readable_version_stmt(
    identity: IdentityContext,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
) -> Select[tuple[DocumentVersionRow]]:
    """One version, only when it belongs to ``document_id`` and that document is readable.

    A forged document/version pair (version of another document, or of another tenant) matches
    no row because the version must reference the path document in the same tenant.
    """
    return (
        select(DocumentVersionRow)
        .join(
            DocumentRow,
            and_(
                DocumentRow.id == DocumentVersionRow.document_id,
                DocumentRow.tenant_id == DocumentVersionRow.tenant_id,
            ),
        )
        .where(
            DocumentVersionRow.id == version_id,
            DocumentVersionRow.document_id == document_id,
            DocumentVersionRow.tenant_id == identity.tenant_id,
            document_read_predicate(identity),
        )
    )


# ---------------------------------------------------------------------------------------------
# Shared authorized search scope (MVP-024, plan 8.4).
#
# One scope object is resolved inside one REPEATABLE READ, READ ONLY transaction and then used by
# every retrieval path (lexical, vector, hydration). Filter values are always bound parameters:
# the statements below are built from SQLAlchemy expressions only (no text(), no f-strings).
# ---------------------------------------------------------------------------------------------

# The SQL value comes from the domain enum; migration 0007's CHECK pins the same set.
_COLLECTION_TENANT_VISIBILITY: Final = CollectionVisibility.TENANT.value
_RESOLVED: Final = object()
_UUID_ARRAY = ARRAY(PgUUID(as_uuid=True))
_TEXT_ARRAY = ARRAY(Text())
_SNAPSHOT_BEGIN_SQL: Final = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
_SNAPSHOT_CHECK_SQL: Final = text(
    "SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')"
)
_SCOPE_NOT_FOUND_MESSAGE: Final = "Search scope not found."


class ScopeNotFound(Exception):
    """The single failure for any invalid or unauthorized search filter.

    The message is fixed and carries no IDs, so the caller can map it to one uniform 404 whether
    the requested collection/version is missing, archived, owned by someone else, in another
    tenant, or mixed with valid IDs.
    """

    def __init__(self) -> None:
        super().__init__(_SCOPE_NOT_FOUND_MESSAGE)


@dataclass(frozen=True)
class SearchScope:
    """Resolved, authorized search filters. Constructed ONLY by ``resolve_scope``.

    ``valid_on`` (S11-015e) is a filter, not an authorization term: it is applied in
    ``_constrain`` next to the other filters, so every branch that reads the eligible statement
    applies it before ranking.
    """

    identity: IdentityContext
    collection_ids: tuple[UUID, ...] | None
    document_types: tuple[str, ...]
    reference: tuple[str, str] | None
    version_scope: Literal["published", "explicit"]
    version_ids: tuple[UUID, ...]
    valid_on: date | None = None
    _resolved: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._resolved is not _RESOLVED:
            raise TypeError("SearchScope is constructed only by resolve_scope")


@contextmanager
def search_read_transaction(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """One short REPEATABLE READ, READ ONLY transaction (mirrors ReadService._read_transaction).

    Authorization (``resolve_scope``), candidate selection and final hydration all run on this
    session, so they share one snapshot. The statement is a fixed literal, not client input.
    """
    with session_factory.begin() as session:
        session.execute(_SNAPSHOT_BEGIN_SQL)
        yield session


def _require_snapshot(session: Session) -> None:
    isolation, read_only = session.execute(_SNAPSHOT_CHECK_SQL).one()
    if isolation != "repeatable read" or read_only != "on":
        raise RuntimeError("resolve_scope requires a search_read_transaction session")


def resolve_scope(
    session: Session,
    identity: IdentityContext,
    command: SearchCommand,
    version_scope: Literal["published", "explicit"],
) -> SearchScope:
    """Validate and authorize the command's filters inside the caller's snapshot transaction.

    Domain validation runs first (``ValidationError``, not an authorization result). Then every
    requested collection must be ACTIVE, readable by the identity (owner, TENANT or admin) and in
    the tenant; every explicit version must exist, be in the tenant, belong to a readable ACTIVE
    document. Any mismatch between requested and found IDs raises ``ScopeNotFound`` for the whole
    request.
    """
    validate_search_command(command)
    if version_scope != command.version_scope:
        raise ValidationError("version_scope does not match the command", field="version_scope")
    _require_snapshot(session)

    filters = command.filters
    collection_ids = filters.collection_ids
    if collection_ids is not None:
        found_collections = set(
            session.scalars(
                select(CollectionRow.id).where(
                    CollectionRow.id == any_(literal(list(collection_ids), _UUID_ARRAY)),
                    collection_search_predicate(identity),
                )
            ).all()
        )
        if found_collections != set(collection_ids):
            raise ScopeNotFound()

    version_ids: tuple[UUID, ...] = ()
    if version_scope == "explicit":
        requested_versions = filters.version_ids
        found_versions = set(
            session.scalars(
                select(DocumentVersionRow.id)
                .join(
                    DocumentRow,
                    and_(
                        DocumentRow.id == DocumentVersionRow.document_id,
                        DocumentRow.tenant_id == DocumentVersionRow.tenant_id,
                    ),
                )
                .where(
                    DocumentVersionRow.id == any_(literal(list(requested_versions), _UUID_ARRAY)),
                    DocumentVersionRow.tenant_id == identity.tenant_id,
                    document_read_predicate(identity),
                    DocumentRow.lifecycle_status == DocumentLifecycleStatus.ACTIVE.value,
                )
            ).all()
        )
        if found_versions != set(requested_versions):
            raise ScopeNotFound()
        version_ids = tuple(requested_versions)

    reference: tuple[str, str] | None = None
    if filters.reference_type is not None and filters.reference_id is not None:
        reference = (filters.reference_type, filters.reference_id)

    return SearchScope(
        identity=identity,
        collection_ids=collection_ids,
        document_types=tuple(filters.document_types),
        reference=reference,
        version_scope=version_scope,
        version_ids=version_ids,
        valid_on=filters.valid_on,
        _resolved=_RESOLVED,
    )


def valid_on_predicate(
    valid_on: date,
    document: type[DocumentRow] | AliasedClass[DocumentRow] = DocumentRow,
) -> ColumnElement[bool]:
    """Keep a document whose legal validity is not NOT_YET_IN_FORCE and not EXPIRED on ``valid_on``.

    That is IN_FORCE or UNKNOWN (design 6.5, S11-015e): a missing ``valid_from`` never excludes,
    a missing ``valid_to`` never excludes, and both missing (undated) is kept. ``valid_to`` is
    inclusive (``valid_on == valid_to`` is kept). The terms are NULL-safe: a NULL date passes the
    ``IS NULL`` branch, so three-valued logic cannot drop an undated document. The function
    applies to the documents entity given (the table by default). It is not an authorization term
    and it is never part of ``document_read_predicate``.
    """
    return and_(
        or_(document.valid_from.is_(None), document.valid_from <= valid_on),
        or_(document.valid_to.is_(None), document.valid_to >= valid_on),
    )


def _constrain[S: Select[Any]](scope: SearchScope, stmt: S) -> S:
    """Apply the shared eligibility joins and predicates to a chunk-based SELECT.

    Every joined table is also equated on ``tenant_id`` (and on the composite lineage columns).
    The tenant comparison is a top-level WHERE term; ``document_read_predicate`` pins the
    document tenant and carries the owner/TENANT/admin disjunction.
    """
    identity = scope.identity
    stmt = (
        stmt.select_from(ChunkRow)
        .join(
            IndexGenerationRow,
            and_(
                IndexGenerationRow.tenant_id == ChunkRow.tenant_id,
                IndexGenerationRow.document_id == ChunkRow.document_id,
                IndexGenerationRow.document_version_id == ChunkRow.document_version_id,
                IndexGenerationRow.id == ChunkRow.index_generation_id,
            ),
        )
        .join(
            DocumentVersionRow,
            and_(
                DocumentVersionRow.tenant_id == ChunkRow.tenant_id,
                DocumentVersionRow.document_id == ChunkRow.document_id,
                DocumentVersionRow.id == ChunkRow.document_version_id,
                DocumentVersionRow.active_index_generation_id == ChunkRow.index_generation_id,
            ),
        )
        .join(
            DocumentRow,
            and_(
                DocumentRow.tenant_id == ChunkRow.tenant_id,
                DocumentRow.id == ChunkRow.document_id,
            ),
        )
        .where(
            ChunkRow.tenant_id == identity.tenant_id,
            document_read_predicate(identity),
            DocumentRow.lifecycle_status == DocumentLifecycleStatus.ACTIVE.value,
            IndexGenerationRow.status == GenerationStatus.READY.value,
        )
    )
    if scope.version_scope == "published":
        stmt = stmt.where(DocumentRow.search_version_id == DocumentVersionRow.id)
    else:
        stmt = stmt.where(
            DocumentVersionRow.id == any_(literal(list(scope.version_ids), _UUID_ARRAY))
        )
    if scope.document_types:
        stmt = stmt.where(
            DocumentRow.doc_type == any_(literal(list(scope.document_types), _TEXT_ARRAY))
        )
    if scope.reference is not None:
        ref_type, ref_id = scope.reference
        stmt = stmt.where(
            exists(
                select(DocumentReferenceRow.document_id)
                .where(
                    DocumentReferenceRow.tenant_id == DocumentRow.tenant_id,
                    DocumentReferenceRow.document_id == DocumentRow.id,
                    DocumentReferenceRow.ref_type == ref_type,
                    DocumentReferenceRow.ref_id == ref_id,
                )
                .correlate_except(DocumentReferenceRow)
            )
        )
    if scope.collection_ids is not None:
        # One EXISTS over all requested collections: a document in several of them appears once.
        # The document predicate above is independent: a readable collection never widens it.
        stmt = stmt.where(
            collection_membership_exists(identity, scope.collection_ids, active_only=True)
        )
    if scope.valid_on is not None:
        # Filter term (S11-015e), not an authorization term: documents dated outside the day are
        # dropped before ranking, in the same statement as the other filters.
        stmt = stmt.where(valid_on_predicate(scope.valid_on, DocumentRow))
    return stmt


def collection_membership_exists(
    identity: IdentityContext,
    collection_ids: Sequence[UUID],
    *,
    active_only: bool,
) -> Exists:
    """EXISTS: the enclosing document is a member of one of ``collection_ids`` the caller may read.

    Correlates to the enclosing ``documents`` row. Every joined row is equated on ``tenant_id``.
    ``active_only`` adds ``lifecycle_status = 'ACTIVE'`` on the collection (search); listings of
    one collection by ID pass ``False``. This never grants document access: callers must also
    apply ``document_read_predicate`` to the document row.
    """
    collection_term = (
        collection_search_predicate(identity)
        if active_only
        else collection_read_predicate(identity)
    )
    return exists(
        select(CollectionDocumentRow.document_id)
        .join(
            CollectionRow,
            and_(
                CollectionRow.tenant_id == CollectionDocumentRow.tenant_id,
                CollectionRow.id == CollectionDocumentRow.collection_id,
            ),
        )
        .where(
            CollectionDocumentRow.tenant_id == DocumentRow.tenant_id,
            CollectionDocumentRow.document_id == DocumentRow.id,
            CollectionDocumentRow.collection_id == any_(literal(list(collection_ids), _UUID_ARRAY)),
            collection_term,
        )
        # Never correlate the collection tables to an enclosing query's FROM list.
        .correlate_except(CollectionDocumentRow, CollectionRow)
    )


def eligible_chunks_stmt(scope: SearchScope) -> Select[tuple[ChunkRow]]:
    """Every chunk the scope allows, as a composable Select over the joined chunk entity.

    Callers may add ORDER BY, LIMIT, columns or joins. Run it on the scope's snapshot session.
    """
    return _constrain(scope, select(ChunkRow))


def eligible_identifier_chunks_stmt(scope: SearchScope) -> Select[tuple[ChunkRow]]:
    """Eligible chunks joined to their identifier rows (``chunk_identifiers``, S11-014d).

    The join keeps the eligible statement intact: every chunk still passes
    ``eligible_chunks_stmt``. The identifier rows must carry the chunk's tenant. The tenant term is
    the first column of the B-tree ``(tenant_id, identifier_norm)``, so an identifier lookup can use
    that index. Callers add their own ``identifier_norm`` predicate and columns. No other
    authorization term is added here.
    """
    return (
        eligible_chunks_stmt(scope)
        .join(
            ChunkIdentifierRow,
            and_(
                ChunkIdentifierRow.tenant_id == ChunkRow.tenant_id,
                ChunkIdentifierRow.chunk_id == ChunkRow.id,
            ),
        )
        .where(ChunkIdentifierRow.tenant_id == scope.identity.tenant_id)
    )


def eligible_chunk_ids_subquery(scope: SearchScope) -> CTE:
    """The eligible chunk IDs as a named CTE, for use in ``IN``/join clauses of a later query."""
    return _constrain(scope, select(ChunkRow.id)).cte("eligible_chunk_ids")


def hydrate_chunks_stmt(scope: SearchScope, chunk_ids: Sequence[UUID]) -> Select[tuple[ChunkRow]]:
    """Final hydration with the SAME scope re-applied: IDs outside the scope never return."""
    ids = list(dict.fromkeys(chunk_ids))
    return eligible_chunks_stmt(scope).where(ChunkRow.id == any_(literal(ids, _UUID_ARRAY)))
