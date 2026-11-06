"""MVP-014: authorized metadata, history and original download APIs over HTTP.

Real PostgreSQL (runtime role for reads, migrator role for SQL fixtures that need controlled
timestamps or lifecycle changes) and real S3 through the HTTP emulator. Requests go through
Starlette's TestClient, so identity parsing, problem handlers and the streaming response run for
real. Uploads go through the real POST routes; the remaining setup uses owner-role SQL.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import boto3  # type: ignore[import-untyped]
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.api.services import ServiceContainer
from dkms.application.document_service import DocumentService
from dkms.application.read_service import ReadService
from dkms.application.version_service import VersionService
from dkms.config import Settings
from dkms.main import create_app
from fixtures.uploads.builders import CONTENT_TYPE, upload_body

pytestmark = pytest.mark.integration

PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
TEXT_V1 = b"Solicitud de permiso, version uno.\n"
TEXT_V2 = b"Solicitud de permiso, version dos.\n"
TEXT_V3 = b"Solicitud de permiso, version tres.\n"
MAX_FILE = 64 * 1024
TITLE_PRIVATE = "Alice private permit notes"
TITLE_TENANT = "Shared permit procedure"


def _sqla(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


class Env:
    """Helpers for one tenant. Each test uses a fresh tenant ID."""

    def __init__(
        self,
        *,
        engine: Engine,
        owner: Engine,
        settings: Settings,
        store: Any,
        tenant: str,
        temp_root: Path,
    ) -> None:
        self.engine = engine
        self.owner = owner
        self.settings = settings
        self.store = store
        self.tenant = tenant
        self.temp_root = temp_root
        self.factory = build_sessionmaker(engine)

    # -- app and requests ------------------------------------------------------

    def app(self) -> FastAPI:
        documents = DocumentService(self.factory, self.store, self.settings)
        versions = VersionService(self.factory, self.store, self.settings)
        reads = ReadService(self.factory, self.store, self.settings)
        return create_app(
            self.settings,
            services=ServiceContainer(
                self.settings,
                document_service=documents,
                version_service=versions,
                read_service=reads,
            ),
        )

    def get(
        self,
        app: FastAPI,
        path: str,
        *,
        user: str = factories.USER_ALICE,
        tenant: str | None = None,
        roles: str | None = None,
    ) -> Any:
        headers = {"X-User-Id": user, "X-Tenant-Id": tenant or self.tenant}
        if roles is not None:
            headers["X-User-Roles"] = roles
        return TestClient(app, raise_server_exceptions=False).get(path, headers=headers)

    def upload(
        self,
        app: FastAPI,
        *,
        file_bytes: bytes = TEXT_V1,
        filename: str = "guide.txt",
        metadata: dict[str, Any] | None = None,
        user: str = factories.USER_ALICE,
    ) -> dict[str, Any]:
        body = upload_body(
            file_bytes,
            filename=filename,
            metadata=json.dumps(metadata).encode("utf-8") if metadata is not None else None,
        )
        response = TestClient(app, raise_server_exceptions=False).post(
            "/v1/documents",
            content=body,
            headers={
                "X-User-Id": user,
                "X-Tenant-Id": self.tenant,
                "Idempotency-Key": f"read-key-{uuid4().hex[:20]}",
                "Content-Type": CONTENT_TYPE,
            },
        )
        assert response.status_code == 202, response.text
        result: dict[str, Any] = response.json()
        return result

    def append(
        self,
        app: FastAPI,
        document_id: str,
        *,
        expected: str,
        file_bytes: bytes,
        user: str = factories.USER_ALICE,
    ) -> dict[str, Any]:
        metadata = json.dumps({"expected_current_version_id": expected}).encode("utf-8")
        body = upload_body(file_bytes, filename="guide.txt", metadata=metadata)
        response = TestClient(app, raise_server_exceptions=False).post(
            f"/v1/documents/{document_id}/versions",
            content=body,
            headers={
                "X-User-Id": user,
                "X-Tenant-Id": self.tenant,
                "Idempotency-Key": f"read-append-{uuid4().hex[:20]}",
                "Content-Type": CONTENT_TYPE,
            },
        )
        assert response.status_code == 202, response.text
        result: dict[str, Any] = response.json()
        return result

    # -- owner-role fixtures -----------------------------------------------------

    def sql(self, statement: str, **params: Any) -> None:
        with self.owner.begin() as conn:
            conn.execute(text(statement), {"t": self.tenant, **params})

    def insert_document(
        self,
        *,
        owner: str = factories.USER_ALICE,
        title: str,
        created_at: datetime,
        visibility: str = "PRIVATE",
        doc_type: str | None = None,
        lifecycle: str = "ACTIVE",
    ) -> UUID:
        doc_id = uuid4()
        self.sql(
            """
            INSERT INTO documents (id, tenant_id, owner_user_id, title, doc_type, language,
                metadata, visibility, lifecycle_status, row_revision, created_by,
                created_at, updated_at)
            VALUES (:id, :t, :u, :title, :doc_type, 'en', '{}'::jsonb, :vis, :life, 1, :u,
                :ts, :ts)
            """,
            id=doc_id,
            u=owner,
            title=title,
            doc_type=doc_type,
            vis=visibility,
            life=lifecycle,
            ts=created_at,
        )
        return doc_id

    def insert_collection(
        self, *, owner: str = factories.USER_ALICE, lifecycle: str = "ACTIVE"
    ) -> UUID:
        collection_id = uuid4()
        self.sql(
            """
            INSERT INTO collections (id, tenant_id, owner_user_id, name, visibility,
                lifecycle_status, row_revision, created_by)
            VALUES (:id, :t, :u, 'Test collection', 'PRIVATE', :life, 1, :u)
            """,
            id=collection_id,
            u=owner,
            life=lifecycle,
        )
        return collection_id

    def attach(self, collection_id: UUID, document_id: UUID) -> None:
        self.sql(
            """
            INSERT INTO collection_documents (tenant_id, collection_id, document_id, added_by)
            VALUES (:t, :c, :d, :u)
            """,
            c=collection_id,
            d=document_id,
            u=factories.USER_ALICE,
        )

    def set_lifecycle(self, document_id: UUID, lifecycle: str) -> None:
        self.sql(
            "UPDATE documents SET lifecycle_status = :life WHERE tenant_id = :t AND id = :d",
            life=lifecycle,
            d=document_id,
        )

    # -- inspection ------------------------------------------------------------------

    def object_key(self, version_id: str) -> str:
        with self.engine.connect() as conn:
            value = conn.execute(
                text("SELECT object_key FROM document_versions WHERE tenant_id = :t AND id = :v"),
                {"t": self.tenant, "v": UUID(version_id)},
            ).scalar_one()
        return str(value)

    def audit_rows(self, action: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT action, outcome, document_id, document_version_id, metadata
                    FROM audit_events WHERE tenant_id = :t AND action = :a
                    ORDER BY occurred_at
                    """
                ),
                {"t": self.tenant, "a": action},
            ).mappings()
            return [dict(row) for row in rows]

    def s3(self) -> Any:
        assert self.settings.s3_access_key_id is not None
        return boto3.session.Session().client(
            "s3",
            endpoint_url=self.settings.s3_endpoint_url,
            region_name=self.settings.s3_region,
            aws_access_key_id=self.settings.s3_access_key_id.get_secret_value(),
            aws_secret_access_key=self.settings.s3_secret_access_key.get_secret_value(),  # type: ignore[union-attr]
        )


