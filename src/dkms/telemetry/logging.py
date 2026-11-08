"""Structured logging with a redaction filter (MVP-028a).

``configure_logging`` installs one stderr handler on the root logger: JSON lines by default with
the fields ``ts``, ``level``, ``logger``, ``event``, ``request_id`` plus safe extra fields. The
:class:`RedactingFilter` drops any extra field or message-dict key whose name is on the denylist
(case-insensitive, ``_`` and ``-`` equivalent) and truncates string values longer than 256
characters. Neither the filter nor the formatter raises; a broken record is logged with a fixed
fallback instead.

Tracebacks are not serialised: only the exception class name is emitted (``exc_type``), so that
exception text such as SQL bind values never reaches the log.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

MAX_STRING_CHARS: Final = 256
TRUNCATION_SUFFIX: Final = "..."
MAX_DEPTH: Final = 5
HANDLER_MARKER: Final = "_dkms_telemetry_handler"

DENYLIST: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "cookie",
        "x-user-id",
        "x-tenant-id",
        "x-user-roles",
        "body",
        "text",
        "query",
        "password",
        "secret",
        "dsn",
        "sql",
        "params",
        "token",
        "key",
    }
)

_STANDARD_ATTRS: Final[frozenset[str]] = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys() | {"message", "asctime", "taskName"}
)
_TEXT_FORMAT: Final = "%(asctime)s %(levelname)s %(name)s %(message)s"


def _normalise_key(key: object) -> str:
    return str(key).strip().lower().replace("_", "-")


def is_denied(key: object) -> bool:
    """True when a field name is on the redaction denylist."""
    return _normalise_key(key) in DENYLIST


def truncate(value: str) -> str:
    """Cap a string at ``MAX_STRING_CHARS`` characters, marking the cut."""
    if len(value) <= MAX_STRING_CHARS:
        return value
    return value[:MAX_STRING_CHARS] + TRUNCATION_SUFFIX


def _sanitize(value: Any, depth: int = 0) -> Any:
    """Truncate strings and remove denylisted keys from nested mappings; bounded recursion."""
    if isinstance(value, str):
        return truncate(value)
    if depth >= MAX_DEPTH:
        return "<truncated>"
    if isinstance(value, Mapping):
        return {str(k): _sanitize(v, depth + 1) for k, v in value.items() if not is_denied(k)}
    if isinstance(value, list | tuple):
        return [_sanitize(item, depth + 1) for item in value]
    return value


class RedactingFilter(logging.Filter):
    """Drops denylisted extra fields and message-dict keys; truncates long strings.

    Installed on the handler so that it applies to records from every logger. ``filter`` always
    returns True: redaction must never suppress a record, and must never raise.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            for name in list(vars(record)):
                if name in _STANDARD_ATTRS or name.startswith("_"):
                    continue
                if is_denied(name):
                    delattr(record, name)
                    continue
                setattr(record, name, _sanitize(getattr(record, name)))
            if isinstance(record.msg, Mapping):
                record.msg = _sanitize(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(
                    truncate(arg) if isinstance(arg, str) else arg for arg in record.args
                )
        except Exception:
            # Redaction failure must not drop the record or raise into the caller.
            return True
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Never raises; falls back to a minimal object on error."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            payload: dict[str, Any] = {
                "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "event": truncate(record.getMessage()),
                "request_id": None,
            }
            if record.exc_info and record.exc_info[0] is not None:
                payload["exc_type"] = record.exc_info[0].__name__
            for name, value in vars(record).items():
                if name in _STANDARD_ATTRS or name.startswith("_"):
                    continue
                payload[name] = value
            return json.dumps(payload, default=str, sort_keys=True)
        except Exception:
            return json.dumps(
                {"level": getattr(record, "levelname", "ERROR"), "event": "log_format_failed"},
                sort_keys=True,
            )


def is_configured() -> bool:
    """True when the root logger already carries the DKMS telemetry handler."""
    return any(getattr(h, HANDLER_MARKER, False) for h in logging.getLogger().handlers)


def configure_logging(level: str | int = "INFO", json: bool = True) -> logging.Handler:
    """Install the DKMS stderr handler on the root logger. Idempotent.

    A second call reuses the existing handler and only updates the root level.
    """
    root = logging.getLogger()
    root.setLevel(level)
    for existing in root.handlers:
        if getattr(existing, HANDLER_MARKER, False):
            return existing

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if json else logging.Formatter(_TEXT_FORMAT))
    handler.addFilter(RedactingFilter())
    setattr(handler, HANDLER_MARKER, True)
    root.addHandler(handler)
    return handler
