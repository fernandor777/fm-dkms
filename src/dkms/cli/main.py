"""Command line entry point: `python -m dkms.cli` (MVP-008 profile seeding only).

Commands:
  seed-profile --tenant-id T [--model-revision R]
      Requires DKMS_MIGRATION_DATABASE_URL (migrator DSN, postgresql+psycopg://). The runtime DSN
      is never read. Without --model-revision the revision is Settings.embedding_model_revision.
  models fetch|verify [--manifest PATH] [--dest DIR]
      Pinned model artifacts (MVP-020a). Only `fetch` uses the network; see dkms.cli.artifacts.
  reconcile uploads|generations [--apply] [--grace-hours N] [--limit N] [--page-size N]
      Orphan sweep (MVP-029d). Runtime DSN and object store; dry run unless --apply; see
      dkms.cli.reconcile. Uses DKMS_DATABASE_URL, never the migrator DSN.
  refresh-lexical enqueue [--apply] [--limit N] [--tenant-id T] [--retry-dead] [--page-size N]
  refresh-lexical status
      REFRESH_LEXICAL backfill (S11-014e4). Runtime DSN; dry run unless --apply; see
      dkms.cli.refresh_lexical and docs/runbooks/refresh-lexical-backfill.md.
  purge-plan --tenant-id T --document-id UUID
      Read-only purge plan for one document (S11-016d). No apply mode; runtime DSN; see
      dkms.cli.purge_plan and docs/runbooks/purge-plan.md.
Exit codes: 0 success or no-op, 1 conflict, database, verification or download error,
2 usage or configuration error. For `reconcile`: 1 also when the report has row errors. For
`purge-plan`: 1 also when the document is not found in the tenant.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from dkms.cli.artifacts import add_models_parser, run_models_command
from dkms.cli.models import ProfileConflictError, seed_profile
from dkms.cli.purge_plan import add_purge_plan_parser, run_purge_plan_command
from dkms.cli.reconcile import add_reconcile_parser, run_reconcile_command
from dkms.cli.refresh_lexical import add_refresh_lexical_parser, run_refresh_lexical_command
from dkms.config import Settings
from dkms.domain import ValidationError

MIGRATION_URL_ENV = "DKMS_MIGRATION_DATABASE_URL"
REQUIRED_DRIVER_PREFIX = "postgresql+psycopg://"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dkms.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    add_models_parser(commands)
    add_reconcile_parser(commands)
    add_refresh_lexical_parser(commands)
    add_purge_plan_parser(commands)
    seed = commands.add_parser(
        "seed-profile", help="insert the initial embedding profile for one tenant (idempotent)"
    )
    seed.add_argument("--tenant-id", required=True, help="opaque tenant identifier")
    seed.add_argument(
        "--model-revision",
        default=None,
        help="model revision (default: DKMS_EMBEDDING_MODEL_REVISION from Settings)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "models":
        return run_models_command(args)
    if args.command == "reconcile":
        return run_reconcile_command(args)
    if args.command == "refresh-lexical":
        return run_refresh_lexical_command(args)
    if args.command == "purge-plan":
        return run_purge_plan_command(args)
    url = os.environ.get(MIGRATION_URL_ENV, "").strip()
    if not url.startswith(REQUIRED_DRIVER_PREFIX):
        print(
            f"error: {MIGRATION_URL_ENV} must be set to the migrator DSN with the "
            f"{REQUIRED_DRIVER_PREFIX} driver prefix",
            file=sys.stderr,
        )
        return 2
    try:
        revision = args.model_revision or Settings().embedding_model_revision
    except ValueError as exc:
        print(f"error: invalid configuration: {exc}", file=sys.stderr)
        return 2

    engine = create_engine(url, poolclass=NullPool)
    try:
        action, profile_id = seed_profile(engine, args.tenant_id, revision)
    except (ValidationError, ProfileConflictError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1 if isinstance(exc, ProfileConflictError) else 2
    except SQLAlchemyError as exc:
        print(f"error: database operation failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(f"seed-profile: {action.value} tenant={args.tenant_id} profile_id={profile_id}")
    return 0