def assert_problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["status"] == status
    assert body["code"] == code
    assert body["request_id"] == response.headers["x-request-id"]
    return body


def not_found_body(response: Any) -> dict[str, Any]:
    """The uniform 404 body with the request ID removed (it differs per request)."""
    body = assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
    body.pop("request_id")
    return body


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
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "tmp-root"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    yield root
    leftovers = list(root.iterdir())
    assert leftovers == [], f"temp entries left behind: {leftovers}"


@pytest.fixture
def env(
    migrated_db: Any,
    engine: Engine,
    owner: Engine,
    s3_store: Any,
    s3_test_settings: Settings,
    temp_root: Path,
) -> Env:
    settings = s3_test_settings.model_copy(
        update={
            "environment": "test",
            "database_url": SecretStr(_sqla(migrated_db.runtime_dsn)),
            "max_upload_bytes": MAX_FILE,
            "metadata_max_bytes": 4096,
            "upload_multipart_overhead_bytes": 16 * 1024,
        }
    )
    return Env(
        engine=engine,
        owner=owner,
        settings=settings,
        store=s3_store,
        tenant=f"tenant-{uuid4().hex[:12]}",
        temp_root=temp_root,
    )


@pytest.fixture
def seeded(env: Env) -> dict[str, Any]:
    """Alice uploads a PRIVATE doc (v1) and a TENANT doc (v1) through the real route."""
    app = env.app()
    private = env.upload(app, metadata=valid_create_metadata_dict(TITLE_PRIVATE))
    tenant_doc = env.upload(
        app,
        file_bytes=TEXT_V1,
        metadata=valid_create_metadata_dict(TITLE_TENANT, visibility="TENANT"),
    )
    return {"app": app, "private": private, "tenant": tenant_doc}


