"""`python -m dkms.cli purge-plan --tenant-id T --document-id UUID` (S11-016d). Read-only dry run.

The command lists every place that holds data of one document (database rows and object keys,
with the object listing under both roots) and the purge verdict each place receives. It deletes,
redacts and writes nothing: there is no ``--apply`` flag, and the database work runs in a READ
ONLY transaction. The design is docs/runbooks/purge-plan.md; the report is docs/contracts.md,
section "Purge plan (S11-016d)".

``--tenant-id`` is required and is checked in the same query as the document ID. A document ID
alone is never trusted: a document that does not exist in that tenant gives exit 1 with a generic
message and no plan, whether it exists in another tenant or nowhere.

The command runs as the runtime role (``DKMS_DATABASE_URL``). The migrator DSN is never read. The
object store is the one the worker uses (``build_object_store``).

Output: the JSON report (``schema_version`` 1) on stdout and nothing else. Progress, counts and
errors go to stderr. Secrets, DSNs and SQL text are never printed.

Exit codes: 0 plan produced (also when the document is under legal hold: the hold is reported,
not an error), 1 operational failure (database or storage unavailable, a query failed; no plan is
printed) or the document is not found in the tenant, 2 usage or configuration error (argparse
usage errors also exit 2).
"""

from __future__ import annotations

import argparse
import re
import sys
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Final

from pydantic import ValidationError

from dkms.adapters.db.repositories.purge_plan import DocumentNotFoundError
from dkms.adapters.db.session import DatabaseNotConfiguredError, build_engine, build_sessionmaker
from dkms.application.purge_plan import PurgePlanService, report_json
from dkms.config import Settings
from dkms.telemetry.logging import configure_logging
from dkms.worker.wiring import WiringError, build_object_store

EXIT_OK: Final = 0
EXIT_FAILURE: Final = 1
EXIT_USAGE: Final = 2

MAX_TENANT_ID_CHARS: Final = 128  # the same bound as ck_*_tenant_id_format and refresh-lexical
_CONTROL_CHARS: Final = re.compile(r"[\x01-\x1f\x7f]")
NOT_FOUND_MESSAGE: Final = "error: document not found in this tenant"


def _tenant_id(raw: str) -> str:
    if not 1 <= len(raw) <= MAX_TENANT_ID_CHARS or _CONTROL_CHARS.search(raw):
        raise argparse.ArgumentTypeError(
            f"must be 1 to {MAX_TENANT_ID_CHARS} characters with no control characters"
        )
    return raw


def _document_id(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a UUID") from None


def add_purge_plan_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    plan = commands.add_parser(
        "purge-plan",
        help="read-only plan of every artifact of one document and its purge verdict",
    )
    plan.add_argument(
        "--tenant-id",
        type=_tenant_id,
        required=True,
        help="opaque tenant identifier the document belongs to (required)",
    )
    plan.add_argument(
        "--document-id",
        type=_document_id,
        required=True,
        help="document UUID inside that tenant (required)",
    )


def _describe_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_input=False, include_url=False):
        location = ".".join(str(item) for item in error["loc"]) or "settings"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def run_purge_plan_command(
    args: argparse.Namespace,
    *,
    settings_loader: Callable[[], Settings] = Settings,
    engine_factory: Callable[[Settings], Any] = build_engine,
    store_factory: Callable[[Settings], Any] = build_object_store,
    service_factory: Callable[[Any, Any], Any] = PurgePlanService,
) -> int:
    """Build and print the plan. The keyword arguments replace collaborators in tests."""
    configure_logging(level="INFO", json=True)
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

    print("purge-plan: starting mode=dry-run", file=sys.stderr)
    try:
        service = service_factory(build_sessionmaker(engine), store)
        report: Mapping[str, Any] = service.plan(args.tenant_id, args.document_id)
    except DocumentNotFoundError:
        # Generic on purpose: the same text whether the document is in another tenant or nowhere.
        print(NOT_FOUND_MESSAGE, file=sys.stderr)
        return EXIT_FAILURE
    except Exception as exc:
        # Only the exception class is reported: messages may carry DSNs, keys or SQL text.
        print(
            f"error: purge-plan failed: operational error ({type(exc).__name__})",
            file=sys.stderr,
        )
        return EXIT_FAILURE
    finally:
        engine.dispose()

    _print_summary(report)
    print(report_json(report), end="")
    return EXIT_OK


def _print_summary(report: Mapping[str, Any]) -> None:
    summary = report["summary"]
    print(
        f"purge-plan: done mode=dry-run objects_found={summary['objects_found']} "
        f"objects_missing={summary['objects_missing']} orphans={summary['orphans']} "
        f"noncurrent_versions={summary['noncurrent_versions']} "
        f"delete_markers={summary['delete_markers']} "
        f"versions={summary['versions_status'].replace(' ', '_')}",
        file=sys.stderr,
    )
    if report["blocked_by_legal_hold"]:
        print(
            "purge-plan: WARNING the document is under legal hold; a purge would be refused",
            file=sys.stderr,
        )
