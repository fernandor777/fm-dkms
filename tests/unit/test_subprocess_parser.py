"""MVP-018c isolated parsing: child contract, limits, env allowlist and cleanup (no ML, no DB).

Fake children are small ``python -c`` scripts passed as ``child_command``; the parser appends the
real parse arguments after them, which the scripts ignore except ``--out-dir``. Real text parsing
runs through the real ``dkms.worker.parse_child``. Waits are bounded polls of an observable state
(a marker file, a thread, an Event); no assertion depends on a fixed sleep.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from io import BufferedReader, BytesIO
from pathlib import Path

import pytest

from dkms.adapters.parsing.text import (
    MIME_TEXT_MARKDOWN,
    MIME_TEXT_PLAIN,
    ParseError,
    ParseErrorCode,
    TextDocumentParser,
)
from dkms.config import Settings
from dkms.worker import parse_child, subprocess_parser
from dkms.worker.parse_child import EXIT_CRASH
from dkms.worker.subprocess_parser import (
    ParseCaps,
    ParseInterrupted,
    SubprocessDocumentParser,
    _BoundedCapture,
    _Running,
    child_environment,
    compute_limits,
    sweep_stale_parse_dirs,
)

BOUND = 15.0  # hang guard for waits only
CAPS = ParseCaps(
    max_chars=1_000_000,
    max_pdf_pages=200,
    max_docx_uncompressed_bytes=100 * 1024 * 1024,
    max_docx_entries=1000,
    max_compression_ratio=100,
)

SCRIPT_SLEEP = """
import os, sys, time
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(600)
"""
SCRIPT_GRANDCHILD = """
import subprocess, sys, time
grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
open(sys.argv[1], "w").write(str(grand.pid))
time.sleep(600)
"""
SCRIPT_IGNORE_TERM = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(600)
"""
SCRIPT_TYPED = """
import sys
out = sys.argv[sys.argv.index("--out-dir") + 1]
open(out + "/error.json", "w").write(sys.argv[1])
sys.exit(3)
"""
SCRIPT_SIGKILL_SELF = """
import os, signal
os.kill(os.getpid(), signal.SIGKILL)
"""
SCRIPT_GARBAGE = """
import sys
out = sys.argv[sys.argv.index("--out-dir") + 1]
open(out + "/artifact.json", "wb").write(b"\\xff not json")
"""
SCRIPT_EXIT_ZERO_EMPTY = """
pass
"""
SCRIPT_CRASH = """
raise SystemExit(1)
"""
SCRIPT_ENV_DUMP = """
import json, os, sys
open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))
"""


def _command(script: str, *args: str) -> tuple[str, ...]:
    return (sys.executable, "-c", script, *args)


def _parser(
    tmp_path: Path,
    command: tuple[str, ...] | None = None,
    *,
    grace: float = 0.5,
) -> SubprocessDocumentParser:
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    return SubprocessDocumentParser(
        caps=CAPS,
        memory_limit_mb=6144,
        temp_base_dir=base,
        child_command=command,
        grace_seconds=grace,
    )


def _input(tmp_path: Path, text: str = "Plain permit text.\n", name: str = "in.txt") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _base_is_empty(tmp_path: Path) -> bool:
    return os.listdir(tmp_path / "base") == []


def _wait_for(predicate: Callable[[], bool]) -> None:
    end = time.monotonic() + BOUND
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("condition not reached within the test bound")
        time.sleep(0.01)