def valid_create_metadata_dict(title: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"title": title, "language": "en"}
    body.update(extra)
    return body


# ---------------------------------------------------------------------------
# Content: accepted but unindexed, history, immutability of older versions
# ---------------------------------------------------------------------------


def test_unindexed_upload_is_downloadable_and_byte_identical(env: Env) -> None:
    app = env.app()
    created = env.upload(app, metadata=valid_create_metadata_dict(TITLE_PRIVATE))
    doc_id, version_id = created["document_id"], created["version_id"]

    response = env.get(app, f"/v1/documents/{doc_id}/versions/{version_id}/content")

    assert response.status_code == 200, response.text
    assert response.content == TEXT_V1
    assert response.headers["content-length"] == str(len(TEXT_V1))
    assert response.headers["etag"] == f'"{hashlib.sha256(TEXT_V1).hexdigest()}"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].startswith("attachment; filename=")
    assert response.headers["content-type"].startswith("text/plain")
    # The version is still QUEUED: download does not depend on indexing.
    versions = env.get(app, f"/v1/documents/{doc_id}/versions").json()
    assert versions["items"][0]["index_status"] == "QUEUED"


def test_history_is_newest_first_and_bounded_with_cursor(env: Env) -> None:
    app = env.app()
    created = env.upload(app, metadata=valid_create_metadata_dict(TITLE_PRIVATE))
    doc_id = created["document_id"]
    v2 = env.append(app, doc_id, expected=created["version_id"], file_bytes=TEXT_V2)
    v3 = env.append(app, doc_id, expected=v2["version_id"], file_bytes=TEXT_V3)

    first = env.get(app, f"/v1/documents/{doc_id}/versions?limit=2")
    assert first.status_code == 200, first.text
    page1 = first.json()
    assert set(page1) == {"items", "next_cursor"}
    assert [item["version_number"] for item in page1["items"]] == [3, 2]
    assert page1["items"][0]["id"] == v3["version_id"]
    assert page1["items"][0]["is_current"] is True
    assert page1["items"][0]["is_search"] is False
    assert page1["items"][0]["created_by"] == factories.USER_ALICE
    assert page1["next_cursor"] is not None

    second = env.get(app, f"/v1/documents/{doc_id}/versions?limit=2&cursor={page1['next_cursor']}")
    assert second.status_code == 200, second.text
    page2 = second.json()
    assert [item["version_number"] for item in page2["items"]] == [1]
    assert page2["items"][0]["id"] == created["version_id"]
    assert page2["items"][0]["is_current"] is False
    assert page2["next_cursor"] is None


def test_older_version_content_is_unchanged_after_a_new_version(env: Env) -> None:
    app = env.app()
    created = env.upload(app, metadata=valid_create_metadata_dict(TITLE_PRIVATE))
    doc_id = created["document_id"]
    env.append(app, doc_id, expected=created["version_id"], file_bytes=TEXT_V2)

    old = env.get(app, f"/v1/documents/{doc_id}/versions/{created['version_id']}/content")

    assert old.status_code == 200
    assert old.content == TEXT_V1


def test_forged_document_and_other_document_version_is_404(env: Env) -> None:
    app = env.app()
    doc_a = env.upload(app, metadata=valid_create_metadata_dict("Document A"))
    doc_b = env.upload(app, metadata=valid_create_metadata_dict("Document B"), file_bytes=TEXT_V2)

    response = env.get(
        app, f"/v1/documents/{doc_a['document_id']}/versions/{doc_b['version_id']}/content"
    )

    assert_problem(response, 404, "DOCUMENT_NOT_FOUND")
    assert "originals/" not in response.text


