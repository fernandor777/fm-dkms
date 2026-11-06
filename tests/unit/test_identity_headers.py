"""MVP-009: trusted-header identity parsing, the identity dependency and the worker reservation.

Header parsing is not an authentication boundary (plan 2, 7, MVP-032). These tests cover format
and uniqueness rules only. The spoof test through a real gateway belongs to MVP-032.
"""

from __future__ import annotations

import logging
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError

from dkms.adapters.identity.trusted_headers import (
    IdentityRejectedError,
    parse_trusted_headers,
)
from dkms.api.dependencies import get_identity
from dkms.config import Settings
from dkms.domain import ValidationError
from dkms.domain.identity import (
    SYSTEM_WORKER_USER_ID,
    IdentityContext,
    is_reserved_user_id,
    system_worker_identity,
)
from dkms.main import create_app

REQUEST_ID = "req-unit-0001"
ADMIN = frozenset({"DKMS_ADMIN"})
NONE: frozenset[str] = frozenset()


def hdrs(*pairs: tuple[str, str | bytes]) -> list[tuple[bytes, bytes]]:
    """Raw ASGI-style header pairs; names keep the caller's case, as on the wire."""
    out: list[tuple[bytes, bytes]] = []
    for name, value in pairs:
        raw = value if isinstance(value, bytes) else value.encode("utf-8")
        out.append((name.encode("latin-1"), raw))
    return out


def valid(*extra: tuple[str, str | bytes]) -> list[tuple[bytes, bytes]]:
    return hdrs(("X-User-Id", "alice"), ("X-Tenant-Id", "tenant-a"), *extra)


ACCEPTED: list[tuple[str, list[tuple[bytes, bytes]], tuple[str, str, frozenset[str]]]] = [
    ("user_and_tenant", valid(), ("tenant-a", "alice", NONE)),
    (
        "lowercase_names_on_wire",
        hdrs(("x-user-id", "alice"), ("x-tenant-id", "tenant-a")),
        ("tenant-a", "alice", NONE),
    ),
    ("admin_role", valid(("X-User-Roles", "DKMS_ADMIN")), ("tenant-a", "alice", ADMIN)),
    (
        "mixed_roles_admin_recognized",
        valid(("X-User-Roles", "DKMS_ADMIN, foo")),
        ("tenant-a", "alice", ADMIN),
    ),
    (
        "unknown_roles_grant_nothing",
        valid(("X-User-Roles", "foo,bar")),
        ("tenant-a", "alice", NONE),
    ),
    ("empty_roles_header", valid(("X-User-Roles", "")), ("tenant-a", "alice", NONE)),
    (
        "empty_tokens_around_admin",
        valid(("X-User-Roles", ",,DKMS_ADMIN,")),
        ("tenant-a", "alice", ADMIN),
    ),
    (
        "admin_first_then_unknown",
        valid(("X-User-Roles", "DKMS_ADMIN,foo")),
        ("tenant-a", "alice", ADMIN),
    ),
    (
        "admin_after_unknown_is_not_admin",
        valid(("X-User-Roles", "foo, DKMS_ADMIN")),
        ("tenant-a", "alice", NONE),
    ),
    (
        "admin_with_leading_space_alone",
        valid(("X-User-Roles", " DKMS_ADMIN")),
        ("tenant-a", "alice", NONE),
    ),
    (
        "admin_with_trailing_space_alone",
        valid(("X-User-Roles", "DKMS_ADMIN ")),
        ("tenant-a", "alice", NONE),
    ),
    (
        "lowercase_admin_is_not_admin",
        valid(("X-User-Roles", "dkms_admin")),
        ("tenant-a", "alice", NONE),
    ),
    (
        "mixed_case_admin_is_not_admin",
        valid(("X-User-Roles", "Dkms_Admin")),
        ("tenant-a", "alice", NONE),
    ),
    (
        "id_at_128_chars",
        hdrs(("X-User-Id", "u" * 128), ("X-Tenant-Id", "t")),
        ("t", "u" * 128, NONE),
    ),
    (
        "utf8_id_accepted",
        hdrs(("X-User-Id", "usuario-ñ"), ("X-Tenant-Id", "tenant-a")),
        ("tenant-a", "usuario-ñ", NONE),
    ),
]

