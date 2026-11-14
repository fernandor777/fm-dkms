"""S11-014e4: `python -m dkms.cli refresh-lexical` argument parsing, exit codes and stdout (no DB).

The service is replaced by a fake, so no connection is ever made. The engine is built lazily from a
URL and never connects. The migrator DSN is never read.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from dkms.application.refresh_lexical_backfill import (
    MODE_APPLY,
    MODE_DRY_RUN,
    EnqueueReport,
    StatusReport,
)
from dkms.cli.main import main
from dkms.cli.refresh_lexical import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_USAGE,
    add_refresh_lexical_parser,
    run_refresh_lexical_command,
)
from dkms.config import Settings

DSN = "postgresql+psycopg://dkms_runtime:s3cr3t-pass@db.internal:5432/dkms"
MIGRATOR_DSN = "postgresql+psycopg://dkms:m1gr4tor-pass@db.internal:5432/dkms"
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dkms.cli")
    add_refresh_lexical_parser(parser.add_subparsers(dest="command", required=True))
    return parser


def _parse(*argv: str) -> argparse.Namespace:
    return _parser().parse_args(["refresh-lexical", *argv])


def _enqueue_report(*, mode: str = MODE_DRY_RUN) -> EnqueueReport:
    return EnqueueReport(
        mode=mode,
        limit=100,
        retry_dead=False,
        limit_reached=False,
        scanned=3,
        eligible=2,
        enqueued=2 if mode == MODE_APPLY else 0,
        would_enqueue=0 if mode == MODE_APPLY else 2,
        waves=1,
        skipped={"active_job_exists": 1},
    )


def _status_report() -> StatusReport:
    return StatusReport(current=4, stale=2, refresh_jobs={"PENDING": 1, "DEAD": 0})


class _FakeService:
    """Records the constructor arguments and the call; returns scripted reports."""

    def __init__(self, raise_with: BaseException | None = None) -> None:
        self.raise_with = raise_with
        self.init_calls: list[dict[str, Any]] = []
        self.enqueue_calls: list[bool] = []
        self.status_calls = 0

    def factory(self) -> Callable[..., Any]:
        fake = self

        class FakeBackfill:
            def __init__(self, sessions: Any, settings: Any, **kwargs: Any) -> None:
                fake.init_calls.append({"settings": settings, **kwargs})

            def enqueue(self, apply: bool) -> EnqueueReport:
                fake.enqueue_calls.append(apply)
                if fake.raise_with is not None:
                    raise fake.raise_with
                return _enqueue_report(mode=MODE_APPLY if apply else MODE_DRY_RUN)

            def status(self) -> StatusReport:
                fake.status_calls += 1
                if fake.raise_with is not None:
                    raise fake.raise_with
                return _status_report()

        return FakeBackfill


def _run(
    args: argparse.Namespace,
    fake: _FakeService,
    *,
    settings: Settings | None = None,
) -> int:
    return run_refresh_lexical_command(
        args,
        settings_loader=lambda: settings or Settings(_env_file=None, database_url=DSN),
        service_factory=fake.factory(),
    )


# ---------------------------------------------------------------- argument parsing


def test_enqueue_defaults_are_a_dry_run_with_limit_100_and_page_100() -> None:
    args = _parse("enqueue")

    assert args.refresh_lexical_command == "enqueue"
    assert args.apply is False
    assert args.limit == 100
    assert args.page_size == 100
    assert args.tenant_id is None
    assert args.retry_dead is False


def test_enqueue_options_are_parsed_at_their_bounds() -> None:
    args = _parse(
        "enqueue",
        "--apply",
        "--limit",
        "10000",
        "--page-size",
        "1000",
        "--tenant-id",
        "tenant-a",
        "--retry-dead",
    )

    assert args.apply is True
    assert args.limit == 10_000
    assert args.page_size == 1000
    assert args.tenant_id == "tenant-a"
    assert args.retry_dead is True
    assert _parse("enqueue", "--limit", "1", "--page-size", "1").limit == 1
    assert _parse("enqueue", "--tenant-id", "t" * 128).tenant_id == "t" * 128


def test_status_takes_no_options_and_is_parsed() -> None:
    assert _parse("status").refresh_lexical_command == "status"


@pytest.mark.parametrize(
    "argv",
    [
        ["enqueue", "--limit", "0"],
        ["enqueue", "--limit", "10001"],
        ["enqueue", "--limit", "many"],
        ["enqueue", "--page-size", "0"],
        ["enqueue", "--page-size", "1001"],
        ["enqueue", "--page-size", "few"],
        ["enqueue", "--tenant-id", ""],
        ["enqueue", "--tenant-id", "t" * 129],
        ["enqueue", "--tenant-id", "bad\x01id"],
        ["enqueue", "--tenant-id", "bad\x7fid"],
        ["status", "--apply"],
        ["status", "--limit", "5"],
        ["sideways"],
        [],
    ],
)
def test_invalid_arguments_exit_two_through_main_without_stdout(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["refresh-lexical", *argv])

    assert raised.value.code == EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_the_refresh_lexical_command_alone_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["refresh-lexical"])

    assert raised.value.code == EXIT_USAGE
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------- exit codes and stdout


def test_dry_run_prints_only_the_json_report_and_passes_the_bounds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeService()
    code = _run(
        _parse("enqueue", "--limit", "7", "--page-size", "3", "--tenant-id", "tenant-a"), fake
    )

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert fake.enqueue_calls == [False]
    assert fake.init_calls[-1]["limit"] == 7
    assert fake.init_calls[-1]["page_size"] == 3
    assert fake.init_calls[-1]["tenant_id"] == "tenant-a"
    assert fake.init_calls[-1]["retry_dead"] is False
    assert captured.out == _enqueue_report().to_json() + "\n"
    data = json.loads(captured.out)
    assert data["mode"] == "dry-run"
    assert data["counts"]["would_enqueue"] == 2
    assert data["counts"]["enqueued"] == 0
    assert "refresh-lexical enqueue" in captured.err  # progress goes to stderr


def test_apply_reaches_the_service_and_reports_enqueued(capsys: pytest.CaptureFixture[str]) -> None:
    fake = _FakeService()
    code = _run(_parse("enqueue", "--apply", "--retry-dead"), fake)

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert fake.enqueue_calls == [True]
    assert fake.init_calls[-1]["retry_dead"] is True
    data = json.loads(captured.out)
    assert data["mode"] == MODE_APPLY
    assert data["counts"]["enqueued"] == 2
    assert "enqueued=2" in captured.err


def test_status_prints_the_status_report_and_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeService()
    code = _run(_parse("status"), fake)

    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert fake.status_calls == 1
    assert fake.enqueue_calls == []
    assert captured.out == _status_report().to_json() + "\n"
    assert json.loads(captured.out)["active_generations"] == {
        "current": 4,
        "stale": 2,
        "total": 6,
    }


def test_operational_failure_exits_one_with_the_class_name_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeService(raise_with=OperationalError("SELECT 1", {}, Exception(DSN)))

    code = _run(_parse("enqueue", "--apply"), fake)

    captured = capsys.readouterr()
    assert code == EXIT_FAILURE
    assert captured.out == ""
    assert "OperationalError" in captured.err
    assert "s3cr3t-pass" not in captured.err
    assert "db.internal" not in captured.err


def test_status_failure_exits_one_with_the_class_name_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeService(raise_with=RuntimeError(f"boom {DSN}"))

    code = _run(_parse("status"), fake)

    captured = capsys.readouterr()
    assert code == EXIT_FAILURE
    assert captured.out == ""
    assert "RuntimeError" in captured.err
    assert "s3cr3t-pass" not in captured.err


def test_missing_runtime_dsn_exits_two_without_building_the_service(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _FakeService()

    code = _run(_parse("enqueue"), fake, settings=Settings(_env_file=None))

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert fake.init_calls == []
    assert fake.enqueue_calls == []
    assert captured.out == ""
    assert "DKMS_DATABASE_URL" in captured.err


def test_only_the_migrator_url_set_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DKMS_DATABASE_URL", raising=False)
    monkeypatch.setenv("DKMS_MIGRATION_DATABASE_URL", MIGRATOR_DSN)

    assert main(["refresh-lexical", "enqueue"]) == EXIT_USAGE
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "DKMS_DATABASE_URL" in captured.err
    assert "m1gr4tor-pass" not in captured.err


def test_wrong_driver_is_a_configuration_error_without_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(
        _env_file=None, database_url="postgresql://dkms_runtime:s3cr3t-pass@db.internal/dkms"
    )
    fake = _FakeService()

    code = _run(_parse("status"), fake, settings=settings)

    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert captured.out == ""
    assert "s3cr3t-pass" not in captured.err
    assert fake.init_calls == []


def test_invalid_settings_are_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DKMS_DATABASE_URL", DSN)
    monkeypatch.setenv("DKMS_ENVIRONMENT", "sometimes")

    assert main(["refresh-lexical", "status"]) == EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_the_enqueue_report_holds_counts_and_reason_names_only() -> None:
    data = json.loads(_enqueue_report().to_json())

    assert set(data) == {
        "command",
        "counts",
        "limit",
        "limit_reached",
        "mode",
        "retry_dead",
        "schema_version",
    }
    assert set(data["counts"]) == {
        "eligible",
        "enqueued",
        "scanned",
        "skipped",
        "waves",
        "would_enqueue",
    }
    assert data["counts"]["skipped"] == {"active_job_exists": 1}
    assert UUID_PATTERN.search(json.dumps(data)) is None
