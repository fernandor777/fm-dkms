#!/usr/bin/env python3
"""Run a chosen set of project checks and write a Markdown report (stdlib only).

Each check is an existing make target or script. Unlike ``make verify`` (the fixed release gate),
checks can be switched on and off and a failure does not stop the others. Every known check is
listed in the report as PASS, FAIL or NOT RUN, so a check that was not selected, or whose image
build failed, never reads as passed.

Exit codes: 0 every selected check passed, 1 a selected check did not pass, 2 bad arguments,
130 interrupted.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PASS, FAIL, NOT_RUN = "PASS", "FAIL", "NOT RUN"


@dataclass(frozen=True)
class Check:
    name: str
    command: tuple[str, ...]
    description: str
    default: bool = True
    needs: tuple[str, ...] = ()  # image builds (make targets) the command does not do itself


CHECKS: tuple[Check, ...] = (
    Check("ci-local", ("make", "ci-local"), "lint, types, unit tests, repository checks"),
    Check("integration", ("make", "test-integration"), "database and services"),
    Check("e2e", ("make", "test-e2e"), "API and worker as processes"),
    Check("gateway", ("make", "test-gateway"), "trusted ingress proxy"),
    Check("ml-integration", ("make", "test-ml-integration"), "real model, index and reindex"),
    Check(
        "container-smoke",
        ("make", "container-smoke"),
        "image contents and hardening",
        needs=("build", "build-ml"),
    ),
    Check("stack-ml", ("make", "test-stack-ml"), "semantic search on a full stack"),
    Check("ml", ("make", "test-ml"), "real OCR and retrieval thresholds"),
    Check("s3-provider", ("make", "test-s3-provider"), "second S3 server", default=False),
    Check(
        "lock-images",
        ("python3", "scripts/lock_images.py"),
        "rewrites infra/images.lock.json",
        default=False,
        needs=("build", "build-ml"),
    ),
)

# Listed in every report: nothing here runs them.
MANUAL = ("two embedder replicas", "load test on the target hardware")


@dataclass
class Result:
    name: str
    status: str
    detail: str = ""
    seconds: float | None = None
    log: str = ""


Runner = Callable[[Sequence[str], Path], int]


def select(only: Sequence[str], with_: Sequence[str], without: Sequence[str]) -> list[Check]:
    """The checks to run, in catalogue order. Raises ``ValueError`` on an unknown name."""
    known = {check.name for check in CHECKS}
    unknown = sorted({*only, *with_, *without} - known)
    if unknown:
        raise ValueError(f"unknown check: {', '.join(unknown)}")
    wanted = set(only) if only else {c.name for c in CHECKS if c.default}
    wanted |= set(with_)
    wanted -= set(without)
    return [c for c in CHECKS if c.name in wanted]


def run_command(command: Sequence[str], log: Path) -> int:
    env = dict(os.environ)
    # Parallel Compose builds of the same stages fail on some hosts.
    env.setdefault("COMPOSE_PARALLEL_LIMIT", "1")
    env.setdefault("COMPOSE_BAKE", "false")
    with log.open("wb") as out:
        return subprocess.run(command, cwd=REPO, env=env, stdout=out, stderr=out).returncode


def git_state() -> tuple[str, str]:
    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else "unknown"

    status = git("status", "--porcelain")
    return git("rev-parse", "--short", "HEAD"), "clean" if not status else "has changes"


def render(results: Sequence[Result], *, commit: str, tree: str, started: str) -> str:
    counts = {s: sum(r.status == s for r in results) for s in (PASS, FAIL, NOT_RUN)}
    lines = [
        "# Check run",
        "",
        f"- Started (UTC): {started}",
        f"- Commit: `{commit}`, working tree: {tree}",
        f"- {counts[PASS]} passed, {counts[FAIL]} failed, {counts[NOT_RUN]} not run",
        "",
        "| Check | Result | Seconds | Note | Log |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        seconds = "" if r.seconds is None else f"{r.seconds:.0f}"
        log = f"`{r.log}`" if r.log else ""
        lines.append(f"| {r.name} | {r.status} | {seconds} | {r.detail} | {log} |")
    return "\n".join(lines) + "\n"


def run(
    selected: Sequence[Check],
    out_dir: Path,
    *,
    runner: Runner = run_command,
    fail_fast: bool = False,
    git: Callable[[], tuple[str, str]] = git_state,
) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    commit, tree = git()
    started = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    names = {c.name for c in selected}
    results = {
        c.name: Result(c.name, NOT_RUN, "pending" if c.name in names else "not selected")
        for c in CHECKS
    }
    manual = [Result(name, NOT_RUN, "manual") for name in MANUAL]
    report = out_dir / "report.md"

    def write() -> None:
        rows = [*results.values(), *manual]
        report.write_text(render(rows, commit=commit, tree=tree, started=started), "utf-8")

    def step(name: str, command: Sequence[str]) -> tuple[int, float, str]:
        log = out_dir / f"{name}.log"
        print(f"run_checks: {name}: {' '.join(command)}", flush=True)
        begin = time.monotonic()
        code = runner(command, log)
        return code, time.monotonic() - begin, str(log)

    built: dict[str, bool] = {}
    stopped = ""
    write()
    try:
        for check in selected:
            result = results[check.name]
            if stopped:
                result.detail = stopped
                continue
            for target in check.needs:
                if target not in built:
                    code, _, _ = step(target, ("make", target))
                    built[target] = code == 0
            broken = [t for t in check.needs if not built[t]]
            if broken:
                result.detail = f"`make {broken[0]}` failed"
            else:
                code, result.seconds, result.log = step(check.name, check.command)
                result.status = PASS if code == 0 else FAIL
                result.detail = "" if code == 0 else f"exit {code}"
            if fail_fast and result.status != PASS:
                stopped = f"stopped after {check.name}"
            write()
    except KeyboardInterrupt:
        for check in selected:
            if results[check.name].detail == "pending":
                results[check.name].detail = "interrupted"
        write()
        print(f"run_checks: interrupted; report: {report}", file=sys.stderr)
        return 130
    write()
    print(report.read_text("utf-8"))
    print(f"run_checks: report: {report}")
    return 0 if all(results[c.name].status == PASS for c in selected) else 1


def _names(value: str) -> list[str]:
    return [name.strip() for name in value.split(",") if name.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--only", type=_names, default=[], help="run just these (comma separated)")
    parser.add_argument("--with", dest="with_", type=_names, default=[], help="add checks")
    parser.add_argument("--without", type=_names, default=[], help="drop checks")
    parser.add_argument("--fail-fast", action="store_true", help="stop at the first failure")
    parser.add_argument("--list", action="store_true", help="show the checks and exit")
    parser.add_argument("--out", type=Path, help="directory for the report and logs")
    args = parser.parse_args(argv)
    if args.list:
        for check in CHECKS:
            default = "on " if check.default else "off"
            print(f"{check.name:16} {default} {check.description}")
        return 0
    try:
        selected = select(args.only, args.with_, args.without)
    except ValueError as exc:
        parser.error(str(exc))
    if not selected:
        parser.error("no check selected")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return run(selected, args.out or REPO / ".ci-logs" / f"checks-{stamp}")


if __name__ == "__main__":
    sys.exit(main())