REJECTED: list[tuple[str, list[tuple[bytes, bytes]]]] = [
    ("missing_user", hdrs(("X-Tenant-Id", "tenant-a"))),
    ("missing_tenant", hdrs(("X-User-Id", "alice"))),
    ("missing_both", []),
    ("empty_user", hdrs(("X-User-Id", ""), ("X-Tenant-Id", "tenant-a"))),
    ("blank_user", hdrs(("X-User-Id", "   "), ("X-Tenant-Id", "tenant-a"))),
    ("blank_tenant", hdrs(("X-User-Id", "alice"), ("X-Tenant-Id", "\t"))),
    ("leading_space_user", hdrs(("X-User-Id", " alice"), ("X-Tenant-Id", "tenant-a"))),
    ("trailing_space_user", hdrs(("X-User-Id", "alice "), ("X-Tenant-Id", "tenant-a"))),
    ("trailing_space_tenant", hdrs(("X-User-Id", "alice"), ("X-Tenant-Id", "tenant-a "))),
    ("duplicate_user_same_case", valid(("X-User-Id", "alice"))),
    ("duplicate_user_differing_case", valid(("x-user-id", "alice"))),
    ("duplicate_user_different_values", valid(("X-USER-ID", "bob"))),
    ("duplicate_tenant_same_case", valid(("X-Tenant-Id", "tenant-b"))),
    ("duplicate_tenant_differing_case", valid(("x-tenant-id", "tenant-b"))),
    ("duplicate_roles", valid(("X-User-Roles", "DKMS_ADMIN"), ("x-user-roles", "foo"))),
    ("nul_in_user", hdrs(("X-User-Id", "al\x00ice"), ("X-Tenant-Id", "tenant-a"))),
    ("del_in_user", hdrs(("X-User-Id", "al\x7fice"), ("X-Tenant-Id", "tenant-a"))),
    ("c1_in_tenant", hdrs(("X-User-Id", "alice"), ("X-Tenant-Id", "ten\x85ant"))),
    ("bidi_override_in_user", hdrs(("X-User-Id", "‮eciltn"), ("X-Tenant-Id", "tenant-a"))),
    ("bidi_isolate_in_tenant", hdrs(("X-User-Id", "alice"), ("X-Tenant-Id", "t⁦a"))),
    ("user_129_chars", hdrs(("X-User-Id", "u" * 129), ("X-Tenant-Id", "tenant-a"))),
    ("tenant_129_chars", hdrs(("X-User-Id", "alice"), ("X-Tenant-Id", "t" * 129))),
    ("invalid_utf8_user", hdrs(("X-User-Id", b"\xff\xfe"), ("X-Tenant-Id", "tenant-a"))),
    ("reserved_worker_id", hdrs(("X-User-Id", SYSTEM_WORKER_USER_ID), ("X-Tenant-Id", "tenant-a"))),
    (
        "reserved_namespace_other",
        hdrs(("X-User-Id", "system:scheduler"), ("X-Tenant-Id", "tenant-a")),
    ),
    ("reserved_namespace_case", hdrs(("X-User-Id", "System:Worker"), ("X-Tenant-Id", "tenant-a"))),
    (
        "reserved_fullwidth_colon",
        hdrs(("X-User-Id", "system\uff1aworker"), ("X-Tenant-Id", "tenant-a")),
    ),
    ("reserved_long_s", hdrs(("X-User-Id", "\u017fystem:worker"), ("X-Tenant-Id", "tenant-a"))),
    ("reserved_uppercase_namespace", hdrs(("X-User-Id", "SYSTEM:x"), ("X-Tenant-Id", "tenant-a"))),
]


@pytest.mark.parametrize(("case", "headers", "expected"), ACCEPTED, ids=[c[0] for c in ACCEPTED])
def test_valid_headers_build_identity(
    case: str, headers: list[tuple[bytes, bytes]], expected: tuple[str, str, frozenset[str]]
) -> None:
    identity = parse_trusted_headers(headers, REQUEST_ID)
    assert (identity.tenant_id, identity.user_id, identity.roles) == expected
    assert identity.request_id == REQUEST_ID


@pytest.mark.parametrize(("case", "headers"), REJECTED, ids=[c[0] for c in REJECTED])
def test_invalid_headers_are_rejected(case: str, headers: list[tuple[bytes, bytes]]) -> None:
    with pytest.raises(IdentityRejectedError):
        parse_trusted_headers(headers, REQUEST_ID)


def test_length_limit_is_exactly_128_characters() -> None:
    assert (
        parse_trusted_headers(
            hdrs(("X-User-Id", "u" * 128), ("X-Tenant-Id", "t" * 128)), REQUEST_ID
        ).user_id
        == "u" * 128
    )
    with pytest.raises(IdentityRejectedError):
        parse_trusted_headers(hdrs(("X-User-Id", "u" * 129), ("X-Tenant-Id", "t")), REQUEST_ID)


@pytest.mark.parametrize(
    "user_id",
    [
        SYSTEM_WORKER_USER_ID,
        "system:x",
        "SYSTEM:worker",
        "system\uff1aworker",
        "\u017fystem:worker",
    ],
)
def test_reserved_system_namespace_is_never_accepted_from_headers(user_id: str) -> None:
    assert is_reserved_user_id(user_id)
    with pytest.raises(IdentityRejectedError):
        parse_trusted_headers(hdrs(("X-User-Id", user_id), ("X-Tenant-Id", "tenant-a")), REQUEST_ID)


