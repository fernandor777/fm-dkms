"""Generate or verify SHA-256 checksums of Alembic revisions and their SQL (plan 4.2, MVP-006).

Covers every file in migrations/versions/*.py and migrations/sql/*.sql, recorded in
migrations/checksums.json. Released revisions are immutable.

  --write                       record NEW files only. Refuses (exit 1) to change the digest of any
                                already-recorded file, and refuses if a recorded file is missing.
  --write --rebless-unreleased REV
                                like --write, but may also re-record the files of revision REV
                                (versions/REV.py and sql/REV.sql). Use only for a revision that has
                                never been released; the revision name must be given explicitly.
  --check                       verify every recorded digest; fail on changed, missing, or
                                unrecorded files (used by `make check`).

Each file is hashed once per run. Exit 0 on success, 1 on a refused change or failed check,
2 on usage errors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = REPO_ROOT / "migrations"
CHECKSUMS_FILE = "checksums.json"
PATTERNS = ("versions/*.py", "sql/*.sql")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def current_checksums(migrations_dir: Path = MIGRATIONS_DIR) -> dict[str, str]:
    """Relative path (under migrations/) -> SHA-256, computed once per file."""
    found: dict[str, str] = {}
    for pattern in PATTERNS:
        for path in sorted(migrations_dir.glob(pattern)):
            if path.is_file() and path.name != "__init__.py":
                found[path.relative_to(migrations_dir).as_posix()] = _sha256(path)
    return found


def load_recorded(checksums_path: Path) -> dict[str, str]:
    data = json.loads(checksums_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise ValueError(f"{checksums_path} must map strings to strings")
    return data


def write(migrations_dir: Path = MIGRATIONS_DIR, rebless: str | None = None) -> int:
    checksums_path = migrations_dir / CHECKSUMS_FILE
    recorded = load_recorded(checksums_path) if checksums_path.exists() else {}
    actual = current_checksums(migrations_dir)

    allowed: set[str] = set()
    if rebless is not None:
        allowed = {f"versions/{rebless}.py", f"sql/{rebless}.sql"}
        if not allowed & actual.keys():
            print(f"migration checksums: no files found for revision {rebless!r}", file=sys.stderr)
            return 2

    missing = sorted(set(recorded) - set(actual))
    if missing:
        for name in missing:
            print(
                f"migration checksums: refusing, recorded file is missing: {name}", file=sys.stderr
            )
        return 1

    changed = sorted(n for n in recorded if actual.get(n, recorded[n]) != recorded[n])
    refused = [n for n in changed if n not in allowed]
    if refused:
        for name in refused:
            print(
                "migration checksums: refusing to change the recorded digest of "
                f"{name} (released files are immutable; --rebless-unreleased REV only "
                "applies to an unreleased revision)",
                file=sys.stderr,
            )
        return 1

    added = sorted(set(actual) - set(recorded))
    result = dict(recorded)
    for name in [*changed, *added]:
        result[name] = actual[name]
    if changed or added:
        checksums_path.write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(
        f"migration checksums: {len(added)} added, {len(changed)} re-recorded, "
        f"{len(result)} entries in {checksums_path}"
    )
    return 0


def check(migrations_dir: Path = MIGRATIONS_DIR) -> int:
    checksums_path = migrations_dir / CHECKSUMS_FILE
    if not checksums_path.exists():
        print(f"migration checksums: {checksums_path} is missing; run --write", file=sys.stderr)
        return 1
    recorded = load_recorded(checksums_path)
    actual = current_checksums(migrations_dir)
    problems: list[str] = []
    for name, digest in sorted(recorded.items()):
        if name not in actual:
            problems.append(f"recorded file missing: {name}")
        elif actual[name] != digest:
            problems.append(f"checksum mismatch (released file changed): {name}")
    for name in sorted(set(actual) - set(recorded)):
        problems.append(f"unrecorded migration file (record it with --write after review): {name}")
    if problems:
        for problem in problems:
            print(f"migration checksums: {problem}", file=sys.stderr)
        return 1
    print(f"migration checksums: ok ({len(recorded)} entries)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true", help="record new files (add-only)")
    group.add_argument("--check", action="store_true", help="verify recorded checksums")
    parser.add_argument(
        "--rebless-unreleased",
        metavar="REV",
        default=None,
        help="with --write: also re-record files of this unreleased revision",
    )
    args = parser.parse_args(argv)
    if args.rebless_unreleased and not args.write:
        parser.error("--rebless-unreleased is only valid with --write")
    if args.write:
        return write(rebless=args.rebless_unreleased)
    return check()


if __name__ == "__main__":
    raise SystemExit(main())
