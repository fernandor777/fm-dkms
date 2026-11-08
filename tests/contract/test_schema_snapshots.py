"""JSON-schema snapshots of key DTOs with readable diffs.

Snapshots live in ``tests/contract/snapshots``. They are regenerated only when the
environment variable ``UPDATE_SNAPSHOTS=1`` is set; review the resulting diff before
committing. A missing snapshot fails the test instead of being created silently.
"""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from dkms.api.errors import ProblemDetails
from dkms.api.schemas.collections import CollectionCreate, CollectionPatch, CollectionView
from dkms.api.schemas.common import Page
from dkms.api.schemas.documents import CreateDocumentMetadata, DocumentView, UploadAccepted
from dkms.api.schemas.processing import (
    ChunkView,
    ExtractionView,
    ProcessingView,
    ReindexAccepted,
)
from dkms.api.schemas.search import SearchRequest, SearchResponse

SNAPSHOT_DIR = Path(__file__).parent / "snapshots"
UPDATE_ENV = "UPDATE_SNAPSHOTS"

SNAPSHOT_MODELS: dict[str, type[BaseModel]] = {
    "create_document_metadata": CreateDocumentMetadata,
    "upload_accepted": UploadAccepted,
    "document_view": DocumentView,
    "collection_create": CollectionCreate,
    "collection_patch": CollectionPatch,
    "collection_view": CollectionView,
    "search_request": SearchRequest,
    "search_response": SearchResponse,
    "processing_view": ProcessingView,
    "reindex_accepted": ReindexAccepted,
    "extraction_view": ExtractionView,
    "chunk_view": ChunkView,
    "problem_details": ProblemDetails,
}


def render(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def readable_diff(expected: str, actual: str, name: str) -> str:
    diff = difflib.unified_diff(
        expected.splitlines(keepends=False),
        actual.splitlines(keepends=False),
        fromfile=f"snapshot/{name}.json",
        tofile="current schema",
        lineterm="",
    )
    return "\n".join(diff)


def assert_snapshot(name: str, data: Any) -> None:
    path = SNAPSHOT_DIR / f"{name}.json"
    rendered = render(data)
    if os.environ.get(UPDATE_ENV) == "1":
        path.write_text(rendered, encoding="utf-8")
        return
    if not path.exists():
        pytest.fail(f"missing snapshot {path.name}; regenerate with {UPDATE_ENV}=1 and review")
    expected = path.read_text(encoding="utf-8")
    if expected != rendered:
        pytest.fail(f"schema drift in {name}:\n{readable_diff(expected, rendered, name)}")


@pytest.mark.parametrize("name", sorted(SNAPSHOT_MODELS))
def test_key_schema_matches_snapshot(name: str) -> None:
    schema = SNAPSHOT_MODELS[name].model_json_schema(mode="validation")
    assert_snapshot(name, schema)


def test_collection_list_page_schema_is_stable() -> None:
    schema = Page[CollectionView].model_json_schema(mode="validation")
    assert_snapshot("collection_list_page", schema)


SEARCH_COMPONENTS = ("SearchRequest", "SearchResponse", "SearchResult", "SearchSource")


def test_search_operation_openapi_is_stable() -> None:
    """POST /v1/knowledge/search as published in OpenAPI (MVP-027): operation plus its schemas."""
    from dkms.config import Settings
    from dkms.main import create_app

    spec = create_app(Settings(_env_file=None)).openapi()
    schemas = spec["components"]["schemas"]
    operation = {
        "path": "/v1/knowledge/search",
        "operation": spec["paths"]["/v1/knowledge/search"],
        "schemas": {name: schemas[name] for name in (*SEARCH_COMPONENTS, "ProblemDetails")},
    }
    assert_snapshot("search_operation", operation)


def test_health_ready_openapi_is_stable() -> None:
    """GET /health/ready (MVP-028c): unauthenticated readiness operation and its body schema."""
    from dkms.config import Settings
    from dkms.main import create_app

    spec = create_app(Settings(_env_file=None)).openapi()
    schemas = spec["components"]["schemas"]
    operation = {
        "path": "/health/ready",
        "operation": spec["paths"]["/health/ready"],
        "schemas": {"ReadinessBody": schemas["ReadinessBody"]},
    }
    assert_snapshot("health_ready_operation", operation)


def test_readable_diff_names_the_changed_line() -> None:
    diff = readable_diff('{\n  "a": 1\n}\n', '{\n  "a": 2\n}\n', "demo")
    assert "--- snapshot/demo.json" in diff
    assert '-  "a": 1' in diff and '+  "a": 2' in diff


def test_snapshot_directory_has_one_file_per_key_schema() -> None:
    expected = {f"{name}.json" for name in SNAPSHOT_MODELS} | {
        "collection_list_page.json",
        "search_operation.json",
        "health_ready_operation.json",
        "reconcile_report.json",  # MVP-029d; checked by test_reconcile_report_schema.py
    }
    present = {path.name for path in SNAPSHOT_DIR.glob("*.json")}
    assert present == expected