def _alive(pid: int) -> bool:
    """True for a live, non-zombie process (zombies reparented to a non-reaping PID 1 are dead).

    A process that exits while its stat file is being read fails with ESRCH, which Python raises
    as ProcessLookupError, not FileNotFoundError. Both mean the process is gone.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _read_pid(marker: Path) -> int:
    _wait_for(lambda: marker.exists() and marker.read_text().strip() != "")
    return int(marker.read_text())


# --- limits -----------------------------------------------------------------------------------


def test_compute_limits_derives_cpu_from_timeout_and_threads() -> None:
    limits = compute_limits(timeout_seconds=10, memory_limit_mb=6144, cpu_threads=4)
    assert limits.cpu_seconds == 10 * 4 + 30
    assert limits.memory_bytes == 6144 * 1024 * 1024
    assert limits.nofile == 1024
    assert limits.fsize_bytes == 256 * 1024 * 1024
    assert limits.timeout_seconds == 10


def test_compute_limits_uses_at_least_one_thread_and_rejects_bad_values() -> None:
    assert compute_limits(timeout_seconds=5, memory_limit_mb=1, cpu_threads=0).cpu_seconds == 35
    with pytest.raises(ValueError):
        compute_limits(timeout_seconds=0, memory_limit_mb=1)
    with pytest.raises(ValueError):
        compute_limits(timeout_seconds=1, memory_limit_mb=0)


def test_child_limits_are_passed_as_argv_flags() -> None:
    argv = compute_limits(timeout_seconds=7, memory_limit_mb=512, cpu_threads=1).as_argv()
    assert argv[argv.index("--memory-bytes") + 1] == str(512 * 1024 * 1024)
    assert "--cpu-seconds" in argv and "--nofile" in argv and "--fsize-bytes" in argv


def test_child_applies_rlimits_before_work() -> None:
    """Runs the real limit code in a fresh interpreter, so the pytest process is not affected."""
    script = (
        "import argparse, resource;"
        "from dkms.worker.parse_child import apply_resource_limits;"
        "ns = argparse.Namespace(cpu_seconds=70, memory_bytes=512*1024*1024, nofile=256,"
        " fsize_bytes=1024*1024);"
        "apply_resource_limits(ns);"
        "print(resource.getrlimit(resource.RLIMIT_CORE)[0],"
        " resource.getrlimit(resource.RLIMIT_CPU)[0],"
        " resource.getrlimit(resource.RLIMIT_AS)[0] // (1024*1024),"
        " resource.getrlimit(resource.RLIMIT_NOFILE)[0],"
        " resource.getrlimit(resource.RLIMIT_FSIZE)[0])"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=BOUND, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["0", "70", "512", "256", str(1024 * 1024)]


# --- environment ------------------------------------------------------------------------------


def test_child_environment_is_an_allowlist(tmp_path: Path) -> None:
    env = child_environment(
        home=tmp_path, models_dir=Path("/models/cache"), manifest_path=Path("/models/manifest.json")
    )
    assert set(env) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "TMP",
        "TEMP",
        "MPLCONFIGDIR",
        "LANG",
        "LC_ALL",
        "PYTHONDONTWRITEBYTECODE",
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "DKMS_MODELS_DIR",
        "DKMS_EMBEDDING_MANIFEST_PATH",
    }
    assert env["HF_HUB_OFFLINE"] == "1" and env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["HOME"] == str(tmp_path)


def test_secrets_never_reach_the_child_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = {
        "DKMS_DATABASE_URL": "postgresql+psycopg://runtime:S3CRET-DB@db/dkms",
        "DKMS_MIGRATION_DATABASE_URL": "postgresql+psycopg://migr:S3CRET-MIG@db/dkms",
        "DKMS_S3_SECRET_ACCESS_KEY": "S3CRET-S3",
        "DKMS_S3_ACCESS_KEY_ID": "S3CRET-KEYID",
        "AWS_SECRET_ACCESS_KEY": "S3CRET-AWS",
        "DKMS_SOMETHING_ELSE": "S3CRET-OTHER",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    dump = tmp_path / "env.json"
    parser = _parser(tmp_path, _command(SCRIPT_ENV_DUMP, str(dump)))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.PARSE_CHILD_FAILED
    seen = json.loads(dump.read_text())
    for name, value in secrets.items():
        assert name not in seen
        assert value not in json.dumps(seen)
    assert seen["HF_HUB_OFFLINE"] == "1"
    assert _base_is_empty(tmp_path)


# --- error mapping at the child boundary ------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "code", "retryable"),
    [
        ({"code": "ENCRYPTED_DOCUMENT", "retryable": False}, "ENCRYPTED_DOCUMENT", False),
        ({"code": "OCR_UNAVAILABLE", "retryable": True}, "OCR_UNAVAILABLE", True),
        (
            {"code": "MODEL_ARTIFACT_UNAVAILABLE", "retryable": True},
            "MODEL_ARTIFACT_UNAVAILABLE",
            True,
        ),
    ],
)
def test_typed_child_failure_keeps_code_and_flag(
    tmp_path: Path, payload: dict[str, object], code: str, retryable: bool
) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_TYPED, json.dumps(payload)))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert caught.value.code.value == code
    assert caught.value.retryable is retryable
    assert _base_is_empty(tmp_path)


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps({"code": "NOT_A_CODE", "retryable": False}),
        json.dumps({"code": "ENCRYPTED_DOCUMENT", "retryable": "no"}),
        json.dumps({"code": "ENCRYPTED_DOCUMENT"}),
        json.dumps({"code": "ENCRYPTED_DOCUMENT", "retryable": False, "message": "extra"}),
        json.dumps(["ENCRYPTED_DOCUMENT"]),
    ],
)
def test_malformed_error_file_is_child_failure(tmp_path: Path, payload: str) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_TYPED, payload))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.PARSE_CHILD_FAILED
    assert caught.value.retryable is True
    assert _base_is_empty(tmp_path)


def test_signal_death_is_resource_limit(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_SIGKILL_SELF))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.PARSE_RESOURCE_LIMIT
    assert caught.value.retryable is False
    assert _base_is_empty(tmp_path)


@pytest.mark.parametrize("script", [SCRIPT_CRASH, SCRIPT_GARBAGE, SCRIPT_EXIT_ZERO_EMPTY])
def test_crash_garbage_or_missing_output_is_retryable_child_failure(
    tmp_path: Path, script: str
) -> None:
    parser = _parser(tmp_path, _command(script))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.PARSE_CHILD_FAILED
    assert caught.value.retryable is True
    assert _base_is_empty(tmp_path)


def test_missing_interpreter_is_retryable_child_failure(tmp_path: Path) -> None:
    parser = _parser(tmp_path, ("/nonexistent/dkms-python", "-m", "dkms.worker.parse_child"))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.PARSE_CHILD_FAILED
    assert _base_is_empty(tmp_path)


def test_unsupported_mime_fails_before_any_child_or_temp_directory(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_CRASH))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), "text/csv", language_hint="en", timeout_seconds=30)
    assert caught.value.code is ParseErrorCode.UNSUPPORTED_MIME_TYPE
    assert _base_is_empty(tmp_path)


# --- real text children -----------------------------------------------------------------------


def test_real_text_child_matches_in_process_parser(tmp_path: Path) -> None:
    source = "# Permit\n\nSolicitud de permiso: año 2026, niño.\n\n## Anexo\n\nCódigo\n"
    path = _input(tmp_path, source, "doc.md")
    parser = _parser(tmp_path)
    parsed = parser.parse(path, MIME_TEXT_MARKDOWN, language_hint="es", timeout_seconds=60)
    expected = TextDocumentParser().parse(
        path, MIME_TEXT_MARKDOWN, language_hint="es", timeout_seconds=60
    )
    assert parsed == expected
    assert parsed.language == "es"
    assert [block.section_path for block in parsed.blocks][-1] == ("Permit", "Anexo")
    assert _base_is_empty(tmp_path)


def test_real_text_child_reports_typed_text_errors(tmp_path: Path) -> None:
    path = tmp_path / "bad.txt"
    path.write_bytes(b"\xff\xfe broken")
    parser = _parser(tmp_path)
    with pytest.raises(ParseError) as caught:
        parser.parse(path, MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=60)
    assert caught.value.code is ParseErrorCode.INVALID_UTF8
    assert caught.value.retryable is False
    assert _base_is_empty(tmp_path)


def test_original_input_is_never_modified(tmp_path: Path) -> None:
    path = _input(tmp_path, "Keep me exactly.\r\nSecond line.\r\n")
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    parser = _parser(tmp_path)
    parser.parse(path, MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=60)
    assert path.exists()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_missing_input_file_raises_os_error_without_leftovers(tmp_path: Path) -> None:
    parser = _parser(tmp_path)
    with pytest.raises(OSError):
        parser.parse(
            tmp_path / "absent.txt", MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=5
        )
    assert _base_is_empty(tmp_path)


# --- timeout, cancel and stop -----------------------------------------------------------------


def test_timeout_kills_the_child_and_cleans_up(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    parser = _parser(tmp_path, _command(SCRIPT_SLEEP, str(marker)), grace=0.5)
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=1)
    assert caught.value.code is ParseErrorCode.PARSE_TIMEOUT
    assert caught.value.retryable is False
    assert not _alive(_read_pid(marker))
    assert _base_is_empty(tmp_path)


def test_timeout_escalates_to_sigkill_when_sigterm_is_ignored(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    parser = _parser(tmp_path, _command(SCRIPT_IGNORE_TERM, str(marker)), grace=0.2)
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=1)
    assert caught.value.code is ParseErrorCode.PARSE_TIMEOUT
    assert not _alive(_read_pid(marker))
    assert _base_is_empty(tmp_path)


def test_timeout_kills_grandchildren_too(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild"
    parser = _parser(tmp_path, _command(SCRIPT_GRANDCHILD, str(marker)))
    with pytest.raises(ParseError) as caught:
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=1)
    assert caught.value.code is ParseErrorCode.PARSE_TIMEOUT
    assert not _alive(_read_pid(marker))
    assert _base_is_empty(tmp_path)


def test_cancel_from_another_thread_kills_group_and_is_idempotent(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild"
    parser = _parser(tmp_path, _command(SCRIPT_GRANDCHILD, str(marker)))
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=120)
            outcome.append(None)
        except BaseException as exc:  # recorded for the assertion below
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    grandchild = _read_pid(marker)
    parser.cancel()
    parser.cancel()  # idempotent
    worker.join(BOUND)
    assert not worker.is_alive()
    assert isinstance(outcome[0], ParseInterrupted)
    assert not _alive(grandchild)
    assert _base_is_empty(tmp_path)


def test_cancel_before_parse_raises_without_spawning(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    parser = _parser(tmp_path, _command(SCRIPT_SLEEP, str(marker)))
    parser.cancel()
    with pytest.raises(ParseInterrupted):
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert not marker.exists()
    assert _base_is_empty(tmp_path)


def test_should_stop_is_polled_and_kills_the_child(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    stop = threading.Event()
    parser = _parser(tmp_path, _command(SCRIPT_SLEEP, str(marker)))
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            parser.parse(
                _input(tmp_path),
                MIME_TEXT_PLAIN,
                language_hint="en",
                timeout_seconds=120,
                should_stop=stop.is_set,
            )
            outcome.append(None)
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    child = _read_pid(marker)
    stop.set()
    worker.join(BOUND)
    assert isinstance(outcome[0], ParseInterrupted)
    assert not _alive(child)
    assert _base_is_empty(tmp_path)


def _race_leader_exit(parser: SubprocessDocumentParser, on_exit: Callable[[], None]) -> None:
    """Make the supervise loop observe the leader's exit before it checks any stop request.

    The wrapper waits (bounded) until the child leader has exited, runs ``on_exit`` (for example
    ``cancel()``), and then calls the real ``_supervise``, whose loop ends at once through
    ``leader_exited()``. This is the race where a stop lands as the child exits.
    """
    real_supervise = parser._supervise

    def racing_supervise(run: object, timeout_seconds: int, should_stop: object) -> None:
        end = time.monotonic() + BOUND
        while not run.leader_exited():  # type: ignore[attr-defined]
            if time.monotonic() > end:
                raise AssertionError("child did not exit within the test bound")
            time.sleep(0.01)
        on_exit()
        real_supervise(run, timeout_seconds, should_stop)  # type: ignore[arg-type]

    parser._supervise = racing_supervise  # type: ignore[method-assign]


def test_cancel_landing_as_child_exits_is_interrupted_not_resource_limit(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_SIGKILL_SELF))
    _race_leader_exit(parser, parser.cancel)
    with pytest.raises(ParseInterrupted):
        parser.parse(_input(tmp_path), MIME_TEXT_PLAIN, language_hint="en", timeout_seconds=30)
    assert _base_is_empty(tmp_path)


def test_should_stop_landing_as_child_exits_is_interrupted_not_resource_limit(
    tmp_path: Path,
) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_SIGKILL_SELF))
    stop = threading.Event()
    _race_leader_exit(parser, stop.set)
    with pytest.raises(ParseInterrupted):
        parser.parse(
            _input(tmp_path),
            MIME_TEXT_PLAIN,
            language_hint="en",
            timeout_seconds=30,
            should_stop=stop.is_set,
        )
    assert _base_is_empty(tmp_path)


def test_signal_death_without_any_stop_request_is_still_resource_limit(tmp_path: Path) -> None:
    parser = _parser(tmp_path, _command(SCRIPT_SIGKILL_SELF))
    with pytest.raises(ParseError) as caught:
        parser.parse(
            _input(tmp_path),
            MIME_TEXT_PLAIN,
            language_hint="en",
            timeout_seconds=30,
            should_stop=lambda: False,
        )
    assert caught.value.code is ParseErrorCode.PARSE_RESOURCE_LIMIT
    assert caught.value.retryable is False
    assert _base_is_empty(tmp_path)


def test_stop_landing_as_successful_child_exits_keeps_the_document(tmp_path: Path) -> None:
    """A child that exited 0 with a valid artifact is not reinterpreted by a late stop request."""
    stop = threading.Event()
    parser = _parser(tmp_path)
    _race_leader_exit(parser, stop.set)
    parsed = parser.parse(
        _input(tmp_path),
        MIME_TEXT_PLAIN,
        language_hint="en",
        timeout_seconds=60,
        should_stop=stop.is_set,
    )
    assert parsed.canonical_text.startswith("Plain permit text.")
    assert _base_is_empty(tmp_path)


def test_should_stop_false_lets_a_real_text_parse_finish(tmp_path: Path) -> None:
    parser = _parser(tmp_path)
    parsed = parser.parse(
        _input(tmp_path),
        MIME_TEXT_PLAIN,
        language_hint="en",
        timeout_seconds=60,
        should_stop=lambda: False,
    )
    assert parsed.canonical_text.startswith("Plain permit text.")
    assert _base_is_empty(tmp_path)


def test_settings_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.parser_timeout_seconds == 240
    assert defaults.parser_memory_limit_mb == 6144
    monkeypatch.setenv("DKMS_PARSER_MEMORY_LIMIT_MB", "2048")
    monkeypatch.setenv("DKMS_PARSER_TIMEOUT_SECONDS", "45")
    overridden = Settings(_env_file=None)
    assert overridden.parser_memory_limit_mb == 2048
    assert overridden.parser_timeout_seconds == 45


def test_from_settings_uses_the_configured_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    from dkms.worker.parsing_step import ParsingStep

    settings = Settings(_env_file=None)
    parser = SubprocessDocumentParser.from_settings(settings)
    assert parser._memory_limit_mb == 6144
    assert parser._caps.max_pdf_pages == 200
    step = ParsingStep.from_settings(settings)
    assert step._timeout_seconds == 240
    monkeypatch.setenv("DKMS_PARSER_TIMEOUT_SECONDS", "42")
    assert ParsingStep.from_settings(Settings(_env_file=None))._timeout_seconds == 42


# --- stale temporary directories ----------------------------------------------------------------

NOW = 1_000_000.0
HOUR = 3600.0


def _aged_dir(path: Path, age_seconds: float) -> Path:
    path.mkdir(parents=True)
    os.utime(path, (NOW - age_seconds, NOW - age_seconds))
    return path


def test_sweep_removes_only_old_real_parse_directories(tmp_path: Path) -> None:
    base = tmp_path / "tmp"
    base.mkdir()
    old = _aged_dir(base / "dkms-parse-old", 2 * HOUR)
    (old / "out").mkdir()
    (old / "out" / "artifact.json").write_text("{}")
    os.utime(old, (NOW - 2 * HOUR, NOW - 2 * HOUR))  # writing inside a directory bumps its mtime
    fresh = _aged_dir(base / "dkms-parse-fresh", 10)
    other = _aged_dir(base / "unrelated-old", 2 * HOUR)
    named_file = base / "dkms-parse-x"
    named_file.write_text("not a directory")
    os.utime(named_file, (NOW - 2 * HOUR, NOW - 2 * HOUR))

    removed = sweep_stale_parse_dirs(base, now=lambda: NOW)

    assert removed == 1
    assert not old.exists()
    assert fresh.is_dir()
    assert other.is_dir()
    assert named_file.is_file()


def test_sweep_never_follows_or_removes_symlinks(tmp_path: Path) -> None:
    base = tmp_path / "tmp"
    base.mkdir()
    target = _aged_dir(tmp_path / "target", 2 * HOUR)
    (target / "keep.txt").write_text("keep")
    outside = _aged_dir(tmp_path / "outside", 2 * HOUR)
    (outside / "secret.txt").write_text("secret")
    for name in ("dkms-parse-link-old", "dkms-parse-link-new"):
        (base / name).symlink_to(
            target if name.endswith("old") else outside, target_is_directory=True
        )
    os.utime(base / "dkms-parse-link-old", (NOW - 2 * HOUR, NOW - 2 * HOUR), follow_symlinks=False)

    removed = sweep_stale_parse_dirs(base, now=lambda: NOW)

    assert removed == 0
    assert (base / "dkms-parse-link-old").is_symlink()
    assert (base / "dkms-parse-link-new").is_symlink()
    assert (target / "keep.txt").read_text() == "keep"
    assert (outside / "secret.txt").read_text() == "secret"


def test_sweep_threshold_is_configurable_and_missing_base_is_zero(tmp_path: Path) -> None:
    base = tmp_path / "tmp"
    base.mkdir()
    _aged_dir(base / "dkms-parse-a", 120)
    assert sweep_stale_parse_dirs(base, older_than_seconds=60, now=lambda: NOW) == 1
    assert sweep_stale_parse_dirs(tmp_path / "missing", now=lambda: NOW) == 0


def test_sweep_defaults_to_the_system_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    _aged_dir(tmp_path / "dkms-parse-default", 2 * HOUR)
    assert sweep_stale_parse_dirs(now=lambda: NOW) == 1


class _ExitedProc:
    pid = 0

    def wait(self) -> int:
        return 0


def test_child_stderr_is_never_logged_only_its_byte_count(caplog: pytest.LogCaptureFixture) -> None:
    # S11-016c (F-16): parse child output can carry document text. Only its size is logged.
    secret = b"CHILD-STDERR-DOCUMENT-TEXT-SECRET"
    running = _Running(
        proc=_ExitedProc(),  # type: ignore[arg-type]
        stdout=_BoundedCapture(BufferedReader(BytesIO(b"")), 1024),
        stderr=_BoundedCapture(BufferedReader(BytesIO(secret)), 1024),
    )
    with caplog.at_level(logging.DEBUG, logger=subprocess_parser.logger.name):
        assert running.close() == 0
    assert "CHILD-STDERR" not in caplog.text
    assert f"parse child stderr captured bytes={len(secret)}" in caplog.text


# --- worker death (PR_SET_PDEATHSIG) ------------------------------------------------------------


def test_die_with_parent_arms_sigkill_through_prctl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, ...]] = []

    class FakeLibc:
        def prctl(self, *args: int) -> int:
            calls.append(args)
            return 0

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parse_child.ctypes, "CDLL", lambda *a, **k: FakeLibc())
    parse_child._die_with_parent()
    assert calls == [(parse_child.PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)]
    assert parse_child.PR_SET_PDEATHSIG == 1


@pytest.mark.parametrize(
    "failure",
    [OSError("no libc"), AttributeError("no prctl"), ValueError("bad"), TypeError("bad")],
)
def test_die_with_parent_swallows_errors(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    class BrokenLibc:
        def prctl(self, *args: int) -> int:
            raise failure

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(parse_child.ctypes, "CDLL", lambda *a, **k: BrokenLibc())
    parse_child._die_with_parent()
    monkeypatch.setattr(parse_child.ctypes, "CDLL", _raise_oserror)
    parse_child._die_with_parent()


def _raise_oserror(*args: object, **kwargs: object) -> object:
    raise OSError("cannot load libc")


def test_die_with_parent_is_a_no_op_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_load(*args: object, **kwargs: object) -> object:
        raise AssertionError("libc must not be loaded off Linux")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(parse_child.ctypes, "CDLL", must_not_load)
    parse_child._die_with_parent()


def test_child_exits_at_once_when_its_parent_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A --parent-pid that is not our parent means the parent died before PDEATHSIG was armed."""
    monkeypatch.setattr(parse_child, "_die_with_parent", lambda: None)
    out = tmp_path / "out"
    out.mkdir()
    argv = [
        "--input", str(_input(tmp_path)),
        "--mime", MIME_TEXT_PLAIN,
        "--out-dir", str(out),
        "--timeout-seconds", "30",
        "--max-chars", "1000",
        "--max-pdf-pages", "1",
        "--max-docx-bytes", "1000",
        "--max-docx-entries", "1",
        "--max-ratio", "1",
        "--cpu-seconds", "30",
        "--memory-bytes", str(1 << 30),
        "--nofile", "256",
        "--fsize-bytes", str(1 << 20),
        "--parent-pid", str(os.getppid() + 1),
    ]  # fmt: skip
    assert parse_child.main(argv) == EXIT_CRASH
    assert list(out.iterdir()) == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux-only")
