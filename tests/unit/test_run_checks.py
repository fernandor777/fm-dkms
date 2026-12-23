"""Unit tests for scripts/run_checks.py. Nothing is executed: the command runner is injected."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_checks", REPO / "scripts" / "run_checks.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rc = _load_script()


class Runner:
    def __init__(self, failing: tuple[str, ...] = ()) -> None:
        self.calls: list[str] = []
        self._failing = failing

    def __call__(self, command: Sequence[str], log: Path) -> int:
        self.calls.append(command[-1])
        return 1 if command[-1] in self._failing else 0


def _run(tmp_path: Path, names: list[str], runner: Runner, **kwargs: bool) -> tuple[int, str]:
    code = rc.run(
        rc.select(names, [], []),
        tmp_path,
        runner=runner,
        git=lambda: ("abc1234", "clean"),
        **kwargs,
    )
    return code, (tmp_path / "report.md").read_text("utf-8")


def _row(report: str, name: str) -> str:
    return next(line for line in report.splitlines() if line.startswith(f"| {name} |"))


def test_selection_defaults_and_switches() -> None:
    defaults = [c.name for c in rc.select([], [], [])]
    assert "integration" in defaults
    assert "s3-provider" not in defaults and "lock-images" not in defaults
    changed = [c.name for c in rc.select([], ["s3-provider"], ["ml"])]
    assert "s3-provider" in changed and "ml" not in changed
    assert [c.name for c in rc.select(["e2e", "ci-local"], [], [])] == ["ci-local", "e2e"]
    with pytest.raises(ValueError, match="nope"):
        rc.select(["nope"], [], [])


def test_unselected_checks_are_reported_as_not_run(tmp_path: Path) -> None:
    code, report = _run(tmp_path, ["e2e"], Runner())
    assert code == 0
    assert "| PASS |" in _row(report, "e2e")
    assert "| NOT RUN |  | not selected |" in _row(report, "integration")
    assert "1 passed, 0 failed" in report


def test_a_failure_is_reported_and_the_rest_still_run(tmp_path: Path) -> None:
    runner = Runner(failing=("test-integration",))
    code, report = _run(tmp_path, ["integration", "e2e"], runner)
    assert code == 1
    assert runner.calls == ["test-integration", "test-e2e"]
    assert "| FAIL |" in _row(report, "integration")
    assert "| PASS |" in _row(report, "e2e")


def test_fail_fast_leaves_the_rest_not_run(tmp_path: Path) -> None:
    runner = Runner(failing=("test-integration",))
    code, report = _run(tmp_path, ["integration", "e2e"], runner, fail_fast=True)
    assert code == 1
    assert runner.calls == ["test-integration"]
    assert "stopped after integration" in _row(report, "e2e")


def test_a_failed_image_build_does_not_pass_its_checks(tmp_path: Path) -> None:
    runner = Runner(failing=("build-ml",))
    code, report = _run(tmp_path, ["container-smoke"], runner)
    assert code == 1
    assert runner.calls == ["build", "build-ml"]
    assert "`make build-ml` failed" in _row(report, "container-smoke")


def test_an_interrupted_run_says_so(tmp_path: Path) -> None:
    def interrupt(command: Sequence[str], log: Path) -> int:
        raise KeyboardInterrupt

    code, report = _run(tmp_path, ["e2e"], interrupt)  # type: ignore[arg-type]
    assert code == 130
    assert "| NOT RUN |  | interrupted |" in _row(report, "e2e")


def test_every_make_target_exists() -> None:
    makefile = (REPO / "Makefile").read_text("utf-8")
    targets = [c.command[1] for c in rc.CHECKS if c.command[0] == "make"]
    targets += [t for c in rc.CHECKS for t in c.needs]
    for target in targets:
        assert f"\n{target}:" in makefile, target
