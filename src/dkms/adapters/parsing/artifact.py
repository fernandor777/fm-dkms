"""Canonical text artifact: schema, pure serializer and validating loader (MVP-017).

The artifact is the JSON document stored by MVP-021 (no storage or IO happens here). IDs and the
source hash are supplied by the caller. ``schema_version`` is ``PARSER_ARTIFACT_SCHEMA_VERSION``.

Schema (schema_version 1), serialized as canonical JSON (sorted keys, compact separators,
UTF-8, ``ensure_ascii=False``, no NaN/Infinity)::

    {
      "schema_version": 1,
      "version_id": "<uuid>",
      "source_sha256": "<64 lowercase hex>",
      "generation_id": "<uuid>",
      "extraction_id": "<uuid>",
      "parser": {"id": "dkms-text", "version": "1", "options_hash": "<64 hex>"},
      "language": "en" | "es" | "und",
      "page_count": null,
      "canonical_text": "<str>",
      "blocks": [
        {"ordinal": 0, "text": "<str>", "section_path": ["<str>", ...],
         "page_start": null, "page_end": null,
         "source_locator": {"char_start": int, "char_end": int,
                            "line_start": int, "line_end": int}}
      ],
      "warnings": ["<str>", ...],
      "identity": {...}            # optional (MVP-021b); see below
    }

``identity`` is an optional JSON object written by the pipeline (MVP-021b) that records the source,
tokenizer, chunking, embedding and pipeline identity of the generation. Its content is not
interpreted by the loader beyond being a JSON object; producers own its keys. Artifacts without it
remain valid schema_version 1 documents.

Source locators (MVP-018a extension, still schema_version 1). ``char_start``/``char_end`` are
required. ``line_start``/``line_end`` (1-based, a pair) are present for TXT and Markdown blocks
only. ``page``, ``bbox`` and ``origin`` (a triple) are present for PDF blocks only: ``page`` is the
1-based page of the first provenance entry, ``bbox`` is ``[l, t, r, b]`` as Docling reports it and
``origin`` is the coordinate origin string (``TOPLEFT`` or ``BOTTOMLEFT``). When ``page`` is
present it equals ``page_start``. ``"ocr": true`` (MVP-018b) is present only on a PDF block whose
text Docling produced by OCR; it is never written as ``false`` and requires ``page``. The document
``warnings`` list contains ``"ocr_used"`` when any block carries it.

Invariants checked by ``load_artifact``: ``ordinal`` equals the block index; ``canonical_text``
is NFC with no CR characters and equals the blocks' texts joined by exactly ``\\n\\n``; each block
satisfies ``canonical_text[char_start:char_end] == text`` with ``0 <= char_start < char_end``;
``line_start``/``line_end`` are 1-based line numbers of the normalized source.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, cast
from uuid import UUID

from dkms.domain import JsonValue, ValidationError, is_sha256_hex
from dkms.domain.indexing import (
    PARSER_ARTIFACT_SCHEMA_VERSION,
    ExtractedBlock,
    ParsedDocument,
)

__all__ = [
    "ArtifactError",
    "CanonicalArtifact",
    "build_artifact",
    "load_artifact",
    "rebind_artifact",
    "serialize_artifact",
]

_TOP_KEYS: Final = frozenset(
    {
        "schema_version",
        "version_id",
        "source_sha256",
        "generation_id",
        "extraction_id",
        "parser",
        "language",
        "page_count",
        "canonical_text",
        "blocks",
        "warnings",
    }
)
_OPTIONAL_TOP_KEYS: Final = frozenset({"identity"})
_PARSER_KEYS: Final = frozenset({"id", "version", "options_hash"})
_BLOCK_KEYS: Final = frozenset(
    {"ordinal", "text", "section_path", "page_start", "page_end", "source_locator"}
)
_LOCATOR_REQUIRED: Final = frozenset({"char_start", "char_end"})
_LOCATOR_OPTIONAL: Final = frozenset({"line_start", "line_end", "page", "bbox", "origin", "ocr"})
_COORD_ORIGINS: Final = frozenset({"TOPLEFT", "BOTTOMLEFT"})
_LANGUAGES: Final = frozenset({"en", "es", "und"})


class ArtifactError(ValueError):
    """Artifact rejected by ``load_artifact``. ``code`` is public; messages name fields only."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CanonicalArtifact:
    version_id: UUID
    source_sha256: str
    generation_id: UUID
    extraction_id: UUID
    document: ParsedDocument
    identity: dict[str, JsonValue] | None = None


