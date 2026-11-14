"""S11-016a: docs/data-inventory.md matches the live schema and the storage key module.

The inventory declares, in two fenced blocks at its end, every public table with its columns and
every object-key symbol of ``dkms.adapters.storage.keys``. This module checks:

  (i) after ``alembic upgrade head`` on a throwaway PostgreSQL database, the set of public base
      tables and the set of columns of each table equal the ``dkms-inventory-schema`` block, and
      every table has a row in the table index (section 2.1) and a column table (section 2.6);
  (ii) every ``*_PREFIX`` string constant and every public builder of the key module that returns
      ``str`` equals the ``dkms-inventory-keys`` block, and each name is described in section 3.

A new table, column or key symbol fails this test until the inventory is updated in the same
change. Deterministic and fast: one migrated database per module, no network, no object store.
"""

from __future__ import annotations

import inspect
import re
import typing
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import psycopg
import pytest

from dkms.adapters.storage import keys

if TYPE_CHECKING:
    from tests.integration.conftest import DatabaseTarget

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = REPO_ROOT / "docs" / "data-inventory.md"
SCHEMA_BLOCK = "dkms-inventory-schema"
KEYS_BLOCK = "dkms-inventory-keys"


def _read_inventory() -> str:
    return INVENTORY.read_text(encoding="utf-8")


def _fenced_lines(text: str, info: str) -> list[str]:
    pattern = re.compile(rf"^```{re.escape(info)}\n(.*?)^```$", re.MULTILINE | re.DOTALL)
    blocks = pattern.findall(text)
    assert len(blocks) == 1, f"docs/data-inventory.md must contain exactly one {info} block"
    return [line.strip() for line in blocks[0].splitlines() if line.strip()]


def _declared_schema(text: str) -> dict[str, set[str]]:
    declared: dict[str, set[str]] = {}
    for line in _fenced_lines(text, SCHEMA_BLOCK):
        table, sep, columns = line.partition(": ")
        assert sep, f"malformed {SCHEMA_BLOCK} line: {line!r}"
        assert table not in declared, f"table {table!r} is declared twice"
        declared[table] = {column.strip() for column in columns.split(",")}
    return declared


def _live_schema(dsn: str) -> dict[str, set[str]]:
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        tables = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        ).fetchall()
        columns = conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public'"
        ).fetchall()
    live: dict[str, set[str]] = {str(row[0]): set() for row in tables}
    for table, column in columns:
        live[str(table)].add(str(column))
    return live


def _section(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _returns_str(function: object) -> bool:
    return typing.get_type_hints(function).get("return") is str


def _key_symbols(module: ModuleType) -> set[str]:
    symbols: set[str] = set()
    for name, value in vars(module).items():
        if name.startswith("_"):
            continue
        if name.endswith("_PREFIX") and isinstance(value, str):
            symbols.add(name)
        elif (
            inspect.isfunction(value)
            and value.__module__ == module.__name__
            and _returns_str(value)
        ):
            symbols.add(name)
    return symbols


@pytest.fixture(scope="module")
def inventory_text() -> str:
    return _read_inventory()


def test_public_tables_and_columns_match_the_inventory(
    migrated_db: DatabaseTarget, inventory_text: str
) -> None:
    declared = _declared_schema(inventory_text)
    live = _live_schema(migrated_db.migrator_dsn)
    assert live, "no public base tables after alembic upgrade head"

    undeclared_tables = sorted(set(live) - set(declared))
    absent_tables = sorted(set(declared) - set(live))
    assert not undeclared_tables, f"tables missing from data-inventory.md: {undeclared_tables}"
    assert not absent_tables, f"declared tables absent from the database: {absent_tables}"

    for table in sorted(live):
        undeclared = sorted(live[table] - declared[table])
        absent = sorted(declared[table] - live[table])
        assert not undeclared and not absent, (
            f"{table}: columns missing from the inventory {undeclared}; "
            f"declared but absent from the database {absent}"
        )


def test_every_table_is_indexed_and_classified_in_the_inventory(
    migrated_db: DatabaseTarget, inventory_text: str
) -> None:
    live = _live_schema(migrated_db.migrator_dsn)
    index = _section(inventory_text, "### 2.1 ", "### 2.2 ")
    columns = _section(inventory_text, "### 2.6 ", "## 3. ")
    for table in sorted(live):
        assert f"| `{table}` |" in index, f"{table} has no row in the section 2.1 table index"
        assert f"#### `{table}`" in columns, f"{table} has no column table in section 2.6"


def test_every_object_key_symbol_is_declared_and_described(inventory_text: str) -> None:
    declared = set(_fenced_lines(inventory_text, KEYS_BLOCK))
    discovered = _key_symbols(keys)
    assert discovered, "no key symbols found in dkms.adapters.storage.keys"

    undeclared = sorted(discovered - declared)
    stale = sorted(declared - discovered)
    assert not undeclared, f"key symbols missing from data-inventory.md: {undeclared}"
    assert not stale, f"declared key symbols absent from keys.py: {stale}"

    objects = _section(inventory_text, "## 3. ", "## 4. ")
    for name in sorted(discovered):
        assert f"`{name}`" in objects, f"{name} is not described in section 3"
    for name in sorted(discovered):
        if name.endswith("_PREFIX"):
            root = getattr(keys, name)
            assert root in objects, f"root {root!r} of {name} is not in section 3"
