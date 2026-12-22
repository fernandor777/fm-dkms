"""MVP-018c worker seam: error mapping table, child result mapping and heartbeat independence.

The heartbeat test runs the real Scheduler with a fake queue while a real child sleeps. Every
ordering is driven by Events set from the fakes; the only waits are bounded Event or poll waits.
"""

from __future__ import annotations

import argparse
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from dkms.adapters.parsing.text import ParseError, ParseErrorCode
from dkms.domain.jobs import JobKind, JobLease
from dkms.worker import parse_child
from dkms.worker.handlers import RetryableJobError, TerminalJobError
from dkms.worker.parsing_step import (
    PARSE_INTERRUPTED_CODE,
    ParsingStep,
    failure_for_parse_error,
)
from dkms.worker.scheduler import Scheduler
from dkms.worker.subprocess_parser import ParseCaps, SubprocessDocumentParser

BOUND = 15.0

# Expected retryability for every public code. A new ParseErrorCode must be added here.
EXPECTED_RETRYABLE: dict[ParseErrorCode, bool] = {
    ParseErrorCode.UNSUPPORTED_MIME_TYPE: False,
    ParseErrorCode.INVALID_UTF8: False,
    ParseErrorCode.NUL_BYTE: False,
    ParseErrorCode.CONTROL_CHARACTER: False,
    ParseErrorCode.EMPTY_TEXT: False,
    ParseErrorCode.TEXT_TOO_LARGE: False,
    ParseErrorCode.ENCRYPTED_DOCUMENT: False,
    ParseErrorCode.CORRUPT_DOCUMENT: False,
    ParseErrorCode.TOO_MANY_PAGES: False,
    ParseErrorCode.DOCX_LIMIT_EXCEEDED: False,
    ParseErrorCode.NO_EXTRACTABLE_TEXT: False,
    ParseErrorCode.OCR_UNAVAILABLE: False,  # default flag; a run-time Tesseract failure sets True
    ParseErrorCode.PARSE_TIMEOUT: False,
    ParseErrorCode.PARSE_RESOURCE_LIMIT: False,
    ParseErrorCode.PARSE_CHILD_FAILED: True,
    ParseErrorCode.MODEL_ARTIFACT_UNAVAILABLE: True,
}


def test_every_parse_error_code_has_a_decided_retryability() -> None:
    assert set(EXPECTED_RETRYABLE) == set(ParseErrorCode)


@pytest.mark.parametrize("code", list(ParseErrorCode))
def test_unflagged_error_is_terminal_for_every_code(code: ParseErrorCode) -> None:
    # The default flag is False; only the producers set retryable=True (see EXPECTED_RETRYABLE).
    assert isinstance(failure_for_parse_error(ParseError(code)), TerminalJobError)


@pytest.mark.parametrize("code", list(ParseErrorCode))
def test_flagged_error_maps_to_the_flag(code: ParseErrorCode) -> None:
    retryable = EXPECTED_RETRYABLE[code]
    failure = failure_for_parse_error(ParseError(code, retryable=retryable))
    assert isinstance(failure, RetryableJobError if retryable else TerminalJobError)
    assert failure.code == code.value
    assert failure.retryable is retryable


def test_ocr_unavailable_retryable_only_when_flagged() -> None:
    assert isinstance(
        failure_for_parse_error(ParseError(ParseErrorCode.OCR_UNAVAILABLE)), TerminalJobError
    )
    retryable = failure_for_parse_error(ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=True))
    assert isinstance(retryable, RetryableJobError)


def test_failure_never_carries_the_message() -> None:
    failure = failure_for_parse_error(ParseError(ParseErrorCode.CORRUPT_DOCUMENT))
    assert str(failure) == "CORRUPT_DOCUMENT"


def _step(tmp_path: Path, command: tuple[str, ...]) -> ParsingStep:
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    parser = SubprocessDocumentParser(
        caps=ParseCaps(1_000_000, 200, 1024, 10, 100),
        memory_limit_mb=6144,
        temp_base_dir=base,
        child_command=command,
        grace_seconds=0.5,
    )
    return ParsingStep(parser, timeout_seconds=30)


def test_step_maps_a_real_text_child_result_and_errors(tmp_path: Path) -> None:
    good = tmp_path / "good.txt"
    good.write_text("A permit note.\n", encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"\x00 nul")
    base = tmp_path / "base"
    base.mkdir()
    # No child_command: the real dkms.worker.parse_child runs the text parser.
    step = ParsingStep(
        SubprocessDocumentParser(
            caps=ParseCaps(1_000_000, 200, 1024, 10, 100),
            memory_limit_mb=6144,
            temp_base_dir=base,
        ),
        timeout_seconds=60,
    )
    document = step.run(good, "text/plain", language_hint="en", should_stop=lambda: False)
    assert document.canonical_text == "A permit note."
    with pytest.raises(TerminalJobError) as caught:
        step.run(bad, "text/plain", language_hint="en", should_stop=lambda: False)
    assert caught.value.code == "NUL_BYTE"
    assert list(base.iterdir()) == []


