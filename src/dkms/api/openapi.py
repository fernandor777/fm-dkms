"""What the route declarations cannot say, added to the generated OpenAPI document (ADR-018).

The upload routes read their multipart body from the request stream and identity is parsed from raw
headers, so FastAPI sees neither. Only the document changes here; no request is handled differently.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import FastAPI
from pydantic import BaseModel

from dkms.api.schemas.documents import CreateDocumentMetadata, NewVersionMetadata
from dkms.domain.identity import HEADER_TENANT_ID, HEADER_USER_ID, HEADER_USER_ROLES

__all__ = ["CONTENT_DIGEST_PARAMETER", "IF_MATCH_PARAMETER", "OPENAPI_TAGS", "install_openapi"]

OPENAPI_TAGS: Final = [
    {"name": "documents", "description": "Upload, read and manage documents."},
    {"name": "versions", "description": "Immutable versions of a document and their originals."},
    {"name": "collections", "description": "Flat collections and their members."},
    {"name": "relations", "description": "Typed, directed relations between documents."},
    {"name": "processing", "description": "Indexing status, extracted evidence and reindexing."},
    {"name": "search", "description": "Search over the published index."},
    {"name": "health", "description": "Unauthenticated liveness and readiness probes."},
]

# The routes read If-Match as optional so that a missing header is their own 428, not a 422.
IF_MATCH_PARAMETER: Final[dict[str, Any]] = {
    "in": "header",
    "name": "If-Match",
    "required": True,
    "schema": {"anyOf": [{"type": "string"}, {"type": "null"}], "title": "If-Match"},
}
CONTENT_DIGEST_PARAMETER: Final[dict[str, Any]] = {
    "in": "header",
    "name": "Content-Digest",
    "required": False,
    "schema": {"type": "string"},
    "description": "RFC 9530 sha-256 digest of the whole request body. A mismatch is rejected.",
}

_GATEWAY_NOTE: Final = (
    " The gateway sets this header after authenticating the caller; in production clients must "
    "not send it."
)
_SECURITY_SCHEMES: Final = {
    name: {"type": "apiKey", "in": "header", "name": header, "description": text + _GATEWAY_NOTE}
    for name, header, text in (
        ("UserId", HEADER_USER_ID, "ID of the calling user."),
        ("TenantId", HEADER_TENANT_ID, "ID of the caller's tenant."),
        ("UserRoles", HEADER_USER_ROLES, "Optional roles; only DKMS_ADMIN has an effect."),
    )
}
# Either the two required headers, or those and the optional roles header.
_SECURITY: Final[list[dict[str, list[str]]]] = [
    {"UserId": [], "TenantId": []},
    {"UserId": [], "TenantId": [], "UserRoles": []},
]

_UPLOADS: Final[dict[str, tuple[type[BaseModel], str]]] = {
    "/v1/documents": (CreateDocumentMetadata, '{"title": "Permit guide", "language": "es"}'),
    "/v1/documents/{document_id}/versions": (
        NewVersionMetadata,
        '{"expected_current_version_id": "00000000-0000-0000-0000-000000000000"}',
    ),
}
_REF: Final = "#/components/schemas/{model}"


def _register(schemas: dict[str, Any], model: type[BaseModel]) -> None:
    schema = model.model_json_schema(ref_template=_REF)
    nested = schema.pop("$defs", {})
    for name, value in {**nested, model.__name__: schema}.items():
        schemas.setdefault(name, value)


def _upload_body(model: type[BaseModel], example: str) -> dict[str, Any]:
    # metadata is declared as a string holding JSON: it must be a form field, and an object-typed
    # part makes Swagger UI send it as a file, which the receiver rejects.
    return {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file", "metadata"],
                    "additionalProperties": False,
                    "properties": {
                        "file": {
                            "type": "string",
                            "format": "binary",
                            "contentMediaType": "application/octet-stream",
                            "description": "The .txt, .md, .pdf or .docx file, with a filename.",
                        },
                        "metadata": {
                            "type": "string",
                            "contentMediaType": "application/json",
                            "contentSchema": {"$ref": _REF.format(model=model.__name__)},
                            "description": f"A {model.__name__} object as JSON text.",
                            "examples": [example],
                        },
                    },
                }
            }
        },
    }


def install_openapi(app: FastAPI) -> None:
    """Wrap ``app.openapi`` so the generated document also declares identity and upload bodies."""
    generate = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        spec = generate()
        components = spec.setdefault("components", {})
        components["securitySchemes"] = _SECURITY_SCHEMES
        for path, operations in spec["paths"].items():
            if path.startswith("/v1/"):
                for operation in operations.values():
                    operation["security"] = _SECURITY
        for path, (model, example) in _UPLOADS.items():
            _register(components["schemas"], model)
            spec["paths"][path]["post"]["requestBody"] = _upload_body(model, example)
        return spec

    app.openapi = openapi  # type: ignore[method-assign]
