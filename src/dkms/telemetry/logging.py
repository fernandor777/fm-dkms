"""Structured logging with a redaction filter (MVP-028a).

``configure_logging`` installs one stderr handler on the root logger: JSON lines by default with
the fields ``ts``, ``level``, ``logger``, ``event``, ``request_id`` plus safe extra fields. The
:class:`RedactingFilter` does two things to every record:

* Key redaction: an extra field or message-dict key is dropped when its normalised name (lowercase,
  ``-`` and whitespace replaced by ``_``) is on :data:`DENYLIST`, or contains one of the
  :data:`DENYLIST_FRAGMENTS` (for example ``api_key``, ``secret_key``, ``database_url``).
* Value scrubbing: every string that reaches the output (the formatted message, string extras,
  nested values, message arguments) has credentials in URLs, bearer/basic/authorization values,
  ``password=``/``secret=``-style fragments and long hex or base64-like tokens replaced by
  markers (see :func:`scrub`). Strings are truncated to ``MAX_STRING_CHARS`` characters after
  scrubbing.

Non-primitive values (exceptions, arbitrary objects) are reduced to their type name, and lists are
capped at ``MAX_ITEMS`` elements. Neither the filter nor the formatter raises; a broken record is
logged with a fixed fallback instead.

Tracebacks are not serialised: only the exception class name is emitted (``exc_type``), so that
exception text such as SQL bind values never reaches the log, in JSON or text mode.

The API server routes uvicorn's own loggers through this handler with
``telemetry/uvicorn_log_config.json`` (S11-016c). :class:`AccessLogPathFilter` removes the query
string from the access log lines.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Final
from uuid import UUID

MAX_STRING_CHARS: Final = 256
TRUNCATION_SUFFIX: Final = "..."
MAX_DEPTH: Final = 5
MAX_ITEMS: Final = 20
HANDLER_MARKER: Final = "_dkms_telemetry_handler"
REDACTED: Final = "[REDACTED]"
REDACTED_TOKEN: Final = "[REDACTED_TOKEN]"

DENYLIST: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "cookie",
        "x_user_id",
        "x_tenant_id",
        "x_user_roles",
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
        # Content-bearing names: dropped outright, not just truncated.
        "filename",
        "file_name",
        "title",
        "object_key",
        "s3_key",
        "content",
    }
)

# Matched as substrings of the normalised key.
DENYLIST_FRAGMENTS: Final[tuple[str, ...]] = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "credential",
    "authorization",
    "cookie",
    "dsn",
    "connection_string",
    "database_url",
    "db_url",
)

# Value scrubbing. All patterns are linear: userinfo and values stop at delimiters, runs use fixed
# character classes, and each pattern is compiled once.
_URL_CREDENTIALS: Final = re.compile(
    r"((?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]*+://)[^\s/@]++@"
)
_AUTHORIZATION_HEADER: Final = re.compile(
    r"(?i)\bauthorization(\s*[=:]\s*)(?:(?:bearer|basic|digest|token)\s++)?\S++"
)
_BEARER_TOKEN: Final = re.compile(r"(?i)\bbearer\s++\S++")
_BASIC_TOKEN: Final = re.compile(r"(?i)\bbasic\s++[A-Za-z0-9+/=._\-]{8,}")
_SECRET_ASSIGNMENT: Final = re.compile(
    r"(?i)(password|passwd|secret|token|api_key|apikey|access_key)[\"']?\s*+[=:]\s*+"
    r"[\"']?[^\s\"',;&]++"
)
_JWT: Final = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*")
_HEX_RUN: Final = re.compile(r"[0-9A-Fa-f]{32,}")
_TOKEN_RUN: Final = re.compile(r"[A-Za-z0-9+/_\-]{40,}")


def _token_or_identifier(match: re.Match[str]) -> str:
    """Redact a long run only when it looks random (upper, lower and a digit all present).

    Identifiers such as ``reconcile-<uuid>`` request ids or ``snake_case_metric_names`` are lower
    case and must stay readable. Hex runs are handled by ``_HEX_RUN`` independently.
    """
    run = match.group(0)
    if (
        any(c.isupper() for c in run)
        and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    ):
        return REDACTED_TOKEN
    return run


_STANDARD_ATTRS: Final[frozenset[str]] = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None)).keys() | {"message", "asctime", "taskName"}
)
_TEXT_FORMAT: Final = "%(asctime)s %(levelname)s %(name)s %(message)s"
_UNFORMATTABLE: Final = "<unformattable log message>"


def _normalise_key(key: object) -> str:
    return re.sub(r"[\s\-]+", "_", str(key).strip().lower())


def is_denied(key: object) -> bool:
    """True when a field name is on the denylist or contains a denylisted fragment."""
    name = _normalise_key(key)
    if name in DENYLIST:
        return True
    return any(fragment in name for fragment in DENYLIST_FRAGMENTS)


def scrub(value: str) -> str:
    """Replace credentials and token-like runs in a string. Output is not truncated."""
    value = _URL_CREDENTIALS.sub(r"\1" + REDACTED + "@", value)
    value = _AUTHORIZATION_HEADER.sub(r"authorization\1" + REDACTED, value)
    value = _BEARER_TOKEN.sub("Bearer " + REDACTED, value)
    value = _BASIC_TOKEN.sub("Bearer " + REDACTED, value)
    value = _SECRET_ASSIGNMENT.sub(r"\1=" + REDACTED, value)
    value = _JWT.sub(REDACTED_TOKEN, value)
    value = _HEX_RUN.sub(REDACTED_TOKEN, value)
    return _TOKEN_RUN.sub(_token_or_identifier, value)


def truncate(value: str) -> str:
    """Cap a string at ``MAX_STRING_CHARS`` characters, marking the cut."""
    if len(value) <= MAX_STRING_CHARS:
        return value
    return value[:MAX_STRING_CHARS] + TRUNCATION_SUFFIX


def _clean_text(value: str) -> str:
    """Scrub first, then truncate, so a secret straddling the cut is still removed."""
    return truncate(scrub(value))


_SAFE_SCALARS: Final = (UUID, datetime, date, time, timedelta, Decimal)


def _sanitize(value: Any, depth: int = 0) -> Any:
    """Scrub strings, drop denylisted keys, bound recursion and reduce objects to type names."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, _SAFE_SCALARS):
        return _clean_text(str(value))
    if isinstance(value, Enum):
        return _clean_text(str(value.value))
    if depth >= MAX_DEPTH:
        return "<truncated>"
    if isinstance(value, Mapping):
        return {
            _clean_text(str(k)): _sanitize(v, depth + 1)
            for k, v in value.items()
            if not is_denied(k)
        }
    if isinstance(value, list | tuple):
        return [_sanitize(item, depth + 1) for item in list(value)[:MAX_ITEMS]]
    return type(value).__name__