def test_unknown_version_and_unknown_document_have_the_same_body(env: Env) -> None:
    app = env.app()
    created = env.upload(app, metadata=valid_create_metadata_dict(TITLE_PRIVATE))
    unknown_version = env.get(
        app, f"/v1/documents/{created['document_id']}/versions/{uuid4()}/content"
    )
    unknown_document = env.get(app, f"/v1/documents/{uuid4()}/versions/{uuid4()}/content")

    assert not_found_body(unknown_version) == not_found_body(unknown_document)


# ---------------------------------------------------------------------------
# Tenant and owner authorization
# ---------------------------------------------------------------------------


def test_same_user_id_in_another_tenant_sees_nothing(env: Env, seeded: dict[str, Any]) -> None:
    app = seeded["app"]
    other_tenant = f"tenant-other-{uuid4().hex[:10]}"
    doc_id = seeded["private"]["document_id"]
    version_id = seeded["private"]["version_id"]

    listing = env.get(app, "/v1/documents", tenant=other_tenant)
    detail = env.get(app, f"/v1/documents/{doc_id}", tenant=other_tenant)
    versions = env.get(app, f"/v1/documents/{doc_id}/versions", tenant=other_tenant)
    content = env.get(
        app, f"/v1/documents/{doc_id}/versions/{version_id}/content", tenant=other_tenant
    )

    assert listing.status_code == 200
    assert listing.json() == {"items": [], "next_cursor": None}
    expected = not_found_body(detail)
    assert not_found_body(versions) == expected
    assert not_found_body(content) == expected
    assert TITLE_PRIVATE not in detail.text


def test_bob_in_same_tenant_reads_tenant_documents_but_not_private_ones(
    env: Env, seeded: dict[str, Any]
) -> None:
    app = seeded["app"]
    bob = factories.USER_BOB
    tenant_id = seeded["tenant"]["document_id"]
    tenant_version = seeded["tenant"]["version_id"]
    private_id = seeded["private"]["document_id"]
    private_version = seeded["private"]["version_id"]

    listing = env.get(app, "/v1/documents", user=bob)
    assert listing.status_code == 200
    titles = [item["title"] for item in listing.json()["items"]]
    assert titles == [TITLE_TENANT]

    assert env.get(app, f"/v1/documents/{tenant_id}", user=bob).status_code == 200
    assert env.get(app, f"/v1/documents/{tenant_id}/versions", user=bob).status_code == 200
    content = env.get(app, f"/v1/documents/{tenant_id}/versions/{tenant_version}/content", user=bob)
    assert content.status_code == 200
    assert content.content == TEXT_V1

    private_detail = env.get(app, f"/v1/documents/{private_id}", user=bob)
    private_versions = env.get(app, f"/v1/documents/{private_id}/versions", user=bob)
    private_content = env.get(
        app, f"/v1/documents/{private_id}/versions/{private_version}/content", user=bob
    )
    expected = not_found_body(private_detail)
    assert not_found_body(private_versions) == expected
    assert not_found_body(private_content) == expected
    assert TITLE_PRIVATE not in private_detail.text


def test_tenant_admin_reads_all_documents_of_the_tenant(env: Env, seeded: dict[str, Any]) -> None:
    app = seeded["app"]
    admin = factories.USER_ADMIN

    listing = env.get(app, "/v1/documents", user=admin, roles="DKMS_ADMIN")

    titles = {item["title"] for item in listing.json()["items"]}
    assert titles == {TITLE_PRIVATE, TITLE_TENANT}
    private_id = seeded["private"]["document_id"]
    private_version = seeded["private"]["version_id"]
    content = env.get(
        app,
        f"/v1/documents/{private_id}/versions/{private_version}/content",
        user=admin,
        roles="DKMS_ADMIN",
    )
    assert content.status_code == 200


# ---------------------------------------------------------------------------
# Lists: pagination, filters, collections, archived documents, shape
# ---------------------------------------------------------------------------


