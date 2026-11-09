#!/usr/bin/env python3
"""Repository checks (MVP-032d): one migration head, OpenAPI snapshot, lock cleanliness, checksums.

Run it inside the locked environment (`make repo-checks` = `uv run --frozen python ...`), because
the OpenAPI check imports the application package. No database, Docker or network is used.

Sub-checks (each prints one line, failures print details):
  migration-head          ast-parse migrations/versions/*.py (never imported): unique revision IDs,
                          no missing parent, one root, no cycle, every revision reaches the head.
  migration-head/alembic  `alembic heads` (offline, reads no database) must report the same head.
                          Skipped when alembic is not importable in this interpreter.
  openapi                 create_app(Settings(_env_file=None)).openapi() rendered as JSON (sorted
                          keys, indent 2, trailing newline) must equal docs/openapi.json.
  lock/uv-lock-check      `uv lock --check`; uv.lock sha256 must be unchanged by it.
  lock/git-diff           `git diff --exit-code -- uv.lock` in a git work tree; else skipped.
  lock/images-lock        infra/images.lock.json uv_lock_sha256 == sha256(uv.lock); Dockerfile
                          PYTHON_IMAGE == images.lock.json python_base.reference.
  migrations-checksums    scripts/migration_checksums.py --check.

Usage:
  python scripts/repo_checks.py                 run every check (default, same as --check)
  python scripts/repo_checks.py --write-openapi regenerate docs/openapi.json, then review the diff

Exit codes: 0 no failures (skipped checks are printed and are NOT passes), 1 at least one failure,
2 usage error.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
VERSIONS_DIR = REPO / "migrations" / "versions"
ALEMBIC_INI = REPO / "alembic.ini"
OPENAPI_SNAPSHOT = REPO / "docs" / "openapi.json"
UV_LOCK = REPO / "uv.lock"
IMAGES_LOCK = REPO / "infra" / "images.lock.json"
DOCKERFILE = REPO / "Dockerfile"
MIGRATION_CHECKSUMS = REPO / "scripts" / "migration_checksums.py"
DIFF_MAX_LINES = 120
TOOL_OUTPUT_MAX_LINES = 20

Status = Literal["pass", "fail", "skipped"]


@dataclass
class CheckResult:
    name: str
    status: Status
    lines: list[str] = field(default_factory=list)

    def render(self) -> str:
        label = self.status.upper()
        summary = self.lines[0] if self.lines else ""
        out = [f"[{label}] {self.name}: {summary}"]
        out.extend(f"    {line}" for line in self.lines[1:])
        return "\n".join(out)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _truncate(lines: Sequence[str], limit: int) -> list[str]:
    if len(lines) <= limit:
        return list(lines)
    return [*lines[:limit], f"... truncated {len(lines) - limit} more lines"]


def _tail(text: str, limit: int = TOOL_OUTPUT_MAX_LINES) -> list[str]:
    return _truncate([line for line in text.splitlines() if line.strip()], limit)


# --------------------------------------------------------------------------- migration head


@dataclass(frozen=True)
class Revision:
    file: str
    revision: str
    parents: tuple[str, ...]


def _revision_literal(node: ast.expr, file: str, attr: str) -> str | None | tuple[str, ...]:
    if isinstance(node, ast.Constant) and node.value is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Tuple | ast.List) and all(
        isinstance(item, ast.Constant) and isinstance(item.value, str) for item in node.elts
    ):
        return tuple(str(item.value) for item in node.elts if isinstance(item, ast.Constant))
    raise ValueError(f"{file}: {attr} must be a string literal, None or a tuple of strings")


def parse_revision_file(path: Path) -> Revision:
    """Read revision/down_revision as literals from the module AST; the module is never executed."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: dict[str, str | None | tuple[str, ...]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
            found[target.id] = _revision_literal(value, path.name, target.id)
    if "revision" not in found or not isinstance(found["revision"], str):
        raise ValueError(f"{path.name}: no literal string `revision`")
    if "down_revision" not in found:
        raise ValueError(f"{path.name}: no `down_revision`")
    down = found["down_revision"]
    parents: tuple[str, ...]
    if down is None:
        parents = ()
    elif isinstance(down, str):
        parents = (down,)
    else:
        parents = down
    return Revision(file=path.name, revision=found["revision"], parents=parents)


