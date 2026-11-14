"""Shared fixtures and Env of the S11-028b audit tests (moved in S11-017b, unchanged)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionService
from dkms.application.document_service import DocumentService
from dkms.application.read_service import ReadService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body

ALICE = factories.USER_ALICE


BOB = factories.USER_BOB


TEXT = b"Solicitud de permiso, auditoria.\n"


SECRET_TITLE = "Zeta confidential permit title"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class Env:
    def __init__(self, *, engine: Engine, owner: Engine, settings: Settings, store: Any) -> None:
        self.engine = engine
        self.owner = owner
        self.settings = settings
        self.store = store
        self.tenant = f"tenant-{uuid4().hex[:12]}"
        self.factory = build_sessionmaker(engine)

    def app(self) -> FastAPI:
        return create_app(
            self.settings,
            services=ServiceContainer(
                self.settings,
                document_service=DocumentService(self.factory, self.store, self.settings),
                version_service=VersionService(self.factory, self.store, self.settings),
                read_service=ReadService(self.factory, self.store, self.settings),
                collection_service=CollectionService(self.factory),
            ),
        )

    def call(
        self,
        app: FastAPI,
        method: str,
        path: str,
        *,
        user: str | None = ALICE,
        tenant: str | None = None,
        omit_tenant: bool = False,
        json_body: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        request_headers: dict[str, str] = {}
        if user is not None:
            request_headers["X-User-Id"] = user
        if not omit_tenant:
            request_headers["X-Tenant-Id"] = self.tenant if tenant is None else tenant
        request_headers.update(headers or {})
        client = TestClient(app, raise_server_exceptions=False)
        return client.request(
            method, path, json=json_body, content=content, headers=request_headers
        )

    def upload(
        self,
        app: FastAPI,
        *,
        key: str | None = None,
        metadata: dict[str, Any] | None = None,
        file_bytes: bytes = TEXT,
        user: str = ALICE,
        path: str = "/v1/documents",
    ) -> Any:
        meta = {"title": SECRET_TITLE, "language": "en"} if metadata is None else metadata
        body = upload_body(
            file_bytes,
            filename="secret-guide.txt",
            metadata=json.dumps(meta).encode("utf-8"),
        )
        return self.call(
            app,
            "POST",
            path,
            user=user,
            content=body,
            headers={
                "Idempotency-Key": key or f"k-{uuid4().hex[:20]}",
                "Content-Type": CONTENT_TYPE,
            },
        )

    def upload_ok(self, app: FastAPI) -> str:
        response = self.upload(app)
        assert response.status_code == 202, response.text
        document_id: str = response.json()["document_id"]
        return document_id

    def audit(
        self, *, action: str | None = None, request_id: str | None = None
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = :t"]
        params: dict[str, Any] = {"t": self.tenant}
        if action is not None:
            clauses.append("action = :a")
            params["a"] = action
        if request_id is not None:
            clauses.append("request_id = :r")
            params["r"] = request_id
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT action, outcome, document_id::text AS document_id, "
                    "document_version_id::text AS document_version_id, "
                    "collection_id::text AS collection_id, actor_user_id, request_id, metadata "
                    f"FROM audit_events WHERE {' AND '.join(clauses)} ORDER BY occurred_at, id"
                ),
                params,
            ).mappings()
            return [dict(row) for row in rows]

    def count(self, table: str) -> int:
        with self.engine.connect() as conn:
            value = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"), {"t": self.tenant}
            ).scalar_one()
        return int(value)


@pytest.fixture(scope="module")
def engine(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(_sqla(migrated_db.runtime_dsn), pool_size=5, max_overflow=10)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def owner(migrated_db: Any) -> Iterator[Engine]:
    eng = create_engine(migrated_db.migrator_sqlalchemy_url)
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture
def env(
    migrated_db: Any, engine: Engine, owner: Engine, s3_store: Any, s3_test_settings: Settings
) -> Env:
    # The service container builds its own engine from settings, so the DSN must be the real one
    # (str(engine.url) masks the password).
    settings = s3_test_settings.model_copy(
        update={
            "environment": "test",
            "database_url": SecretStr(_sqla(migrated_db.runtime_dsn)),
        }
    )
    return Env(engine=engine, owner=owner, settings=settings, store=s3_store)
