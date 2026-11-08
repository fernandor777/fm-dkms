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
    # Prose, not a single run: a run of hex/base64 characters is now scrubbed as a token.
    long_value = "lorem ipsum " * 100
    logger, stream, handler = _capture("dkms.test.long")
    try:
        logger.info("payload", extra={"detail": long_value, "short": "b" * 20 + " end"})
    finally:
        logger.removeHandler(handler)
    record = _lines(stream)[0]
    assert isinstance(record["detail"], str)
    assert len(record["detail"]) == tlog.MAX_STRING_CHARS + len(tlog.TRUNCATION_SUFFIX)
    assert record["detail"].startswith("lorem ipsum " * 20)
    assert record["short"] == "b" * 20 + " end"


def test_long_message_and_long_message_args_are_truncated() -> None:
    logger, stream, handler = _capture("dkms.test.msg")
    try:
        logger.info("prefix %s", "note " * 180)
    finally:
        logger.removeHandler(handler)
    event = _lines(stream)[0]["event"]
    assert isinstance(event, str)
    assert len(event) <= tlog.MAX_STRING_CHARS + len(tlog.TRUNCATION_SUFFIX)
    assert "note " * 100 not in str(event)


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


DSN_SECRET = "dsn-pw-HUNTER-42"
URL_SECRET = "urlpw-SECRET-77"
HEX64 = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"


def _emit(
    name: str, msg: object, *args: object, **extra: object
) -> tuple[str, list[dict[str, object]]]:
    logger, stream, handler = _capture(name)
    try:
        logger.info(msg, *args, extra=extra or None)  # type: ignore[arg-type]
    finally:
        logger.removeHandler(handler)
    return stream.getvalue(), _lines(stream)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("api_key", SECRET),
        ("secret_key", SECRET),
        ("access_key", SECRET),
        ("x_api_key", SECRET),
        ("object_key", "tenant/doc/original.pdf"),
        ("filename", "tax-return-2024.pdf"),
        ("title", "Confidential merger memo"),
        ("database_url", f"postgresql://dkms:{DSN_SECRET}@db/x"),
        ("refresh_token", SECRET),
        ("authorization_header", BEARER),
        ("Api-Key", SECRET),
    ],
)
def test_sensitive_key_variants_are_dropped(key: str, value: str) -> None:
    # Keys go through a message dict: "filename" is a stdlib LogRecord attribute and cannot be
    # passed as an ``extra`` at all (logging raises KeyError), so dict keys cover every variant.
    output, records = _emit("dkms.test.keys", {"event": "upload", key: value})
    assert value not in output
    assert key not in records[0]
    # A dict message is rendered as text in ``event``; the surviving keys are still there.
    assert "'event': 'upload'" in str(records[0]["event"])


def test_nested_dict_token_is_dropped() -> None:
    output, _ = _emit("dkms.test.nested", "nested", meta={"inner": {"token": SECRET, "n": 3}})
    assert SECRET not in output
    assert '"n": 3' in output


def test_exception_as_message_arg_and_extra_show_only_type_name() -> None:
    exc = ValueError(f"bad bind {SECRET} {DSN_SECRET}")
    output, records = _emit("dkms.test.exc", "failed: %s", exc)
    assert SECRET not in output
    assert records[0]["event"] == "failed: ValueError"
    output, records = _emit("dkms.test.exc2", "extra exc", error=exc)
    assert SECRET not in output
    assert records[0]["error"] == "ValueError"


def test_exception_text_absent_in_text_mode_traceback() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(tlog.RedactingFilter())
    logger = logging.getLogger("dkms.test.textexc")
    logger.handlers = [handler]
    logger.propagate = False
    try:
        try:
            raise RuntimeError(f"select with {SECRET}")
        except RuntimeError:
            logger.error("db call failed", exc_info=True)
    finally:
        logger.removeHandler(handler)
    assert SECRET not in stream.getvalue()
    assert "RuntimeError" in stream.getvalue()


def test_url_credentials_in_message_and_arg_are_scrubbed() -> None:
    output, records = _emit("dkms.test.url", "connect to postgresql://user:pw-SECRET@host/x")
    assert "pw-SECRET" not in output
    assert records[0]["event"] == "connect to postgresql://[REDACTED]@host/x"
    output, records = _emit("dkms.test.url2", "upstream %s", f"https://user:{URL_SECRET}@host")
    assert URL_SECRET not in output
    assert records[0]["event"] == "upstream https://[REDACTED]@host"


