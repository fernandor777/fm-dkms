"""ADR-018: the generated OpenAPI document says what an API consumer needs."""

from __future__ import annotations

from typing import Any

import pytest

from dkms.config import Settings
from dkms.main import create_app

UPLOADS = ["/v1/documents", "/v1/documents/{document_id}/versions"]


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    return create_app(Settings(_env_file=None)).openapi()


def _operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [(path, method, op) for path, ops in spec["paths"].items() for method, op in ops.items()]


def test_every_operation_has_a_known_tag_and_a_description(spec: dict[str, Any]) -> None:
    known = {tag["name"] for tag in spec["tags"]}
    for path, method, operation in _operations(spec):
        assert set(operation.get("tags", [])) <= known and operation.get("tags"), (path, method)
        assert operation.get("description"), (path, method)


def test_v1_declares_identity_headers_and_health_does_not(spec: dict[str, Any]) -> None:
    schemes = spec["components"]["securitySchemes"]
    assert {s["name"] for s in schemes.values()} == {"X-User-Id", "X-Tenant-Id", "X-User-Roles"}
    for path, method, operation in _operations(spec):
        if path.startswith("/v1/"):
            assert {"UserId": [], "TenantId": []} in operation["security"], (path, method)
        else:
            assert "security" not in operation, (path, method)


@pytest.mark.parametrize("path", UPLOADS)
def test_upload_declares_both_parts_and_a_resolvable_metadata_schema(
    spec: dict[str, Any], path: str
) -> None:
    body = spec["paths"][path]["post"]["requestBody"]
    schema = body["content"]["multipart/form-data"]["schema"]
    assert body["required"] is True
    assert schema["required"] == ["file", "metadata"]
    metadata = schema["properties"]["metadata"]
    # A string part: an object part is sent as a file by Swagger UI, which the receiver rejects.
    assert metadata["type"] == "string"
    reference = metadata["contentSchema"]["$ref"].rsplit("/", 1)[1]
    assert reference in spec["components"]["schemas"]


def test_every_component_reference_resolves(spec: dict[str, Any]) -> None:
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "$ref" in node:
                assert node["$ref"].rsplit("/", 1)[1] in spec["components"]["schemas"], node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(spec)


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_collection_writes_require_if_match_once(spec: dict[str, Any], method: str) -> None:
    parameters = spec["paths"]["/v1/collections/{collection_id}"][method]["parameters"]
    matching = [p for p in parameters if p["name"] == "If-Match"]
    assert [p["required"] for p in matching] == [True]