def graph_problems(revs: Sequence[Revision]) -> tuple[list[str], list[str]]:
    """Return (problems, heads). Healthy means no problems and exactly one head."""
    problems: list[str] = []
    by_id: dict[str, Revision] = {}
    for rev in revs:
        if rev.revision in by_id:
            other = by_id[rev.revision].file
            problems.append(f"duplicate revision {rev.revision!r} in {other} and {rev.file}")
        else:
            by_id[rev.revision] = rev
    if not by_id:
        return ["no revisions found"], []
    for rev in by_id.values():
        for parent in rev.parents:
            if parent not in by_id:
                problems.append(f"{rev.file}: missing parent {parent!r}")
    if problems:
        return problems, []

    roots = sorted(r for r, rev in by_id.items() if not rev.parents)
    if len(roots) != 1:
        problems.append(f"expected a single root, found {len(roots)}: {roots}")

    remaining = {r: set(rev.parents) for r, rev in by_id.items()}
    while True:
        ready = [r for r, pending in remaining.items() if not pending]
        if not ready:
            break
        for r in ready:
            del remaining[r]
        for pending in remaining.values():
            pending.difference_update(ready)
    if remaining:
        problems.append(f"cycle among revisions: {sorted(remaining)}")

    children: dict[str, set[str]] = {r: set() for r in by_id}
    for rev in by_id.values():
        for parent in rev.parents:
            children[parent].add(rev.revision)
    heads = sorted(r for r, kids in children.items() if not kids)
    if len(heads) != 1:
        problems.append(f"expected exactly one head, found {len(heads)}: {heads}")

    for head in heads if len(heads) == 1 else []:
        reached: set[str] = set()
        stack = [head]
        while stack:
            current = stack.pop()
            if current in reached:
                continue
            reached.add(current)
            stack.extend(by_id[current].parents)
        unreached = sorted(set(by_id) - reached)
        if unreached:
            problems.append(f"revisions not connected to head {head!r}: {unreached}")
    return problems, heads


def check_migration_head(versions_dir: Path = VERSIONS_DIR) -> CheckResult:
    return _migration_head(versions_dir)[0]


def _migration_head(versions_dir: Path) -> tuple[CheckResult, str | None]:
    name = "migration-head"
    if not versions_dir.is_dir():
        return CheckResult(name, "fail", [f"versions directory missing: {versions_dir}"]), None
    files = sorted(p for p in versions_dir.glob("*.py") if p.name != "__init__.py")
    revs: list[Revision] = []
    errors: list[str] = []
    for path in files:
        try:
            revs.append(parse_revision_file(path))
        except (ValueError, SyntaxError, UnicodeDecodeError) as exc:
            errors.append(str(exc))
    if errors:
        return CheckResult(
            name, "fail", [f"cannot read {len(errors)} revision file(s)", *errors]
        ), None
    problems, heads = graph_problems(revs)
    if problems:
        return CheckResult(name, "fail", [f"{len(problems)} problem(s)", *problems]), None
    result = CheckResult(name, "pass", [f"{len(revs)} revisions, one root, one head {heads[0]}"])
    return result, heads[0]


def check_alembic_heads(expected_head: str | None, ini: Path = ALEMBIC_INI) -> CheckResult:
    name = "migration-head/alembic"
    if importlib.util.find_spec("alembic") is None:
        return CheckResult(name, "skipped", ["skipped: alembic is not importable here"])
    if expected_head is None:
        return CheckResult(name, "fail", ["no AST head to compare with"])
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), "heads"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CheckResult(name, "fail", [f"alembic heads could not run: {exc}"])
    if proc.returncode != 0:
        return CheckResult(
            name, "fail", [f"alembic heads exit={proc.returncode}", *_tail(proc.stderr)]
        )
    heads = re.findall(r"^(\S+)\s+\(head\)\s*$", proc.stdout, re.MULTILINE)
    if len(heads) != 1:
        return CheckResult(name, "fail", [f"alembic reports {len(heads)} heads: {heads}"])
    if heads[0] != expected_head:
        return CheckResult(
            name, "fail", [f"alembic head {heads[0]!r} differs from AST head {expected_head!r}"]
        )
    return CheckResult(name, "pass", [f"alembic head {heads[0]!r} matches the AST result"])