def test_dsn_string_value_in_message_is_scrubbed() -> None:
    output, _ = _emit("dkms.test.dsn", f"dsn is postgresql://dkms:{DSN_SECRET}@db:5432/dkms")
    assert DSN_SECRET not in output
    assert "postgresql://[REDACTED]@db:5432/dkms" in output


def test_authorization_header_text_is_scrubbed() -> None:
    output, records = _emit("dkms.test.auth", "got Authorization: Bearer abc.def.ghi-SECRET today")
    assert "abc.def.ghi-SECRET" not in output
    assert records[0]["event"] == "got authorization: [REDACTED] today"


def test_password_assignment_in_message_is_scrubbed() -> None:
    output, records = _emit("dkms.test.pwassign", "login password=hunter2 ok")
    assert "hunter2" not in output
    assert records[0]["event"] == "login password=[REDACTED] ok"


def test_64_hex_string_is_scrubbed() -> None:
    output, records = _emit("dkms.test.hex", "digest %s", HEX64)
    assert HEX64 not in output
    assert records[0]["event"] == "digest [REDACTED_TOKEN]"


def test_base64_run_is_scrubbed() -> None:
    blob = "QWxhZGRpbjpvcGVuIHNlc2FtZVRva2VuMTIzNDU2Nzg5MA"
    output, _ = _emit("dkms.test.b64", "blob %s", blob)
    assert blob not in output


def test_safe_fields_are_not_mangled() -> None:
    output, records = _emit(
        "dkms.test.safe",
        "request_handled",
        request_id="6f1c2d3e-4a5b-4c6d-8e7f-901234567890",
        status_code=404,
        result_count=12,
        outcome_code="ok",
        duration_ms=3.5,
        flag=True,
    )
    record = records[0]
    assert record["event"] == "request_handled"
    assert record["request_id"] == "6f1c2d3e-4a5b-4c6d-8e7f-901234567890"
    assert record["status_code"] == 404
    assert record["result_count"] == 12
    assert record["outcome_code"] == "ok"
    assert record["duration_ms"] == 3.5
    assert record["flag"] is True


def test_long_list_is_capped_and_objects_become_type_names() -> None:
    class Opaque:
        def __str__(self) -> str:
            return f"opaque {SECRET}"

    output, records = _emit("dkms.test.list", "items", items=list(range(50)), obj=Opaque())
    assert records[0]["items"] == list(range(tlog.MAX_ITEMS))
    assert records[0]["obj"] == "Opaque"
    assert SECRET not in output


def test_hundred_kb_string_scrubs_quickly() -> None:
    import time

    payload = ("token=abc postgresql://u:p@h/x Bearer zz " * 3000)[:100_000]
    start = time.perf_counter()
    cleaned = tlog._clean_text(payload)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0
    assert len(cleaned) <= tlog.MAX_STRING_CHARS + len(tlog.TRUNCATION_SUFFIX)
    worst = "x://" * 30_000 + "A" * 40_000
    start = time.perf_counter()
    tlog.scrub(worst)
    assert time.perf_counter() - start < 1.0


def test_scrub_keeps_readable_identifiers_but_redacts_random_tokens_and_jwts() -> None:
    import base64
    import os
    import uuid

    from dkms.telemetry.logging import REDACTED_TOKEN, scrub

    request_id = f"reconcile-{uuid.uuid4()}"
    metric_name = "dkms_audit_write_failures_total_by_reason_and_more_things"
    assert scrub(request_id) == request_id
    assert scrub(metric_name) == metric_name
    assert scrub(base64.b64encode(os.urandom(48)).decode()) == REDACTED_TOKEN
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123_-xyzABC456"
    assert scrub(f"token was {jwt} ok") == f"token was {REDACTED_TOKEN} ok"


def test_uuid_and_date_args_stay_readable_and_safe_lazy_args_are_kept() -> None:
    import logging
    from datetime import UTC, datetime
    from uuid import uuid4

    from dkms.telemetry.logging import RedactingFilter

    op = uuid4()
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    record = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "conflict operation_id=%s at %s", (op, when), None
    )
    assert RedactingFilter().filter(record) is True
    assert str(op) in record.getMessage()
    assert "2026-01-02" in record.getMessage()

    counted = logging.LogRecord("t", logging.WARNING, __file__, 1, "count=%d", (1,), None)
    RedactingFilter().filter(counted)
    assert counted.args == (1,)

    boom = logging.LogRecord(
        "t", logging.ERROR, __file__, 1, "failed: %s", (ValueError("pw=x"),), None
    )
    RedactingFilter().filter(boom)
    assert boom.getMessage() == "failed: ValueError"
