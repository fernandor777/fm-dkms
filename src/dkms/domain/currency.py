"""Currency block of a search hit and of ``GET /v1/documents/{id}``.

Design v0.3.0 section 6.5, S11-015b.

Pure values and functions. No SQL, no HTTP. ``adapters/db/currency.py`` fetches the raw facts in the
same statement as the results. This module derives the block from them.

Stage 1.1 fields here: ``is_latest_version``, ``current_version_number``, ``newer_version_status``,
``valid_from``, ``valid_to``, ``legally_superseded`` (S11-015d) and ``validity_status`` (S11-015e).

``legally_superseded`` is a fact of the DOCUMENT, not of one version: a readable SUPERSEDES or
REPEALS relation targets it. It is set on every block of that document, latest or not.
``stale_result_count`` counts a result once when it is not the latest version OR is legally
superseded (``count_stale``).

``newer_version_status`` is the processing state of the document's current version, seen from an
older revision. ``READY`` (and SUPERSEDED, unknown) maps to nothing and the field is omitted:
publication sets READY together with the search pointer, so a READY current revision is already
published and the hit is a historical one, not a pending one (S11-015b driver decision).

``validity_status`` (S11-015e) is the status of the document's legal dates on one ``as_of`` date.
The function is pure, and ``valid_to`` is INCLUSIVE. ``effective_as_of`` and ``tenant_today`` fix
the date: the request ``as_of``, else ``filters.valid_on``, else today in the tenant time zone (one
deployment-wide zone, ``DKMS_TENANT_TIMEZONE``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from enum import StrEnum
from typing import Final
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dkms.domain import ValidationError
from dkms.domain.indexing import VersionIndexStatus

__all__ = [
    "CurrencyBlock",
    "NewerVersionStatus",
    "TENANT_UTC_ZONE_NAME",
    "ValidityStatus",
    "check_as_of_pair",
    "count_stale",
    "derive_currency",
    "document_currency",
    "effective_as_of",
    "newer_version_status",
    "parse_tenant_timezone",
    "tenant_today",
    "validity_status",
]

# The one zone name that never needs the IANA database (no tzdata lookup at startup).
TENANT_UTC_ZONE_NAME: Final = "UTC"


class NewerVersionStatus(StrEnum):
    """Processing state of the newer revision. Only these four values ever reach a client."""

    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    RETRY_WAIT = "RETRY_WAIT"
    FAILED = "FAILED"


class ValidityStatus(StrEnum):
    """Legal validity of a document on one date (design 6.5). Always sent on the wire."""

    IN_FORCE = "IN_FORCE"
    NOT_YET_IN_FORCE = "NOT_YET_IN_FORCE"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


def validity_status(as_of: date, valid_from: date | None, valid_to: date | None) -> ValidityStatus:
    """The status on ``as_of``. Pure.

    Both dates absent: ``UNKNOWN`` (not recorded, so not judged). ``as_of`` before ``valid_from``:
    ``NOT_YET_IN_FORCE``. ``valid_to`` present and ``as_of`` after it: ``EXPIRED``. Otherwise
    ``IN_FORCE``. ``valid_to`` is inclusive: ``as_of == valid_to`` is still ``IN_FORCE``.
    """
    if valid_from is None and valid_to is None:
        return ValidityStatus.UNKNOWN
    if valid_from is not None and as_of < valid_from:
        return ValidityStatus.NOT_YET_IN_FORCE
    if valid_to is not None and as_of > valid_to:
        return ValidityStatus.EXPIRED
    return ValidityStatus.IN_FORCE


def parse_tenant_timezone(name: str) -> tzinfo:
    """The tenant zone for an IANA name (``DKMS_TENANT_TIMEZONE``). Raises ``ValueError``.

    ``UTC`` returns ``datetime.UTC`` without reading the tz database. Any other name must be a key
    of the IANA database (``zoneinfo``); an unknown or malformed name raises ``ValueError`` with a
    fixed message that never echoes the input.
    """
    if name == TENANT_UTC_ZONE_NAME:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError("DKMS_TENANT_TIMEZONE must be an IANA time zone name") from exc


def tenant_today(instant: datetime, zone: tzinfo) -> date:
    """The calendar date of an aware ``instant`` in the tenant zone. Pure.

    A naive datetime is refused: a date computed from a naive value would silently use one zone.
    """
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("instant must be timezone-aware")
    return instant.astimezone(zone).date()


def check_as_of_pair(as_of: date | None, valid_on: date | None) -> None:
    """Refuse ``as_of`` and ``filters.valid_on`` when both are given and differ (422). Pure."""
    if as_of is not None and valid_on is not None and as_of != valid_on:
        raise ValidationError(
            "as_of and filters.valid_on must be equal when both are given", field="as_of"
        )


def effective_as_of(as_of: date | None, valid_on: date | None, today: date) -> date:
    """The date the statuses are computed for: ``as_of``, else ``valid_on``, else ``today``.

    Raises ``ValidationError`` through ``check_as_of_pair`` when both are given and differ. Pure.
    """
    check_as_of_pair(as_of, valid_on)
    if as_of is not None:
        return as_of
    if valid_on is not None:
        return valid_on
    return today


@dataclass(frozen=True)
class CurrencyBlock:
    """The currency fields of one hit or of one document. Plain values."""

    is_latest_version: bool
    current_version_number: int | None
    newer_version_status: NewerVersionStatus | None  # None when the version is the latest
    valid_from: date | None
    valid_to: date | None
    # S11-015e: the status of the document's dates on the request's as_of. Never omitted.
    validity_status: ValidityStatus
    # S11-015d: a readable SUPERSEDES or REPEALS source targets the document. False is omitted on
    # the wire (CurrencyView), so a hidden source is indistinguishable from no relation.
    legally_superseded: bool = False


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


def derive_currency(
    *,
    version_id: UUID | None,
    current_version_id: UUID | None,
    current_version_number: int | None,
    current_index_status: str | None,
    valid_from: date | None,
    valid_to: date | None,
    as_of: date,
    legally_superseded: bool = False,
) -> CurrencyBlock:
    """Currency of one version of a document (search hit).

    ``is_latest_version`` is true only when ``version_id`` equals the document's
    ``current_version_id``. A document with no current pointer has no latest version. The newer
    status is derived from the CURRENT version's index status, and only for a non-latest version.
    ``validity_status`` is computed for ``as_of`` from the document's dates.
    """
    is_latest = current_version_id is not None and version_id == current_version_id
    newer = None if is_latest else newer_version_status(current_index_status)
    return CurrencyBlock(
        is_latest_version=is_latest,
        current_version_number=current_version_number,
        newer_version_status=newer,
        valid_from=valid_from,
        valid_to=valid_to,
        validity_status=validity_status(as_of, valid_from, valid_to),
        legally_superseded=legally_superseded,
    )


def document_currency(
    *,
    current_version_id: UUID | None,
    current_version_number: int | None,
    valid_from: date | None,
    valid_to: date | None,
    as_of: date,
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
        as_of=as_of,
        legally_superseded=legally_superseded,
    )


def count_stale(blocks: Iterable[CurrencyBlock]) -> int:
    """``stale_result_count``: the results that are not the latest version or are superseded.

    One result counts once, even when both facts hold.
    """
    return sum(1 for block in blocks if not block.is_latest_version or block.legally_superseded)
