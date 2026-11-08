"""`python -m dkms.cli reconcile uploads|generations` (MVP-029d). Operator sweep, not user-facing.

  reconcile uploads     [--apply] [--grace-hours N] [--limit N] [--page-size N]
  reconcile generations [--apply] [--grace-hours N] [--limit N] [--page-size N]

Default is a dry run: nothing changes unless ``--apply`` is given. ``--grace-hours`` (default 24,
greater than 0, at most 87600) sets how long a lease or a BUILDING/FAILED generation must have
been expired or old before it is a candidate. ``--limit`` bounds the candidates scanned per phase
(each sweep has two phases, so a run scans at most ``2 * limit`` rows). ``--page-size`` (1..1000,
default 100) bounds each keyset page.

The sweep runs as the runtime role (``DKMS_DATABASE_URL``): it updates ``upload_operations`` and
``index_generations``/``extractions`` status and inserts audit rows, all of which the runtime role
is granted. The migrator DSN is never read. Objects are reached through the same
``build_object_store`` factory the worker uses.

Output: the JSON report (``schema_version`` 1, see docs/contracts.md) on stdout and nothing else.
Progress, logs and errors go to stderr. Secrets, DSNs and object keys are never printed.

Exit codes: 0 sweep finished with no row errors (a dry run included), 1 operational failure
(database or storage unavailable, or any row error; the report is still printed for row errors),
2 usage or configuration error (argparse usage errors also exit 2).
"""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final

from pydantic import ValidationError

from dkms.adapters.db.session import DatabaseNotConfiguredError, build_engine, build_sessionmaker
from dkms.application.reconcile_service import (
    GenerationReconciler,
    SweepReport,
    UploadReconciler,
)
from dkms.config import Settings
from dkms.telemetry.logging import configure_logging
from dkms.worker.wiring import WiringError, build_object_store

EXIT_OK: Final = 0
EXIT_FAILURE: Final = 1
EXIT_USAGE: Final = 2

DEFAULT_GRACE_HOURS: Final = 24.0
MAX_GRACE_HOURS: Final = 87_600.0  # ten years; keeps timedelta arithmetic far from overflow
DEFAULT_PAGE_SIZE: Final = 100
MAX_PAGE_SIZE: Final = 1000


@dataclass(frozen=True)
class _Sweep:
    reconciler_class: type[UploadReconciler] | type[GenerationReconciler]
    method: str


# Injection point for tests: the sweep kind selects the reconciler class and its method.
SWEEPS: Final[Mapping[str, _Sweep]] = {
    "uploads": _Sweep(UploadReconciler, "sweep_uploads"),
    "generations": _Sweep(GenerationReconciler, "sweep_generations"),
}


def _grace_hours(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of hours") from None
    if not math.isfinite(value) or not 0 < value <= MAX_GRACE_HOURS:
        raise argparse.ArgumentTypeError(f"must be greater than 0 and at most {MAX_GRACE_HOURS:g}")
    return value


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _page_size(raw: str) -> int:
    value = _positive_int(raw)
    if value > MAX_PAGE_SIZE:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_PAGE_SIZE}")
    return value


def add_reconcile_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    reconcile = commands.add_parser(
        "reconcile",
        help="sweep abandoned uploads or failed generation outputs (dry run unless --apply)",
    )
    kinds = reconcile.add_subparsers(dest="reconcile_command", required=True)
    for name, help_text in (
        ("uploads", "abandon expired upload reservations and delete orphan originals"),
        ("generations", "fail stale BUILDING and delete FAILED generation outputs"),
    ):
        sub = kinds.add_parser(name, help=help_text)
        sub.add_argument(
            "--apply",
            action="store_true",
            help="perform the actions (default: dry run, nothing changes)",
        )
        sub.add_argument(
            "--grace-hours",
            type=_grace_hours,
            default=DEFAULT_GRACE_HOURS,
            help=(
                "hours of expiry or age before a candidate qualifies "
                f"(default {DEFAULT_GRACE_HOURS:g})"
            ),
        )
        sub.add_argument(
            "--limit",
            type=_positive_int,
            default=None,
            help=(
                "maximum number of candidates to scan per phase, so at most 2x per run "
                "(default: unlimited)"
            ),
        )
        sub.add_argument(
            "--page-size",
            type=_page_size,
            default=DEFAULT_PAGE_SIZE,
            help=f"candidates per database page, 1..{MAX_PAGE_SIZE} (default {DEFAULT_PAGE_SIZE})",
        )


def _describe_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(item) for item in error["loc"]) or "settings"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def run_reconcile_command(
    args: argparse.Namespace,
    *,
    settings_loader: Callable[[], Settings] = Settings,
    engine_factory: Callable[[Settings], Any] = build_engine,
    store_factory: Callable[[Settings], Any] = build_object_store,
    sweeps: Mapping[str, _Sweep] = SWEEPS,
) -> int:
    """Run one sweep. The keyword arguments replace collaborators in tests; the CLI passes none."""
    configure_logging(level="INFO", json=True)
    kind = args.reconcile_command
    mode = "apply" if args.apply else "dry-run"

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
        store = store_factory(settings)
    except WiringError as exc:
        engine.dispose()
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    print(
        f"reconcile {kind}: starting mode={mode} grace_hours={args.grace_hours:g}", file=sys.stderr
    )
    sweep = sweeps[kind]
    try:
        reconciler = sweep.reconciler_class(
            build_sessionmaker(engine),
            store,
            grace=timedelta(hours=args.grace_hours),
            page_size=args.page_size,
            limit=args.limit,
        )
        report: SweepReport = getattr(reconciler, sweep.method)(apply=args.apply)
    except Exception as exc:
        # Only the exception class is reported: messages may carry DSNs, keys or SQL text.
        print(
            f"error: reconcile {kind} failed: operational error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return EXIT_FAILURE
    finally:
        engine.dispose()

    print(report.to_json())
    counts = report.counts
    print(
        f"reconcile {kind}: done mode={mode} scanned={counts.scanned} eligible={counts.eligible} "
        f"applied={counts.applied} errors={counts.errors}",
        file=sys.stderr,
    )
    if counts.errors:
        print(
            f"error: reconcile {kind} finished with {counts.errors} row error(s); "
            "see actions with result 'error' or 'audit_failed'",
            file=sys.stderr,
        )
        return EXIT_FAILURE
    return EXIT_OK