def test_step_turns_child_crash_into_retryable_failure(tmp_path: Path) -> None:
    step = _step(tmp_path, (sys.executable, "-c", "raise SystemExit(1)"))
    source = tmp_path / "in.txt"
    source.write_text("x\n", encoding="utf-8")
    with pytest.raises(RetryableJobError) as caught:
        step.run(source, "text/plain", language_hint="en", should_stop=lambda: False)
    assert caught.value.code == "PARSE_CHILD_FAILED"


def test_step_reports_interruption_as_retryable(tmp_path: Path) -> None:
    step = _step(tmp_path, (sys.executable, "-c", "import time; time.sleep(600)"))
    source = tmp_path / "in.txt"
    source.write_text("x\n", encoding="utf-8")
    with pytest.raises(RetryableJobError) as caught:
        step.run(source, "text/plain", language_hint="en", should_stop=lambda: True)
    assert caught.value.code == PARSE_INTERRUPTED_CODE


def test_step_cancel_is_forwarded_to_the_parser(tmp_path: Path) -> None:
    step = _step(tmp_path, (sys.executable, "-c", "pass"))
    step.cancel()
    source = tmp_path / "in.txt"
    source.write_text("x\n", encoding="utf-8")
    with pytest.raises(RetryableJobError) as caught:
        step.run(source, "text/plain", language_hint="en", should_stop=lambda: False)
    assert caught.value.code == PARSE_INTERRUPTED_CODE


def test_step_rejects_a_non_positive_timeout(tmp_path: Path) -> None:
    parser = SubprocessDocumentParser(
        caps=ParseCaps(1, 1, 1, 1, 1), memory_limit_mb=64, temp_base_dir=tmp_path
    )
    with pytest.raises(ValueError):
        ParsingStep(parser, timeout_seconds=0)


# --- child in-process result mapping (no subprocess) ------------------------------------------


def _child_args(out_dir: Path, mime: str, source: Path, **extra: Any) -> argparse.Namespace:
    argv = [
        "--input", str(source), "--mime", mime, "--language", "en",
        "--out-dir", str(out_dir), "--timeout-seconds", "30", "--max-chars", "1000",
        "--max-pdf-pages", "5", "--max-docx-bytes", "1000000", "--max-docx-entries", "10",
        "--max-ratio", "100", "--cpu-seconds", "60", "--memory-bytes", "1073741824",
        "--nofile", "256", "--fsize-bytes", "1048576",
    ]  # fmt: skip
    return parse_child._build_parser().parse_args(argv)


def _error_payload(out_dir: Path) -> dict[str, object]:
    import json

    return json.loads((out_dir / parse_child.ERROR_FILE).read_text())


def test_child_maps_model_problems_to_retryable_model_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DKMS_MODELS_DIR", raising=False)
    monkeypatch.delenv("DKMS_EMBEDDING_MANIFEST_PATH", raising=False)
    source = tmp_path / "in.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    out = tmp_path / "out"
    out.mkdir()
    code = parse_child.run(_child_args(out, "application/pdf", source))
    assert code == parse_child.EXIT_TYPED_FAILURE
    assert _error_payload(out) == {"code": "MODEL_ARTIFACT_UNAVAILABLE", "retryable": True}


def test_child_maps_manifest_errors_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DKMS_MODELS_DIR", str(tmp_path))
    monkeypatch.setenv("DKMS_EMBEDDING_MANIFEST_PATH", str(tmp_path / "missing.json"))
    source = tmp_path / "in.docx"
    source.write_bytes(b"PK\x03\x04")
    out = tmp_path / "out"
    out.mkdir()
    assert (
        parse_child.run(
            _child_args(
                out,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                source,
            )
        )
        == 3
    )
    assert _error_payload(out)["code"] == "MODEL_ARTIFACT_UNAVAILABLE"


