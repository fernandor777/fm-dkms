"""Pure unit tests for the upload service: request hash, key validation, boundaries (MVP-012a)."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

import factories
from dkms.api.errors import ErrorCode
from dkms.application import document_service as service_module
from dkms.application.document_service import (
    CODE_COLLECTION_ARCHIVED,
    CODE_COLLECTION_NOT_FOUND,
    CODE_DOCUMENT_NOT_FOUND,
    CODE_IDEMPOTENCY_KEY_REUSED,
    CODE_INTERNAL_ERROR,
    CODE_STORAGE_UNAVAILABLE,
    CODE_UPLOAD_IN_PROGRESS,
    ENDPOINT_SCOPE,
    UploadError,
    compute_request_hash,
    validate_idempotency_key,
)
from dkms.domain import ValidationError
from dkms.domain.documents import CreateDocumentCommand, ExternalReference, ValidatedUpload

PAYLOAD = b"Solicitud de permiso.\n"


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


def _command(**overrides: object) -> CreateDocumentCommand:
    values: dict[str, object] = {"collection_ids": ()}
    values.update(overrides)
    return factories.make_create_document_command(**values)


def test_request_hash_is_64_hex_and_stable(tmp_path: Path) -> None:
    upload = _upload(tmp_path)
    first = compute_request_hash(_command(), upload)
    assert first == compute_request_hash(_command(), upload)
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


def test_request_hash_ignores_set_order_and_duplicates_of_normalized_fields(tmp_path: Path) -> None:
    upload = _upload(tmp_path)
    a = UUID("c0000000-0000-4000-8000-0000000000aa")
    b = UUID("c0000000-0000-4000-8000-0000000000bb")
    refs_forward = (
        ExternalReference("PROCESS_DEFINITION", "A"),
        ExternalReference("PROCESS_DEFINITION", "B"),
    )
    refs_reverse = tuple(reversed(refs_forward))
    left = compute_request_hash(_command(collection_ids=(a, b), references=refs_forward), upload)
    right = compute_request_hash(_command(collection_ids=(b, a), references=refs_reverse), upload)
    assert left == right


def test_request_hash_ignores_metadata_key_order(tmp_path: Path) -> None:
    upload = _upload(tmp_path)
    left = compute_request_hash(_command(metadata={"a": 1, "b": {"x": 1, "y": 2}}), upload)
    right = compute_request_hash(_command(metadata={"b": {"y": 2, "x": 1}, "a": 1}), upload)
    assert left == right


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Other"},
        {"description": None},
        {"doc_type": "OTHER"},
        {"language": "en"},
        {"visibility": "TENANT"},
        {"metadata": {"department": "Works"}},
        {"references": (ExternalReference("PROCESS_DEFINITION", "OTHER"),)},
        {"collection_ids": (UUID("c0000000-0000-4000-8000-0000000000cc"),)},
        {"source_client": "other-client"},
    ],
)
def test_request_hash_changes_for_each_body_field(
    tmp_path: Path, change: dict[str, object]
) -> None:
    upload = _upload(tmp_path)
    assert compute_request_hash(_command(**change), upload) != compute_request_hash(
        _command(), upload
    )


def test_request_hash_changes_with_file_identity(tmp_path: Path) -> None:
    base = compute_request_hash(_command(), _upload(tmp_path))
    other_bytes = compute_request_hash(_command(), _upload(tmp_path, payload=b"other\n"))
    other_name = compute_request_hash(_command(), _upload(tmp_path, name="other.txt"))
    assert base != other_bytes
    assert base != other_name


def test_request_hash_does_not_depend_on_identity(tmp_path: Path) -> None:
    # The request hash takes only the command and file; identity lives in the key binding.
    import inspect

    params = inspect.signature(compute_request_hash).parameters
    assert list(params) == ["command", "upload"]
    assert ENDPOINT_SCOPE == "POST /v1/documents"


@pytest.mark.parametrize("value", ["a", "k" * 128, "upload-key_0001:v2!~"])
def test_idempotency_key_accepts_printable_ascii_without_spaces(value: str) -> None:
    validate_idempotency_key(value)


@pytest.mark.parametrize(
    "value",
    ["", "k" * 129, "has space", "tab\tkey", "new\nline", "non-ascii-é", "del\x7f"],
)
def test_idempotency_key_rejects_empty_long_spaced_control_and_non_ascii(value: str) -> None:
    with pytest.raises(ValidationError) as raised:
        validate_idempotency_key(value)
    assert raised.value.field == "Idempotency-Key"


def test_upload_error_codes_are_api_error_codes() -> None:
    codes = {
        CODE_IDEMPOTENCY_KEY_REUSED,
        CODE_UPLOAD_IN_PROGRESS,
        CODE_COLLECTION_NOT_FOUND,
        CODE_COLLECTION_ARCHIVED,
        CODE_DOCUMENT_NOT_FOUND,
        CODE_STORAGE_UNAVAILABLE,
        CODE_INTERNAL_ERROR,
    }
    assert codes <= {code.value for code in ErrorCode}


def test_upload_error_carries_headers_copy() -> None:
    headers = {"Retry-After": "7"}
    error = UploadError(CODE_UPLOAD_IN_PROGRESS, 409, "busy", headers=headers)
    headers["Retry-After"] = "99"
    assert error.headers == {"Retry-After": "7"}
    assert error.status == 409


def test_service_module_has_no_fastapi_boto_or_api_imports() -> None:
    """The service stays free of HTTP and cloud SDK imports; the route maps errors (MVP-012b)."""
    probe = (
        "import importlib, sys\n"
        "importlib.import_module('dkms.application.document_service')\n"
        "importlib.import_module('dkms.application.pipeline')\n"
        "importlib.import_module('dkms.application.unit_of_work')\n"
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


def test_service_exposes_the_expected_entry_point() -> None:
    assert hasattr(service_module.DocumentService, "accept_initial_upload")
    assert service_module.ACCEPTED_STATUS_CODE == 202


def test_lock_order_sorts_uuid_values_not_text() -> None:
    """Mixed case breaks text order: 'F' < 'a' as text, but 0xF > 0xA as UUID values."""
    from dkms.adapters.db.repositories.collections import lock_order

    ten = UUID("0000000a-0000-4000-8000-000000000000")  # lower case, value 0xA
    fifteen = UUID("0000000F-0000-4000-8000-000000000000")  # upper case, value 0xF
    odd = UUID("0ffffff0-0000-4000-8000-000000000000")
    high = UUID("ffffffff-0000-4000-8000-000000000000")
    raw = ["0000000F-0000-4000-8000-000000000000", "0000000a-0000-4000-8000-000000000000"]
    assert sorted(raw) == raw  # raw text order puts the upper-case 'F' first
    assert lock_order([high, fifteen, odd, ten]) == (ten, fifteen, odd, high)
    assert lock_order([fifteen, UUID(str(fifteen).lower()), high]) == (fifteen, high)
    assert lock_order([]) == ()
