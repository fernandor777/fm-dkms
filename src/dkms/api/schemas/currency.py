"""Currency block DTO (design v0.3.0 section 6.5, S11-015b/d). Additive: Stage 1 clients ignore it.

``newer_version_status`` is present only when the version is not the latest. It is OMITTED from the
JSON otherwise (not sent as null), which matches "only when not latest" in the design.

``legally_superseded`` is present only when true (S11-015d). It is OMITTED when false, never sent as
false or null, so a superseding document the caller cannot read is indistinguishable from none.
The design example shows false; the acceptance and the ADR-014 addendum decide omission.

The other fields are always present: ``is_latest_version``, ``current_version_number`` and the two
validity dates may be null. ``validity_status`` (S11-015e) is always present, an enum string, and
is computed for the request's ``as_of`` date (never omitted, never null).
"""

from __future__ import annotations

from datetime import date
from typing import Self

from pydantic import Field

from dkms.api.schemas.common import StrictModel
from dkms.domain.currency import CurrencyBlock, NewerVersionStatus, ValidityStatus

__all__ = ["CurrencyView"]


class CurrencyView(StrictModel):
    is_latest_version: bool
    """True when this is the document's current version."""
    current_version_number: int | None = Field(ge=1)
    """Number of the current version."""
    # Omitted from the JSON when None (exclude_if), never serialized as null.
    newer_version_status: NewerVersionStatus | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """Processing state of the newer version. Present only when this one is not the latest."""
    valid_from: date | None
    """First day the instrument is in force (YYYY-MM-DD), if recorded."""
    valid_to: date | None
    """Last day the instrument is in force (YYYY-MM-DD), if recorded."""
    # S11-015e: the status on the request date. Always sent, never omitted.
    validity_status: ValidityStatus
    """IN_FORCE, NOT_YET_IN_FORCE, EXPIRED or UNKNOWN on the as_of date."""
    # S11-015d: omitted from the JSON when False (never sent as false), like newer_version_status.
    legally_superseded: bool = Field(default=False, exclude_if=lambda value: value is False)
    """Present and true only when a document you can read supersedes or repeals this one."""

    @classmethod
    def from_domain(cls, block: CurrencyBlock) -> Self:
        return cls(
            is_latest_version=block.is_latest_version,
            current_version_number=block.current_version_number,
            newer_version_status=block.newer_version_status,
            valid_from=block.valid_from,
            valid_to=block.valid_to,
            validity_status=block.validity_status,
            legally_superseded=block.legally_superseded,
        )