def test_equal_created_at_pages_have_no_duplicates_or_skips(env: Env) -> None:
    app = env.app()
    stamp = datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
    ids = [env.insert_document(title=f"Same time {i}", created_at=stamp) for i in range(5)]

    collected: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        query = "/v1/documents?limit=2" + (f"&cursor={cursor}" if cursor else "")
        response = env.get(app, query)
        assert response.status_code == 200, response.text
        body = response.json()
        collected.extend(item["id"] for item in body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
        assert pages < 10
    assert pages == 3
    assert len(collected) == len(set(collected)) == 5
    assert set(collected) == {str(i) for i in ids}
    # Equal timestamps are ordered by id, descending.
    assert collected == sorted(collected, reverse=True)


def test_next_cursor_is_null_on_the_last_page_and_absent_totals(
    env: Env, seeded: dict[str, Any]
) -> None:
    app = seeded["app"]

    response = env.get(app, "/v1/documents?limit=1")

    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    assert len(body["items"]) == 1
    assert body["next_cursor"] is not None
    last = env.get(app, f"/v1/documents?limit=1&cursor={body['next_cursor']}").json()
    assert len(last["items"]) == 1
    assert last["next_cursor"] is None
    for key in ("total", "count", "total_count"):
        assert key not in response.text


def test_cursor_tampering_and_wrong_kind_are_validation_errors(
    env: Env, seeded: dict[str, Any]
) -> None:
    app = seeded["app"]
    doc_id = seeded["private"]["document_id"]
    env.append(app, doc_id, expected=seeded["private"]["version_id"], file_bytes=TEXT_V2)
    doc_cursor = env.get(app, "/v1/documents?limit=1").json()["next_cursor"]
    version_cursor = env.get(app, f"/v1/documents/{doc_id}/versions?limit=1").json()["next_cursor"]
    assert doc_cursor is not None and version_cursor is not None

    flipped = version_cursor[:-1] + ("A" if version_cursor[-1] != "A" else "B")
    for cursor in ("not-a-cursor!!", flipped, version_cursor):
        response = env.get(app, f"/v1/documents?cursor={cursor}")
        assert_problem(response, 422, "VALIDATION_ERROR")

    response = env.get(app, f"/v1/documents/{doc_id}/versions?cursor={doc_cursor}")
    assert_problem(response, 422, "VALIDATION_ERROR")


def test_doc_type_filter_and_reference_pair(env: Env) -> None:
    app = env.app()
    stamp = datetime(2026, 2, 1, tzinfo=UTC)
    match = env.insert_document(title="Process", created_at=stamp, doc_type="PROCESS_GUIDE")
    env.insert_document(title="Other", created_at=stamp, doc_type="FORM")
    # A reference lives in document_references; insert it through the owner role.
    env.sql(
        """
        INSERT INTO document_references (tenant_id, document_id, ref_type, ref_id, relation_kind)
        VALUES (:t, :d, 'PROCESS_DEFINITION', 'BUILDING_PERMIT', 'RELATED')
        """,
        d=match,
    )

    by_type = env.get(app, "/v1/documents?doc_type=PROCESS_GUIDE").json()
    assert [item["id"] for item in by_type["items"]] == [str(match)]
    assert by_type["items"][0]["references"] == [
        {"ref_type": "PROCESS_DEFINITION", "ref_id": "BUILDING_PERMIT", "relation_kind": "RELATED"}
    ]

    by_ref = env.get(
        app, "/v1/documents?reference_type=PROCESS_DEFINITION&reference_id=BUILDING_PERMIT"
    ).json()
    assert [item["id"] for item in by_ref["items"]] == [str(match)]

    unpaired = env.get(app, "/v1/documents?reference_type=PROCESS_DEFINITION")
    assert_problem(unpaired, 422, "VALIDATION_ERROR")
    unpaired_id = env.get(app, "/v1/documents?reference_id=BUILDING_PERMIT")
    assert_problem(unpaired_id, 422, "VALIDATION_ERROR")


def test_collection_filter_uses_or_semantics(env: Env) -> None:
    app = env.app()
    stamp = datetime(2026, 3, 1, tzinfo=UTC)
    doc_a = env.insert_document(title="In A", created_at=stamp)
    doc_b = env.insert_document(title="In B", created_at=stamp)
    env.insert_document(title="In neither", created_at=stamp)
    coll_a = env.insert_collection()
    coll_b = env.insert_collection()
    env.attach(coll_a, doc_a)
    env.attach(coll_b, doc_b)
    env.attach(coll_b, doc_a)  # doc A is in both: EXISTS must not duplicate it

    response = env.get(app, f"/v1/documents?collection_id={coll_a}&collection_id={coll_b}")

    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["items"]]
    assert sorted(ids) == sorted([str(doc_a), str(doc_b)])
    assert len(ids) == len(set(ids))
    only_a = env.get(app, f"/v1/documents?collection_id={coll_a}").json()
    assert [item["id"] for item in only_a["items"]] == [str(doc_a)]