def build_artifact(
    parsed: ParsedDocument,
    *,
    version_id: UUID,
    source_sha256: str,
    generation_id: UUID,
    extraction_id: UUID,
    identity: Mapping[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    """Pure conversion of a parsed document to the schema-1 mapping (no serialization)."""
    if not is_sha256_hex(source_sha256):
        raise ValidationError("source_sha256 must be SHA-256 hex", field="source_sha256")
    blocks: list[JsonValue] = []
    for ordinal, block in enumerate(parsed.blocks):
        section_path: list[JsonValue] = list(block.section_path)
        blocks.append(
            {
                "ordinal": ordinal,
                "text": block.text,
                "section_path": section_path,
                "page_start": block.page_start,
                "page_end": block.page_end,
                "source_locator": dict(block.source_locator),
            }
        )
    warnings: list[JsonValue] = list(parsed.warnings)
    parser: dict[str, JsonValue] = {
        "id": parsed.parser_id,
        "version": parsed.parser_version,
        "options_hash": parsed.options_hash,
    }
    mapping: dict[str, JsonValue] = {
        "schema_version": PARSER_ARTIFACT_SCHEMA_VERSION,
        "version_id": str(version_id),
        "source_sha256": source_sha256,
        "generation_id": str(generation_id),
        "extraction_id": str(extraction_id),
        "parser": parser,
        "language": parsed.language,
        "page_count": parsed.page_count,
        "canonical_text": parsed.canonical_text,
        "blocks": blocks,
        "warnings": warnings,
    }
    if identity is not None:
        mapping["identity"] = dict(identity)
    return mapping


def serialize_artifact(
    parsed: ParsedDocument,
    *,
    version_id: UUID,
    source_sha256: str,
    generation_id: UUID,
    extraction_id: UUID,
    identity: Mapping[str, JsonValue] | None = None,
) -> bytes:
    """Canonical JSON bytes: same input always yields identical bytes."""
    mapping = build_artifact(
        parsed,
        version_id=version_id,
        source_sha256=source_sha256,
        generation_id=generation_id,
        extraction_id=extraction_id,
        identity=identity,
    )
    text = json.dumps(
        mapping,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return text.encode("utf-8")


def rebind_artifact(
    data: bytes,
    *,
    expected_version_id: UUID,
    expected_generation_id: UUID,
    expected_extraction_id: UUID,
    generation_id: UUID,
    extraction_id: UUID,
) -> bytes:
    """Re-serialize a stored artifact under new generation and extraction IDs (S11-014e3).

    Pure: no storage and no clock. The stored identity must equal the expected one, or
    ``ArtifactError("ARTIFACT_IDENTITY_MISMATCH")`` is raised. The top-level ``generation_id`` and
    ``extraction_id`` change. So does every whole-string occurrence of the old IDs in the optional
    ``identity`` object, where the indexing pipeline writes them. Everything else is kept: version,
    source hash, parser, language, page count, canonical text, blocks, locators and warnings. A
    block text that happens to contain an ID is never edited. The bytes come from
    ``serialize_artifact``, the writer the indexing pipeline uses, so a rebind to the same IDs
    reproduces the input bytes.
    """
    artifact = load_artifact(data)
    if (artifact.version_id, artifact.generation_id, artifact.extraction_id) != (
        expected_version_id,
        expected_generation_id,
        expected_extraction_id,
    ):
        raise ArtifactError(
            "ARTIFACT_IDENTITY_MISMATCH", "stored artifact identity is not the expected identity"
        )
    renames = {
        str(expected_generation_id): str(generation_id),
        str(expected_extraction_id): str(extraction_id),
    }
    identity = (
        None
        if artifact.identity is None
        else cast(dict[str, JsonValue], _rename_ids(artifact.identity, renames))
    )
    return serialize_artifact(
        artifact.document,
        version_id=artifact.version_id,
        source_sha256=artifact.source_sha256,
        generation_id=generation_id,
        extraction_id=extraction_id,
        identity=identity,
    )


def _rename_ids(value: JsonValue, renames: Mapping[str, str]) -> JsonValue:
    """Replace whole-string values that are exact keys of ``renames``; recurse into containers."""
    if isinstance(value, dict):
        return {key: _rename_ids(item, renames) for key, item in value.items()}
    if isinstance(value, list):
        return [_rename_ids(item, renames) for item in value]
    if isinstance(value, str):
        return renames.get(value, value)
    return value


def load_artifact(data: bytes) -> CanonicalArtifact:
    """Parse and validate artifact bytes. Raises ``ArtifactError`` on any violation."""
    try:
        raw: object = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError):
        raise ArtifactError("ARTIFACT_JSON_INVALID", "artifact is not valid UTF-8 JSON") from None
    if not isinstance(raw, dict) or not _TOP_KEYS <= set(raw) <= _TOP_KEYS | _OPTIONAL_TOP_KEYS:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", "root must have exactly the schema keys")
    root = raw
    identity: dict[str, JsonValue] | None = None
    if "identity" in root:
        if not isinstance(root["identity"], dict):
            raise ArtifactError("ARTIFACT_SCHEMA_INVALID", "identity must be an object")
        identity = cast(dict[str, JsonValue], root["identity"])
    schema_version = root["schema_version"]
    if type(schema_version) is not int or schema_version != PARSER_ARTIFACT_SCHEMA_VERSION:
        raise ArtifactError("ARTIFACT_SCHEMA_VERSION", "unsupported artifact schema_version")

    parser = _mapping(root["parser"], "parser", _PARSER_KEYS)
    language = root["language"]
    if language not in _LANGUAGES:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", "language must be en, es or und")
    page_count = root["page_count"]
    if page_count is not None and (type(page_count) is not int or page_count < 1):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", "page_count must be null or >= 1")
    canonical_text = _string(root["canonical_text"], "canonical_text")
    if canonical_text != unicodedata.normalize("NFC", canonical_text) or "\r" in canonical_text:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", "canonical_text must be NFC with LF only")
    warnings = tuple(_string(item, "warnings") for item in _list(root["warnings"], "warnings"))

    blocks = tuple(
        _load_block(item, ordinal, canonical_text)
        for ordinal, item in enumerate(_list(root["blocks"], "blocks"))
    )
    if canonical_text != "\n\n".join(block.text for block in blocks):
        raise ArtifactError(
            "ARTIFACT_OFFSET_MISMATCH", "canonical_text must be the blocks joined by blank lines"
        )
    try:
        document = ParsedDocument(
            blocks=blocks,
            canonical_text=canonical_text,
            page_count=page_count,
            language=cast(Literal["en", "es", "und"], language),
            parser_id=_string(parser["id"], "parser.id"),
            parser_version=_string(parser["version"], "parser.version"),
            options_hash=_string(parser["options_hash"], "parser.options_hash"),
            warnings=warnings,
        )
    except ValidationError as exc:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", exc.message) from None
    return CanonicalArtifact(
        version_id=_uuid(root["version_id"], "version_id"),
        source_sha256=_sha256(root["source_sha256"], "source_sha256"),
        generation_id=_uuid(root["generation_id"], "generation_id"),
        extraction_id=_uuid(root["extraction_id"], "extraction_id"),
        document=document,
        identity=identity,
    )


def _load_block(item: object, ordinal: int, canonical_text: str) -> ExtractedBlock:
    block = _mapping(item, f"blocks[{ordinal}]", _BLOCK_KEYS)
    if block["ordinal"] != ordinal or type(block["ordinal"]) is not int:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"blocks[{ordinal}].ordinal mismatch")
    text = _string(block["text"], f"blocks[{ordinal}].text")
    section_path = tuple(
        _string(part, f"blocks[{ordinal}].section_path")
        for part in _list(block["section_path"], f"blocks[{ordinal}].section_path")
    )
    locator = _locator(block["source_locator"], ordinal)
    start = _int(locator["char_start"], f"blocks[{ordinal}].char_start")
    end = _int(locator["char_end"], f"blocks[{ordinal}].char_end")
    if not 0 <= start < end <= len(canonical_text) or canonical_text[start:end] != text:
        raise ArtifactError(
            "ARTIFACT_OFFSET_MISMATCH",
            f"blocks[{ordinal}]: canonical_text[char_start:char_end] does not match text",
        )
    page_start = block["page_start"]
    page_end = block["page_end"]
    for name, value in (("page_start", page_start), ("page_end", page_end)):
        if value is not None and (type(value) is not int or value < 1):
            raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"blocks[{ordinal}].{name} invalid")
    locator_json: dict[str, JsonValue] = {"char_start": start, "char_end": end}
    if "line_start" in locator:
        line_start = _int(locator["line_start"], f"blocks[{ordinal}].line_start")
        line_end = _int(locator["line_end"], f"blocks[{ordinal}].line_end")
        if not 1 <= line_start <= line_end:
            raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"blocks[{ordinal}]: invalid line range")
        locator_json["line_start"] = line_start
        locator_json["line_end"] = line_end
    if "page" in locator:
        page = _int(locator["page"], f"blocks[{ordinal}].page")
        if page < 1 or page != page_start:
            raise ArtifactError(
                "ARTIFACT_SCHEMA_INVALID", f"blocks[{ordinal}].page must equal page_start"
            )
        locator_json["page"] = page
        locator_json["bbox"] = _bbox(locator["bbox"], ordinal)
        origin = _string(locator["origin"], f"blocks[{ordinal}].origin")
        if origin not in _COORD_ORIGINS:
            raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"blocks[{ordinal}].origin invalid")
        locator_json["origin"] = origin
    if "ocr" in locator:
        if locator["ocr"] is not True:
            raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"blocks[{ordinal}].ocr must be true")
        locator_json["ocr"] = True
    try:
        return ExtractedBlock(
            text=text,
            section_path=section_path,
            page_start=cast(int | None, page_start),
            page_end=cast(int | None, page_end),
            source_locator=locator_json,
        )
    except ValidationError as exc:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", exc.message) from None


