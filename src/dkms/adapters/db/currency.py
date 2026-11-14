"""Currency facts fetched in the same SQL as the results (design v0.3.0 section 6.5, S11-015b/d).

Two statements carry these facts: the search hydration (``application/search_service.py``, through
``add_currency``) and the document detail read (``adapters/db/repositories/reads.py``, through
``join_current_version`` and ``legally_superseded_column``). Each joins the document's current
version row once, by primary key, so the cost is one indexed lookup per row already fetched and no
extra query per result.

``CurrentVersion`` is a second alias of ``document_versions``. The join is LEFT OUTER on the
composite key ``(tenant_id, document_id, id)`` that ``documents.current_version_id`` references (FK
``fk_documents_current_version``). It is not an authorization term. It never removes a row (outer
join, at most one row per document) and never adds one. The tenant comparison is part of the join
condition only. Every read predicate stays in ``dkms.adapters.db.scope``.

``legally_superseded`` (S11-015d) is an EXISTS column over the enclosing documents row. It is not a
WHERE term, so it never changes which rows a statement returns. It is true only when a SUPERSEDES or
REPEALS relation points at the document and its SOURCE document passes ``document_read_predicate``
applied to the alias ``SupersederDocument``. The predicate is the same function the document reads
use, only written against the alias. A hidden source contributes nothing.

The raw columns are labelled here. ``currency_from_mapping`` turns them into the domain block
through the pure ``dkms.domain.currency`` functions, so the labels are defined in one module only.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Exists, and_, exists, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Select

from dkms.adapters.db.models import DocumentRelationRow, DocumentRow, DocumentVersionRow
from dkms.adapters.db.scope import document_read_predicate
from dkms.domain.currency import CurrencyBlock, derive_currency
from dkms.domain.identity import IdentityContext
from dkms.domain.relations import RelationType

__all__ = [
    "CurrentVersion",
    "LABEL_CURRENT_INDEX_STATUS",
    "LABEL_CURRENT_VERSION_ID",
    "LABEL_CURRENT_VERSION_NUMBER",
    "LABEL_LEGALLY_SUPERSEDED",
    "LABEL_VALID_FROM",
    "LABEL_VALID_TO",
    "SupersederDocument",
    "add_currency",
    "currency_columns",
    "currency_from_mapping",
    "join_current_version",
    "legally_superseded_column",
    "legally_superseded_exists",
]

CurrentVersion = aliased(DocumentVersionRow, name="current_version")
# The SOURCE document of a relation, read through the same predicate as every document read.
SupersederDocument = aliased(DocumentRow, name="superseding_document")

LABEL_CURRENT_VERSION_ID: Final = "currency_current_version_id"
LABEL_CURRENT_VERSION_NUMBER: Final = "currency_current_version_number"
LABEL_CURRENT_INDEX_STATUS: Final = "currency_current_index_status"
LABEL_VALID_FROM: Final = "currency_valid_from"
LABEL_VALID_TO: Final = "currency_valid_to"
LABEL_LEGALLY_SUPERSEDED: Final = "currency_legally_superseded"

# The relation types that make the target legally superseded (AMENDS and RELATED never do).
_SUPERSEDING_RELATION_TYPES: Final = (
    RelationType.SUPERSEDES.value,
    RelationType.REPEALS.value,
)


def join_current_version[S: Select[Any]](stmt: S) -> S:
    """LEFT OUTER JOIN the current version of each document that ``stmt`` selects."""
    return stmt.outerjoin(
        CurrentVersion,
        and_(
            CurrentVersion.tenant_id == DocumentRow.tenant_id,
            CurrentVersion.document_id == DocumentRow.id,
            CurrentVersion.id == DocumentRow.current_version_id,
        ),
    )


def legally_superseded_exists(identity: IdentityContext) -> Exists:
    """EXISTS: a readable SUPERSEDES or REPEALS source relation targets the enclosing document.

    Correlated to the enclosing ``documents`` row by ``(tenant_id, id)``: the relation's target is
    that row. The relation is joined to its source through the composite key, so the source row is
    in the same tenant. ``document_read_predicate`` on the alias decides whether the source counts.
    The predicate carries the caller's tenant, so a relation outside it never counts either.
    """
    return exists(
        select(DocumentRelationRow.target_document_id)
        .select_from(DocumentRelationRow)
        .join(
            SupersederDocument,
            and_(
                SupersederDocument.tenant_id == DocumentRelationRow.tenant_id,
                SupersederDocument.id == DocumentRelationRow.source_document_id,
            ),
        )
        .where(
            DocumentRelationRow.tenant_id == DocumentRow.tenant_id,
            DocumentRelationRow.target_document_id == DocumentRow.id,
            DocumentRelationRow.relation_type.in_(_SUPERSEDING_RELATION_TYPES),
            document_read_predicate(identity, SupersederDocument),
        )
        # Never correlate the relation or the alias to an enclosing query's FROM list.
        .correlate_except(DocumentRelationRow, SupersederDocument)
    )


def legally_superseded_column(identity: IdentityContext) -> Any:
    """The EXISTS as a labelled SELECT column (no WHERE term is added to the statement)."""
    return legally_superseded_exists(identity).label(LABEL_LEGALLY_SUPERSEDED)


def currency_columns(identity: IdentityContext) -> tuple[Any, ...]:
    """Labelled raw facts of one document, for the search hydration and the document detail.

    The current pointer, its number and index status, the validity dates and the legal-supersession
    flag. ``version_number`` and ``index_status`` are NULL when there is no current pointer.
    """
    return (
        DocumentRow.current_version_id.label(LABEL_CURRENT_VERSION_ID),
        CurrentVersion.version_number.label(LABEL_CURRENT_VERSION_NUMBER),
        CurrentVersion.index_status.label(LABEL_CURRENT_INDEX_STATUS),
        DocumentRow.valid_from.label(LABEL_VALID_FROM),
        DocumentRow.valid_to.label(LABEL_VALID_TO),
        legally_superseded_column(identity),
    )


def add_currency(stmt: Select[Any], identity: IdentityContext) -> Select[Any]:
    """The currency join and columns on a chunk or document statement (search hydration)."""
    return join_current_version(stmt).add_columns(*currency_columns(identity))


def currency_from_mapping(version_id: UUID, row: RowMapping, *, as_of: date) -> CurrencyBlock:
    """The domain block of one hit, from its row (``version_id`` is the chunk's own version).

    ``as_of`` is the request's effective date (S11-015e): ``validity_status`` is computed for it.
    """
    current_number: int | None = row[LABEL_CURRENT_VERSION_NUMBER]
    current_status: str | None = row[LABEL_CURRENT_INDEX_STATUS]
    valid_from: date | None = row[LABEL_VALID_FROM]
    valid_to: date | None = row[LABEL_VALID_TO]
    superseded: bool = bool(row[LABEL_LEGALLY_SUPERSEDED])
    return derive_currency(
        version_id=version_id,
        current_version_id=row[LABEL_CURRENT_VERSION_ID],
        current_version_number=current_number,
        current_index_status=current_status,
        valid_from=valid_from,
        valid_to=valid_to,
        as_of=as_of,
        legally_superseded=superseded,
    )
