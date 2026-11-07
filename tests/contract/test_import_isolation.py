"""Domain and ports must not pull in HTTP, ORM, validation-framework or cloud SDK modules.

Each module is imported in a fresh interpreter so that modules already loaded by pytest
cannot mask a forbidden import.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

DOMAIN_AND_PORT_MODULES = [
    "dkms.domain",
    "dkms.domain.identity",
    "dkms.domain.documents",
    "dkms.domain.collections",
    "dkms.domain.jobs",
    "dkms.domain.indexing",
    "dkms.domain.search",
    "dkms.domain.embedding_spec",
    "dkms.domain.authorization",
    "dkms.ports",
    "dkms.ports.object_store",
    "dkms.ports.parser",
    "dkms.ports.chunker",
    "dkms.ports.embeddings",
    "dkms.ports.repositories",
    "dkms.ports.tokenizer",
]

FORBIDDEN_ROOTS = (
    "fastapi",
    "starlette",
    "pydantic",
    "pydantic_core",
    "pydantic_settings",
    "sqlalchemy",
    "alembic",
    "psycopg",
    "boto3",
    "botocore",
    "httpx",
    "dkms.api",
    "dkms.adapters",
    "dkms.worker",
    "dkms.application",
)

_PROBE = """
import importlib, sys
importlib.import_module({module!r})
forbidden = {forbidden!r}
bad = sorted(
    name for name in sys.modules
    if any(name == root or name.startswith(root + ".") for root in forbidden)
)
print("\\n".join(bad))
"""


@pytest.mark.parametrize("module", DOMAIN_AND_PORT_MODULES)
def test_module_imports_no_framework_or_adapter(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE.format(module=module, forbidden=FORBIDDEN_ROOTS)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", f"{module} imported forbidden modules: {result.stdout}"