def _locator(value: object, ordinal: int) -> dict[str, object]:
    where = f"blocks[{ordinal}].source_locator"
    if not isinstance(value, dict):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must be an object")
    keys = set(value)
    line_keys = keys & {"line_start", "line_end"}
    spatial_keys = keys & {"page", "bbox", "origin"}
    allowed = _LOCATOR_REQUIRED | _LOCATOR_OPTIONAL
    if not _LOCATOR_REQUIRED <= keys <= allowed:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} has missing or unknown keys")
    if line_keys not in (set(), {"line_start", "line_end"}):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} needs both line keys or neither")
    if spatial_keys not in (set(), {"page", "bbox", "origin"}):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} needs page, bbox and origin")
    if "ocr" in keys and "page" not in keys:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where}.ocr requires page")
    return cast(dict[str, object], value)


def _bbox(value: object, ordinal: int) -> list[JsonValue]:
    where = f"blocks[{ordinal}].bbox"
    items = _list(value, where)
    if len(items) != 4:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must have four numbers")
    result: list[JsonValue] = []
    for item in items:
        if type(item) is not float and type(item) is not int:
            raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must hold numbers")
        result.append(item)
    return result


def _reject_constant(name: str) -> JsonValue:
    raise ValueError(f"non-finite JSON constant {name}")


def _mapping(value: object, where: str, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must have exactly the schema keys")
    return cast(dict[str, object], value)


def _list(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must be a list")
    return cast(list[object], value)


def _string(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must be a string")
    return value


def _int(value: object, where: str) -> int:
    if type(value) is not int:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must be an integer")
    return value


def _uuid(value: object, where: str) -> UUID:
    try:
        return UUID(_string(value, where))
    except ValueError:
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must be a UUID") from None


def _sha256(value: object, where: str) -> str:
    text = _string(value, where)
    if not is_sha256_hex(text):
        raise ArtifactError("ARTIFACT_SCHEMA_INVALID", f"{where} must be SHA-256 hex")
    return text
