"""MVP-023a wiring: processing, extraction and chunk routes with a fake ReadService (no DB, no S3).

Checks HTTP behavior only: parameter and cursor validation before any service call, the uniform
404, the 409/503/500 mapping, the response shapes, and that no job error detail or object key is
serialized. Real SQL, authorization and object reads are covered by
tests/integration/test_api_processing_read.py.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from dkms.api.schemas.common import (
    decode_block_cursor,
    decode_chunk_cursor,
    encode_block_cursor,
    encode_chunk_cursor,
)
from dkms.api.services import ServiceContainer
from dkms.application.read_service import (
    ChunkRecord,
    ExtractionBlockRecord,
    ExtractionRecord,
    JobRecord,
    PageResult,
    ProcessingRecord,
    ReadError,
    VersionRecord,
)
from dkms.config import Settings
from dkms.domain import ValidationError
from dkms.domain.documents import Language
from dkms.domain.indexing import VersionIndexStatus
from dkms.domain.jobs import JobKind, JobStatus
from dkms.main import create_app

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
STAMP = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
OBJECT_KEY = "derived/tenant-a/doc/extraction.json"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql+psycopg://u:p@h/d"),
    )


class FakeReads:
    """Records calls and returns canned records. Method names mirror ReadService."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.processing_result: ProcessingRecord | None = None
        self.extraction_result: ExtractionRecord | None = None
        self.chunks_result: PageResult[ChunkRecord] | None = None
        self.error: ReadError | None = None
        self.after: Any = None
        self.limit: int | None = None

    def _maybe_raise(self, name: str) -> None:
        self.calls.append(name)
        if self.error is not None:
            raise self.error

    def processing(
        self, identity: Any, document_id: UUID, *, after: Any, limit: int
    ) -> ProcessingRecord | None:
        self._maybe_raise("processing")
        self.after, self.limit = after, limit
        return self.processing_result

    def extraction(
        self, identity: Any, document_id: UUID, version_id: UUID, *, after: Any, limit: int
    ) -> ExtractionRecord:
        self._maybe_raise("extraction")
        self.after, self.limit = after, limit
        assert self.extraction_result is not None
        return self.extraction_result

    def chunks(
        self, identity: Any, document_id: UUID, version_id: UUID, *, after: Any, limit: int
    ) -> PageResult[ChunkRecord] | None:
        self._maybe_raise("chunks")
        self.after, self.limit = after, limit
        return self.chunks_result


def _client(reads: FakeReads) -> TestClient:
    settings = _settings()
    app: FastAPI = create_app(settings, services=ServiceContainer(settings, read_service=reads))  # type: ignore[arg-type]
    return TestClient(app, raise_server_exceptions=False)


def _job(status: JobStatus = JobStatus.RETRY_WAIT) -> JobRecord:
    return JobRecord(
        id=uuid4(),
        document_version_id=uuid4(),
        kind=JobKind.INDEX_VERSION,
        status=status,
        step="EMBED",
        attempts=2,
        max_attempts=5,
        last_error_code="STORAGE_UNAVAILABLE",
        next_attempt_at=STAMP,
        updated_at=STAMP,
    )


def _version(number: int = 1, *, active: UUID | None = None) -> VersionRecord:
    return VersionRecord(
        id=uuid4(),
        document_id=uuid4(),
        version_number=number,
        sha256="a" * 64,
        size_bytes=10,
        mime_type="text/plain",
        original_filename="guide.txt",
        source_client=None,
        created_by="user-alice",
        index_status=VersionIndexStatus.READY,
        active_index_generation_id=active,
        error_code=None,
        error_summary=None,
        created_at=STAMP,
        is_current=True,
        is_search=True,
    )


def _chunk(generation_id: UUID, ordinal: int) -> ChunkRecord:
    return ChunkRecord(
        id=uuid4(),
        generation_id=generation_id,
        ordinal=ordinal,
        content=f"chunk {ordinal}",
        content_hash="b" * 64,
        page_start=1,
        page_end=1,
        section_path=["Section"],
        char_start=0,
        char_end=7,
        token_count=3,
        source_locator={"char_start": 0, "char_end": 7},
    )


def _extraction(
    generation_id: UUID, blocks: list[ExtractionBlockRecord], more: bool
) -> ExtractionRecord:
    return ExtractionRecord(
        version_id=uuid4(),
        generation_id=generation_id,
        extraction_id=uuid4(),
        parser_id="dkms-text",
        parser_version="1",
        page_count=None,
        language_detected="es",
        created_at=STAMP,
        blocks=PageResult(items=tuple(blocks), has_more=more),
    )