class RedactingFilter(logging.Filter):
    """Drops denylisted extra fields and message-dict keys; scrubs and truncates string values.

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
            else:
                # Sanitise args first (exceptions become type names), then format and scrub the
                # final text, then drop the args.
                keep_args = False
                if isinstance(record.args, Mapping):
                    record.args = _sanitize(record.args)
                elif isinstance(record.args, tuple):
                    record.args = tuple(
                        arg
                        if isinstance(arg, bool | int | float) or arg is None
                        else _sanitize(arg)
                        for arg in record.args
                    )
                    keep_args = all(
                        a is None or isinstance(a, bool | int | float | str) for a in record.args
                    )
                try:
                    text = record.getMessage()
                except Exception:
                    text = _UNFORMATTABLE
                    keep_args = False
                scrubbed = scrub(text)
                if not (keep_args and scrubbed == text):
                    # Lazy args are kept only when the formatted text needs no scrubbing, so
                    # handlers and tests can still read them; otherwise freeze the clean text.
                    record.msg = scrubbed
                    record.args = ()
            if record.exc_info and record.exc_info[0] is not None:
                # Text mode appends exc_text; keep only the class name so exception text
                # (which may carry SQL bind values) never reaches the output.
                record.exc_text = record.exc_info[0].__name__
        except Exception:
            # Redaction failure must not drop the record or raise into the caller.
            return True
        return True


class AccessLogPathFilter(logging.Filter):
    """Keeps the query string out of the uvicorn access log (S11-016c, F-05).

    uvicorn logs ``'%s - "%s %s HTTP/%s" %d'`` with the client address, method, path with query
    string, HTTP version and status. This filter replaces the path-with-query argument by the path
    alone, so query values (for example ``reference_id``) never reach any handler. It is attached
    to the ``uvicorn.access`` logger by ``uvicorn_log_config.json``. ``filter`` always returns True.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            # uvicorn percent-quotes the path, so a literal "?" can only be the query separator.
            record.args = (args[0], args[1], args[2].split("?", 1)[0], args[3], args[4])
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Never raises; falls back to a minimal object on error."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            if isinstance(record.msg, Mapping):
                event = _clean_text(str(_sanitize(record.msg)))
            else:
                event = _clean_text(record.getMessage())
            payload: dict[str, Any] = {
                "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "event": event,
                "request_id": None,
            }
            if record.exc_info and record.exc_info[0] is not None:
                payload["exc_type"] = record.exc_info[0].__name__
            for name, value in vars(record).items():
                if name in _STANDARD_ATTRS or name.startswith("_") or is_denied(name):
                    continue
                payload[name] = _sanitize(value)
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