def test_nfkc_lookalikes_of_reserved_prefix_are_reserved_but_plain_names_are_not() -> None:
    assert is_reserved_user_id("system\uff1aworker")
    assert is_reserved_user_id("\u017fystem:worker")
    assert not is_reserved_user_id("systems-team")
    assert not is_reserved_user_id("my system:user")


def test_worker_identity_is_internal_and_grants_no_admin() -> None:
    worker = system_worker_identity("tenant-a", REQUEST_ID)
    assert worker.user_id == SYSTEM_WORKER_USER_ID
    assert worker.roles == NONE
    assert not worker.is_admin


def test_identity_context_request_id_must_be_valid() -> None:
    with pytest.raises(ValidationError, match="request_id"):
        IdentityContext(tenant_id="t", user_id="u", roles=NONE, request_id=" bad")


def test_auth_mode_other_than_trusted_headers_is_rejected_at_settings() -> None:
    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, auth_mode="jwt")  # type: ignore[arg-type]


# --- FastAPI dependency wiring (no database) -------------------------------------------------

SENTINEL_TITLE = "SENTINEL_FOREIGN_TITLE_4242"


def _identity_app() -> FastAPI:
    app = create_app(Settings(_env_file=None))

    @app.get("/test/whoami")
    def whoami(identity: Annotated[IdentityContext, Depends(get_identity)]) -> dict[str, object]:
        return {
            "tenant_id": identity.tenant_id,
            "user_id": identity.user_id,
            "is_admin": identity.is_admin,
            "request_id": identity.request_id,
        }

    return app


def test_dependency_returns_identity_with_middleware_request_id() -> None:
    client = TestClient(_identity_app())
    response = client.get(
        "/test/whoami",
        headers={"X-User-Id": "alice", "X-Tenant-Id": "tenant-a", "X-User-Roles": "DKMS_ADMIN"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["tenant_id"] == "tenant-a"
    assert body["user_id"] == "alice"
    assert body["is_admin"] is True
    assert body["request_id"] == response.headers["X-Request-ID"]


def test_dependency_generates_request_id_when_client_sends_unsafe_one() -> None:
    client = TestClient(_identity_app())
    response = client.get(
        "/test/whoami",
        headers={"X-User-Id": "alice", "X-Tenant-Id": "tenant-a", "X-Request-ID": "bad id!"},
    )
    assert response.status_code == 200
    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    assert response.json()["request_id"] != "bad id!"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Tenant-Id": "tenant-a"},
        {"X-User-Id": " alice", "X-Tenant-Id": "tenant-a"},
        {"X-User-Id": SYSTEM_WORKER_USER_ID, "X-Tenant-Id": "tenant-a"},
    ],
    ids=["none", "no_user", "whitespace_user", "reserved_worker"],
)
def test_dependency_returns_generic_401_without_echoing_values(headers: dict[str, str]) -> None:
    client = TestClient(_identity_app(), raise_server_exceptions=False)
    response = client.get("/test/whoami", headers={**headers, "X-Foo": SENTINEL_TITLE})
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == "UNAUTHENTICATED"
    assert body["detail"] == "Authentication is required."
    assert SENTINEL_TITLE not in response.text
    assert SYSTEM_WORKER_USER_ID not in response.text


def test_dependency_rejects_duplicate_headers_with_401() -> None:
    client = TestClient(_identity_app(), raise_server_exceptions=False)
    response = client.get(
        "/test/whoami",
        headers=[
            ("X-User-Id", "alice"),
            ("x-user-id", "bob"),
            ("X-Tenant-Id", "tenant-a"),
        ],
    )
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"


def test_rejection_is_logged_at_warning_with_reason_and_request_id_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = TestClient(_identity_app(), raise_server_exceptions=False)
    with caplog.at_level(logging.WARNING, logger="dkms.api.identity"):
        response = client.get(
            "/test/whoami",
            headers=[
                ("X-User-Id", "alice"),
                ("X-User-Id", "SENTINEL_LOG_VALUE_9001"),
                ("X-Tenant-Id", "tenant-a"),
            ],
        )
    assert response.status_code == 401
    records = [r for r in caplog.records if r.name == "dkms.api.identity"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert "reason=duplicate X-User-Id header" in message
    assert f"request_id={response.headers['X-Request-ID']}" in message
    assert "SENTINEL_LOG_VALUE_9001" not in caplog.text


def test_missing_application_settings_is_500_problem_not_bare_error() -> None:
    app = _identity_app()
    delattr(app.state, "settings")
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/test/whoami", headers={"X-User-Id": "alice", "X-Tenant-Id": "tenant-a"})
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "INTERNAL_ERROR"
