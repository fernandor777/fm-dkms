"""Shared API DTO building blocks (plan sections 7, 7.2).

- ``StrictModel``: every request/response DTO forbids unknown fields.
- ``Page[T]``: ``{items, next_cursor}`` envelope; there are no global counts.
- Opaque cursor codec: base64url of a canonical JSON tuple, strictly re-encoded on decode.
- Problem responses are defined once in ``dkms.api.errors`` and re-exported here.
"""

import base64
import binascii
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Annotated, Any, Final
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, ValidationInfo

from dkms.api.errors import ErrorCode, FieldError, ProblemDetails
from dkms.domain import ValidationError
from dkms.domain.validity import validate_validity_range

__all__ = [
    "CURSOR_MAX_CHARS",
    "ErrorCode",
    "FieldError",
    "IsoDate",
    "ListQuery",
    "Page",
    "ProblemDetails",
    "StrictModel",
    "UtcDateTime",
    "validity_end_not_before_start",
    "decode_block_cursor",
    "decode_chunk_cursor",
    "decode_created_cursor",
    "decode_version_cursor",
    "domain_validation",
    "encode_block_cursor",
    "encode_chunk_cursor",
    "encode_created_cursor",
    "encode_version_cursor",
]

CURSOR_MAX_CHARS: Final = 512
MAX_LIST_LIMIT: Final = 100
DEFAULT_LIST_LIMIT: Final = 20

_TAG_CREATED: Final = "c"
_TAG_VERSION: Final = "v"
# Cursor bounds: a version number fits PostgreSQL INT; timestamps are sane UTC instants.
MAX_CURSOR_VERSION_NUMBER: Final = 2_147_483_647
_CURSOR_MIN_YEAR: Final = 2000
_CURSOR_MAX_YEAR: Final = 2100