def test_unauthorized_or_unknown_collection_is_404_with_identical_body(env: Env) -> None:
    app = env.app()
    alice_collection = env.insert_collection(owner=factories.USER_ALICE)

    bob_view = env.get(
        app, f"/v1/documents?collection_id={alice_collection}", user=factories.USER_BOB
    )
    unknown = env.get(app, f"/v1/documents?collection_id={uuid4()}")

    first = assert_problem(bob_view, 404, "COLLECTION_NOT_FOUND")
    second = assert_problem(unknown, 404, "COLLECTION_NOT_FOUND")
    first.pop("request_id")
    second.pop("request_id")
    assert first == second


def test_archived_collection_is_409_for_an_authorized_caller(env: Env) -> None:
    app = env.app()
    archived = env.insert_collection(lifecycle="ARCHIVED")

    response = env.get(app, f"/v1/documents?collection_id={archived}")

    assert_problem(response, 409, "COLLECTION_ARCHIVED")


def test_archived_document_is_hidden_from_list_but_readable_by_id(env: Env) -> None:
    app = env.app()
    created = env.upload(app, metadata=valid_create_metadata_dict(TITLE_PRIVATE))
    doc_id = created["document_id"]
    env.set_lifecycle(UUID(doc_id), "ARCHIVED")

    listing = env.get(app, "/v1/documents").json()
    assert doc_id not in [item["id"] for item in listing["items"]]

    detail = env.get(app, f"/v1/documents/{doc_id}")
    assert detail.status_code == 200
    assert detail.json()["lifecycle_status"] == "ARCHIVED"
    assert env.get(app, f"/v1/documents/{doc_id}/versions").status_code == 200
    content = env.get(app, f"/v1/documents/{doc_id}/versions/{created['version_id']}/content")
    assert content.status_code == 200
    assert content.content == TEXT_V1


def test_responses_never_expose_keys_or_storage_fields(env: Env, seeded: dict[str, Any]) -> None:
    app = seeded["app"]
    doc_id = seeded["private"]["document_id"]
    key = env.object_key(seeded["private"]["version_id"])
    bodies = [
        env.get(app, "/v1/documents").text,
        env.get(app, f"/v1/documents/{doc_id}").text,
        env.get(app, f"/v1/documents/{doc_id}/versions").text,
    ]
    for text_body in bodies:
        assert key not in text_body
        assert "object_key" not in text_body
        assert "originals/" not in text_body


def test_document_view_carries_current_version_processing_summary(
    env: Env, seeded: dict[str, Any]
) -> None:
    app = seeded["app"]

    body = env.get(app, f"/v1/documents/{seeded['private']['document_id']}").json()

    assert body["processing"]["current_version_index_status"] == "QUEUED"
    assert body["processing"]["active_job_status"] == "PENDING"
    assert body["current_version_id"] == seeded["private"]["version_id"]
    assert body["references"] == []


# ---------------------------------------------------------------------------
# Download audit, headers and failure handling
# ---------------------------------------------------------------------------


def test_successful_download_writes_a_success_audit_row(env: Env, seeded: dict[str, Any]) -> None:
    app = seeded["app"]
    doc_id = seeded["private"]["document_id"]
    version_id = seeded["private"]["version_id"]

    response = env.get(app, f"/v1/documents/{doc_id}/versions/{version_id}/content")
    assert response.status_code == 200

    rows = env.audit_rows("VERSION_DOWNLOADED")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "SUCCESS"
    assert str(rows[0]["document_id"]) == doc_id
    assert str(rows[0]["document_version_id"]) == version_id


