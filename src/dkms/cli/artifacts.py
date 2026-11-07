"""`python -m dkms.cli models {fetch,verify}` (MVP-020a). Local artifact handling only.

  models fetch  [--manifest PATH] [--dest DIR]   network: downloads missing/mismatching files
  models verify [--manifest PATH] [--dest DIR]   offline: presence, size and SHA-256 only

Defaults: manifest `models/manifest.json`; dest `<DKMS_MODELS_DIR>/<model>/<revision>`.
Exit codes: 0 ok, 1 verification or download failure, 2 usage, configuration or manifest error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Final

from dkms.config import Settings
from dkms.model_artifacts.fetch import FetchedFile, FetchError, fetch_model
from dkms.model_artifacts.manifest import (
    ManifestError,
    ModelManifest,
    default_model_dir,
    load_manifest,
    verify_model_dir,
)

DEFAULT_MANIFEST: Final = Path("models/manifest.json")
EXIT_OK: Final = 0
EXIT_FAILURE: Final = 1
EXIT_USAGE: Final = 2


def add_models_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    models = commands.add_parser("models", help="pinned model artifacts (MVP-020a)")
    actions = models.add_subparsers(dest="models_command", required=True)
    for name, help_text in (
        ("fetch", "download and verify missing or mismatching files (network)"),
        ("verify", "verify local files offline; never downloads"),
    ):
        sub = actions.add_parser(name, help=help_text)
        sub.add_argument(
            "--manifest",
            type=Path,
            default=DEFAULT_MANIFEST,
            help="manifest path (default: models/manifest.json)",
        )
        sub.add_argument(
            "--dest",
            type=Path,
            default=None,
            help="model directory (default: DKMS_MODELS_DIR/<model>/<revision>)",
        )


def run_models_command(args: argparse.Namespace) -> int:
    try:
        manifest = load_manifest(args.manifest)
    except ManifestError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    try:
        dest = args.dest if args.dest is not None else _default_dest(manifest)
    except ValueError as exc:
        print(f"error: invalid configuration: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if dest.exists() and not dest.is_dir():
        print(f"error: destination is not a directory: {dest}", file=sys.stderr)
        return EXIT_USAGE
    if args.models_command == "verify":
        return _verify(manifest, dest)
    return _fetch(manifest, dest)


def _default_dest(manifest: ModelManifest) -> Path:
    return default_model_dir(Settings().models_dir, manifest)


def _verify(manifest: ModelManifest, dest: Path) -> int:
    result = verify_model_dir(manifest, dest)
    for problem in result.problems:
        print(f"models verify: FAILED {problem.path}: {problem.kind.value} ({problem.detail})")
    if not result.ok:
        print(
            f"models verify: {len(result.problems)} of {result.files_checked} files failed "
            f"dest={dest}",
            file=sys.stderr,
        )
        return EXIT_FAILURE
    print(f"models verify: ok ({result.files_checked} files) dest={dest}")
    return EXIT_OK


def _fetch(manifest: ModelManifest, dest: Path) -> int:
    def report(item: FetchedFile) -> None:
        detail = "already verified, skipped" if item.status == "verified" else "downloaded"
        print(f"models fetch: {item.path} {detail} ({item.size_bytes} bytes)")

    try:
        results = fetch_model(manifest, dest, on_status=report)
    except FetchError as exc:
        print(f"models fetch: FAILED: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    downloaded = sum(1 for item in results if item.status == "downloaded")
    print(
        f"models fetch: ok ({downloaded} downloaded, {len(results) - downloaded} already "
        f"verified) dest={dest}"
    )
    return EXIT_OK