def test_child_is_killed_when_its_parent_is_sigkilled(tmp_path: Path) -> None:
    """Real kernel behaviour: the child arms PDEATHSIG, its parent is SIGKILLed, the child dies.

    The child is a small script that calls the real ``_die_with_parent`` (not the parse child's
    full argv path, which needs a real input file and would race the kill). It prints a readiness
    line only after arming, so the kill cannot land before the signal is armed.
    """
    child_src = (
        "import os, time\n"
        "from dkms.worker.parse_child import _die_with_parent\n"
        "_die_with_parent()\n"
        "print(os.getpid(), flush=True)\n"
        "time.sleep(600)\n"
    )
    intermediary_src = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_src!r}])\n"
        "time.sleep(600)\n"
    )
    intermediary = subprocess.Popen(
        [sys.executable, "-c", intermediary_src], stdout=subprocess.PIPE, text=True
    )
    child_pid = -1
    try:
        assert intermediary.stdout is not None
        child_pid = int(intermediary.stdout.readline())
        assert _alive(child_pid)
        intermediary.kill()
        intermediary.wait(timeout=BOUND)
        _wait_for(lambda: not _alive(child_pid))
    finally:
        intermediary.kill()
        if child_pid > 0 and _alive(child_pid):
            os.kill(child_pid, signal.SIGKILL)
