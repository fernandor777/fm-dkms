"""HTTP DTO contracts (plan sections 7.1-7.3): validation, defaults, PATCH and cursors."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError as PydanticValidationError

import factories
from dkms.api import errors as api_errors
from dkms.api.schemas import common
from dkms.api.schemas.collections import (
    AttachDocument,
    CollectionCreate,
    CollectionPatch,
    CollectionView,
)
from dkms.api.schemas.common import (
    ListQuery,
    Page,
    ProblemDetails,
    decode_created_cursor,
    decode_version_cursor,
    encode_created_cursor,
    encode_version_cursor,
)
from dkms.api.schemas.documents import CreateDocumentMetadata, NewVersionMetadata, UploadAccepted
from dkms.api.schemas.processing import ReindexRequest
from dkms.api.schemas.search import SearchRequest, SearchResponse
from dkms.domain import ValidationError as DomainValidationError

DOC_ID = "20f12500-3786-4cbd-993d-e910696cfe61"
VERSION_ID = "78fb7215-0a52-4b56-bda9-76badbd9d16d"
COLLECTION_ID = "c07acd0e-4f6b-4583-88e2-a44ac7c83644"
FORBIDDEN_IDENTITY_AND_POINTER_FIELDS = [
    "tenant_id",
    "owner_user_id",
    "current_version_id",
    "search_version_id",
    "parent_id",
    "object_key",
    "model_profile_id",
    "embedding_profile_id",
]


def _create_payload(**extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": "Building permit procedure",
        "description": "Staff guidance",
        "doc_type": "PROCESS_GUIDE",
        "language": "es",
        "visibility": "PRIVATE",
        "metadata": {"department": "Planning"},
        "references": [
            {
                "ref_type": "PROCESS_DEFINITION",
                "ref_id": "BUILDING_PERMIT",
                "relation_kind": "RELATED",
            }
        ],
        "collection_ids": [COLLECTION_ID],
        "source_client": "geopermit",
    }
    payload.update(extra)
    return payload


# --- documents -------------------------------------------------------------------------


def test_create_document_metadata_plan_example_is_valid() -> None:
    model = CreateDocumentMetadata.model_validate(_create_payload())
    command = model.to_domain()
    assert command.language == "es"
    assert command.visibility == "PRIVATE"
    assert command.collection_ids == (UUID(COLLECTION_ID),)


@pytest.mark.parametrize("language", ["en", "es", "und"])
def test_create_document_metadata_accepts_en_es_und(language: str) -> None:
    assert CreateDocumentMetadata.model_validate(_create_payload(language=language))


def test_create_document_metadata_defaults_are_private_and_empty() -> None:
    minimal = CreateDocumentMetadata.model_validate({"title": "T", "language": "und"})
    assert minimal.visibility == "PRIVATE"
    assert minimal.metadata == {}
    assert minimal.references == []
    assert minimal.collection_ids == []
    assert minimal.description is None


def test_create_document_metadata_allows_explicit_tenant_visibility() -> None:
    model = CreateDocumentMetadata.model_validate(_create_payload(visibility="TENANT"))
    assert model.to_domain().visibility == "TENANT"


@pytest.mark.parametrize("field", FORBIDDEN_IDENTITY_AND_POINTER_FIELDS)
def test_create_document_metadata_rejects_identity_pointer_and_parent_fields(field: str) -> None:
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(_create_payload(**{field: None}))
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(_create_payload(**{field: "x"}))


def test_create_document_metadata_rejects_unknown_language_and_bad_collection_count() -> None:
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(_create_payload(language="fr"))
    too_many = [str(UUID(int=i + 1)) for i in range(21)]
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(_create_payload(collection_ids=too_many))


def test_create_document_metadata_rejects_oversized_metadata() -> None:
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(_create_payload(metadata={"k": "a" * (16 * 1024)}))


def test_new_version_metadata_requires_expected_pointer() -> None:
    model = NewVersionMetadata.model_validate({"expected_current_version_id": VERSION_ID})
    assert model.to_domain().expected_current_version_id == UUID(VERSION_ID)
    with pytest.raises(PydanticValidationError):
        NewVersionMetadata.model_validate({})
    with pytest.raises(PydanticValidationError):
        NewVersionMetadata.model_validate(
            {"expected_current_version_id": VERSION_ID, "object_key": "x"}
        )


def test_upload_accepted_shape_and_queued_status() -> None:
    body = {
        "document_id": DOC_ID,
        "version_id": VERSION_ID,
        "version_number": 1,
        "job_id": "5bd5493d-cccb-4a6c-8592-c5c8e4bbac31",
        "index_status": "QUEUED",
        "links": {
            "document": f"/v1/documents/{DOC_ID}",
            "processing": f"/v1/documents/{DOC_ID}/processing",
        },
    }
    accepted = UploadAccepted.model_validate(body)
    assert accepted.model_dump(mode="json") == body
    with pytest.raises(PydanticValidationError):
        UploadAccepted.model_validate({**body, "index_status": "READY"})


# --- collections -----------------------------------------------------------------------


def test_collection_create_valid_and_context_pairs() -> None:
    create = CollectionCreate.model_validate(
        {"name": "Regulations", "context_type": "PROCESS", "context_id": "BUILDING_PERMIT"}
    )
    assert create.to_domain().context_system is None
    with pytest.raises(PydanticValidationError):
        CollectionCreate.model_validate({"name": "X", "context_type": "PROCESS"})
    with pytest.raises(PydanticValidationError):
        CollectionCreate.model_validate({"name": "X", "context_system": "SYS"})


@pytest.mark.parametrize(
    "extra",
    [
        {"parent_id": None},
        {"parent_id": COLLECTION_ID},
        {"visibility": None},  # S11-011c: visibility accepts PRIVATE/TENANT; null is refused
        {"tenant_id": "tenant-b"},
        {"owner_user_id": "user-bob"},
    ],
)
def test_collection_create_rejects_parent_visibility_and_identity(extra: dict[str, object]) -> None:
    with pytest.raises(PydanticValidationError):
        CollectionCreate.model_validate({"name": "X", **extra})


@pytest.mark.parametrize("extra", [{"parent_id": None}, {"visibility": None}])
def test_collection_patch_rejects_parent_and_visibility_even_when_null(
    extra: dict[str, object],
) -> None:
    with pytest.raises(PydanticValidationError):
        CollectionPatch.model_validate(extra)


def test_collection_patch_omitted_differs_from_explicit_null() -> None:
    omitted = CollectionPatch.model_validate({"name": "New name"}).to_domain()
    assert omitted.changed_fields == frozenset({"name"})
    assert omitted.description is None

    cleared = CollectionPatch.model_validate({"description": None}).to_domain()
    assert cleared.changed_fields == frozenset({"description"})


def test_collection_patch_null_name_is_rejected_and_empty_patch_is_noop() -> None:
    with pytest.raises(PydanticValidationError):
        CollectionPatch.model_validate({"name": None})
    assert CollectionPatch.model_validate({}).to_domain().changed_fields == frozenset()


def test_collection_patch_context_pair_must_not_be_split_in_one_request() -> None:
    with pytest.raises(PydanticValidationError):
        CollectionPatch.model_validate({"context_type": "PROCESS", "context_id": None})
    ok = CollectionPatch.model_validate({"context_type": None, "context_id": None})
    assert ok.to_domain().changed_fields == frozenset({"context_type", "context_id"})


def test_collection_view_and_attach_document_shapes() -> None:
    attach = AttachDocument.model_validate({"document_id": DOC_ID})
    assert attach.document_id == UUID(DOC_ID)
    with pytest.raises(PydanticValidationError):
        AttachDocument.model_validate({"document_id": DOC_ID, "visibility": "TENANT"})
    view = CollectionView.model_validate(
        {
            "id": COLLECTION_ID,
            "owner_user_id": "user-alice",
            "name": "Regulations",
            "description": None,
            "visibility": "PRIVATE",
            "context_type": None,
            "context_id": None,
            "context_system": None,
            "status": "ACTIVE",
            "row_revision": 1,
            "created_at": "2026-11-05T12:00:00Z",
            "updated_at": "2026-11-05T12:00:00Z",
        }
    )
    assert view.created_at.tzinfo is not None
    assert view.status == "ACTIVE"


def test_reindex_request_accepts_only_empty_object() -> None:
    assert ReindexRequest.model_validate({}) is not None
    with pytest.raises(PydanticValidationError):
        ReindexRequest.model_validate({"priority": 1})


# --- search ------------------------------------------------------------------------------


def test_search_defaults_match_plan_section_7_3() -> None:
    request = SearchRequest.model_validate({"query": "requisitos"})
    command = request.to_domain()
    assert command.mode == "hybrid"
    assert command.filters.collection_ids is None
    assert command.filters.document_types == ()
    assert command.filters.reference_type is None
    assert command.filters.reference_id is None
    assert command.filters.version_ids == ()
    assert command.version_scope == "published"
    assert command.limit == 10


def test_search_plan_example_request_is_valid() -> None:
    request = SearchRequest.model_validate(
        {
            "query": "requisitos para construir cerca de un humedal",
            "mode": "hybrid",
            "filters": {
                "collection_ids": [COLLECTION_ID],
                "document_types": ["PROCESS_GUIDE"],
            },
            "version_scope": "published",
            "limit": 10,
        }
    )
    assert request.to_domain().filters.collection_ids == (UUID(COLLECTION_ID),)


def test_search_omitted_collection_ids_ok_but_empty_list_is_422() -> None:
    assert (
        SearchRequest.model_validate({"query": "q", "filters": {}}).filters.collection_ids is None
    )
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": "q", "filters": {"collection_ids": []}})


def test_search_reference_type_and_id_must_be_paired() -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate(
            {"query": "q", "filters": {"reference_type": "PROCESS_DEFINITION"}}
        )
    ok = SearchRequest.model_validate(
        {
            "query": "q",
            "filters": {"reference_type": "PROCESS_DEFINITION", "reference_id": "BUILDING_PERMIT"},
        }
    )
    assert ok.to_domain().filters.reference_id == "BUILDING_PERMIT"


def test_search_explicit_scope_requires_version_ids_and_published_rejects_them() -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": "q", "version_scope": "explicit"})
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate(
            {"query": "q", "version_scope": "published", "filters": {"version_ids": [VERSION_ID]}}
        )
    ok = SearchRequest.model_validate(
        {"query": "q", "version_scope": "explicit", "filters": {"version_ids": [VERSION_ID]}}
    )
    assert ok.to_domain().version_scope == "explicit"
    too_many = [str(UUID(int=i + 1)) for i in range(21)]
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate(
            {"query": "q", "version_scope": "explicit", "filters": {"version_ids": too_many}}
        )


@pytest.mark.parametrize("query", ["", "   ", "q" * 2001])
def test_search_query_bounds(query: str) -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": query})
    assert SearchRequest.model_validate({"query": "q" * 2000})


@pytest.mark.parametrize("limit", [0, 51])
def test_search_limit_bounds(limit: int) -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": "q", "limit": limit})
    assert SearchRequest.model_validate({"query": "q", "limit": 50}).limit == 50


@pytest.mark.parametrize("field", ["tenant_id", "owner_user_id", "model_profile_id", "object_key"])
def test_search_request_rejects_identity_and_profile_fields(field: str) -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": "q", field: "x"})


def test_search_response_shape_snippet_limit_and_null_cursor() -> None:
    result = {
        "document_id": DOC_ID,
        "version_id": VERSION_ID,
        "version_number": 1,
        "extraction_id": "b0000000-0000-4000-8000-000000000001",
        "chunk_id": "10000000-0000-4000-8000-000000000001",
        "title": "Building permit procedure",
        "snippet": "Requisitos para permiso.",
        "page_start": None,
        "page_end": None,
        "section_path": ["Requisitos"],
        "source_locator": {"start": 0, "end": 24},
        "score": 0.5,
        "score_type": "rrf",
        "source": {
            "document_url": f"/v1/documents/{DOC_ID}",
            "version_content_url": f"/v1/documents/{DOC_ID}/versions/{VERSION_ID}/content",
        },
        "currency": {
            "is_latest_version": True,
            "current_version_number": 1,
            "valid_from": None,
            "valid_to": None,
            "validity_status": "UNKNOWN",
        },
    }
    response = SearchResponse.model_validate(
        {
            "query": "q",
            "mode": "hybrid",
            "results": [result],
            "stale_result_count": 0,
            "index_note": None,
            "as_of": "2026-06-15",
        }
    )
    assert response.next_cursor is None
    assert response.results[0].score_type == "rrf"
    with pytest.raises(PydanticValidationError):
        SearchResponse.model_validate(
            {
                "query": "q",
                "mode": "hybrid",
                "results": [],
                "next_cursor": "abc",
                "stale_result_count": 0,
            }
        )
    with pytest.raises(PydanticValidationError):
        SearchResponse.model_validate(
            {
                "query": "q",
                "mode": "hybrid",
                "results": [{**result, "snippet": "s" * 601, "score_type": "rrf"}],
                "stale_result_count": 0,
            }
        )
    with pytest.raises(PydanticValidationError):
        SearchResponse.model_validate(
            {
                "query": "q",
                "mode": "hybrid",
                "results": [{**result, "score_type": "probability"}],
                "stale_result_count": 0,
            }
        )


# --- pagination and cursors --------------------------------------------------------------


def test_list_query_defaults_and_bounds() -> None:
    query = ListQuery.model_validate({})
    assert query.limit == 20
    assert query.cursor is None
    assert ListQuery.model_validate({"limit": 100}).limit == 100
    with pytest.raises(PydanticValidationError):
        ListQuery.model_validate({"limit": 101})
    with pytest.raises(PydanticValidationError):
        ListQuery.model_validate({"limit": 0})


def test_page_envelope_has_items_and_nullable_cursor_only() -> None:
    page = Page[int].model_validate({"items": [1, 2]})
    assert page.model_dump(mode="json") == {"items": [1, 2], "next_cursor": None}
    with pytest.raises(PydanticValidationError):
        Page[int].model_validate({"items": [], "total": 3})


def test_created_cursor_round_trip_is_exact() -> None:
    created = datetime(2026, 11, 5, 12, 30, 15, 123456, tzinfo=UTC)
    row_id = UUID("c07acd0e-4f6b-4583-88e2-a44ac7c83644")
    token = encode_created_cursor(created, row_id)
    assert decode_created_cursor(token) == (created, row_id)
    assert "=" not in token and "+" not in token and "/" not in token


def test_created_cursor_normalizes_offset_to_utc_and_round_trips() -> None:
    offset = timezone(timedelta(hours=-6))
    local = datetime(2026, 11, 5, 6, 0, 0, tzinfo=offset)
    row_id = UUID(int=7)
    token = encode_created_cursor(local, row_id)
    decoded, _ = decode_created_cursor(token)
    assert decoded == local and decoded.utcoffset() == timedelta(0)


def test_version_cursor_round_trip() -> None:
    row_id = UUID("78fb7215-0a52-4b56-bda9-76badbd9d16d")
    token = encode_version_cursor(3, row_id)
    assert decode_version_cursor(token) == (3, row_id)


def _raw_token(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


@pytest.mark.parametrize(
    "token",
    [
        "",
        "!!!not-base64!!!",
        "x",
        _raw_token(["c", "2026-11-05T12:00:00+00:00"]),
        _raw_token(["v", 1, "78fb7215-0a52-4b56-bda9-76badbd9d16d"]),
        _raw_token(["c", "2026-11-05T12:00:00", "78fb7215-0a52-4b56-bda9-76badbd9d16d"]),
        _raw_token(["c", "2026-11-05T12:00:00+00:00", "not-a-uuid"]),
        _raw_token(["c", 5, "78fb7215-0a52-4b56-bda9-76badbd9d16d"]),
        _raw_token({"c": 1}),
    ],
)
def test_tampered_or_foreign_created_cursor_is_rejected(token: str) -> None:
    with pytest.raises(DomainValidationError):
        decode_created_cursor(token)


def test_cursor_from_another_ordering_is_rejected() -> None:
    created_token = encode_created_cursor(datetime(2026, 1, 1, tzinfo=UTC), UUID(int=1))
    version_token = encode_version_cursor(1, UUID(int=1))
    with pytest.raises(DomainValidationError):
        decode_version_cursor(created_token)
    with pytest.raises(DomainValidationError):
        decode_created_cursor(version_token)


def test_cursor_with_padding_or_altered_characters_is_rejected() -> None:
    token = encode_version_cursor(2, UUID(int=9))
    with pytest.raises(DomainValidationError):
        decode_version_cursor(token + "=")
    with pytest.raises(DomainValidationError):
        decode_version_cursor(token[:-1] + ("A" if token[-1] != "A" else "B"))
    with pytest.raises(DomainValidationError):
        decode_version_cursor("A" * 600)


def test_problem_details_is_the_single_definition_in_errors_module() -> None:
    assert common.ProblemDetails is api_errors.ProblemDetails
    assert set(ProblemDetails.model_fields) >= {
        "type",
        "title",
        "status",
        "detail",
        "code",
        "request_id",
    }
    body = ProblemDetails(
        title="Conflict",
        status=409,
        detail="Version conflict.",
        code=api_errors.ErrorCode.VERSION_CONFLICT,
        request_id="req-1",
    )
    assert body.model_dump(mode="json", exclude_none=True)["code"] == "VERSION_CONFLICT"


def test_factories_identities_are_stable() -> None:
    assert factories.tenant_a_alice().tenant_id == factories.TENANT_A
    assert factories.tenant_b_alice().user_id == factories.tenant_a_alice().user_id
    assert factories.tenant_a_admin().is_admin
