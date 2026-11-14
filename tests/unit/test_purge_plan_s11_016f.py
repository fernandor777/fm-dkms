"""S11-016f (F-30): the purge plan lists audit rows that name a document in their metadata.

The audit writers put artifact IDs in ``audit_events.metadata`` (``target_document_id`` on the
relation rows, ``version_id``, ``job_id``, ``generation_id``). Before this change the plan listed
audit rows by ``document_id`` only, so the row a relation writes on the other end was missing.

The pins here are against the code, not the inventory text:

- the metadata keys of every dict literal that any module under ``src/dkms`` writes as audit
  metadata, and whose name is an identifier (``*_id`` or containing ``document``), are exactly the
  keys of ``METADATA_LOCATOR_KEYS``. A new writer key fails this test until it is classified;
- the statement reads the id, the action and the other end's document ID only, and it names every
  locator key and the version column;
- the place is registered once, with verdict KEEP, and its inventory row is the audit row.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

from dkms.adapters.db.repositories import purge_plan as repo
from dkms.application.purge_plan import DATABASE_RULES, VERDICT_KEEP

SRC = Path(__file__).resolve().parents[2] / "src" / "dkms"


def _writer_metadata_keys() -> set[str]:
    """Every string key of a dict literal written as audit metadata under src/dkms."""
    keys: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        literals: list[ast.Dict] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "metadata" and isinstance(keyword.value, ast.Dict):
                        literals.append(keyword.value)
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "metadata"
                and isinstance(node.value, ast.Dict)
            ):
                literals.append(node.value)
            if isinstance(node, ast.FunctionDef) and node.name == "_audit_metadata":
                literals.extend(
                    sub.value
                    for sub in ast.walk(node)
                    if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Dict)
                )
        for literal in literals:
            for key in literal.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    keys.add(key.value)
    return keys


def _is_identifier_key(name: str) -> bool:
    return name.endswith("_id") or "document" in name


def test_locator_keys_are_exactly_the_identifier_keys_the_writers_write() -> None:
    written = {key for key in _writer_metadata_keys() if _is_identifier_key(key)}
    assert written, "the walk must find the audit writers, or the pin proves nothing"
    assert written == set(repo.METADATA_LOCATOR_KEYS), (
        f"writers put {sorted(written)}; the plan knows {sorted(repo.METADATA_LOCATOR_KEYS)}"
    )


def test_the_relation_writer_is_the_document_locator() -> None:
    assert repo.METADATA_LOCATOR_KEYS["target_document_id"] is None
    assert "target_document_id" in _writer_metadata_keys()


def test_the_other_document_statement_names_every_locator_key_and_the_version_column() -> None:
    statement = repo.OTHER_DOCUMENT_AUDIT_SQL
    for key in repo.METADATA_LOCATOR_KEYS:
        assert f"metadata ->> '{key}'" in statement, key
    assert "document_version_id IN" in statement
    assert "document_id IS DISTINCT FROM :document_id" in statement
    assert "tenant_id = :tenant_id" in statement


def test_the_other_document_statement_selects_key_columns_only() -> None:
    select_list = repo.OTHER_DOCUMENT_AUDIT_SQL.split(" FROM ", 1)[0]
    assert select_list == "SELECT id, action, document_id"


def test_the_place_is_registered_once_with_verdict_keep_and_its_inventory_row() -> None:
    rules: list[Any] = [r for r in DATABASE_RULES if r.place == repo.PLACE_AUDIT_OTHER_DOCUMENT]
    assert len(rules) == 1
    rule = rules[0]
    assert rule.verdict == VERDICT_KEEP
    assert rule.row == "`audit_events`"
    assert rule.verdict_in_cell is True
    assert repo.PLACE_AUDIT_OTHER_DOCUMENT in repo.PLACE_NAMES
    assert re.fullmatch(r"audit_events \(.+\)", repo.PLACE_AUDIT_OTHER_DOCUMENT)
