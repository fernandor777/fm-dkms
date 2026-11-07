"""Canonical text artifact JSON: serializer, loader and schema validation (MVP-017)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from dkms.adapters.parsing import (
    ArtifactError,
    build_artifact,
    load_artifact,
    parse_text_bytes,
    serialize_artifact,
)
from dkms.domain import ValidationError

VERSION_ID = UUID(int=10)
GENERATION_ID = UUID(int=20)
EXTRACTION_ID = UUID(int=30)
SHA = "b" * 64
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "parsing"
MD = b"# Title\n\nBody text with \xc3\xb1.\n\n## Sub\n\n```\n# not heading\n```\n"


def _parsed(data: bytes = MD, *, markdown: bool = True) -> Any:
    return parse_text_bytes(data, markdown=markdown, language_hint="es")


def _artifact_dict(data: bytes = MD) -> dict[str, Any]:
    parsed = _parsed(data)
    mapping = build_artifact(
        parsed,
        version_id=VERSION_ID,
        source_sha256=SHA,
        generation_id=GENERATION_ID,
        extraction_id=EXTRACTION_ID,
    )
    return copy.deepcopy(mapping)


def _bytes(mapping: dict[str, Any]) -> bytes:
    return json.dumps(mapping, ensure_ascii=False).encode("utf-8")


def test_serialized_artifact_has_schema_one_fields_and_canonical_form() -> None:
    raw = serialize_artifact(
        _parsed(),
        version_id=VERSION_ID,
        source_sha256=SHA,
        generation_id=GENERATION_ID,
        extraction_id=EXTRACTION_ID,
    )
    document = json.loads(raw.decode("utf-8"))
    assert set(document) == {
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
    assert document["schema_version"] == 1
    assert document["version_id"] == str(VERSION_ID)
    assert document["generation_id"] == str(GENERATION_ID)
    assert document["extraction_id"] == str(EXTRACTION_ID)
    assert document["source_sha256"] == SHA
    assert document["parser"] == {
        "id": "dkms-text",
        "version": "1",
        "options_hash": _parsed().options_hash,
    }
    assert document["page_count"] is None
    assert [block["ordinal"] for block in document["blocks"]] == [0, 1, 2, 3]
    assert set(document["blocks"][0]) == {
        "ordinal",
        "text",
        "section_path",
        "page_start",
        "page_end",
        "source_locator",
    }
    # Canonical JSON: sorted keys, compact separators, non-ASCII kept as UTF-8.
    assert raw == json.dumps(
        document, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    assert "ñ" in raw.decode("utf-8")


def test_round_trip_reproduces_the_parsed_document() -> None:
    parsed = _parsed()
    raw = serialize_artifact(
        parsed,
        version_id=VERSION_ID,
        source_sha256=SHA,
        generation_id=GENERATION_ID,
        extraction_id=EXTRACTION_ID,
    )
    loaded = load_artifact(raw)
    assert loaded.version_id == VERSION_ID
    assert loaded.generation_id == GENERATION_ID
    assert loaded.extraction_id == EXTRACTION_ID
    assert loaded.source_sha256 == SHA
    assert loaded.document == parsed


def test_round_trip_of_every_fixture_matches_offsets() -> None:
    for path in sorted(FIXTURES.iterdir()):
        mime_markdown = path.suffix == ".md"
        parsed = parse_text_bytes(path.read_bytes(), markdown=mime_markdown, language_hint="und")
        raw = serialize_artifact(
            parsed,
            version_id=VERSION_ID,
            source_sha256=SHA,
            generation_id=GENERATION_ID,
            extraction_id=EXTRACTION_ID,
        )
        assert load_artifact(raw).document == parsed


def test_build_artifact_rejects_bad_source_hash() -> None:
    with pytest.raises(ValidationError):
        build_artifact(
            _parsed(),
            version_id=VERSION_ID,
            source_sha256="ABC",
            generation_id=GENERATION_ID,
            extraction_id=EXTRACTION_ID,
        )


def test_serialization_is_stable_across_calls() -> None:
    kwargs = {
        "version_id": VERSION_ID,
        "source_sha256": SHA,
        "generation_id": GENERATION_ID,
        "extraction_id": EXTRACTION_ID,
    }
    assert serialize_artifact(_parsed(), **kwargs) == serialize_artifact(_parsed(), **kwargs)


def test_valid_mapping_loads() -> None:
    assert load_artifact(_bytes(_artifact_dict())).document.canonical_text.startswith("# Title")


def test_unsupported_schema_version_is_rejected() -> None:
    mapping = _artifact_dict()
    mapping["schema_version"] = 2
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_SCHEMA_VERSION"


def test_boolean_schema_version_is_rejected() -> None:
    mapping = _artifact_dict()
    mapping["schema_version"] = True
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_SCHEMA_VERSION"


@pytest.mark.parametrize("missing", ["warnings", "blocks", "parser"])
def test_missing_top_level_key_is_rejected(missing: str) -> None:
    mapping = _artifact_dict()
    del mapping[missing]
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_SCHEMA_INVALID"


def test_extra_key_is_rejected() -> None:
    mapping = _artifact_dict()
    mapping["surprise"] = 1
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_SCHEMA_INVALID"


def test_offset_that_does_not_match_block_text_is_rejected() -> None:
    mapping = _artifact_dict()
    mapping["blocks"][1]["source_locator"]["char_end"] -= 1
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_OFFSET_MISMATCH"


def test_block_text_change_is_rejected_by_offset_invariant() -> None:
    mapping = _artifact_dict()
    mapping["blocks"][0]["text"] = "Other"
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_OFFSET_MISMATCH"


def test_canonical_text_must_be_blocks_joined_by_blank_line() -> None:
    mapping = _artifact_dict()
    mapping["canonical_text"] = mapping["canonical_text"].replace("\n\n", "\n", 1)
    with pytest.raises(ArtifactError):
        load_artifact(_bytes(mapping))


def test_crlf_in_canonical_text_is_rejected() -> None:
    mapping = _artifact_dict()
    mapping["canonical_text"] = mapping["canonical_text"].replace("\n", "\r\n")
    with pytest.raises(ArtifactError):
        load_artifact(_bytes(mapping))


def test_non_nfc_canonical_text_is_rejected() -> None:
    mapping = _artifact_dict(b"Cafe\xcc\x81 con leche\n")
    mapping["canonical_text"] = mapping["canonical_text"].replace("é", "é")
    mapping["blocks"][0]["text"] = mapping["canonical_text"]
    mapping["blocks"][0]["source_locator"]["char_end"] = len(mapping["canonical_text"])
    with pytest.raises(ArtifactError):
        load_artifact(_bytes(mapping))


def test_ordinal_mismatch_is_rejected() -> None:
    mapping = _artifact_dict()
    mapping["blocks"][1]["ordinal"] = 5
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert info.value.code == "ARTIFACT_SCHEMA_INVALID"


def test_invented_page_numbers_are_rejected() -> None:
    mapping = _artifact_dict()
    mapping["blocks"][0]["page_start"] = 1
    mapping["blocks"][0]["page_end"] = 1
    # Pages are allowed by the schema shape (PDF in MVP-018) but must be consistent.
    load_artifact(_bytes(mapping))
    mapping["blocks"][0]["page_start"] = 0
    with pytest.raises(ArtifactError):
        load_artifact(_bytes(mapping))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("version_id",), "not-a-uuid"),
        (("source_sha256",), "F" * 64),
        (("language",), "fr"),
        (("page_count",), 0),
        (("page_count",), True),
        (("warnings",), "bom_stripped"),
        (("parser", "options_hash"), "short"),
    ],
)
def test_invalid_field_values_are_rejected(path: tuple[str, ...], value: object) -> None:
    mapping = _artifact_dict()
    target = mapping
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ArtifactError):
        load_artifact(_bytes(mapping))


def test_invalid_json_is_rejected() -> None:
    with pytest.raises(ArtifactError) as info:
        load_artifact(b"{not json")
    assert info.value.code == "ARTIFACT_JSON_INVALID"


def test_non_finite_numbers_are_rejected() -> None:
    raw = _bytes(_artifact_dict()).replace(b'"page_count": null', b'"page_count": NaN')
    with pytest.raises(ArtifactError) as info:
        load_artifact(raw)
    assert info.value.code == "ARTIFACT_JSON_INVALID"


def test_error_messages_do_not_echo_document_content() -> None:
    mapping = _artifact_dict(b"Secreto confidencial\n")
    mapping["blocks"][0]["text"] = "Secreto confidencial"
    mapping["canonical_text"] = "Secreto confidencial"
    mapping["blocks"][0]["source_locator"]["char_end"] = 99
    with pytest.raises(ArtifactError) as info:
        load_artifact(_bytes(mapping))
    assert "Secreto" not in str(info.value)
