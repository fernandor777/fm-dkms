"""S11-014e3: the pure artifact rebind (driver decision a). No storage, no database.

``rebind_artifact`` re-serializes a stored canonical artifact under new generation and extraction
IDs through ``serialize_artifact``, the indexing writer. The checks: a rebind to the same IDs is
byte-identical to the input (writer parity); a rebind to new IDs changes only the identity IDs (top
level and the optional ``identity`` object); block text is never edited; a stored identity that is
not the expected one is refused.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest

from dkms.adapters.parsing import ArtifactError, load_artifact, parse_text_bytes
from dkms.adapters.parsing.artifact import rebind_artifact, serialize_artifact

pytestmark = pytest.mark.unit

VERSION_ID = UUID(int=10)
OLD_GENERATION = UUID(int=20)
OLD_EXTRACTION = UUID(int=30)
NEW_GENERATION = UUID(int=40)
NEW_EXTRACTION = UUID(int=50)
SHA = "b" * 64
MARKDOWN = (
    "# Obra\n\nLa edificación principal requiere licencia previa.\n\n"
    f"Identificador interno {OLD_GENERATION} dentro del texto.\n\n"
    "## Sección\n\nTexto final del documento."
).encode()
IDENTITY: dict[str, Any] = {
    "schema_version": 1,
    "generation_id": str(OLD_GENERATION),
    "extraction_id": str(OLD_EXTRACTION),
    "pipeline_fingerprint": "e" * 64,
    "source": {"sha256": SHA, "size_bytes": len(MARKDOWN)},
    "chunking": {"max_tokens": 512},
    "related": [str(OLD_GENERATION), "keep-me"],
}


def _artifact(identity: dict[str, Any] | None = IDENTITY) -> bytes:
    parsed = parse_text_bytes(MARKDOWN, markdown=True, language_hint="es")
    return serialize_artifact(
        parsed,
        version_id=VERSION_ID,
        source_sha256=SHA,
        generation_id=OLD_GENERATION,
        extraction_id=OLD_EXTRACTION,
        identity=identity,
    )


def _rebind(data: bytes, *, expected_generation: UUID = OLD_GENERATION) -> bytes:
    return rebind_artifact(
        data,
        expected_version_id=VERSION_ID,
        expected_generation_id=expected_generation,
        expected_extraction_id=OLD_EXTRACTION,
        generation_id=NEW_GENERATION,
        extraction_id=NEW_EXTRACTION,
    )


def test_a_rebind_to_the_same_ids_reproduces_the_input_bytes() -> None:
    data = _artifact()
    same = rebind_artifact(
        data,
        expected_version_id=VERSION_ID,
        expected_generation_id=OLD_GENERATION,
        expected_extraction_id=OLD_EXTRACTION,
        generation_id=OLD_GENERATION,
        extraction_id=OLD_EXTRACTION,
    )
    assert same == data


def test_a_rebind_changes_only_the_identity_ids() -> None:
    data = _artifact()
    rebound = _rebind(data)

    before = json.loads(data.decode("utf-8"))
    after = json.loads(rebound.decode("utf-8"))
    assert after["generation_id"] == str(NEW_GENERATION)
    assert after["extraction_id"] == str(NEW_EXTRACTION)
    assert after["version_id"] == before["version_id"]
    assert after["source_sha256"] == before["source_sha256"]
    assert after["parser"] == before["parser"]
    assert after["language"] == before["language"]
    assert after["page_count"] == before["page_count"]
    assert after["canonical_text"] == before["canonical_text"]
    assert after["blocks"] == before["blocks"]
    assert after["warnings"] == before["warnings"]


def test_the_identity_block_takes_the_new_ids_and_keeps_everything_else() -> None:
    rebound = json.loads(_rebind(_artifact()).decode("utf-8"))

    identity = rebound["identity"]
    assert identity["generation_id"] == str(NEW_GENERATION)
    assert identity["extraction_id"] == str(NEW_EXTRACTION)
    assert identity["related"] == [str(NEW_GENERATION), "keep-me"]
    assert identity["pipeline_fingerprint"] == IDENTITY["pipeline_fingerprint"]
    assert identity["source"] == IDENTITY["source"]
    assert identity["chunking"] == IDENTITY["chunking"]


def test_block_text_that_contains_an_old_id_is_never_edited() -> None:
    rebound = load_artifact(_rebind(_artifact()))
    texts = [block.text for block in rebound.document.blocks]
    assert any(str(OLD_GENERATION) in text for text in texts)


def test_the_rebound_artifact_loads_with_the_new_identity() -> None:
    artifact = load_artifact(_rebind(_artifact()))
    assert (artifact.version_id, artifact.generation_id, artifact.extraction_id) == (
        VERSION_ID,
        NEW_GENERATION,
        NEW_EXTRACTION,
    )


def test_an_artifact_without_an_identity_block_is_rebound_too() -> None:
    rebound = load_artifact(_rebind(_artifact(identity=None)))
    assert rebound.identity is None
    assert rebound.generation_id == NEW_GENERATION


def test_a_stored_identity_that_is_not_the_expected_one_is_refused() -> None:
    with pytest.raises(ArtifactError) as caught:
        _rebind(_artifact(), expected_generation=UUID(int=99))
    assert caught.value.code == "ARTIFACT_IDENTITY_MISMATCH"


def test_a_non_artifact_is_refused_with_its_schema_code() -> None:
    with pytest.raises(ArtifactError):
        _rebind(b"{not json")