def test_denied_download_is_audited_without_resource_data(env: Env, seeded: dict[str, Any]) -> None:
    app = seeded["app"]
    doc_id = seeded["private"]["document_id"]
    version_id = seeded["private"]["version_id"]

    response = env.get(
        app, f"/v1/documents/{doc_id}/versions/{version_id}/content", user=factories.USER_BOB
    )
    assert response.status_code == 404

    rows = env.audit_rows("ACCESS_DENIED")
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "DENIED"
    assert str(row["document_id"]) == doc_id
    assert str(row["document_version_id"]) == version_id
    assert row["metadata"] == {"action": "download"}
    serialized = json.dumps(row, default=str)
    assert TITLE_PRIVATE not in serialized


def test_content_disposition_is_one_safe_header_for_hostile_filenames(env: Env) -> None:
    app = env.app()
    names = [
        'quo"te.txt',
        "uniécode مرحبا.txt",
        "semi;colon.txt",
        ("very-long-" * 30) + ".txt",
    ]
    for name in names:
        created = env.upload(
            app, filename=name, metadata=valid_create_metadata_dict(f"Doc {name[:8]}")
        )
        response = env.get(
            app,
            f"/v1/documents/{created['document_id']}/versions/{created['version_id']}/content",
        )
        assert response.status_code == 200, (name, response.text)
        disposition = response.headers["content-disposition"]
        assert disposition.startswith("attachment; ")
        assert "\r" not in disposition and "\n" not in disposition
        assert disposition.isascii()
        assert "filename*=UTF-8" in disposition


def test_missing_object_is_a_sanitized_500_with_failure_audit(
    env: Env, seeded: dict[str, Any]
) -> None:
    app = seeded["app"]
    doc_id = seeded["private"]["document_id"]
    version_id = seeded["private"]["version_id"]
    key = env.object_key(version_id)
    env.store.delete(key)

    response = env.get(app, f"/v1/documents/{doc_id}/versions/{version_id}/content")

    body = assert_problem(response, 500, "INTERNAL_ERROR")
    assert key not in response.text
    assert "http" not in response.text.lower()
    assert "originals/" not in json.dumps(body)
    rows = env.audit_rows("DOWNLOAD_FAILED")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "FAILURE"
    assert rows[0]["metadata"] == {"action": "download", "reason": "object_missing"}
    assert env.audit_rows("VERSION_DOWNLOADED") == []


def test_corrupt_metadata_never_returns_200_with_a_short_body(
    env: Env, seeded: dict[str, Any]
) -> None:
    app = seeded["app"]
    doc_id = seeded["private"]["document_id"]
    version_id = seeded["private"]["version_id"]
    key = env.object_key(version_id)
    bucket = env.settings.s3_bucket
    assert bucket is not None
    env.s3().copy_object(
        Bucket=bucket,
        Key=key,
        CopySource={"Bucket": bucket, "Key": key},
        MetadataDirective="REPLACE",
        ContentType="text/plain",
        Metadata={
            "sha256": hashlib.sha256(TEXT_V1).hexdigest(),
            "size": str(len(TEXT_V1) + 7),
        },
    )

    response = env.get(app, f"/v1/documents/{doc_id}/versions/{version_id}/content")

    assert response.status_code != 200
    assert_problem(response, 500, "INTERNAL_ERROR")
    assert key not in response.text
    rows = env.audit_rows("DOWNLOAD_FAILED")
    assert len(rows) == 1
    assert rows[0]["metadata"]["reason"] == "object_invalid"


def test_every_read_response_is_a_json_envelope_for_lists(env: Env) -> None:
    app = env.app()
    response = env.get(app, "/v1/documents")
    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}
    assert json.loads(response.text)["next_cursor"] is None


def test_document_ids_are_uuid_strings_in_all_responses(env: Env, seeded: dict[str, Any]) -> None:
    app = seeded["app"]
    body = env.get(app, "/v1/documents").json()
    for item in body["items"]:
        UUID(item["id"])
        assert item["owner_user_id"] == factories.USER_ALICE
        assert item["created_at"].endswith("+00:00") or item["created_at"].endswith("Z")


def test_invalid_identity_is_401_on_read_routes(env: Env) -> None:
    app = env.app()
    response = TestClient(app, raise_server_exceptions=False).get("/v1/documents")
    assert_problem(response, 401, "UNAUTHENTICATED")
