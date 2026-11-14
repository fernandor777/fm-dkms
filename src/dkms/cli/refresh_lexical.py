"""`python -m dkms.cli refresh-lexical enqueue|status` (S11-014e4, ADR-014). Operator backfill.

  refresh-lexical enqueue [--apply] [--limit N] [--tenant-id T] [--retry-dead] [--page-size N]
  refresh-lexical status

``enqueue`` is a dry run unless ``--apply`` is given: nothing changes. ``--limit`` (default 100, at
most 10000) bounds the eligible versions of one run, which are the jobs enqueued in apply mode.
``--tenant-id`` restricts the run to one tenant. ``--retry-dead`` also re-enqueues versions whose
newest REFRESH_LEXICAL job is DEAD. ``--page-size`` (1..1000, default 100) bounds each wave, and
each wave is one short transaction. The runbook is docs/runbooks/refresh-lexical-backfill.md.

``status`` prints the counts of active READY generations (current, stale) and of REFRESH_LEXICAL
jobs (pending, leased, retry_wait, dead). It writes nothing.

The command runs as the runtime role (``DKMS_DATABASE_URL``). The migrator DSN is never read. The
lexical identity is computed from this process's settings, so run it with the same
``DKMS_IDENTIFIER_PATTERNS`` as the worker.

Output: the JSON report (``schema_version`` 1, see docs/contracts.md) on stdout and nothing else.
Progress and errors go to stderr. The report holds counts only: no tenant, document, version,
generation or job identifier, and no title, content or identifier value. DSNs are never printed.

Exit codes: 0 finished (a dry run included; skipped versions are not an error), 1 operational
failure (database unavailable or a query failed; a failed apply is rerun safely), 2 usage or
configuration error (argparse usage errors also exit 2).
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from typing import Any, Final

from pydantic import ValidationError

from dkms.adapters.db.session import DatabaseNotConfiguredError, build_engine, build_sessionmaker
from dkms.application.refresh_lexical_backfill import (
    DEFAULT_LIMIT,
    DEFAULT_PAGE_SIZE,
    MAX_LIMIT,
    MAX_PAGE_SIZE,
    EnqueueReport,
    RefreshBackfillService,
    StatusReport,
)
from dkms.config import Settings

EXIT_OK: Final = 0
EXIT_FAILURE: Final = 1
EXIT_USAGE: Final = 2

MAX_TENANT_ID_CHARS: Final = 128  # ck_processing_jobs_tenant_id_format
_CONTROL_CHARS: Final = re.compile(r"[\x01-\x1f\x7f]")


def _tenant_id(raw: str) -> str:
    if not 1 <= len(raw) <= MAX_TENANT_ID_CHARS or _CONTROL_CHARS.search(raw):
        raise argparse.ArgumentTypeError(
            f"must be 1 to {MAX_TENANT_ID_CHARS} characters with no control characters"
        )
    return raw


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError("must be an integer") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return value

    return parse


def add_refresh_lexical_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    refresh = commands.add_parser(
        "refresh-lexical",
        help="enqueue or report REFRESH_LEXICAL jobs for stale lexical generations",
    )
    kinds = refresh.add_subparsers(dest="refresh_lexical_command", required=True)

    enqueue = kinds.add_parser(
        "enqueue", help="enqueue REFRESH_LEXICAL jobs (dry run unless --apply)"
    )
    enqueue.add_argument(
        "--apply",
        action="store_true",
        help="insert the jobs (default: dry run, nothing changes)",
    )
    enqueue.add_argument(
        "--limit",
        type=_bounded_int(1, MAX_LIMIT),
        default=DEFAULT_LIMIT,
        help=f"maximum eligible versions this run, 1..{MAX_LIMIT} (default {DEFAULT_LIMIT})",
    )
    enqueue.add_argument(
        "--tenant-id",
        type=_tenant_id,
        default=None,
        help="restrict the run to one tenant (default: all tenants)",
    )
    enqueue.add_argument(
        "--retry-dead",
        action="store_true",
        help="also re-enqueue versions whose newest REFRESH_LEXICAL job is DEAD",
    )
    enqueue.add_argument(
        "--page-size",
        type=_bounded_int(1, MAX_PAGE_SIZE),
        default=DEFAULT_PAGE_SIZE,
        help=(
            f"versions per wave (one transaction each), 1..{MAX_PAGE_SIZE} "
            f"(default {DEFAULT_PAGE_SIZE})"
        ),
    )

    kinds.add_parser("status", help="count current and stale active generations and refresh jobs")


def _describe_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(item) for item in error["loc"]) or "settings"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def _progress(line: str) -> None:
    print(line, file=sys.stderr)


def run_refresh_lexical_command(
    args: argparse.Namespace,
    *,
    settings_loader: Callable[[], Settings] = Settings,
    engine_factory: Callable[[Settings], Any] = build_engine,
    service_factory: Callable[..., Any] = RefreshBackfillService,
) -> int:
    """Run ``enqueue`` or ``status``. The keyword arguments replace collaborators in tests."""
    command = args.refresh_lexical_command
    try:
        settings = settings_loader()
    except ValidationError as exc:
        print(f"error: invalid configuration: {_describe_validation_error(exc)}", file=sys.stderr)
        return EXIT_USAGE
    if settings.database_url is None:
        print("error: DKMS_DATABASE_URL is not set (runtime DSN)", file=sys.stderr)
        return EXIT_USAGE
    try:
        engine = engine_factory(settings)
    except (DatabaseNotConfiguredError, ValueError):
        print(
            "error: invalid configuration: DKMS_DATABASE_URL must use the postgresql+psycopg "
            "driver",
            file=sys.stderr,
        )
        return EXIT_USAGE

    try:
        sessions = build_sessionmaker(engine)
        if command == "enqueue":
            print(
                f"refresh-lexical enqueue: starting mode={'apply' if args.apply else 'dry-run'} "
                f"limit={args.limit} page_size={args.page_size}",
                file=sys.stderr,
            )
            service = service_factory(
                sessions,
                settings,
                limit=args.limit,
                page_size=args.page_size,
                tenant_id=args.tenant_id,
                retry_dead=args.retry_dead,
                progress=_progress,
            )
            enqueue_report: EnqueueReport = service.enqueue(apply=args.apply)
            _print_enqueue_summary(enqueue_report)
            report_text = enqueue_report.to_json()
        else:
            service = service_factory(sessions, settings, progress=_progress)
            status_report: StatusReport = service.status()
            report_text = status_report.to_json()
    except Exception as exc:
        # Only the exception class is reported: messages may carry DSNs, SQL text or content.
        print(
            f"error: refresh-lexical {command} failed: operational error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return EXIT_FAILURE
    finally:
        engine.dispose()

    print(report_text)
    return EXIT_OK


def _print_enqueue_summary(report: EnqueueReport) -> None:
    skipped = ",".join(f"{key}={report.skipped[key]}" for key in sorted(report.skipped)) or "none"
    print(
        f"refresh-lexical enqueue: done mode={report.mode} scanned={report.scanned} "
        f"eligible={report.eligible} enqueued={report.enqueued} "
        f"would_enqueue={report.would_enqueue} limit_reached={str(report.limit_reached).lower()} "
        f"skipped={skipped}",
        file=sys.stderr,
    )
