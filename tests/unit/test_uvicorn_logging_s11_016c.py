"""S11-016c (F-01, F-05): uvicorn logs go through the DKMS handler; the access log has no query.

``uvicorn_log_config.json`` is applied with ``dictConfig`` exactly as ``uvicorn --log-config`` does.
Each test restores the uvicorn loggers afterwards, because dictConfig changes process-wide state.
The end-to-end checks against a real uvicorn process are in tests/integration.
"""

from __future__ import annotations

import io
import json
import logging
import logging.config
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from dkms.telemetry import logging as dkms_logging
from dkms.telemetry.logging import AccessLogPathFilter, JsonFormatter, RedactingFilter

CONFIG_PATH = Path(dkms_logging.__file__).resolve().parent / "uvicorn_log_config.json"
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'
MARKER = "MARKER-S11016C-QUERY-VALUE"


@pytest.fixture
def restore_uvicorn_loggers() -> Iterator[None]:
    saved: dict[str, tuple[list[logging.Handler], list[logging.Filter], bool, int]] = {}
    for name in UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        saved[name] = (
            list(logger.handlers),
            list(logger.filters),
            logger.propagate,
            logger.level,
        )
    yield
    for name, (handlers, filters, propagate, level) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.propagate = propagate
        logger.setLevel(level)


def _apply_config() -> dict[str, Any]:
    config: dict[str, Any] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    logging.config.dictConfig(config)
    return config


def _dkms_handler(name: str) -> logging.Handler:
    logger = logging.getLogger(name)
    handlers = [h for h in logger.handlers if h.name == "dkms"]
    assert len(handlers) == 1, (name, logger.handlers)
    return handlers[0]


def _capture(handler: logging.Handler) -> io.StringIO:
    buffer = io.StringIO()
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(buffer)
    return buffer


def test_config_is_json_and_names_the_dkms_filters_and_formatter() -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    assert config["filters"]["redact"]["()"] == "dkms.telemetry.logging.RedactingFilter"
    assert config["filters"]["access_path"]["()"] == ("dkms.telemetry.logging.AccessLogPathFilter")
    assert config["formatters"]["json"]["()"] == "dkms.telemetry.logging.JsonFormatter"
    assert config["handlers"]["dkms"]["filters"] == ["redact"]
    assert config["loggers"]["uvicorn.access"]["filters"] == ["access_path"]


def test_uvicorn_loggers_use_the_dkms_handler_and_do_not_propagate(
    restore_uvicorn_loggers: None,
) -> None:
    _apply_config()
    for name in ("uvicorn", "uvicorn.access"):
        logger = logging.getLogger(name)
        assert logger.propagate is False, name
        assert [h.name for h in logger.handlers] == ["dkms"], name
    # uvicorn.error has no handler of its own: it reaches the DKMS handler through "uvicorn".
    assert logging.getLogger("uvicorn.error").propagate is True
    handler = _dkms_handler("uvicorn")
    assert isinstance(handler.formatter, JsonFormatter)
    assert any(isinstance(f, RedactingFilter) for f in handler.filters)
    access = logging.getLogger("uvicorn.access")
    assert any(isinstance(f, AccessLogPathFilter) for f in access.filters)


def test_traceback_text_is_not_written_by_the_dkms_handler(
    restore_uvicorn_loggers: None,
) -> None:
    _apply_config()
    buffer = _capture(_dkms_handler("uvicorn"))
    try:
        raise ValueError(f"driver text {MARKER}")
    except ValueError:
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=True)
    line = buffer.getvalue().strip()
    assert MARKER not in line
    payload = json.loads(line)
    assert payload["exc_type"] == "ValueError"
    assert payload["event"].startswith("Exception in ASGI application")


def test_access_filter_keeps_the_path_and_drops_the_query() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        ACCESS_FORMAT,
        ("127.0.0.1:37536", "GET", f"/v1/documents?reference_id={MARKER}", "1.1", 200),
        None,
    )
    assert AccessLogPathFilter().filter(record) is True
    assert record.args == ("127.0.0.1:37536", "GET", "/v1/documents", "1.1", 200)
    assert MARKER not in record.getMessage()
    assert record.getMessage() == '127.0.0.1:37536 - "GET /v1/documents HTTP/1.1" 200'


def test_access_filter_leaves_other_records_alone() -> None:
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 0, "plain %s", ("text?x=1",), None
    )
    AccessLogPathFilter().filter(record)
    assert record.args == ("text?x=1",)


def test_access_line_through_the_configured_logger_has_no_query(
    restore_uvicorn_loggers: None,
) -> None:
    _apply_config()
    buffer = _capture(_dkms_handler("uvicorn"))
    logging.getLogger("uvicorn.access").info(
        ACCESS_FORMAT, "127.0.0.1:37536", "GET", f"/health/live?reference_id={MARKER}", "1.1", 200
    )
    line = buffer.getvalue().strip()
    payload = json.loads(line)
    assert payload["logger"] == "uvicorn.access"
    assert "/health/live" in payload["event"]
    assert "?" not in payload["event"]
    assert MARKER not in line


def _access_event(path: str) -> str:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        ACCESS_FORMAT,
        ("127.0.0.1:1", "GET", path, "1.1", 404),
        None,
    )
    for component in (AccessLogPathFilter(), RedactingFilter()):
        component.filter(record)
    return JsonFormatter().format(record)


def test_lower_case_path_marker_survives_the_access_line_redaction() -> None:
    # The gateway tests use lower-case markers in paths (tests/gateway/test_gateway.py). A
    # mixed-case, digit-bearing run of 40 or more characters is redacted as a token, which would
    # hide the marker from scripts/ci-gateway.sh. This pins why the markers are lower case.
    line = _access_event("/v1/collections/gwmark-denied-0a1b2c3d4e5f-6a7b8c9d")
    assert "gwmark-denied-0a1b2c3d4e5f-6a7b8c9d" in line
    mixed = _access_event("/v1/collections/GWMARK-DENIED-0a1b2c3d4e5f-6a7b8c9d")
    assert "GWMARK-DENIED" not in mixed
    assert "[REDACTED_TOKEN]" in mixed
