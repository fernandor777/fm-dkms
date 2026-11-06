"""Shared API DTO building blocks (plan sections 7, 7.2).

- ``StrictModel``: every request/response DTO forbids unknown fields.
- ``Page[T]``: ``{items, next_cursor}`` envelope; there are no global counts.
- Opaque cursor codec: base64url of a canonical JSON tuple, strictly re-encoded on decode.
- Problem responses are defined once in ``dkms.api.errors`` and re-exported here.
"""

import base64
import binascii
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Final
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from dkms.api.errors import ErrorCode, FieldError, ProblemDetails
from dkms.domain import ValidationError

__all__ = [
    "CURSOR_MAX_CHARS",
    "ErrorCode",
    "FieldError",
    "ListQuery",
    "Page",
    "ProblemDetails",
    "StrictModel",
    "UtcDateTime",
    "decode_created_cursor",
    "decode_version_cursor",
    "domain_validation",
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

    model_config = ConfigDict(extra="forbid")


def _require_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)


UtcDateTime = Annotated[datetime, AfterValidator(_require_utc)]


class ListQuery(StrictModel):
    """Common list query parameters: ``limit`` (1..100, default 20) and an opaque cursor."""

    limit: int = Field(default=DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT)
    cursor: str | None = Field(default=None, min_length=1, max_length=CURSOR_MAX_CHARS)


class Page[T](StrictModel):
    items: list[T]
    next_cursor: str | None = None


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
