from __future__ import annotations

from dkms.api.errors import DEFAULT_STATUS, ErrorCode

# Snapshot of plan section 7.3 (line 576) plus the four framework codes.
PLAN_CODES = {
    "IDEMPOTENCY_KEY_REUSED",
    "UPLOAD_IN_PROGRESS",
    "UPLOAD_KEY_ABANDONED",
    "COLLECTION_NOT_FOUND",
    "DOCUMENT_NOT_FOUND",
    "VERSION_CONFLICT",
    "COLLECTION_ARCHIVED",
    "PRECONDITION_REQUIRED",
    "PRECONDITION_FAILED",
    "UNSUPPORTED_FILE_TYPE",
    "UPLOAD_LIMIT_EXCEEDED",
    "INVALID_DOCUMENT",
    "INDEX_NOT_READY",
    "REINDEX_ALREADY_RUNNING",
    "EMBEDDING_UNAVAILABLE",
    "STORAGE_UNAVAILABLE",
    "VALIDATION_ERROR",
    "UNAUTHENTICATED",
    "NOT_FOUND",
    "INTERNAL_ERROR",
}


def test_error_codes_cover_plan_section_7_3() -> None:
    assert {c.value for c in ErrorCode} - {"HTTP_ERROR"} == PLAN_CODES


def test_every_code_has_a_default_status() -> None:
    assert set(DEFAULT_STATUS) == set(ErrorCode)


def test_plan_statuses_for_listed_codes() -> None:
    expected = {
        "IDEMPOTENCY_KEY_REUSED": 409,
        "UPLOAD_IN_PROGRESS": 409,
        "UPLOAD_KEY_ABANDONED": 409,
        "COLLECTION_NOT_FOUND": 404,
        "DOCUMENT_NOT_FOUND": 404,
        "VERSION_CONFLICT": 409,
        "COLLECTION_ARCHIVED": 409,
        "PRECONDITION_REQUIRED": 428,
        "PRECONDITION_FAILED": 412,
        "UNSUPPORTED_FILE_TYPE": 415,
        "UPLOAD_LIMIT_EXCEEDED": 413,
        "INVALID_DOCUMENT": 422,
        "INDEX_NOT_READY": 409,
        "REINDEX_ALREADY_RUNNING": 409,
        "EMBEDDING_UNAVAILABLE": 503,
        "STORAGE_UNAVAILABLE": 503,
        "VALIDATION_ERROR": 422,
        "UNAUTHENTICATED": 401,
        "NOT_FOUND": 404,
        "INTERNAL_ERROR": 500,
    }
    for code, status in expected.items():
        assert DEFAULT_STATUS[ErrorCode(code)] == status
