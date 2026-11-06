"""Unit tests for scripts/migration_checksums.py (MVP-006 review round 2).

Uses temporary migration trees only. The script is loaded by path inside each test, so this
module still collects in images that do not ship scripts/.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest


def _load_script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "migration_checksums.py"
    spec = importlib.util.spec_from_file_location("migration_checksums", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "versions").mkdir()
    (tmp_path / "sql").mkdir()
    (tmp_path / "versions" / "0001_a.py").write_text("rev a\n", encoding="utf-8")
    (tmp_path / "sql" / "0001_a.sql").write_text("select 1;\n", encoding="utf-8")
    return tmp_path


def _recorded(tree: Path) -> dict[str, str]:
    data: dict[str, str] = json.loads((tree / "checksums.json").read_text(encoding="utf-8"))
    return data


def test_write_records_all_files_then_check_passes(tree: Path) -> None:
    mod = _load_script()
    assert mod.write(tree) == 0
    assert set(_recorded(tree)) == {"versions/0001_a.py", "sql/0001_a.sql"}
    assert mod.check(tree) == 0


def test_write_is_add_only_for_new_files(tree: Path) -> None:
    mod = _load_script()
    mod.write(tree)
    before = _recorded(tree)
    (tree / "versions" / "0002_b.py").write_text("rev b\n", encoding="utf-8")
    assert mod.write(tree) == 0
    after = _recorded(tree)
    assert set(after) == set(before) | {"versions/0002_b.py"}
    assert all(after[k] == before[k] for k in before)


def test_write_refuses_to_change_recorded_digest(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    mod.write(tree)
    before = _recorded(tree)
    (tree / "sql" / "0001_a.sql").write_text("select 2;\n", encoding="utf-8")
    assert mod.write(tree) == 1
    assert _recorded(tree) == before  # file untouched on refusal
    assert "sql/0001_a.sql" in capsys.readouterr().err


def test_write_refuses_when_recorded_file_is_missing(tree: Path) -> None:
    mod = _load_script()
    mod.write(tree)
    (tree / "versions" / "0001_a.py").unlink()
    assert mod.write(tree) == 1


def test_rebless_requires_the_named_revision_and_rewrites_only_it(tree: Path) -> None:
    mod = _load_script()
    mod.write(tree)
    (tree / "versions" / "0002_b.py").write_text("rev b\n", encoding="utf-8")
    mod.write(tree)
    (tree / "sql" / "0001_a.sql").write_text("select 2;\n", encoding="utf-8")
    (tree / "versions" / "0002_b.py").write_text("rev b edited\n", encoding="utf-8")

    # Naming revision 0002 does not allow changing 0001's SQL.
    assert mod.write(tree, rebless="0002_b") == 1

    # Naming the unreleased revision 0001 re-records its files, and nothing else.
    assert mod.write(tree, rebless="0001_a") == 1  # 0002_b still refused
    (tree / "versions" / "0002_b.py").write_text("rev b\n", encoding="utf-8")
    assert mod.write(tree, rebless="0001_a") == 0
    assert _recorded(tree)["sql/0001_a.sql"] == mod.current_checksums(tree)["sql/0001_a.sql"]


def test_rebless_unknown_revision_is_a_usage_error(tree: Path) -> None:
    mod = _load_script()
    mod.write(tree)
    assert mod.write(tree, rebless="0009_nothing") == 2


def test_check_detects_changed_and_unrecorded_files(tree: Path) -> None:
    mod = _load_script()
    mod.write(tree)
    assert mod.check(tree) == 0
    (tree / "versions" / "0001_a.py").write_text("changed\n", encoding="utf-8")
    assert mod.check(tree) == 1
    (tree / "versions" / "0001_a.py").write_text("rev a\n", encoding="utf-8")
    (tree / "sql" / "0002_new.sql").write_text("select 3;\n", encoding="utf-8")
    assert mod.check(tree) == 1


def test_check_fails_without_checksums_file(tree: Path) -> None:
    assert _load_script().check(tree) == 1