def test_child_maps_memory_error_to_resource_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "in.txt"
    source.write_text("x\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()

    def exhausted(args: argparse.Namespace) -> Any:
        raise MemoryError()

    monkeypatch.setattr(parse_child, "_parse", exhausted)
    assert parse_child.run(_child_args(out, "text/plain", source)) == 3
    assert _error_payload(out) == {"code": "PARSE_RESOURCE_LIMIT", "retryable": False}


def test_child_writes_placeholder_ids_and_no_stdout_on_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    source = tmp_path / "in.txt"
    source.write_text("Hola permiso.\n", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    assert parse_child.run(_child_args(out, "text/plain", source)) == 0
    payload = json.loads((out / parse_child.ARTIFACT_FILE).read_text())
    assert payload["version_id"] == str(parse_child.PLACEHOLDER_UUID)
    assert payload["extraction_id"] == str(parse_child.PLACEHOLDER_UUID)
    assert payload["canonical_text"] == "Hola permiso."
    assert capsys.readouterr().out == ""


# --- heartbeat independence (Scheduler + fake queue + real child) -----------------------------


def _lease(path: Path) -> JobLease:
    return JobLease(
        job_id=uuid4(),
        kind=JobKind.INDEX_VERSION,
        tenant_id="tenant-a",
        document_id=uuid4(),
        version_id=uuid4(),
        worker_id="worker-1",
        claim_generation=1,
        lease_until=datetime(2026, 1, 1, tzinfo=UTC),
        pipeline_fingerprint="a" * 64,
        attempt=1,
    )


class _HeartbeatQueue:
    def __init__(self, lease: JobLease, child_marker: Path, beats_needed: int) -> None:
        self._lease = lease
        self._marker = child_marker
        self._needed = beats_needed
        self.beats_with_child_alive = 0
        self.enough_beats = threading.Event()
        self.failures: list[tuple[str, bool]] = []
        self.failed = threading.Event()
        self.releases: list[str] = []
        self.released = threading.Event()
        self._lock = threading.Lock()

    def reap(self, *, limit: int) -> int:
        return 0

    def claim(self, worker_id: str, *, lease_seconds: int) -> JobLease | None:
        return self._lease

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool:
        if self._marker.exists() and self._marker.read_text().strip():
            pid = int(self._marker.read_text())
            if _alive(pid):
                with self._lock:
                    self.beats_with_child_alive += 1
                    if self.beats_with_child_alive >= self._needed:
                        self.enough_beats.set()
        return True

    def fail(self, lease: JobLease, *, code: str, retryable: bool) -> None:
        self.failures.append((code, retryable))
        self.failed.set()

    def release(self, lease: JobLease, *, code: str) -> None:
        self.releases.append(code)
        self.released.set()


class _ParsingHandler:
    """A handler that runs the real parsing step, as MVP-021 will."""

    def __init__(self, step: ParsingStep, source: Path) -> None:
        self._step = step
        self._source = source

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        self._step.run(self._source, "text/plain", language_hint="en", should_stop=should_stop)

    def cancel(self) -> None:
        self._step.cancel()


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def test_heartbeats_keep_arriving_while_the_child_runs(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    script = (
        "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(600)\n"
    )
    base = tmp_path / "base"
    base.mkdir()
    parser = SubprocessDocumentParser(
        caps=ParseCaps(1_000_000, 200, 1024, 10, 100),
        memory_limit_mb=6144,
        temp_base_dir=base,
        child_command=(sys.executable, "-c", script, str(marker)),
    )
    source = tmp_path / "in.txt"
    source.write_text("x\n", encoding="utf-8")
    lease = _lease(source)
    queue = _HeartbeatQueue(lease, marker, beats_needed=3)
    stop = threading.Event()
    scheduler = Scheduler(
        queue,
        _ParsingHandler(ParsingStep(parser, timeout_seconds=120), source),
        worker_id="worker-1",
        lease_seconds=5,
        heartbeat_seconds=0.02,
        stop=stop,
        supervise_tick_seconds=0.02,
    )
    runner = threading.Thread(target=scheduler.run_once, daemon=True)
    runner.start()
    try:
        # Heartbeats arrive from the parent thread while the child is alive and busy.
        assert queue.enough_beats.wait(BOUND)
    finally:
        scheduler.request_stop()
    runner.join(BOUND)
    assert not runner.is_alive()
    assert queue.released.is_set()
    assert queue.releases == [PARSE_INTERRUPTED_CODE]
    assert not queue.failed.is_set()
    child = int(marker.read_text())
    assert not _alive(child)
    assert list(base.iterdir()) == []


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (lambda: MemoryError(), True),
        (lambda: RuntimeError("DefaultCPUAllocator: can't allocate memory"), True),
        (lambda: RuntimeError("Resource temporarily unavailable"), False),
        (lambda: ValueError("corrupt page"), False),
    ],
)
def test_allocation_failures_are_recognised_through_the_exception_chain(
    make: Callable[[], BaseException], expected: bool
) -> None:
    from dkms.adapters.parsing.text import is_allocation_failure

    assert is_allocation_failure(make()) is expected


def test_allocator_message_in_the_cause_chain_is_recognised() -> None:
    from dkms.adapters.parsing.text import is_allocation_failure

    try:
        try:
            raise RuntimeError("[enforce fail] DefaultCPUAllocator: can't allocate memory")
        except RuntimeError as inner:
            raise RuntimeError("Resource temporarily unavailable") from inner
    except RuntimeError as outer:
        assert is_allocation_failure(outer) is True