class StrictModel(BaseModel):
    """Base for all DTOs: unknown fields are rejected with 422."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


def _require_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


UtcDateTime = Annotated[datetime, AfterValidator(_require_utc)]

_ISO_DATE_TEXT: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _require_iso_date_text(value: Any) -> Any:
    """Only the text form ``YYYY-MM-DD`` is accepted (no timestamps, no numbers)."""
    if not isinstance(value, str) or _ISO_DATE_TEXT.fullmatch(value) is None:
        raise ValueError("must be an ISO date in the form YYYY-MM-DD")
    return value


# A calendar date given as ``YYYY-MM-DD`` text. ``None`` is handled by the ``| None`` of a field.
IsoDate = Annotated[date, BeforeValidator(_require_iso_date_text)]


def validity_end_not_before_start(value: date | None, info: ValidationInfo) -> date | None:
    """Field validator for ``valid_to``: refuse it when it precedes the ``valid_from`` in the body.

    When the body does not name ``valid_from`` the stored value is unknown here; the service checks
    the merged range under the row lock instead.
    """
    start: date | None = info.data.get("valid_from")
    with domain_validation():
        validate_validity_range(start, value)
    return value


class ListQuery(StrictModel):
    """Common list query parameters: ``limit`` (1..100, default 20) and an opaque cursor."""

    limit: int = Field(default=DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT)
    cursor: str | None = Field(default=None, min_length=1, max_length=CURSOR_MAX_CHARS)


class Page[T](StrictModel):
    items: list[T]
    """The items of this page."""
    next_cursor: str | None = None
    """Pass as cursor to get the next page; null on the last one."""


@contextmanager
def domain_validation() -> Iterator[None]:
    """Convert domain ``ValidationError`` into ``ValueError`` so Pydantic reports 422."""
    try:
        yield
    except ValidationError as exc:
        raise ValueError(exc.message) from exc


# --- opaque cursor codec -------------------------------------------------------------


def _encode(payload: list[str | int]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _cursor_timestamp_ok(value: datetime) -> bool:
    """Timezone-aware UTC and within the accepted year window."""
    return (
        value.tzinfo is not None
        and value.utcoffset() == UTC.utcoffset(None)
        and _CURSOR_MIN_YEAR <= value.year <= _CURSOR_MAX_YEAR
    )


def _canonical_timestamp(value: datetime) -> str:
    try:
        utc = _require_utc(value)
    except ValueError as exc:
        raise ValidationError("cursor timestamp must be timezone-aware", field="cursor") from exc
    if not _cursor_timestamp_ok(utc):
        raise ValidationError("cursor timestamp is out of range", field="cursor")
    return utc.isoformat(timespec="microseconds")


def encode_created_cursor(created_at: datetime, row_id: UUID) -> str:
    """Cursor for (created_at DESC, id DESC) ordering."""
    return _encode([_TAG_CREATED, _canonical_timestamp(created_at), str(row_id)])


def encode_version_cursor(version_number: int, row_id: UUID) -> str:
    """Cursor for (version_number DESC, id DESC) ordering (version history)."""
    if not 1 <= version_number <= MAX_CURSOR_VERSION_NUMBER:
        raise ValidationError("version_number is out of range", field="cursor")
    return _encode([_TAG_VERSION, version_number, str(row_id)])


def _invalid_cursor() -> ValidationError:
    return ValidationError("cursor is invalid", field="cursor")


def _decode_payload(token: str, tag: str) -> list[object]:
    """Strict base64url + JSON decode; the caller re-encodes to prove canonical form."""
    if not token or len(token) > CURSOR_MAX_CHARS:
        raise _invalid_cursor()
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError) as exc:
        raise _invalid_cursor() from exc
    if not isinstance(payload, list) or len(payload) != 3 or payload[0] != tag:
        raise _invalid_cursor()
    return payload


def decode_created_cursor(token: str) -> tuple[datetime, UUID]:
    payload = _decode_payload(token, _TAG_CREATED)
    stamp, raw_id = payload[1], payload[2]
    if not isinstance(stamp, str) or not isinstance(raw_id, str):
        raise _invalid_cursor()
    try:
        created_at = datetime.fromisoformat(stamp)
        row_id = UUID(raw_id)
    except ValueError as exc:
        raise _invalid_cursor() from exc
    if not _cursor_timestamp_ok(created_at):
        raise _invalid_cursor()
    if encode_created_cursor(created_at, row_id) != token:
        raise _invalid_cursor()
    return created_at, row_id


def decode_version_cursor(token: str) -> tuple[int, UUID]:
    payload = _decode_payload(token, _TAG_VERSION)
    number, raw_id = payload[1], payload[2]
    if isinstance(number, bool) or not isinstance(number, int) or not isinstance(raw_id, str):
        raise _invalid_cursor()
    try:
        row_id = UUID(raw_id)
    except ValueError as exc:
        raise _invalid_cursor() from exc
    if not 1 <= number <= MAX_CURSOR_VERSION_NUMBER:
        raise _invalid_cursor()
    if encode_version_cursor(number, row_id) != token:
        raise _invalid_cursor()
    return number, row_id


# --- generation-bound ordinal cursors (MVP-023a) ---------------------------------------
#
# Evidence lists (extraction blocks, chunks) are keyset-paged by ``ordinal`` ASC. The token also
# binds the active generation it was issued for, so a page can never mix two generations. A
# token from the other evidence kind (different tag) is rejected.

_TAG_BLOCK: Final = "b"
_TAG_CHUNK: Final = "h"
MAX_CURSOR_ORDINAL: Final = 2_147_483_647


def _encode_ordinal(tag: str, generation_id: UUID, ordinal: int) -> str:
    if not 0 <= ordinal <= MAX_CURSOR_ORDINAL:
        raise ValidationError("ordinal is out of range", field="cursor")
    return _encode([tag, str(generation_id), ordinal])


def _decode_ordinal(token: str, tag: str) -> tuple[UUID, int]:
    payload = _decode_payload(token, tag)
    raw_id, ordinal = payload[1], payload[2]
    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or not isinstance(raw_id, str):
        raise _invalid_cursor()
    try:
        generation_id = UUID(raw_id)
    except ValueError as exc:
        raise _invalid_cursor() from exc
    if not 0 <= ordinal <= MAX_CURSOR_ORDINAL:
        raise _invalid_cursor()
    if _encode_ordinal(tag, generation_id, ordinal) != token:
        raise _invalid_cursor()
    return generation_id, ordinal


def encode_block_cursor(generation_id: UUID, ordinal: int) -> str:
    """Cursor after block ``ordinal`` of the given active generation."""
    return _encode_ordinal(_TAG_BLOCK, generation_id, ordinal)


def decode_block_cursor(token: str) -> tuple[UUID, int]:
    return _decode_ordinal(token, _TAG_BLOCK)


def encode_chunk_cursor(generation_id: UUID, ordinal: int) -> str:
    """Cursor after chunk ``ordinal`` of the given active generation."""
    return _encode_ordinal(_TAG_CHUNK, generation_id, ordinal)


def decode_chunk_cursor(token: str) -> tuple[UUID, int]:
    return _decode_ordinal(token, _TAG_CHUNK)
