"""Unit tests for structured logging and redaction (MVP-028a). No network, no services."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest

from dkms.telemetry import logging as tlog

SECRET = "s3cr3t-VALUE-do-not-log"
BODY = "CONFIDENTIAL BODY TEXT 12345"
BEARER = "Bearer abc.def.ghi-SECRET"
COOKIE = "session=cookie-SECRET-value"
TENANT_HEADER = "tenant-acme-SECRET"
SQL = "SELECT * FROM documents WHERE title = 'PII-SQL-BIND'"


@pytest.fixture
def clean_root() -> Iterator[logging.Logger]:
    """Root logger with telemetry handlers removed before and after the test."""
    root = logging.getLogger()
    level = root.level

    def strip() -> None:
        for handler in list(root.handlers):
            if getattr(handler, tlog.HANDLER_MARKER, False):
                root.removeHandler(handler)

    strip()
    yield root
    strip()
    root.setLevel(level)


def _capture(logger_name: str = "dkms.test") -> tuple[logging.Logger, io.StringIO, logging.Handler]:
    """A logger with a handler that uses the production filter and formatter."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(tlog.JsonFormatter())
    handler.addFilter(tlog.RedactingFilter())
    logger = logging.getLogger(logger_name)
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream, handler


def _lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_secrets_bodies_headers_and_sql_are_absent_from_output() -> None:
    logger, stream, handler = _capture("dkms.test.redact")
    try:
        logger.info(
            "request handled",
            extra={
                "authorization": BEARER,
                "cookie": COOKIE,
                "x_user_id": "user-SECRET",
                "X-Tenant-Id": TENANT_HEADER,
                "x-user-roles": "DKMS_ADMIN",
                "body": BODY,
                "text": BODY,
                "query": "private query text",
                "password": SECRET,
                "secret": SECRET,
                "dsn": f"postgresql://u:{SECRET}@host/db",
                "sql": SQL,
                "params": {"title": "PII-SQL-BIND"},
                "token": SECRET,
                "key": SECRET,
                "Authorization": BEARER,
                "safe_field": "kept",
                "status_code": 200,
            },
        )
    finally:
        logger.removeHandler(handler)
    output = stream.getvalue()
    for leaked in (
        BEARER,
        COOKIE,
        "user-SECRET",
        TENANT_HEADER,
        "DKMS_ADMIN",
        BODY,
        "private query text",
        SECRET,
        "PII-SQL-BIND",
        "SELECT * FROM",
    ):
        assert leaked not in output, leaked
    record = _lines(stream)[0]
    assert record["safe_field"] == "kept"
    assert record["status_code"] == 200
    for denied in ("authorization", "cookie", "body", "password", "sql", "params", "key"):
        assert denied not in record


def test_denylisted_keys_in_message_dict_are_dropped_including_nested() -> None:
    logger, stream, handler = _capture("dkms.test.dict")
    try:
        logger.info(
            {
                "event": "upload",
                "Authorization": BEARER,
                "meta": {"Cookie": COOKIE, "ok": "yes", "items": [{"password": SECRET}]},
            }
        )
    finally:
        logger.removeHandler(handler)
    output = stream.getvalue()
    assert BEARER not in output
    assert COOKIE not in output
    assert SECRET not in output
    assert "'ok': 'yes'" in output


def test_long_string_values_are_truncated_and_short_ones_are_kept() -> None:
    long_value = "A" * 1000
    logger, stream, handler = _capture("dkms.test.long")
    try:
        logger.info("payload", extra={"detail": long_value, "short": "B" * 256})
    finally:
        logger.removeHandler(handler)
    record = _lines(stream)[0]
    assert isinstance(record["detail"], str)
    assert len(record["detail"]) == tlog.MAX_STRING_CHARS + len(tlog.TRUNCATION_SUFFIX)
    assert record["detail"].startswith("A" * tlog.MAX_STRING_CHARS)
    assert record["short"] == "B" * 256


