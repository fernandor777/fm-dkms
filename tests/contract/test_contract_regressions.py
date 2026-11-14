"""Regression tests for the MVP-005 review fix packet (one group per item)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError as PydanticValidationError

import factories
from dkms.api.schemas.collections import CollectionListQuery
from dkms.api.schemas.common import (
    MAX_CURSOR_VERSION_NUMBER,
    decode_created_cursor,
    decode_version_cursor,
    encode_created_cursor,
    encode_version_cursor,
)
from dkms.api.schemas.documents import CreateDocumentMetadata, DocumentListQuery
from dkms.api.schemas.search import SearchResult
from dkms.domain import ValidationError, validate_opaque_id, validate_text
from dkms.domain import documents as documents_domain
from dkms.domain.collections import PatchCollectionCommand, validate_patch_collection
from dkms.domain.documents import (
    MAX_DOC_TYPE_CHARS,
    MAX_METADATA_DEPTH,
    ValidatedUpload,
    metadata_size_bytes,
    validate_metadata,
)
from dkms.domain.indexing import ExtractedBlock, IndexedChunk, ParsedDocument
from dkms.domain.jobs import JobLease
from dkms.domain.search import MAX_REFERENCE_ID_CHARS

UUID_TEXT = "78fb7215-0a52-4b56-bda9-76badbd9d16d"


def _nested(depth: int) -> dict[str, object]:
    value: object = "leaf"
    for _ in range(depth - 1):
        value = [value]
    return {"k": value}


def _raw_token(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


# Item 1: a single changed context field is content-validated (pairing is the service's job).


@pytest.mark.parametrize(
    "command",
    [
        PatchCollectionCommand(changed_fields=frozenset({"context_type"}), context_type="bad\x00"),
        PatchCollectionCommand(changed_fields=frozenset({"context_id"}), context_id=" padded"),
        PatchCollectionCommand(changed_fields=frozenset({"context_id"}), context_id="x" * 129),
        PatchCollectionCommand(changed_fields=frozenset({"context_system"}), context_system="a‮"),
    ],
)
def test_single_changed_context_field_is_content_validated(command: PatchCollectionCommand) -> None:
    with pytest.raises(ValidationError):
        validate_patch_collection(command)


def test_single_changed_context_field_valid_value_is_accepted() -> None:
    validate_patch_collection(
        PatchCollectionCommand(changed_fields=frozenset({"context_type"}), context_type="PROCESS")
    )
    validate_patch_collection(
        PatchCollectionCommand(changed_fields=frozenset({"context_id"}), context_id=None)
    )


# Item 2: metadata nesting is capped, iterative, and RecursionError becomes ValidationError.


def test_metadata_nesting_is_capped_at_16_levels() -> None:
    validate_metadata(_nested(MAX_METADATA_DEPTH))
    with pytest.raises(ValidationError):
        validate_metadata(_nested(MAX_METADATA_DEPTH + 1))


def test_very_deep_metadata_is_rejected_without_recursion_error() -> None:
    with pytest.raises(ValidationError):
        validate_metadata(_nested(5000))


def test_recursion_error_during_serialization_maps_to_domain_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_args: object, **_kwargs: object) -> str:
        raise RecursionError("simulated")

    monkeypatch.setattr(documents_domain.json, "dumps", boom)
    with pytest.raises(ValidationError):
        metadata_size_bytes({"a": 1})


def test_deep_metadata_in_api_dto_is_422_not_500() -> None:
    with pytest.raises(PydanticValidationError):
        CreateDocumentMetadata.model_validate(
            {"title": "T", "language": "en", "metadata": _nested(MAX_METADATA_DEPTH + 1)}
        )


# Item 3: bounded cursor version numbers and timestamp window.


def test_version_number_bounds_in_cursor_codec() -> None:
    row_id = UUID(UUID_TEXT)
    assert decode_version_cursor(encode_version_cursor(MAX_CURSOR_VERSION_NUMBER, row_id))[0] == (
        MAX_CURSOR_VERSION_NUMBER
    )
    with pytest.raises(ValidationError):
        encode_version_cursor(MAX_CURSOR_VERSION_NUMBER + 1, row_id)
    with pytest.raises(ValidationError):
        decode_version_cursor(_raw_token(["v", MAX_CURSOR_VERSION_NUMBER + 1, UUID_TEXT]))
    with pytest.raises(ValidationError):
        decode_version_cursor(_raw_token(["v", 0, UUID_TEXT]))


@pytest.mark.parametrize("year", [1999, 2101])
def test_created_cursor_timestamp_window_is_enforced(year: int) -> None:
    stamp = f"{year:04d}-06-01T00:00:00.000000+00:00"
    with pytest.raises(ValidationError):
        decode_created_cursor(_raw_token(["c", stamp, UUID_TEXT]))
    with pytest.raises(ValidationError):
        encode_created_cursor(datetime(year, 6, 1, tzinfo=UTC), UUID(UUID_TEXT))


def test_created_cursor_window_bounds_are_inclusive() -> None:
    for moment in (datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 12, 31, 23, tzinfo=UTC)):
        token = encode_created_cursor(moment, UUID(UUID_TEXT))
        assert decode_created_cursor(token)[0] == moment


def test_created_cursor_requires_utc_offset() -> None:
    offset_stamp = "2026-06-01T00:00:00.000000+02:00"
    with pytest.raises(ValidationError):
        decode_created_cursor(_raw_token(["c", offset_stamp, UUID_TEXT]))
    with pytest.raises(ValidationError):
        encode_created_cursor(datetime(2026, 6, 1), UUID(UUID_TEXT))


# Item 4: C1 controls, U+2028/2029, and bidi overrides/isolates are rejected.


@pytest.mark.parametrize("char", ["\x85", "\x9f", " ", " ", "‮", "⁦", "⁩"])
def test_text_rejects_c1_line_separator_and_bidi_characters(char: str) -> None:
    with pytest.raises(ValidationError):
        validate_text(f"abc{char}def", field="title", max_chars=50)
    with pytest.raises(ValidationError):
        validate_text(f"abc{char}def", field="description", max_chars=50, multiline=True)
    with pytest.raises(ValidationError):
        validate_opaque_id(f"abc{char}def", field="context_id")


def test_multiline_still_allows_newline_tab_and_carriage_return_only() -> None:
    validate_text(
        "line one\nline two\r\n\tindented", field="description", max_chars=100, multiline=True
    )
    with pytest.raises(ValidationError):
        validate_text("a b", field="description", max_chars=100, multiline=True)


def test_filename_with_bidi_override_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        ValidatedUpload(
            local_path=tmp_path,
            original_filename="permit‮gnp.txt",
            mime_type="text/plain",
            size_bytes=1,
            sha256="a" * 64,
        )


# Item 5: chunk and parsed-document invariants.


def _chunk(**overrides: object) -> IndexedChunk:
    base = factories.make_indexed_chunk("Requisitos para permiso.")
    values: dict[str, object] = {
        "id": base.id,
        "ordinal": base.ordinal,
        "content": base.content,
        "content_hash": base.content_hash,
        "section_path": base.section_path,
        "page_start": base.page_start,
        "page_end": base.page_end,
        "char_start": base.char_start,
        "char_end": base.char_end,
        "token_count": base.token_count,
        "source_locator": base.source_locator,
    }
    values.update(overrides)
    return IndexedChunk(**values)


def test_indexed_chunk_valid_factory_is_accepted() -> None:
    assert _chunk().content_hash == factories.make_indexed_chunk().content_hash


def test_indexed_chunk_rejects_empty_content() -> None:
    with pytest.raises(ValidationError):
        _chunk(
            content="",
            char_start=0,
            char_end=0,
            content_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        )


def test_indexed_chunk_rejects_empty_offset_span() -> None:
    with pytest.raises(ValidationError):
        _chunk(char_start=5, char_end=5)


def test_indexed_chunk_rejects_span_length_mismatch() -> None:
    content = "Requisitos para permiso."
    with pytest.raises(ValidationError):
        _chunk(char_end=len(content) + 1)


def test_indexed_chunk_rejects_hash_that_is_not_content_digest() -> None:
    with pytest.raises(ValidationError):
        _chunk(content_hash="c" * 64)


def test_parsed_document_language_must_be_en_es_und() -> None:
    base = factories.make_parsed_document()
    with pytest.raises(ValidationError):
        ParsedDocument(
            blocks=base.blocks,
            canonical_text=base.canonical_text,
            page_count=None,
            language="fr",
            parser_id=base.parser_id,
            parser_version=base.parser_version,
            options_hash=base.options_hash,
            warnings=(),
        )


def test_extracted_block_text_must_be_non_empty() -> None:
    with pytest.raises(ValidationError):
        ExtractedBlock(text="", section_path=(), page_start=None, page_end=None, source_locator={})


# Item 6: lease timestamp must be tz-aware; worker_id length bounds.


def _lease(**overrides: object) -> JobLease:
    base = factories.make_job_lease()
    values: dict[str, object] = {
        "job_id": base.job_id,
        "kind": base.kind,
        "tenant_id": base.tenant_id,
        "document_id": base.document_id,
        "version_id": base.version_id,
        "worker_id": base.worker_id,
        "claim_generation": base.claim_generation,
        "lease_until": base.lease_until,
        "pipeline_fingerprint": base.pipeline_fingerprint,
        "attempt": base.attempt,
    }
    values.update(overrides)
    return JobLease(**values)


def test_job_lease_rejects_naive_lease_until() -> None:
    with pytest.raises(ValidationError):
        _lease(lease_until=datetime(2026, 11, 5, 12, 0, 0))


def test_job_lease_accepts_aware_lease_until() -> None:
    assert _lease().lease_until.tzinfo is not None


@pytest.mark.parametrize("worker_id", ["", "w" * 129, " worker"])
def test_job_lease_worker_id_bounds(worker_id: str) -> None:
    with pytest.raises(ValidationError):
        _lease(worker_id=worker_id)


def test_job_lease_worker_id_at_128_is_accepted() -> None:
    assert _lease(worker_id="w" * 128).worker_id == "w" * 128


# Item 7: filename '.'/'..' and MIME token grammar.


@pytest.mark.parametrize("name", [".", ".."])
def test_dot_filenames_are_rejected(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValidationError):
        ValidatedUpload(
            local_path=tmp_path,
            original_filename=name,
            mime_type="text/plain",
            size_bytes=1,
            sha256="a" * 64,
        )


@pytest.mark.parametrize("mime", ["text", "a/b/c", " text/plain", "text/ plain", "/plain", "text/"])
def test_malformed_mime_types_are_rejected(tmp_path: Path, mime: str) -> None:
    with pytest.raises(ValidationError):
        ValidatedUpload(
            local_path=tmp_path,
            original_filename="a.txt",
            mime_type=mime,
            size_bytes=1,
            sha256="a" * 64,
        )


@pytest.mark.parametrize(
    "mime", ["text/plain", "TEXT/PLAIN", "application/vnd.ms-excel+xml", "application/x.foo_bar"]
)
def test_well_formed_mime_types_are_accepted(tmp_path: Path, mime: str) -> None:
    upload = ValidatedUpload(
        local_path=tmp_path,
        original_filename="a.txt",
        mime_type=mime,
        size_bytes=1,
        sha256="a" * 64,
    )
    assert upload.mime_type == mime


# Item 9: API filter values use domain rules; page order on search results.


def test_document_list_filters_reject_nul_and_bidi_values() -> None:
    with pytest.raises(PydanticValidationError):
        DocumentListQuery.model_validate({"doc_type": "PROCESS\x00"})
    with pytest.raises(PydanticValidationError):
        DocumentListQuery.model_validate({"reference_type": "PROCESS‮"})
    with pytest.raises(PydanticValidationError):
        DocumentListQuery.model_validate({"reference_id": "BUILD\x00ING"})


def test_document_list_reference_pair_and_valid_values() -> None:
    with pytest.raises(PydanticValidationError):
        DocumentListQuery.model_validate({"reference_type": "PROCESS_DEFINITION"})
    query = DocumentListQuery.model_validate(
        {"doc_type": "PROCESS_GUIDE", "reference_type": "PROCESS_DEFINITION", "reference_id": "BP"}
    )
    assert query.reference_id == "BP"


def test_document_list_filter_limits_come_from_domain_constants() -> None:
    field = DocumentListQuery.model_fields["doc_type"]
    assert any(getattr(meta, "max_length", None) == MAX_DOC_TYPE_CHARS for meta in field.metadata)
    ref_field = DocumentListQuery.model_fields["reference_id"]
    assert any(
        getattr(meta, "max_length", None) == MAX_REFERENCE_ID_CHARS for meta in ref_field.metadata
    )


def test_collection_list_context_filters_reject_nul() -> None:
    with pytest.raises(PydanticValidationError):
        CollectionListQuery.model_validate({"context_type": "PROC\x00", "context_id": "x"})
    with pytest.raises(PydanticValidationError):
        CollectionListQuery.model_validate({"context_type": "PROCESS"})


def _search_result(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "document_id": factories.DOCUMENT_ID_1,
        "version_id": factories.VERSION_ID_1,
        "version_number": 1,
        "extraction_id": factories.EXTRACTION_ID_1,
        "chunk_id": factories.CHUNK_ID_1,
        "title": "Guide",
        "snippet": "text",
        "page_start": None,
        "page_end": None,
        "section_path": [],
        "source_locator": {},
        "score": 0.1,
        "score_type": "rrf",
        "source": {"document_url": "/d", "version_content_url": "/c"},
        "currency": {
            "is_latest_version": True,
            "current_version_number": 1,
            "valid_from": None,
            "valid_to": None,
            "validity_status": "UNKNOWN",
        },
    }
    base.update(overrides)
    return base


def test_search_result_rejects_page_end_before_page_start() -> None:
    with pytest.raises(PydanticValidationError):
        SearchResult.model_validate(_search_result(page_start=5, page_end=4))
    assert SearchResult.model_validate(_search_result(page_start=5, page_end=5))
    assert SearchResult.model_validate(_search_result(page_start=None, page_end=3))
