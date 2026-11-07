"""Index lifecycle vocabulary and parser/chunk value objects (plan sections 5.3, 6, 8.3)."""

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from dkms.domain import JsonValue, ValidationError, is_sha256_hex

PARSER_ARTIFACT_SCHEMA_VERSION: Final = 1
# Chunker identity (plan 8.3, ADR 010). Bump CHUNKER_ALGORITHM_VERSION on any change to the
# packing, windowing or locator rules; it is part of the pipeline fingerprint.
CHUNKER_ALGORITHM_VERSION: Final = 1
# Special tokens the embedding tokenizer adds around one sequence (BGE-M3: <s> ... </s>).
CHUNK_SPECIAL_TOKEN_OVERHEAD: Final = 2
_LANGUAGES: Final = frozenset({"en", "es", "und"})


class VersionIndexStatus(StrEnum):
    """``document_versions.index_status`` (plan 5.3; baseline version states)."""

    STORED = "STORED"
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    READY = "READY"
    RETRY_WAIT = "RETRY_WAIT"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"


class GenerationStatus(StrEnum):
    """Shared state set of ``index_generations.status`` and ``extractions.status`` (plan 5.1)."""

    BUILDING = "BUILDING"
    READY = "READY"
    FAILED = "FAILED"


@dataclass(frozen=True)
class ExtractedBlock:
    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    source_locator: dict[str, JsonValue]

    def __post_init__(self) -> None:
        if not self.text:
            raise ValidationError("block text must not be empty", field="text")
        _check_pages(self.page_start, self.page_end)


@dataclass(frozen=True)
class ParsedDocument:
    blocks: tuple[ExtractedBlock, ...]
    canonical_text: str
    page_count: int | None
    language: Literal["en", "es", "und"]
    parser_id: str
    parser_version: str
    options_hash: str
    warnings: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.language not in _LANGUAGES:
            raise ValidationError("language must be one of en, es, und", field="language")
        if self.page_count is not None and self.page_count < 1:
            raise ValidationError("page_count must be >= 1", field="page_count")
        if not is_sha256_hex(self.options_hash):
            raise ValidationError("options_hash must be SHA-256 hex", field="options_hash")


@dataclass(frozen=True)
class IndexedChunk:
    id: UUID
    ordinal: int
    content: str
    content_hash: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int
    token_count: int
    source_locator: dict[str, JsonValue]

    def __post_init__(self) -> None:
        _check_pages(self.page_start, self.page_end)
        if not self.content:
            raise ValidationError("content must not be empty", field="content")
        if self.ordinal < 0:
            raise ValidationError("ordinal must be >= 0", field="ordinal")
        if not 0 <= self.char_start < self.char_end:
            raise ValidationError(
                "char offsets must satisfy 0 <= char_start < char_end", field="char_start"
            )
        if self.char_end - self.char_start != len(self.content):
            raise ValidationError("char_end - char_start must equal len(content)", field="char_end")
        if self.token_count < 1:
            raise ValidationError("token_count must be >= 1", field="token_count")
        if not is_sha256_hex(self.content_hash):
            raise ValidationError("content_hash must be SHA-256 hex", field="content_hash")
        digest = hashlib.sha256(self.content.encode("utf-8")).hexdigest()
        if self.content_hash != digest:
            raise ValidationError(
                "content_hash must equal SHA-256 of the UTF-8 content", field="content_hash"
            )


@dataclass(frozen=True)
class GenerationReceipt:
    generation_id: UUID
    extraction_id: UUID
    embedding_profile_id: UUID
    expected_chunk_count: int
    pipeline_fingerprint: str

    def __post_init__(self) -> None:
        if self.expected_chunk_count < 0:
            raise ValidationError("expected_chunk_count must be >= 0", field="expected_chunk_count")
        if not is_sha256_hex(self.pipeline_fingerprint):
            raise ValidationError(
                "pipeline_fingerprint must be SHA-256 hex", field="pipeline_fingerprint"
            )


@dataclass(frozen=True)
class PublicationResult:
    version_id: UUID
    generation_id: UUID
    promoted: bool


def _check_pages(page_start: int | None, page_end: int | None) -> None:
    # PDF pages are 1-based; pages are never synthesized (plan 8.3).
    for name, value in (("page_start", page_start), ("page_end", page_end)):
        if value is not None and value < 1:
            raise ValidationError(f"{name} must be >= 1 when present", field=name)
    if page_start is not None and page_end is not None and page_end < page_start:
        raise ValidationError("page_end must be >= page_start", field="page_end")
