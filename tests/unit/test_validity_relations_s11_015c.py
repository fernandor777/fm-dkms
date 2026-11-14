"""S11-015c unit tests: validity dates, relations and their HTTP surface (no database).

Covers the pure rules (range, self relation, vocabularies, audit names), the request DTOs for the
PATCH body, the upload metadata and the relation bodies, the upload request hash (unchanged for
Stage 1 requests), and the routes with fake services: status codes, problem mapping, query and body
checks, and the OpenAPI document. Behaviour over real PostgreSQL lives in
tests/integration/test_validity_relations_s11_015c.py and the HTTP security tests in
tests/security/test_relations_http.py.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError as PydanticValidationError

from dkms.api.errors import ProblemError
from dkms.api.schemas.documents import CreateDocumentMetadata, DocumentVisibilityPatch
from dkms.api.schemas.relations import RelationCreate, RelationView
from dkms.api.services import ServiceContainer
from dkms.api.upload.receiver import parse_metadata_json
from dkms.application.document_relation_service import (
    DocumentRelationError,
    RelationRecord,
)
from dkms.application.document_service import compute_request_hash
from dkms.application.document_visibility_service import DocumentVisibilityError
from dkms.config import Settings
from dkms.domain import ValidationError as DomainValidationError
from dkms.domain import audit
from dkms.domain.documents import (
    CreateDocumentCommand,
    DocumentPatchCommand,
    ValidatedUpload,
    validate_create_document,
)
from dkms.domain.relations import RelationDirection, RelationType, validate_relation_ends
from dkms.domain.validity import validate_validity_range
from dkms.main import create_app

pytestmark = pytest.mark.unit

DOC_ID = UUID("33333333-3333-4333-8333-333333333333")
OTHER_ID = UUID("44444444-4444-4444-8444-444444444444")
HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
D1 = date(2026, 1, 15)
D2 = date(2026, 6, 1)


def _settings() -> Settings:
    return Settings(_env_file=None, environment="test")


# ----------------------------------------------------------------------- pure rules


@pytest.mark.parametrize(
    ("valid_from", "valid_to"),
    [(None, None), (D1, None), (None, D1), (D1, D1), (D1, D2)],
)
def test_validity_range_accepts_absent_equal_and_ordered_dates(
    valid_from: date | None, valid_to: date | None
) -> None:
    validate_validity_range(valid_from, valid_to)


def test_validity_range_refuses_valid_to_before_valid_from_with_the_field_name() -> None:
    with pytest.raises(DomainValidationError) as info:
        validate_validity_range(D2, D1)
    assert info.value.field == "valid_to"


def test_create_command_validity_defaults_to_none_and_is_range_checked() -> None:
    base = {
        "title": "Permit",
        "description": None,
        "doc_type": None,
        "language": "en",
        "visibility": "PRIVATE",
        "metadata": {},
        "references": (),
        "collection_ids": (),
        "source_client": None,
    }
    command = CreateDocumentCommand(**base)
    assert command.valid_from is None and command.valid_to is None
    validate_create_document(command)
    with pytest.raises(DomainValidationError):
        validate_create_document(CreateDocumentCommand(**base, valid_from=D2, valid_to=D1))


def test_relation_ends_refuse_a_self_relation_and_accept_two_documents() -> None:
    validate_relation_ends(DOC_ID, OTHER_ID)
    with pytest.raises(DomainValidationError) as info:
        validate_relation_ends(DOC_ID, DOC_ID)
    assert info.value.field == "target_document_id"


def test_relation_vocabulary_is_the_persisted_set() -> None:
    assert {member.value for member in RelationType} == {
        "SUPERSEDES",
        "AMENDS",
        "REPEALS",
        "RELATED",
    }
    assert {member.value for member in RelationDirection} == {"OUTGOING", "INCOMING"}


def test_audit_vocabulary_has_the_validity_and_relation_actions() -> None:
    assert audit.DOCUMENT_VALIDITY_CHANGED == "DOCUMENT_VALIDITY_CHANGED"
    assert audit.DOCUMENT_RELATION_ADDED == "DOCUMENT_RELATION_ADDED"
    assert audit.DOCUMENT_RELATION_REMOVED == "DOCUMENT_RELATION_REMOVED"


def test_patch_command_names_only_the_fields_the_request_carried() -> None:
    command = DocumentPatchCommand(present=frozenset({"valid_to"}), valid_to=None)
    assert command.present == {"valid_to"}
    assert command.visibility is None and command.valid_from is None


# ----------------------------------------------------------------------- PATCH body DTO


def test_patch_body_accepts_each_field_alone_and_together() -> None:
    assert DocumentVisibilityPatch.model_validate({"visibility": "TENANT"}).to_domain().present == {
        "visibility"
    }
    dated = DocumentVisibilityPatch.model_validate({"valid_from": "2026-01-15"})
    assert dated.valid_from == D1 and dated.valid_to is None
    both = DocumentVisibilityPatch.model_validate(
        {"visibility": "PRIVATE", "valid_from": "2026-01-15", "valid_to": "2026-06-01"}
    ).to_domain()
    assert both.present == {"visibility", "valid_from", "valid_to"}
    assert both.visibility == "PRIVATE" and both.valid_to == D2


def test_patch_explicit_null_for_a_date_is_a_clear_not_an_absence() -> None:
    clear = DocumentVisibilityPatch.model_validate({"valid_to": None}).to_domain()
    assert clear.present == {"valid_to"}
    assert clear.valid_to is None
    assert clear.visibility is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"visibility": None},
        {"visibility": "SHARED"},
        {"valid_from": "2026-02-30"},
        {"valid_from": "15/01/2026"},
        {"valid_from": "2026-01-15T00:00:00"},
        {"valid_from": 20260115},
        {"valid_to": True},
        {"valid_from": "2026-06-01", "valid_to": "2026-01-15"},
        {"visibility": "TENANT", "title": "x"},
    ],
)
def test_patch_body_refuses_empty_null_malformed_and_unknown(body: dict[str, Any]) -> None:
    with pytest.raises(PydanticValidationError):
        DocumentVisibilityPatch.model_validate(body)


def test_patch_range_check_is_skipped_when_valid_from_is_absent() -> None:
    """A lone valid_to cannot be compared here; the service checks the merged stored range."""
    assert DocumentVisibilityPatch.model_validate({"valid_to": "2000-01-01"}).valid_to == date(
        2000, 1, 1
    )


# ----------------------------------------------------------------------- upload metadata DTO


def _metadata(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"title": "Zoning certificate", "language": "en"}
    base.update(extra)
    return base


def test_stage1_metadata_without_dates_keeps_null_validity() -> None:
    command = CreateDocumentMetadata.model_validate(_metadata()).to_domain()
    assert command.valid_from is None and command.valid_to is None


def test_upload_metadata_carries_optional_validity_dates() -> None:
    command = CreateDocumentMetadata.model_validate(
        _metadata(valid_from="2026-01-15", valid_to="2026-06-01")
    ).to_domain()
    assert command.valid_from == D1 and command.valid_to == D2


@pytest.mark.parametrize(
    "extra",
    [
        {"valid_from": "2026-06-01", "valid_to": "2026-01-15"},
        {"valid_from": "2026-02-29"},
        {"valid_to": "not a date"},
        {"valid_from": ["2026-01-01"]},
    ],
)
def test_upload_metadata_refuses_bad_dates(extra: dict[str, Any]) -> None:
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(_metadata(**extra))


def test_upload_metadata_error_names_the_field_and_echoes_no_value() -> None:
    raw = json.dumps(_metadata(valid_from="2026-06-01", valid_to="2026-01-15")).encode()
    with pytest.raises(ProblemError) as info:
        parse_metadata_json(raw, CreateDocumentMetadata, _settings())
    assert info.value.status == 422
    assert info.value.detail == "Metadata failed validation: valid_to is invalid"
    assert "2026" not in info.value.detail


def test_upload_metadata_still_rejects_unknown_keys() -> None:
    raw = json.dumps(_metadata(valid_until="2026-06-01")).encode()
    with pytest.raises(ProblemError) as info:
        parse_metadata_json(raw, CreateDocumentMetadata, _settings())
    assert info.value.detail == "Metadata failed validation: unknown field is not allowed"


# ----------------------------------------------------------------------- relation DTOs


def test_relation_create_body_accepts_the_documented_shape() -> None:
    body = RelationCreate.model_validate(
        {
            "target_document_id": str(OTHER_ID),
            "relation_type": "REPEALS",
            "effective_date": "2026-03-01",
        }
    )
    assert body.target_document_id == OTHER_ID
    assert body.relation_type is RelationType.REPEALS
    assert body.effective_date == date(2026, 3, 1)
    assert (
        RelationCreate.model_validate(
            {"target_document_id": str(OTHER_ID), "relation_type": "RELATED"}
        ).effective_date
        is None
    )


@pytest.mark.parametrize(
    "body",
    [
        {"target_document_id": str(OTHER_ID), "relation_type": "SHARES"},
        {"target_document_id": "not-a-uuid", "relation_type": "RELATED"},
        {"target_document_id": str(OTHER_ID), "relation_type": "RELATED", "effective_date": "x"},
        {"target_document_id": str(OTHER_ID), "relation_type": "RELATED", "owner_user_id": "x"},
        {"relation_type": "RELATED"},
    ],
)
def test_relation_create_body_refuses_unknown_and_malformed(body: dict[str, Any]) -> None:
    with pytest.raises(PydanticValidationError):
        RelationCreate.model_validate(body)


def test_relation_view_from_record_returns_only_the_other_end_and_fields() -> None:
    when = datetime(2026, 1, 1, tzinfo=UTC)
    view = RelationView.from_record(
        RelationRecord(
            document_id=OTHER_ID,
            direction=RelationDirection.INCOMING,
            relation_type=RelationType.AMENDS,
            effective_date=None,
            created_at=when,
        )
    )
    assert set(view.model_dump()) == {
        "document_id",
        "direction",
        "relation_type",
        "effective_date",
        "created_at",
    }
    assert view.document_id == OTHER_ID and view.direction is RelationDirection.INCOMING


# ----------------------------------------------------------------------- upload request hash


def _upload() -> ValidatedUpload:
    return ValidatedUpload(
        local_path=Path("/nonexistent/upload.txt"),
        original_filename="upload.txt",
        mime_type="text/plain",
        size_bytes=12,
        sha256="a" * 64,
    )


def _command(**extra: Any) -> CreateDocumentCommand:
    base: dict[str, Any] = {
        "title": "Zoning certificate",
        "description": None,
        "doc_type": None,
        "language": "en",
        "visibility": "PRIVATE",
        "metadata": {},
        "references": (),
        "collection_ids": (),
        "source_client": None,
    }
    base.update(extra)
    return CreateDocumentCommand(**base)


def test_request_hash_of_a_stage1_request_is_unchanged_by_the_validity_fields() -> None:
    """The payload of a request without validity dates is exactly the pre-S11-015c payload."""
    payload = {
        "scope": "POST /v1/documents",
        "title": "Zoning certificate",
        "description": None,
        "doc_type": None,
        "language": "en",
        "visibility": "PRIVATE",
        "metadata": {},
        "references": [],
        "collection_ids": [],
        "source_client": None,
        "file": {
            "sha256": "a" * 64,
            "size_bytes": 12,
            "mime_type": "text/plain",
            "filename": "upload.txt",
        },
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    expected = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    assert compute_request_hash(_command(), _upload()) == expected


def test_request_hash_changes_when_a_validity_date_is_sent() -> None:
    plain = compute_request_hash(_command(), _upload())
    dated = compute_request_hash(_command(valid_from=D1), _upload())
    other = compute_request_hash(_command(valid_from=D2), _upload())
    assert len({plain, dated, other}) == 3


# ----------------------------------------------------------------------- source lock


class _CapturingSession:
    """Records the statements the repository executes. No database is involved."""

    def __init__(self) -> None:
        self.statements: list[Any] = []

    def scalars(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return _NoRow()


class _NoRow:
    def first(self) -> None:
        return None


def test_relation_source_lock_is_for_no_key_update_and_the_default_is_for_update() -> None:
    """Relations lock the source FOR NO KEY UPDATE, which does not conflict with the FOR KEY
    SHARE of a foreign-key check, so reverse-direction relations cannot deadlock.
    The default stays FOR UPDATE.
    """
    from sqlalchemy.dialects import postgresql

    from dkms.adapters.db.repositories.documents import DocumentRepository
    from dkms.domain.identity import IdentityContext

    session = _CapturingSession()
    repo = DocumentRepository(session)  # type: ignore[arg-type]
    identity = IdentityContext(
        tenant_id="tenant-a", user_id="user-alice", roles=frozenset(), request_id="req-1"
    )
    assert repo.lock_writable(identity, DOC_ID, no_key_update=True) is None
    assert repo.lock_writable(identity, DOC_ID) is None
    relation_sql, default_sql = (
        str(stmt.compile(dialect=postgresql.dialect())) for stmt in session.statements
    )
    assert relation_sql.rstrip().endswith("FOR NO KEY UPDATE")
    assert default_sql.rstrip().endswith("FOR UPDATE")


# ----------------------------------------------------------------------- routes with fakes


class _FakeVisibility:
    """Records the PATCH command. ``error`` makes the service refuse, as the real one may."""

    def __init__(self, error: DocumentVisibilityError | None = None) -> None:
        self.commands: list[DocumentPatchCommand] = []
        self.error = error

    def update(self, identity: Any, document_id: UUID, **kwargs: Any) -> None:
        self.commands.append(kwargs["command"])
        if self.error is not None:
            raise self.error


class _FakeRelations:
    def __init__(
        self,
        *,
        records: list[RelationRecord] | None = None,
        error: DocumentRelationError | None = None,
    ) -> None:
        self.records = records or []
        self.error = error
        self.calls: list[str] = []

    def list_relations(self, identity: Any, document_id: UUID) -> list[RelationRecord]:
        self.calls.append("list")
        if self.error is not None:
            raise self.error
        return self.records

    def add(self, identity: Any, document_id: UUID, **kwargs: Any) -> RelationRecord:
        self.calls.append("add")
        if self.error is not None:
            raise self.error
        return RelationRecord(
            document_id=kwargs["target_document_id"],
            direction=RelationDirection.OUTGOING,
            relation_type=kwargs["relation_type"],
            effective_date=kwargs["effective_date"],
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def remove(self, identity: Any, document_id: UUID, **kwargs: Any) -> None:
        self.calls.append("remove")
        if self.error is not None:
            raise self.error


def _client(
    *, visibility: _FakeVisibility | None = None, relations: _FakeRelations | None = None
) -> TestClient:
    settings = _settings()
    app: FastAPI = create_app(
        settings,
        services=ServiceContainer(
            settings,
            document_visibility_service=visibility,  # type: ignore[arg-type]
            document_relation_service=relations,  # type: ignore[arg-type]
        ),
    )
    return TestClient(app, raise_server_exceptions=False)


def test_patch_null_valid_to_reaches_the_service_as_a_clear() -> None:
    # The fake refuses with 404 after recording the command, so no view is needed.
    fake = _FakeVisibility(
        DocumentVisibilityError("DOCUMENT_NOT_FOUND", 404, "Document not found.")
    )
    client = _client(visibility=fake)
    response = client.patch(
        f"/v1/documents/{DOC_ID}",
        json={"valid_to": None},
        headers={**HEADERS, "If-Match": '"2"'},
    )
    assert response.status_code == 404
    assert len(fake.commands) == 1
    assert fake.commands[0].present == {"valid_to"}
    assert fake.commands[0].valid_to is None


def test_patch_range_refused_by_the_service_is_a_422_validation_problem() -> None:
    fake = _FakeVisibility(
        DocumentVisibilityError("VALIDATION_ERROR", 422, "valid_to must not be before valid_from")
    )
    client = _client(visibility=fake)
    response = client.patch(
        f"/v1/documents/{DOC_ID}",
        json={"valid_from": "2026-06-01"},
        headers={**HEADERS, "If-Match": '"2"'},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert response.json()["detail"] == "valid_to must not be before valid_from"


def test_patch_with_a_bad_range_in_the_body_is_422_before_the_service() -> None:
    fake = _FakeVisibility()
    client = _client(visibility=fake)
    response = client.patch(
        f"/v1/documents/{DOC_ID}",
        json={"valid_from": "2026-06-01", "valid_to": "2026-01-15"},
        headers={**HEADERS, "If-Match": '"2"'},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.commands == []


def test_relation_list_returns_the_items_envelope() -> None:
    fake = _FakeRelations(
        records=[
            RelationRecord(
                document_id=OTHER_ID,
                direction=RelationDirection.OUTGOING,
                relation_type=RelationType.SUPERSEDES,
                effective_date=D2,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ]
    )
    response = _client(relations=fake).get(f"/v1/documents/{DOC_ID}/relations", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"items"}
    item = response.json()["items"][0]
    assert item["document_id"] == str(OTHER_ID)
    assert item["direction"] == "OUTGOING"
    assert item["relation_type"] == "SUPERSEDES"
    assert item["effective_date"] == "2026-06-01"


def test_relation_create_is_201_without_if_match() -> None:
    fake = _FakeRelations()
    body = {"target_document_id": str(OTHER_ID), "relation_type": "AMENDS"}
    response = _client(relations=fake).post(
        f"/v1/documents/{DOC_ID}/relations", json=body, headers=HEADERS
    )
    assert response.status_code == 201, response.text
    assert response.json()["document_id"] == str(OTHER_ID)
    assert response.json()["direction"] == "OUTGOING"
    assert fake.calls == ["add"]


@pytest.mark.parametrize(
    ("code", "status"),
    [("HTTP_ERROR", 409), ("VALIDATION_ERROR", 422), ("DOCUMENT_NOT_FOUND", 404)],
)
def test_relation_create_maps_service_failures_to_problem_json(code: str, status: int) -> None:
    fake = _FakeRelations(error=DocumentRelationError(code, status, "sanitized"))
    body = {"target_document_id": str(OTHER_ID), "relation_type": "RELATED"}
    response = _client(relations=fake).post(
        f"/v1/documents/{DOC_ID}/relations", json=body, headers=HEADERS
    )
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == code
    assert response.json()["detail"] == "sanitized"


def test_relation_create_without_identity_is_401_before_the_service() -> None:
    fake = _FakeRelations()
    body = {"target_document_id": str(OTHER_ID), "relation_type": "RELATED"}
    response = _client(relations=fake).post(f"/v1/documents/{DOC_ID}/relations", json=body)
    assert response.status_code == 401
    assert fake.calls == []


def test_relation_delete_needs_both_query_parameters() -> None:
    fake = _FakeRelations()
    client = _client(relations=fake)
    url = f"/v1/documents/{DOC_ID}/relations"
    missing_type = client.delete(url, params={"target_document_id": str(OTHER_ID)}, headers=HEADERS)
    missing_target = client.delete(url, params={"relation_type": "RELATED"}, headers=HEADERS)
    bad_type = client.delete(
        url,
        params={"target_document_id": str(OTHER_ID), "relation_type": "SHARES"},
        headers=HEADERS,
    )
    for response in (missing_type, missing_target, bad_type):
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []


def test_relation_delete_is_204_and_a_missing_relation_is_404_not_found() -> None:
    params = {"target_document_id": str(OTHER_ID), "relation_type": "REPEALS"}
    ok = _client(relations=_FakeRelations()).delete(
        f"/v1/documents/{DOC_ID}/relations", params=params, headers=HEADERS
    )
    assert ok.status_code == 204
    missing = _client(
        relations=_FakeRelations(
            error=DocumentRelationError("NOT_FOUND", 404, "Relation not found.")
        )
    ).delete(f"/v1/documents/{DOC_ID}/relations", params=params, headers=HEADERS)
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_openapi_lists_the_relation_operations_with_their_parameters() -> None:
    spec = create_app(_settings()).openapi()
    path = spec["paths"]["/v1/documents/{document_id}/relations"]
    assert set(path) == {"get", "post", "delete"}
    delete_params = {p["name"]: p["in"] for p in path["delete"]["parameters"]}
    assert delete_params == {
        "document_id": "path",
        "target_document_id": "query",
        "relation_type": "query",
    }
    assert "requestBody" in path["post"]
    assert spec["components"]["schemas"]["RelationType"]["enum"] == [
        "SUPERSEDES",
        "AMENDS",
        "REPEALS",
        "RELATED",
    ]
    patch = spec["paths"]["/v1/documents/{document_id}"]["patch"]
    assert "428" in patch["responses"] and "422" in patch["responses"]


def test_relation_path_id_must_be_a_uuid() -> None:
    fake = _FakeRelations()
    response = _client(relations=fake).get("/v1/documents/not-a-uuid/relations", headers=HEADERS)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert fake.calls == []