def test_long_message_and_long_message_args_are_truncated() -> None:
    logger, stream, handler = _capture("dkms.test.msg")
    try:
        logger.info("prefix %s", "C" * 900)
    finally:
        logger.removeHandler(handler)
    event = _lines(stream)[0]["event"]
    assert isinstance(event, str)
    assert len(event) <= tlog.MAX_STRING_CHARS + len(tlog.TRUNCATION_SUFFIX)
    assert "C" * 300 not in str(event)


def test_each_line_is_valid_json_with_required_fields() -> None:
    logger, stream, handler = _capture("dkms.test.json")
    try:
        logger.warning('quote " and newline \n and unicode ñ', extra={"request_id": "req-1"})
        logger.error("boom", exc_info=ValueError("text with SECRET-SQL-BIND"))
    finally:
        logger.removeHandler(handler)
    lines = _lines(stream)
    assert len(lines) == 2
    first, second = lines
    assert first["level"] == "WARNING"
    assert first["logger"] == "dkms.test.json"
    assert first["request_id"] == "req-1"
    assert "ñ" in str(first["event"])
    assert first["ts"]
    assert second["exc_type"] == "ValueError"
    assert "SECRET-SQL-BIND" not in stream.getvalue()


def test_request_id_is_null_when_not_supplied() -> None:
    logger, stream, handler = _capture("dkms.test.reqid")
    try:
        logger.info("no request")
    finally:
        logger.removeHandler(handler)
    assert _lines(stream)[0]["request_id"] is None


def test_redacting_filter_never_raises_and_never_drops_records() -> None:
    class Hostile:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    record = logging.LogRecord("x", logging.INFO, __file__, 1, "msg", (), None)
    record.__dict__["weird"] = Hostile()
    record.__dict__["password"] = SECRET
    assert tlog.RedactingFilter().filter(record) is True
    assert "password" not in record.__dict__


def test_formatter_never_raises_on_unserialisable_values() -> None:
    class Unprintable:
        def __repr__(self) -> str:
            raise RuntimeError("no repr")

        def __str__(self) -> str:
            raise RuntimeError("no str")

    record = logging.LogRecord("x", logging.INFO, __file__, 1, "msg", (), None)
    record.__dict__["odd"] = Unprintable()
    line = tlog.JsonFormatter().format(record)
    assert json.loads(line)["level"] == "INFO"


def test_configure_logging_installs_json_handler_on_root(clean_root: logging.Logger) -> None:
    handler = tlog.configure_logging(level="WARNING", json=True)
    assert isinstance(handler.formatter, tlog.JsonFormatter)
    assert clean_root.level == logging.WARNING
    assert tlog.is_configured()
    assert any(isinstance(f, tlog.RedactingFilter) for f in handler.filters)


def test_configure_logging_is_idempotent(clean_root: logging.Logger) -> None:
    first = tlog.configure_logging(level="INFO", json=True)
    second = tlog.configure_logging(level="DEBUG", json=True)
    third = tlog.configure_logging(level="INFO", json=False)
    assert first is second is third
    marked = [h for h in clean_root.handlers if getattr(h, tlog.HANDLER_MARKER, False)]
    assert len(marked) == 1
    assert clean_root.level == logging.INFO


def test_configure_logging_text_mode_still_redacts(clean_root: logging.Logger) -> None:
    handler = tlog.configure_logging(level="INFO", json=False)
    assert not isinstance(handler.formatter, tlog.JsonFormatter)
    assert any(isinstance(f, tlog.RedactingFilter) for f in handler.filters)


def test_configure_logging_rejects_unknown_level_name(clean_root: logging.Logger) -> None:
    with pytest.raises((ValueError, TypeError)):
        tlog.configure_logging(level="NOT_A_LEVEL", json=True)


def test_is_configured_false_without_handler(clean_root: logging.Logger) -> None:
    assert not tlog.is_configured()
