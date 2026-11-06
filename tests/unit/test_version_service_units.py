"""Pure unit tests for version append: request hash, scope, imports and OpenAPI (MVP-013)."""

from __future__ import annotations

import hashlib
import inspect
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from dkms.api.errors import ErrorCode
from dkms.application import version_service as version_module
from dkms.application.version_service import (
    compute_version_request_hash,
    version_endpoint_scope,
)
from dkms.config import Settings
from dkms.domain.documents import NewVersionCommand, ValidatedUpload
from dkms.main import create_app

PAYLOAD = b"Solicitud de permiso, version dos.\n"
DOCUMENT = UUID("d0000000-0000-4000-8000-0000000000aa")
OTHER_DOCUMENT = UUID("d0000000-0000-4000-8000-0000000000bb")
EXPECTED = UUID("e0000000-0000-4000-8000-0000000000cc")
OTHER_EXPECTED = UUID("e0000000-0000-4000-8000-0000000000dd")


def _upload(tmp_path: Path, payload: bytes = PAYLOAD, name: str = "guide.txt") -> ValidatedUpload:
    path = tmp_path / "upload.bin"
    path.write_bytes(payload)
    return ValidatedUpload(
        local_path=path,
        original_filename=name,
        mime_type="text/plain",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )


def _command(**overrides: object) -> NewVersionCommand:
    values: dict[str, object] = {"expected_current_version_id": EXPECTED, "source_client": None}
    values.update(overrides)
    return NewVersionCommand(**values)  # type: ignore[arg-type]


def test_scope_binds_the_target_document() -> None:
    assert version_endpoint_scope(DOCUMENT) == f"POST /v1/documents/{DOCUMENT}/versions"
    assert version_endpoint_scope(DOCUMENT) != version_endpoint_scope(OTHER_DOCUMENT)


def test_request_hash_is_64_lowercase_hex_and_stable(tmp_path: Path) -> None:
    first = compute_version_request_hash(DOCUMENT, _command(), _upload(tmp_path))
    assert first == compute_version_request_hash(DOCUMENT, _command(), _upload(tmp_path))
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


@pytest.mark.parametrize(
    "change",
    [
        {"expected_current_version_id": OTHER_EXPECTED},
        {"source_client": "geopermit"},
    ],
    ids=["expected-pointer", "source-client"],
)
def test_request_hash_changes_for_each_body_field(
    tmp_path: Path, change: dict[str, object]
) -> None:
    base = compute_version_request_hash(DOCUMENT, _command(), _upload(tmp_path))
    changed = compute_version_request_hash(DOCUMENT, _command(**change), _upload(tmp_path))
    assert base != changed


def test_request_hash_changes_with_file_identity_and_target_document(tmp_path: Path) -> None:
    base = compute_version_request_hash(DOCUMENT, _command(), _upload(tmp_path))
    assert base != compute_version_request_hash(
        DOCUMENT, _command(), _upload(tmp_path, payload=b"other bytes\n")
    )
    assert base != compute_version_request_hash(
        DOCUMENT, _command(), _upload(tmp_path, name="other.txt")
    )
    assert base != compute_version_request_hash(OTHER_DOCUMENT, _command(), _upload(tmp_path))


def test_request_hash_does_not_depend_on_identity() -> None:
    params = inspect.signature(compute_version_request_hash).parameters
    assert list(params) == ["document_id", "command", "upload"]


def test_version_service_entry_point_and_scope_template() -> None:
    assert hasattr(version_module.VersionService, "append_version")
    assert version_module.version_endpoint_scope(DOCUMENT).startswith("POST /v1/documents/")


def test_error_code_for_conflict_is_an_api_error_code() -> None:
    assert ErrorCode.VERSION_CONFLICT.value == "VERSION_CONFLICT"
    assert ErrorCode.DOCUMENT_NOT_FOUND.value == "DOCUMENT_NOT_FOUND"


@pytest.mark.parametrize(
    "module",
    ["dkms.application.version_service", "dkms.application.upload_protocol"],
)
def test_application_modules_have_no_fastapi_boto_or_api_imports(module: str) -> None:
    probe = (
        "import importlib, sys\n"
        f"importlib.import_module('{module}')\n"
        "forbidden = ('fastapi', 'starlette', 'boto3', 'botocore', 'dkms.api')\n"
        "bad = sorted(n for n in sys.modules if any(n == f or n.startswith(f + '.') "
        "for f in forbidden))\n"
        "print('\\n'.join(bad))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_openapi_documents_the_append_route_with_a_required_idempotency_key() -> None:
    app = create_app(Settings(_env_file=None, environment="test"))
    schema = app.openapi()
    operation = schema["paths"]["/v1/documents/{document_id}/versions"]["post"]

    assert set(operation["responses"]) >= {"202", "401", "404", "409", "413", "415", "422", "503"}
    assert "202" in operation["responses"]
    headers = {p["name"]: p for p in operation["parameters"] if p["in"] == "header"}
    assert headers["Idempotency-Key"]["required"] is True
    path_params = {p["name"]: p for p in operation["parameters"] if p["in"] == "path"}
    assert path_params["document_id"]["schema"]["format"] == "uuid"


def test_append_route_accepts_post_only() -> None:
    schema = create_app(Settings(_env_file=None, environment="test")).openapi()
    assert set(schema["paths"]["/v1/documents/{document_id}/versions"]) == {"post", "get"}
