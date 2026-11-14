"""Currency facts fetched in the same SQL as the results (design v0.3.0 section 6.5, S11-015b).

Two statements carry these facts: the search hydration (``application/search_service.py``, through
``add_currency``) and the document reads (``adapters/db/repositories/reads.py``, through
``join_current_version``). Each joins the document's current version row once, by primary key, so
the cost is one indexed lookup per row already fetched and no extra query per result.

``CurrentVersion`` is a second alias of ``document_versions``. The join is LEFT OUTER on the
composite key ``(tenant_id, document_id, id)`` that ``documents.current_version_id`` references (FK
``fk_documents_current_version``). It is not an authorization term. It never removes a row (outer
join, at most one row per document) and never adds one. The tenant comparison is part of the join
condition only. Every read predicate stays in ``dkms.adapters.db.scope``.

The raw columns are labelled here. ``currency_from_mapping`` turns them into the domain block
through the pure ``dkms.domain.currency`` functions, so the labels are defined in one module only.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Final
from uuid import UUID

from sqlalchemy import and_
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Select

from dkms.adapters.db.models import DocumentRow, DocumentVersionRow
from dkms.domain.currency import CurrencyBlock, derive_currency

__all__ = [
    "CurrentVersion",
    "LABEL_CURRENT_INDEX_STATUS",
    "LABEL_CURRENT_VERSION_ID",
    "LABEL_CURRENT_VERSION_NUMBER",
    "LABEL_VALID_FROM",
    "LABEL_VALID_TO",
    "add_currency",
    "currency_columns",
    "currency_from_mapping",
    "join_current_version",
]

CurrentVersion = aliased(DocumentVersionRow, name="current_version")

LABEL_CURRENT_VERSION_ID: Final = "currency_current_version_id"
LABEL_CURRENT_VERSION_NUMBER: Final = "currency_current_version_number"
LABEL_CURRENT_INDEX_STATUS: Final = "currency_current_index_status"
LABEL_VALID_FROM: Final = "currency_valid_from"
LABEL_VALID_TO: Final = "currency_valid_to"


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


def currency_columns() -> tuple[Any, ...]:
    """Labelled raw facts: the current pointer, its number and index status, and the validity dates.

    ``version_number`` and ``index_status`` are NULL when the document has no current pointer.
    """
    return (
        DocumentRow.current_version_id.label(LABEL_CURRENT_VERSION_ID),
        CurrentVersion.version_number.label(LABEL_CURRENT_VERSION_NUMBER),
        CurrentVersion.index_status.label(LABEL_CURRENT_INDEX_STATUS),
        DocumentRow.valid_from.label(LABEL_VALID_FROM),
        DocumentRow.valid_to.label(LABEL_VALID_TO),
    )


def add_currency(stmt: Select[Any]) -> Select[Any]:
    """The currency join and columns on a chunk or document statement (search hydration)."""
    return join_current_version(stmt).add_columns(*currency_columns())


def currency_from_mapping(version_id: UUID, row: RowMapping) -> CurrencyBlock:
    """The domain block of one hit, from its row (``version_id`` is the chunk's own version)."""
    current_number: int | None = row[LABEL_CURRENT_VERSION_NUMBER]
    current_status: str | None = row[LABEL_CURRENT_INDEX_STATUS]
    valid_from: date | None = row[LABEL_VALID_FROM]
    valid_to: date | None = row[LABEL_VALID_TO]
    return derive_currency(
        version_id=version_id,
        current_version_id=row[LABEL_CURRENT_VERSION_ID],
        current_version_number=current_number,
        current_index_status=current_status,
        valid_from=valid_from,
        valid_to=valid_to,
    )
