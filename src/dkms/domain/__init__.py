"""Pure domain layer: frozen dataclasses, StrEnum vocabularies and command validation.

Plan sections 5-6 (MVP-005). This package and ``dkms.ports`` must not import FastAPI,
Pydantic, SQLAlchemy, boto3 or any adapter/API module; ``tests/contract`` enforces it.
Shared primitives (JSON alias, ``ValidationError``, text/ID checks) live here.
"""

import re
from typing import Final

JsonScalar = str | int | float | bool | None
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]

MAX_OPAQUE_ID_CHARS: Final = 128

# C0 and DEL, C1 controls, line/paragraph separators, bidi embeddings/overrides
# (U+202A-U+202E) and bidi isolates (U+2066-U+2069). Multiline text may keep \t \n \r.
_FORBIDDEN_CHARS: Final = re.compile("[\x00-\x1f\x7f-\x9f  ‪-‮⁦-⁩]")
_MULTILINE_OK: Final = frozenset("\n\r\t")
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")


class ValidationError(Exception):
    """Domain validation failure. Plain exception; HTTP mapping happens in the API layer."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field


def is_sha256_hex(value: str) -> bool:
    """True for a lowercase 64-character hexadecimal SHA-256 digest."""
    return _SHA256_HEX.fullmatch(value) is not None


def _has_forbidden_char(value: str, *, multiline: bool) -> bool:
    for match in _FORBIDDEN_CHARS.finditer(value):
        if multiline and match.group() in _MULTILINE_OK:
            continue
        return True
    return False


def validate_text(value: str, *, field: str, max_chars: int, multiline: bool = False) -> str:
    """Require 1..max_chars non-blank characters; control and bidi characters rejected.

    ``multiline`` permits newline, carriage return and tab (descriptions, queries).
    """
    if not value.strip():
        raise ValidationError(f"{field} must not be blank", field=field)
    if len(value) > max_chars:
        raise ValidationError(f"{field} must be at most {max_chars} characters", field=field)
    if _has_forbidden_char(value, multiline=multiline):
        raise ValidationError(f"{field} must not contain control characters", field=field)
    return value


def validate_opaque_id(value: str, *, field: str, max_chars: int = MAX_OPAQUE_ID_CHARS) -> str:
    """Opaque identifier: 1..max_chars, no control characters, no surrounding whitespace."""
    if not value or value != value.strip():
        raise ValidationError(
            f"{field} must not be empty or have surrounding whitespace", field=field
        )
    if len(value) > max_chars:
        raise ValidationError(f"{field} must be at most {max_chars} characters", field=field)
    if _has_forbidden_char(value, multiline=False):
        raise ValidationError(f"{field} must not contain control characters", field=field)
    return value