# ------------------------------------------------------------------------- processing


def test_processing_view_has_pointers_versions_and_safe_jobs() -> None:
    reads = FakeReads()
    version = _version(3, active=uuid4())
    reads.processing_result = ProcessingRecord(
        document_id=uuid4(),
        current_version_id=version.id,
        search_version_id=version.id,
        versions=PageResult(items=(version,), has_more=False),
        jobs=(_job(),),
    )
    response = _client(reads).get(
        f"/v1/documents/{reads.processing_result.document_id}/processing", headers=HEADERS
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "document_id",
        "current_version_id",
        "search_version_id",
        "versions",
        "jobs",
    }
    assert body["versions"]["items"][0]["index_status"] == "READY"
    assert body["versions"]["items"][0]["active_index_generation_id"] == str(
        version.active_index_generation_id
    )
    job = body["jobs"][0]
    assert job["status"] == "RETRY_WAIT"
    assert job["last_error_code"] == "STORAGE_UNAVAILABLE"
    assert job["last_error_detail"] is None
    assert set(job) == {
        "id",
        "document_version_id",
        "kind",
        "status",
        "step",
        "attempts",
        "max_attempts",
        "last_error_code",
        "last_error_detail",
        "next_attempt_at",
        "updated_at",
    }


def test_processing_versions_cursor_is_emitted_when_more_exist() -> None:
    reads = FakeReads()
    newest, older = _version(2), _version(1)
    reads.processing_result = ProcessingRecord(
        document_id=uuid4(),
        current_version_id=None,
        search_version_id=None,
        versions=PageResult(items=(newest, older), has_more=True),
        jobs=(),
    )
    response = _client(reads).get(f"/v1/documents/{uuid4()}/processing?limit=2", headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["versions"]["next_cursor"] is not None
    assert reads.limit == 2


def test_processing_missing_or_unreadable_document_is_the_uniform_404() -> None:
    reads = FakeReads()
    response = _client(reads).get(f"/v1/documents/{uuid4()}/processing", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"


@pytest.mark.parametrize(
    "query",
    [
        "?limit=0",
        "?limit=101",
        "?cursor=",
        "?cursor=" + "x" * 600,
    ],
)
def test_processing_rejects_bad_parameters_before_the_service(query: str) -> None:
    reads = FakeReads()
    response = _client(reads).get(f"/v1/documents/{uuid4()}/processing{query}", headers=HEADERS)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert reads.calls == []


def test_processing_rejects_a_chunk_cursor_as_the_wrong_kind() -> None:
    reads = FakeReads()
    cursor = encode_chunk_cursor(uuid4(), 0)
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/processing?cursor={cursor}", headers=HEADERS
    )
    assert response.status_code == 422
    assert reads.calls == []


# ------------------------------------------------------------------------- extraction


def test_extraction_view_pages_blocks_and_never_exposes_keys() -> None:
    generation = uuid4()
    reads = FakeReads()
    blocks = [
        ExtractionBlockRecord(
            ordinal=0,
            text="Uno",
            section_path=["A"],
            page_start=None,
            page_end=None,
            source_locator={"char_start": 0, "char_end": 3},
        )
    ]
    reads.extraction_result = _extraction(generation, blocks, more=True)
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction", headers=HEADERS
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["generation_id"] == str(generation)
    assert body["language_detected"] == Language.ES.value
    assert body["blocks"]["items"][0]["text"] == "Uno"
    cursor = body["blocks"]["next_cursor"]
    assert decode_block_cursor(cursor) == (generation, 0)
    assert "derived/" not in response.text
    assert OBJECT_KEY not in response.text


def test_extraction_block_cursor_is_applied_to_the_service() -> None:
    generation = uuid4()
    reads = FakeReads()
    reads.extraction_result = _extraction(generation, [], more=False)
    cursor = encode_block_cursor(generation, 4)
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction?cursor={cursor}&limit=7",
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    assert reads.after == (generation, 4)
    assert reads.limit == 7


def test_extraction_block_limit_defaults_to_fifty_and_caps_at_two_hundred() -> None:
    reads = FakeReads()
    reads.extraction_result = _extraction(uuid4(), [], more=False)
    client = _client(reads)
    client.get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction", headers=HEADERS)
    assert reads.limit == 50
    response = client.get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction?limit=201", headers=HEADERS
    )
    assert response.status_code == 422


