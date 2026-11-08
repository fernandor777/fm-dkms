"""MVP-029d: `python -m dkms.cli reconcile` argument parsing, exit codes and stdout (no database).

Sweeps are replaced by fake reconcilers, so no connection or object store is ever touched. The
engine is built lazily from a URL and never connects.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from dkms.application.reconcile_service import (
    MODE_APPLY,
    MODE_DRY_RUN,
    SUBJECT_GENERATION,
    SUBJECT_UPLOAD,
    SweepAction,
    SweepCounts,
    UploadSweepReport,
)
from dkms.cli.main import main
from dkms.cli.reconcile import (
    DEFAULT_GRACE_HOURS,
    DEFAULT_PAGE_SIZE,
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_USAGE,
    _Sweep,
    add_reconcile_parser,
    run_reconcile_command,
)
from dkms.config import Settings

DSN = "postgresql+psycopg://dkms_runtime:s3cr3t-pass@db.internal:5432/dkms"
OP = "11111111-2222-4333-8444-555555555555"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dkms.cli")
    add_reconcile_parser(parser.add_subparsers(dest="command", required=True))
    return parser


def _parse(*argv: str) -> argparse.Namespace:
    return _parser().parse_args(["reconcile", *argv])


def _report(
    *,
    mode: str = MODE_DRY_RUN,
    errors: int = 0,
    subject: str = SUBJECT_UPLOAD,
) -> UploadSweepReport:
    actions = [
        SweepAction(
            kind="abandon_upload",
            operation_id=OP,
            tenant_id="tenant-a",
            result="planned",
            reason=None,
        )
    ]
    return UploadSweepReport(
        mode=mode,
        grace_seconds=86400,
        counts=SweepCounts(scanned=1, eligible=1, applied=0, errors=errors, skipped_by_reason={}),
        actions=actions,
        subject=subject,
    )


class _Recorder:
    """Records the arguments each fake reconciler received and returns a scripted report."""

    def __init__(self, make_report: Callable[[bool], UploadSweepReport]) -> None:
        self.calls: list[dict[str, Any]] = []
        self.make_report = make_report

    def sweep(self, make_report: Callable[[bool], UploadSweepReport]) -> _Sweep:
        recorder = self

        class FakeReconciler:
            def __init__(self, sessions: Any, store: Any, **kwargs: Any) -> None:
                recorder.calls.append({"store": store, **kwargs})

            def sweep_uploads(self, apply: bool) -> UploadSweepReport:
                recorder.calls[-1]["apply"] = apply
                return make_report(apply)

            sweep_generations = sweep_uploads

        return _Sweep(FakeReconciler, "sweep_uploads")  # type: ignore[arg-type]


def _run(
    args: argparse.Namespace,
    sweep: _Sweep,
    *,
    settings: Settings | None = None,
    engine_factory: Callable[[Settings], Any] | None = None,
    store_factory: Callable[[Settings], Any] | None = None,
) -> int:
    kwargs: dict[str, Any] = {
        "settings_loader": lambda: settings or Settings(_env_file=None, database_url=DSN),
        "store_factory": store_factory or (lambda _settings: object()),
        "sweeps": {"uploads": sweep, "generations": sweep},
    }
    if engine_factory is not None:
        kwargs["engine_factory"] = engine_factory
    return run_reconcile_command(args, **kwargs)


# ---------------------------------------------------------------- argument parsing


def test_defaults_are_dry_run_grace_24_hours_and_page_100() -> None:
    args = _parse("uploads")

    assert args.apply is False
    assert args.grace_hours == DEFAULT_GRACE_HOURS == 24.0
    assert args.limit is None
    assert args.page_size == DEFAULT_PAGE_SIZE == 100
    assert args.reconcile_command == "uploads"


def test_apply_and_bounds_are_parsed_for_both_kinds() -> None:
    args = _parse("generations", "--apply", "--grace-hours", "0.5", "--limit", "7")
    args_page = _parse("uploads", "--page-size", "1000")

    assert args.apply is True
    assert args.grace_hours == 0.5
    assert args.limit == 7
    assert args.reconcile_command == "generations"
    assert args_page.page_size == 1000
    assert _parse("uploads", "--page-size", "1").page_size == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["uploads", "--grace-hours", "0"],
        ["uploads", "--grace-hours", "-1"],
        ["uploads", "--grace-hours", "nan"],
        ["uploads", "--grace-hours", "inf"],
        ["uploads", "--grace-hours", "100000000"],
        ["uploads", "--grace-hours", "soon"],
        ["uploads", "--limit", "0"],
        ["uploads", "--limit", "x"],
        ["uploads", "--page-size", "0"],
        ["uploads", "--page-size", "1001"],
        ["generations", "--page-size", "many"],
        ["sideways"],
        [],
    ],
)
def test_invalid_arguments_exit_two_through_main(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["reconcile", *argv])

    assert raised.value.code == EXIT_USAGE
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------- exit codes and stdout


def test_dry_run_is_the_default_and_prints_only_the_json_report(
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorder = _Recorder(lambda apply: _report(mode=MODE_APPLY if apply else MODE_DRY_RUN))
    code = _run(_parse("uploads"), recorder.sweep(recorder.make_report))

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert recorder.calls[-1]["apply"] is False
    assert captured.out == _report().to_json() + "\n"
    assert json.loads(captured.out)["mode"] == "dry-run"
    assert "reconcile uploads" in captured.err  # progress goes to stderr


def test_apply_flag_reaches_the_sweep_and_grace_becomes_a_timedelta(
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorder = _Recorder(lambda apply: _report(mode=MODE_APPLY if apply else MODE_DRY_RUN))
    code = _run(
        _parse("uploads", "--apply", "--grace-hours", "1.5", "--page-size", "9"),
        recorder.sweep(recorder.make_report),
    )

    assert code == EXIT_OK
    call = recorder.calls[-1]
    assert call["apply"] is True
    assert call["grace"] == timedelta(hours=1.5)
    assert call["page_size"] == 9
    assert call["limit"] is None
    assert json.loads(capsys.readouterr().out)["mode"] == "apply"


def test_row_errors_exit_one_and_the_report_is_still_printed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorder = _Recorder(lambda apply: _report(errors=2))
    code = _run(_parse("uploads", "--apply"), recorder.sweep(recorder.make_report))

    captured = capsys.readouterr()
    assert code == EXIT_FAILURE
    assert json.loads(captured.out)["counts"]["errors"] == 2
    assert "2 row error(s)" in captured.err


def test_operational_failure_exits_one_with_class_name_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(apply: bool) -> UploadSweepReport:
        raise OperationalError("SELECT 1", {}, Exception(DSN))

    recorder = _Recorder(boom)
    code = _run(_parse("generations"), recorder.sweep(recorder.make_report))

    captured = capsys.readouterr()
    assert code == EXIT_FAILURE
    assert captured.out == ""
    assert "OperationalError" in captured.err
    assert "s3cr3t-pass" not in captured.err
    assert "db.internal" not in captured.err


def test_missing_runtime_dsn_exits_two_without_touching_the_sweep(
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorder = _Recorder(lambda apply: _report())
    code = _run(
        _parse("uploads"),
        recorder.sweep(recorder.make_report),
        settings=Settings(_env_file=None),
    )

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert recorder.calls == []
    assert captured.out == ""
    assert "DKMS_DATABASE_URL" in captured.err


def test_main_without_configuration_exits_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DKMS_DATABASE_URL", raising=False)

    assert main(["reconcile", "uploads"]) == EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_migrator_url_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_MIGRATION_DATABASE_URL", DSN)
    monkeypatch.delenv("DKMS_DATABASE_URL", raising=False)

    assert main(["reconcile", "uploads"]) == EXIT_USAGE


def test_wrong_driver_is_a_configuration_error_without_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(
        _env_file=None, database_url="postgresql://dkms_runtime:s3cr3t-pass@db.internal/dkms"
    )
    recorder = _Recorder(lambda apply: _report())
    code = _run(_parse("uploads"), recorder.sweep(recorder.make_report), settings=settings)

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "s3cr3t-pass" not in captured.err
    assert captured.out == ""


def test_fake_object_storage_backend_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DKMS_DATABASE_URL", DSN)
    monkeypatch.setenv("DKMS_STORAGE_BACKEND", "fake")

    assert main(["reconcile", "generations"]) == EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "object storage" in captured.err


def test_invalid_settings_are_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DKMS_DATABASE_URL", DSN)
    monkeypatch.setenv("DKMS_ENVIRONMENT", "sometimes")

    assert main(["reconcile", "uploads"]) == EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_generation_report_serialises_the_id_as_generation_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorder = _Recorder(lambda apply: _report(subject=SUBJECT_GENERATION))
    code = _run(_parse("generations"), recorder.sweep(recorder.make_report))

    data = json.loads(capsys.readouterr().out)
    assert code == EXIT_OK
    assert data["schema_version"] == 1
    assert "generation_id" in data["actions"][0]
    assert "operation_id" not in data["actions"][0]
