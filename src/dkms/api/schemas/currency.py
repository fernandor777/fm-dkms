"""Currency block DTO (design v0.3.0 section 6.5, S11-015b). Additive: Stage 1 clients ignore it.

``newer_version_status`` is present only when the version is not the latest. It is OMITTED from the
JSON otherwise (not sent as null), which matches "only when not latest" in the design. The other
fields are always present: ``current_version_number`` and the two validity dates may be null.

``legally_superseded`` and ``validity_status`` are not here yet (S11-015d and S11-015e).
"""

from __future__ import annotations

from datetime import date
from typing import Self

from pydantic import Field

from dkms.api.schemas.common import StrictModel
from dkms.domain.currency import CurrencyBlock, NewerVersionStatus

__all__ = ["CurrencyView"]


class CurrencyView(StrictModel):
    is_latest_version: bool
    current_version_number: int | None = Field(ge=1)
    # Omitted from the JSON when None (exclude_if), never serialized as null.
    newer_version_status: NewerVersionStatus | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    valid_from: date | None
    valid_to: date | None

    @classmethod
    def from_domain(cls, block: CurrencyBlock) -> Self:
        return cls(
            is_latest_version=block.is_latest_version,
            current_version_number=block.current_version_number,
            newer_version_status=block.newer_version_status,
            valid_from=block.valid_from,
            valid_to=block.valid_to,
        )
