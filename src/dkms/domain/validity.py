"""Legal validity dates of a document (design v0.3.0 section 5.2, S11-015c). Pure rules, no I/O.

``valid_from`` and ``valid_to`` describe the instrument the document represents (entry into force,
repeal), not its file revision. Either one may be absent: ``None`` means "not recorded". When both
are present, ``valid_to`` must not be earlier than ``valid_from``. This is the same rule as the
database CHECK ``ck_documents_valid_range`` (migration 0010), checked here first so that the caller
gets a 422 instead of a constraint violation.
"""

from __future__ import annotations

from datetime import date

from dkms.domain import ValidationError

__all__ = ["validate_validity_range"]


def validate_validity_range(valid_from: date | None, valid_to: date | None) -> None:
    """Raise ``ValidationError`` when both dates are set and ``valid_to`` < ``valid_from``."""
    if valid_from is not None and valid_to is not None and valid_to < valid_from:
        raise ValidationError("valid_to must not be before valid_from", field="valid_to")
