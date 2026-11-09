"""Unit tests for scripts/repo_checks.py (MVP-032d). No Docker, network or PostgreSQL.

The script is loaded by path so this module collects even where scripts/ is not shipped.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit


def _load_script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "repo_checks.py"
    spec = importlib.util.spec_from_file_location("repo_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered first: dataclasses look the module up in sys.modules while it executes.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rc = _load_script()


def _rev(versions: Path, filename: str, revision: str, down: str | None) -> None:
    down_text = "None" if down is None else repr(down)
    (versions / filename).write_text(
        f'revision = "{revision}"\ndown_revision = {down_text}\n', encoding="utf-8"
    )


def test_single_head_passes_on_repo() -> None:
    result = rc.check_migration_head()
    assert result.status == "pass", result.lines


def test_alembic_heads_agrees_with_ast_on_repo() -> None:
    result = rc.check_alembic_heads(rc._migration_head(rc.VERSIONS_DIR)[1])
    assert result.status in {"pass", "skipped"}, result.lines


def test_two_heads_fail(tmp_path: Path) -> None:
    _rev(tmp_path, "0001_root.py", "0001", None)
    _rev(tmp_path, "0002_a.py", "0002", "0001")
    _rev(tmp_path, "0002_b.py", "0003", "0001")
    result = rc.check_migration_head(tmp_path)
    assert result.status == "fail"
    assert any("exactly one head" in line for line in result.lines)


def test_duplicate_revision_fails(tmp_path: Path) -> None:
    _rev(tmp_path, "0001_root.py", "0001", None)
    _rev(tmp_path, "0002_a.py", "0002", "0001")
    _rev(tmp_path, "0002_copy.py", "0002", "0001")
    result = rc.check_migration_head(tmp_path)
    assert result.status == "fail"
    assert any("duplicate revision" in line for line in result.lines)


def test_missing_parent_fails(tmp_path: Path) -> None:
    _rev(tmp_path, "0001_root.py", "0001", None)
    _rev(tmp_path, "0002_a.py", "0002", "0009_ghost")
    result = rc.check_migration_head(tmp_path)
    assert result.status == "fail"
    assert any("missing parent '0009_ghost'" in line for line in result.lines)


def test_two_roots_fail(tmp_path: Path) -> None:
    _rev(tmp_path, "0001_a.py", "0001", None)
    _rev(tmp_path, "0002_b.py", "0002", None)
    result = rc.check_migration_head(tmp_path)
    assert result.status == "fail"
    assert any("single root" in line for line in result.lines)


def test_cycle_fails(tmp_path: Path) -> None:
    _rev(tmp_path, "0001_a.py", "0001", "0002")
    _rev(tmp_path, "0002_b.py", "0002", "0001")
    result = rc.check_migration_head(tmp_path)
    assert result.status == "fail"


def test_linear_chain_passes_and_reports_head(tmp_path: Path) -> None:
    _rev(tmp_path, "0001_a.py", "0001", None)
    _rev(tmp_path, "0002_b.py", "0002", "0001")
    result, head = rc._migration_head(tmp_path)
    assert result.status == "pass"
    assert head == "0002"


def test_non_literal_revision_reports_failure_not_crash(tmp_path: Path) -> None:
    (tmp_path / "0001_bad.py").write_text('revision = "0" + "1"\ndown_revision = None\n')
    result = rc.check_migration_head(tmp_path)
    assert result.status == "fail"


def test_openapi_generation_is_deterministic() -> None:
    first = rc.render_openapi(rc.generate_openapi())
    second = rc.render_openapi(rc.generate_openapi())
    assert first == second
    assert first.endswith("\n")
    assert json.loads(first)["openapi"]


def test_committed_openapi_snapshot_matches() -> None:
    result = rc.check_openapi()
    assert result.status == "pass", result.lines


def test_mutated_openapi_snapshot_fails_with_diff(tmp_path: Path) -> None:
    spec = json.loads(rc.OPENAPI_SNAPSHOT.read_text(encoding="utf-8"))
    spec["info"]["title"] = "MUTATED-TITLE"
    mutated = tmp_path / "openapi.json"
    mutated.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    result = rc.check_openapi(mutated)
    assert result.status == "fail"
    text = "\n".join(result.lines)
    assert "-" in text and "MUTATED-TITLE" in text
    assert "--write-openapi" in text


def test_missing_openapi_snapshot_fails_not_crashes(tmp_path: Path) -> None:
    result = rc.check_openapi(tmp_path / "absent.json")
    assert result.status == "fail"
    assert any("snapshot missing" in line for line in result.lines)


def test_lock_images_hash_mismatch_fails(tmp_path: Path) -> None:
    images = json.loads(rc.IMAGES_LOCK.read_text(encoding="utf-8"))
    images["uv_lock_sha256"] = "0" * 64
    images_copy = tmp_path / "images.lock.json"
    images_copy.write_text(json.dumps(images), encoding="utf-8")
    results = rc.check_lock(images_lock=images_copy, run_uv=False)
    images_result = next(r for r in results if r.name == "lock/images-lock")
    assert images_result.status == "fail"
    assert any("uv_lock_sha256" in line for line in images_result.lines)


def test_lock_git_check_skipped_outside_git(tmp_path: Path) -> None:
    results = rc.check_lock(
        repo=tmp_path,
        uv_lock=rc.UV_LOCK,
        images_lock=rc.IMAGES_LOCK,
        run_uv=False,
    )
    git_result = next(r for r in results if r.name == "lock/git-diff")
    assert git_result.status == "skipped"
    assert "not a git work tree" in git_result.lines[0]
