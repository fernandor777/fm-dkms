"""DEV-ONLY identity fixture (DKMS_DEV_IDENTITY): settings guard, dependency fallback and logging.

The fixture applies only when a request carries none of X-User-Id, X-Tenant-Id or X-User-Roles.
Any identity header, full, partial or duplicate, goes through the normal trusted-header parser.
"""

from __future__ import annotations

import logging
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from dkms.api.dependencies import get_identity
from dkms.config import Settings
from dkms.domain.identity import (
    DEV_IDENTITY_TENANT_ID,
    DEV_IDENTITY_USER_ID,
    IdentityContext,
    is_reserved_user_id,
)
from dkms.main import create_app

pytestmark = pytest.mark.unit

AUDIT_KEY = "test-audit-hash-key-0123456789abcdef-x"


def _app(*, dev_identity: bool) -> FastAPI:
    app = create_app(Settings(_env_file=None, dev_identity=dev_identity))

    @app.get("/test/whoami")
    def whoami(identity: Annotated[IdentityContext, Depends(get_identity)]) -> dict[str, object]:
        return {
            "tenant_id": identity.tenant_id,
            "user_id": identity.user_id,
            "roles": sorted(identity.roles),
            "is_admin": identity.is_admin,
            "request_id": identity.request_id,
        }

    return app


# --- settings -----------------------------------------------------------------------------


def test_dev_identity_defaults_to_false() -> None:
    assert Settings(_env_file=None).dev_identity is False


def test_dev_identity_env_var_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_DEV_IDENTITY", "true")
    assert Settings(_env_file=None).dev_identity is True


@pytest.mark.parametrize("environment", ["development", "test"])
def test_dev_identity_allowed_outside_production(environment: str) -> None:
    settings = Settings(_env_file=None, environment=environment, dev_identity=True)  # type: ignore[arg-type]
    assert settings.dev_identity is True


def test_dev_identity_rejected_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_AUDIT_HASH_KEY", AUDIT_KEY)
    with pytest.raises(ValueError, match="DKMS_DEV_IDENTITY"):
        Settings(_env_file=None, environment="production", dev_identity=True)


def test_production_without_dev_identity_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DKMS_AUDIT_HASH_KEY", AUDIT_KEY)
    settings = Settings(_env_file=None, environment="production", dev_identity=False)
    assert settings.dev_identity is False


def test_redacted_view_includes_non_secret_dev_identity_flag() -> None:
    view = Settings(_env_file=None, dev_identity=True).redacted()
    assert view["dev_identity"] is True
    assert Settings(_env_file=None).redacted()["dev_identity"] is False


def test_fixture_ids_are_valid_and_outside_reserved_namespace() -> None:
    assert DEV_IDENTITY_USER_ID == "dev-user"
    assert DEV_IDENTITY_TENANT_ID == "dev-tenant"
    assert not is_reserved_user_id(DEV_IDENTITY_USER_ID)


# --- dependency ---------------------------------------------------------------------------


def test_fixture_identity_when_enabled_and_no_identity_headers() -> None:
    client = TestClient(_app(dev_identity=True))
    response = client.get("/test/whoami")
    assert response.status_code == 200
    body = response.json()
    assert body["user_id"] == DEV_IDENTITY_USER_ID
    assert body["tenant_id"] == DEV_IDENTITY_TENANT_ID
    assert body["roles"] == []
    assert body["is_admin"] is False
    assert body["request_id"] == response.headers["X-Request-ID"]


def test_no_headers_is_401_when_fixture_disabled() -> None:
    client = TestClient(_app(dev_identity=False))
    assert client.get("/test/whoami").status_code == 401


def test_partial_header_is_401_even_with_fixture_enabled() -> None:
    client = TestClient(_app(dev_identity=True))
    assert client.get("/test/whoami", headers={"X-User-Id": "alice"}).status_code == 401


def test_roles_only_is_401_even_with_fixture_enabled() -> None:
    client = TestClient(_app(dev_identity=True))
    response = client.get("/test/whoami", headers={"X-User-Roles": "DKMS_ADMIN"})
    assert response.status_code == 401


def test_full_headers_win_over_fixture() -> None:
    client = TestClient(_app(dev_identity=True))
    response = client.get(
        "/test/whoami",
        headers={"X-User-Id": "alice", "X-Tenant-Id": "tenant-a", "X-User-Roles": "DKMS_ADMIN"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["user_id"] == "alice"
    assert body["tenant_id"] == "tenant-a"
    assert body["is_admin"] is True


def test_duplicate_user_header_still_rejected_with_fixture_enabled() -> None:
    client = TestClient(_app(dev_identity=True))
    response = client.get(
        "/test/whoami",
        headers=[
            ("X-User-Id", "alice"),
            ("x-user-id", "bob"),
            ("X-Tenant-Id", "tenant-a"),
        ],
    )
    assert response.status_code == 401


def test_fixture_use_logs_warning_without_header_values(caplog: pytest.LogCaptureFixture) -> None:
    client = TestClient(_app(dev_identity=True))
    with caplog.at_level(logging.WARNING, logger="dkms.api.identity"):
        response = client.get("/test/whoami")
    assert response.status_code == 200
    records = [r for r in caplog.records if r.name == "dkms.api.identity"]
    assert len(records) == 1
    message = records[0].getMessage()
    assert records[0].levelno == logging.WARNING
    assert message == f"dev identity used request_id={response.headers['X-Request-ID']}"
    assert DEV_IDENTITY_USER_ID not in message
    assert DEV_IDENTITY_TENANT_ID not in message


# --- startup warning ----------------------------------------------------------------------


def test_startup_warning_logged_when_dev_identity_enabled(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="dkms.main"):
        create_app(Settings(_env_file=None, dev_identity=True))
    messages = [r.getMessage() for r in caplog.records if r.name == "dkms.main"]
    assert any("DEV-ONLY identity fixture is enabled" in m for m in messages)


def test_startup_warning_not_logged_when_dev_identity_disabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="dkms.main"):
        create_app(Settings(_env_file=None, dev_identity=False))
    assert not [r for r in caplog.records if r.name == "dkms.main"]