def migration_head_results(
    versions_dir: Path = VERSIONS_DIR, alembic: bool = True
) -> list[CheckResult]:
    result, head = _migration_head(versions_dir)
    results = [result]
    if alembic and versions_dir == VERSIONS_DIR:
        results.append(check_alembic_heads(head))
    return results


# --------------------------------------------------------------------------- OpenAPI


def generate_openapi() -> dict[str, Any]:
    """Build the app with defaults that ignore any .env file; no database or network is touched."""
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    from dkms.config import Settings
    from dkms.main import create_app

    spec: dict[str, Any] = create_app(Settings(_env_file=None)).openapi()
    return spec


def render_openapi(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_openapi(snapshot: Path = OPENAPI_SNAPSHOT) -> Path:
    snapshot.write_text(render_openapi(generate_openapi()), encoding="utf-8")
    return snapshot


def check_openapi(snapshot: Path = OPENAPI_SNAPSHOT) -> CheckResult:
    name = "openapi"
    try:
        rendered = render_openapi(generate_openapi())
    except Exception as exc:  # report generation failures as a check failure, not a crash
        return CheckResult(
            name, "fail", [f"OpenAPI generation failed: {type(exc).__name__}: {exc}"]
        )
    if not snapshot.exists():
        return CheckResult(
            name,
            "fail",
            [
                f"snapshot missing: {snapshot}",
                "create it with `python scripts/repo_checks.py --write-openapi` and review it",
            ],
        )
    expected = snapshot.read_text(encoding="utf-8")
    if expected == rendered:
        return CheckResult(name, "pass", [f"generated OpenAPI matches {snapshot.name}"])
    diff = difflib.unified_diff(
        expected.splitlines(),
        rendered.splitlines(),
        fromfile=f"{snapshot.name} (committed)",
        tofile="generated from create_app",
        lineterm="",
    )
    return CheckResult(
        name,
        "fail",
        [
            f"generated OpenAPI differs from {snapshot.name}",
            *_truncate(list(diff), DIFF_MAX_LINES),
            "if the API change is intended, run `python scripts/repo_checks.py --write-openapi`,",
            "review the diff in docs/openapi.json, and commit it with the code change",
        ],
    )


# --------------------------------------------------------------------------- lock


def _is_git_work_tree(repo: Path) -> bool | None:
    """True/False, or None when git itself cannot be run."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def check_lock(
    repo: Path = REPO,
    uv_lock: Path = UV_LOCK,
    images_lock: Path = IMAGES_LOCK,
    dockerfile: Path = DOCKERFILE,
    run_uv: bool = True,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    if run_uv:
        uv = shutil.which("uv")
        if uv is None:
            results.append(CheckResult("lock/uv-lock-check", "fail", ["uv not found on PATH"]))
        else:
            before = _sha256(uv_lock)
            proc = subprocess.run(
                [uv, "lock", "--check"], cwd=repo, capture_output=True, text=True, check=False
            )
            after = _sha256(uv_lock)
            if proc.returncode != 0:
                results.append(
                    CheckResult(
                        "lock/uv-lock-check",
                        "fail",
                        [
                            f"uv lock --check exit={proc.returncode}",
                            *_tail(proc.stdout + proc.stderr),
                        ],
                    )
                )
            else:
                results.append(CheckResult("lock/uv-lock-check", "pass", ["uv lock --check ok"]))
            if before == after:
                results.append(
                    CheckResult(
                        "lock/uv-lock-sha256", "pass", [f"uv.lock sha256 unchanged {after}"]
                    )
                )
            else:
                results.append(
                    CheckResult(
                        "lock/uv-lock-sha256",
                        "fail",
                        [f"uv.lock changed during `uv lock --check`: {before} -> {after}"],
                    )
                )

    git_state = _is_git_work_tree(repo)
    if git_state is None:
        results.append(CheckResult("lock/git-diff", "skipped", ["skipped: git is not available"]))
    elif not git_state:
        results.append(CheckResult("lock/git-diff", "skipped", ["skipped: not a git work tree"]))
    else:
        rel = uv_lock.relative_to(repo).as_posix() if uv_lock.is_relative_to(repo) else str(uv_lock)
        proc = subprocess.run(
            ["git", "-C", str(repo), "diff", "--exit-code", "--", rel],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            results.append(CheckResult("lock/git-diff", "pass", [f"no diff in {rel}"]))
        else:
            results.append(
                CheckResult(
                    "lock/git-diff",
                    "fail",
                    [f"{rel} has uncommitted changes", *_tail(proc.stdout)],
                )
            )

    results.append(_check_images_lock(uv_lock, images_lock, dockerfile))
    return results


def _check_images_lock(uv_lock: Path, images_lock: Path, dockerfile: Path) -> CheckResult:
    name = "lock/images-lock"
    try:
        data = json.loads(images_lock.read_text(encoding="utf-8"))
        recorded_uv = data["uv_lock_sha256"]
        recorded_ref = data["images"]["python_base"]["reference"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return CheckResult(
            name, "fail", [f"cannot read {images_lock}: {type(exc).__name__}: {exc}"]
        )
    problems: list[str] = []
    actual_uv = _sha256(uv_lock)
    if recorded_uv != actual_uv:
        problems.append(
            f"uv_lock_sha256 in {images_lock.name} is {recorded_uv}, uv.lock is {actual_uv}"
        )
    try:
        text = dockerfile.read_text(encoding="utf-8")
    except OSError as exc:
        return CheckResult(name, "fail", [f"cannot read {dockerfile}: {exc}"])
    match = re.search(r"^ARG\s+PYTHON_IMAGE=(\S+)\s*$", text, re.MULTILINE)
    if match is None:
        problems.append("Dockerfile has no `ARG PYTHON_IMAGE=` line")
    elif match.group(1) != recorded_ref:
        problems.append(
            f"Dockerfile PYTHON_IMAGE {match.group(1)} differs from "
            f"python_base.reference {recorded_ref}"
        )
    if problems:
        return CheckResult(name, "fail", problems)
    return CheckResult(
        name, "pass", ["uv.lock sha256 and Dockerfile base digest match images.lock.json"]
    )


# --------------------------------------------------------------------------- checksums


def check_migration_checksums() -> CheckResult:
    name = "migrations-checksums"
    proc = subprocess.run(
        [sys.executable, str(MIGRATION_CHECKSUMS), "--check"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    output = _tail(proc.stdout + proc.stderr)
    if proc.returncode == 0:
        return CheckResult(name, "pass", output or ["ok"])
    return CheckResult(name, "fail", [f"exit={proc.returncode}", *output])


# --------------------------------------------------------------------------- driver


def run_checks() -> list[CheckResult]:
    results: list[CheckResult] = []
    results.extend(migration_head_results())
    results.append(check_openapi())
    results.extend(check_lock())
    results.append(check_migration_checksums())
    return results


def summarize(results: Iterable[CheckResult]) -> tuple[list[str], list[str]]:
    failed = [r.name for r in results if r.status == "fail"]
    skipped = [r.name for r in results if r.status == "skipped"]
    return failed, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="run every repository check (default)")
    parser.add_argument(
        "--write-openapi",
        action="store_true",
        help="regenerate docs/openapi.json from create_app and exit (review the diff)",
    )
    args = parser.parse_args(argv)
    if args.check and args.write_openapi:
        parser.error("--check and --write-openapi are mutually exclusive")

    if args.write_openapi:
        try:
            path = write_openapi()
        except Exception as exc:
            print(f"repo checks: could not write OpenAPI snapshot: {type(exc).__name__}: {exc}")
            return 1
        print(f"wrote {path}; review the diff before committing")
        return 0

    results = run_checks()
    for result in results:
        print(result.render())
    failed, skipped = summarize(results)
    if failed:
        print(f"repo checks: FAILED ({len(failed)}): {', '.join(failed)}")
        return 1
    if skipped:
        print(
            f"repo checks: no failures; {len(skipped)} skipped (skipped is not a pass): "
            f"{', '.join(skipped)}"
        )
        return 0
    print(f"repo checks: all {len(results)} passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