def test_extraction_index_not_ready_is_409() -> None:
    reads = FakeReads()
    reads.error = ReadError("INDEX_NOT_READY", 409, "The version has no ready index.")
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction", headers=HEADERS
    )
    assert response.status_code == 409
    assert response.json()["code"] == "INDEX_NOT_READY"


def test_extraction_storage_outage_is_503_and_internal_failure_is_500() -> None:
    reads = FakeReads()
    client = _client(reads)
    reads.error = ReadError("STORAGE_UNAVAILABLE", 503, "Index storage is temporarily unavailable.")
    unavailable = client.get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction", headers=HEADERS
    )
    assert unavailable.status_code == 503
    assert unavailable.json()["code"] == "STORAGE_UNAVAILABLE"

    reads.error = ReadError("INTERNAL_ERROR", 500, "The index evidence could not be read.")
    failed = client.get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction", headers=HEADERS)
    assert failed.status_code == 500
    assert failed.json()["code"] == "INTERNAL_ERROR"
    assert OBJECT_KEY not in failed.text


def test_extraction_denied_is_the_uniform_404() -> None:
    reads = FakeReads()
    reads.error = ReadError("DOCUMENT_NOT_FOUND", 404, "Document not found.")
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/extraction", headers=HEADERS
    )
    assert response.status_code == 404
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"


# ----------------------------------------------------------------------------- chunks


def test_chunks_page_carries_generation_and_no_embeddings() -> None:
    generation = uuid4()
    reads = FakeReads()
    reads.chunks_result = PageResult(
        items=(_chunk(generation, 0), _chunk(generation, 1)), has_more=True
    )
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks?limit=2", headers=HEADERS
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    assert [item["ordinal"] for item in body["items"]] == [0, 1]
    assert all(item["generation_id"] == str(generation) for item in body["items"])
    assert "embedding" not in response.text
    assert decode_chunk_cursor(body["next_cursor"]) == (generation, 1)


def test_chunks_default_limit_is_twenty_and_cursor_is_forwarded() -> None:
    generation = uuid4()
    reads = FakeReads()
    reads.chunks_result = PageResult(items=(), has_more=False)
    client = _client(reads)
    client.get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks", headers=HEADERS)
    assert reads.limit == 20
    cursor = encode_chunk_cursor(generation, 9)
    client.get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks?cursor={cursor}", headers=HEADERS
    )
    assert reads.after == (generation, 9)


def test_chunks_missing_version_or_document_is_404_and_no_index_is_409() -> None:
    reads = FakeReads()
    client = _client(reads)
    reads.chunks_result = None
    missing = client.get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks", headers=HEADERS)
    assert missing.status_code == 404
    assert missing.json()["code"] == "DOCUMENT_NOT_FOUND"

    reads.error = ReadError("INDEX_NOT_READY", 409, "The version has no ready index.")
    not_ready = client.get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks", headers=HEADERS)
    assert not_ready.status_code == 409
    assert not_ready.json()["code"] == "INDEX_NOT_READY"


def test_chunks_reject_a_block_cursor_before_the_service() -> None:
    reads = FakeReads()
    cursor = encode_block_cursor(uuid4(), 0)
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks?cursor={cursor}", headers=HEADERS
    )
    assert response.status_code == 422
    assert reads.calls == []


def test_chunks_reject_unknown_identity_and_bad_limit_before_the_service() -> None:
    reads = FakeReads()
    response = _client(reads).get(
        f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks?limit=0", headers=HEADERS
    )
    assert response.status_code == 422
    assert reads.calls == []
    unauth = _client(reads).get(f"/v1/documents/{uuid4()}/versions/{uuid4()}/chunks")
    assert unauth.status_code == 401
    assert reads.calls == []


# ------------------------------------------------------------------- cursor codec


def test_ordinal_cursor_round_trips_and_rejects_tampering() -> None:
    generation = uuid4()
    token = encode_chunk_cursor(generation, 17)
    assert decode_chunk_cursor(token) == (generation, 17)
    with pytest.raises(ValidationError):
        decode_block_cursor(token)
    with pytest.raises(ValidationError):
        decode_chunk_cursor(token + "A")
    with pytest.raises(ValidationError):
        encode_chunk_cursor(generation, -1)
