"""Every upload-protocol error code string is a real API error code (MVP-013 review fix)."""

from __future__ import annotations

import pytest

import dkms.application.upload_protocol as protocol
from dkms.api.errors import ErrorCode

CODE_CONSTANTS = sorted(
    name
    for name in vars(protocol)
    if name.startswith("CODE_") and isinstance(vars(protocol)[name], str)
)
API_CODES = {member.value for member in ErrorCode}


def test_the_protocol_defines_error_code_constants() -> None:
    assert {"CODE_VERSION_CONFLICT", "CODE_DOCUMENT_NOT_FOUND", "CODE_INTERNAL_ERROR"} <= set(
        CODE_CONSTANTS
    )


@pytest.mark.parametrize("name", CODE_CONSTANTS)
def test_each_code_constant_is_an_error_code_member(name: str) -> None:
    value: str = getattr(protocol, name)
    assert value in API_CODES, f"{name}={value!r} is not an ErrorCode value"
