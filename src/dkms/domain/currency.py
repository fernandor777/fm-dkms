"""Currency block of a search hit and of ``GET /v1/documents/{id}``.

Design v0.3.0 section 6.5, S11-015b.

Pure values and functions. No SQL, no HTTP. ``adapters/db/currency.py`` fetches the raw facts in the
same statement as the results. This module derives the block from them.

Stage 1.1 fields here: ``is_latest_version``, ``current_version_number``, ``newer_version_status``,
``valid_from``, ``valid_to`` and ``legally_superseded`` (S11-015d). ``validity_status`` is NOT part
of this module yet (S11-015e).

``legally_superseded`` is a fact of the DOCUMENT, not of one version: a readable SUPERSEDES or
REPEALS relation targets it. It is set on every block of that document, latest or not.
``stale_result_count`` counts a result once when it is not the latest version OR is legally
superseded (``count_stale``).

``newer_version_status`` is the processing state of the document's current version, seen from an
older revision. ``READY`` (and SUPERSEDED, unknown) maps to nothing and the field is omitted:
publication sets READY together with the search pointer, so a READY current revision is already
published and the hit is a historical one, not a pending one (S11-015b driver decision).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Final
from uuid import UUID

from dkms.domain.indexing import VersionIndexStatus

__all__ = [
    "CurrencyBlock",
    "NewerVersionStatus",
    "count_stale",
    "derive_currency",
    "document_currency",
    "newer_version_status",
]


class NewerVersionStatus(StrEnum):
    """Processing state of the newer revision. Only these four values ever reach a client."""

    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    RETRY_WAIT = "RETRY_WAIT"
    FAILED = "FAILED"


# ``document_versions.index_status`` -> ``newer_version_status``. Every other value (SUPERSEDED, and
# any value a future migration adds) maps to nothing, so the field is omitted. No logging here.
_NEWER_STATUS_BY_INDEX_STATUS: Final[Mapping[str, NewerVersionStatus]] = {
    VersionIndexStatus.STORED.value: NewerVersionStatus.QUEUED,
    VersionIndexStatus.QUEUED.value: NewerVersionStatus.QUEUED,
    VersionIndexStatus.PROCESSING.value: NewerVersionStatus.PROCESSING,
    VersionIndexStatus.RETRY_WAIT.value: NewerVersionStatus.RETRY_WAIT,
    VersionIndexStatus.FAILED.value: NewerVersionStatus.FAILED,
}


def newer_version_status(index_status: str | None) -> NewerVersionStatus | None:
    """The newer revision's processing state for its ``index_status``, or None (omit the field)."""
    if index_status is None:
        return None
    return _NEWER_STATUS_BY_INDEX_STATUS.get(index_status)


@dataclass(frozen=True)
class CurrencyBlock:
    """The currency fields of one hit or of one document. Plain values."""

    is_latest_version: bool
    current_version_number: int | None
    newer_version_status: NewerVersionStatus | None  # None when the version is the latest
    valid_from: date | None
    valid_to: date | None
    # S11-015d: a readable SUPERSEDES or REPEALS source targets the document. False is omitted on
    # the wire (CurrencyView), so a hidden source is indistinguishable from no relation.
    legally_superseded: bool = False


def derive_currency(
    *,
    version_id: UUID | None,
    current_version_id: UUID | None,
    current_version_number: int | None,
    current_index_status: str | None,
    valid_from: date | None,
    valid_to: date | None,
    legally_superseded: bool = False,
) -> CurrencyBlock:
    """Currency of one version of a document (search hit).

    ``is_latest_version`` is true only when ``version_id`` equals the document's
    ``current_version_id``. A document with no current pointer has no latest version. The newer
    status is derived from the CURRENT version's index status, and only for a non-latest version.
    """
    is_latest = current_version_id is not None and version_id == current_version_id
    newer = None if is_latest else newer_version_status(current_index_status)
    return CurrencyBlock(
        is_latest_version=is_latest,
        current_version_number=current_version_number,
        newer_version_status=newer,
        valid_from=valid_from,
        valid_to=valid_to,
        legally_superseded=legally_superseded,
    )


def document_currency(
    *,
    current_version_id: UUID | None,
    current_version_number: int | None,
    valid_from: date | None,
    valid_to: date | None,
    legally_superseded: bool = False,
) -> CurrencyBlock:
    """Currency block of ``GET /v1/documents/{id}``: the block describes the current version.

    The current version is the latest one by definition, so ``is_latest_version`` is true when the
    document has a current version, and no newer status is ever reported.
    """
    return derive_currency(
        version_id=current_version_id,
        current_version_id=current_version_id,
        current_version_number=current_version_number,
        current_index_status=None,
        valid_from=valid_from,
        valid_to=valid_to,
        legally_superseded=legally_superseded,
    )


def count_stale(blocks: Iterable[CurrencyBlock]) -> int:
    """``stale_result_count``: the results that are not the latest version or are superseded.

    One result counts once, even when both facts hold.
    """
    return sum(1 for block in blocks if not block.is_latest_version or block.legally_superseded)
