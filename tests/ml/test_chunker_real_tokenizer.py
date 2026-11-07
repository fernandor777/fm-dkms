"""Token-aware chunking with the real pinned BGE-M3 tokenizer (MVP-019, marker `ml`).

Run only in the test-ml image (compose `network_mode: none`, plus an in-process socket guard). The
tokenizer.json is verified against models/manifest.json and loaded from DKMS_MODELS_DIR. Missing
or corrupt files FAIL here; they are never skipped.
"""

from __future__ import annotations

import hashlib
import socket
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.indexing import TokenAwareChunker
from dkms.adapters.indexing.hf_tokenizer import (
    TOKENIZER_FILE,
    HfTokenizer,
    load_tokenizer_from_settings,
)
from dkms.adapters.parsing import parse_text_bytes
from dkms.adapters.parsing.docling import MIME_PDF, DoclingDocumentParser
from dkms.adapters.parsing.text import BlockPiece, assemble_blocks
from dkms.config import Settings
from dkms.domain.indexing import IndexedChunk, ParsedDocument
from dkms.model_artifacts.manifest import (
    ModelManifest,
    default_docling_dir,
    default_model_dir,
    find_manifest_file,
    load_manifest,
)
from fixtures.documents.builders import PAGE2_HEADING, SPANISH_PHRASE, build_native_pdf

pytestmark = pytest.mark.ml

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "parsing"
EXTRACTION = uuid.UUID("00000000-0000-4000-8000-00000000c001")
DOCLING_VERSION = "2.147.0"


@pytest.fixture(scope="module")
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture(scope="module")
def manifest(settings: Settings) -> ModelManifest:
    return load_manifest(settings.embedding_manifest_path)


@pytest.fixture(scope="module")
def tokenizer(settings: Settings) -> Iterator[HfTokenizer]:
    original_socket = socket.socket

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access attempted during the ML test")

    socket.socket = refuse  # type: ignore[misc,assignment]
    try:
        yield load_tokenizer_from_settings(settings)
    finally:
        socket.socket = original_socket  # type: ignore[misc]


@pytest.fixture(scope="module")
def raw_tokenizer(settings: Settings, manifest: ModelManifest) -> Any:
    import tokenizers  # the ml extra

    path = default_model_dir(settings.models_dir, manifest) / TOKENIZER_FILE
    return tokenizers.Tokenizer.from_file(str(path))


def _doc(text: str, section: tuple[str, ...] = ()) -> ParsedDocument:
    canonical, blocks = assemble_blocks([BlockPiece(text, section, None, None, {})])
    return ParsedDocument(
        blocks=blocks,
        canonical_text=canonical,
        page_count=None,
        language="es",
        parser_id="test",
        parser_version="1",
        options_hash="b" * 64,
        warnings=(),
    )


def _real_count(raw: Any, content: str) -> int:
    return len(raw.encode(content, add_special_tokens=True).ids)


def _assert_chunks(parsed: ParsedDocument, chunks: tuple[IndexedChunk, ...], raw: object) -> None:
    assert chunks
    for position, chunk in enumerate(chunks):
        assert chunk.ordinal == position
        assert chunk.content == parsed.canonical_text[chunk.char_start : chunk.char_end]
        assert chunk.content_hash == hashlib.sha256(chunk.content.encode("utf-8")).hexdigest()
        assert chunk.token_count == _real_count(raw, chunk.content)
        assert chunk.token_count <= 512
        assert chunk.id == uuid.uuid5(EXTRACTION, str(position))
    uncovered = [
        i
        for i, ch in enumerate(parsed.canonical_text)
        if not ch.isspace() and not any(c.char_start <= i < c.char_end for c in chunks)
    ]
    assert uncovered == []


def test_tokenizer_file_matches_the_manifest_pin(
    tokenizer: HfTokenizer, settings: Settings, manifest: ModelManifest
) -> None:
    entry = find_manifest_file(manifest, TOKENIZER_FILE)
    path = default_model_dir(settings.models_dir, manifest) / TOKENIZER_FILE
    assert hashlib.sha256(path.read_bytes()).hexdigest() == entry.sha256
    assert tokenizer.identity == entry.sha256
    assert tokenizer.special_token_overhead == 2


def test_offsets_are_character_offsets_for_emoji_combining_marks_and_cjk(
    tokenizer: HfTokenizer,
) -> None:
    text = "Café 😀 niño, é naïve 中文字符 𝔘𝔫𝔦 solicitud."
    offsets = tokenizer.encode(text).offsets
    assert offsets
    assert offsets[-1][1] == len(text)  # character offsets: the final period ends the text
    for start, end in offsets:
        assert 0 <= start < end <= len(text)
    emoji_index = text.index("😀")
    covering = [text[s:e] for s, e in offsets if s <= emoji_index < e]
    assert covering and "😀" in covering[0]  # the emoji is one character, not two surrogates
    accent = text.index("ñ")
    assert any(s <= accent < e and "ñ" in text[s:e] for s, e in offsets)


def test_token_counts_equal_the_real_tokenizer_with_special_tokens(
    tokenizer: HfTokenizer, raw_tokenizer: Any
) -> None:
    text = (
        "La solicitud incluye el nombre del niño y una canción de referencia. " * 60
        + "Café 😀 é 中文字符. " * 30
    )
    parsed = _doc(text)
    chunks = TokenAwareChunker(tokenizer).chunk(parsed, extraction_id=EXTRACTION)
    assert len(chunks) > 1
    _assert_chunks(parsed, chunks, raw_tokenizer)


def test_ten_thousand_token_spanish_text_windows_overlap_by_64_tokens(
    tokenizer: HfTokenizer, raw_tokenizer: Any
) -> None:
    sentence = "El permiso de construcción requiere un plano del sitio y la firma del propietario. "
    text = sentence * 900
    parsed = _doc(text)
    total = tokenizer.encode(parsed.canonical_text).count
    assert total >= 10_000
    chunks = TokenAwareChunker(tokenizer).chunk(parsed, extraction_id=EXTRACTION)
    _assert_chunks(parsed, chunks, raw_tokenizer)
    assert len(chunks) >= total // 512
    block_offsets = tokenizer.encode(parsed.canonical_text).offsets
    for previous, current in zip(chunks, chunks[1:], strict=False):
        shared = sum(
            1 for start, _end in block_offsets if current.char_start <= start < previous.char_end
        )
        assert 63 <= shared <= 65, shared


def test_spanish_accents_and_mixed_scripts_chunk_on_real_offsets(
    tokenizer: HfTokenizer, raw_tokenizer: Any
) -> None:
    data = (FIXTURES / "spanish.txt").read_bytes()
    parsed = parse_text_bytes(data, markdown=False, language_hint="es")
    chunks = TokenAwareChunker(tokenizer).chunk(parsed, extraction_id=EXTRACTION)
    _assert_chunks(parsed, chunks, raw_tokenizer)
    assert any("niño" in c.content for c in chunks)


def test_mvp017_fixtures_golden_chunks(tokenizer: HfTokenizer, raw_tokenizer: Any) -> None:
    golden: dict[str, tuple[int, str]] = {}
    for name, markdown in (("spanish.txt", False), ("combining.txt", False), ("code.md", True)):
        parsed = parse_text_bytes(
            (FIXTURES / name).read_bytes(), markdown=markdown, language_hint="es"
        )
        chunks = TokenAwareChunker(tokenizer).chunk(parsed, extraction_id=EXTRACTION)
        _assert_chunks(parsed, chunks, raw_tokenizer)
        digest = hashlib.sha256("|".join(c.content_hash for c in chunks).encode()).hexdigest()
        golden[name] = (len(chunks), digest[:16])
    assert golden == GOLDEN_TEXT, golden


def test_docling_native_pdf_chunks_keep_pages(
    tokenizer: HfTokenizer,
    raw_tokenizer: Any,
    settings: Settings,
    manifest: ModelManifest,
    tmp_path: Path,
) -> None:
    pdf = tmp_path / "native.pdf"
    pdf.write_bytes(build_native_pdf())
    original_socket = socket.socket

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access attempted during the ML test")

    socket.socket = refuse  # type: ignore[misc,assignment]
    try:
        parser = DoclingDocumentParser(
            manifest=manifest,
            artifacts_dir=default_docling_dir(settings.models_dir),
            max_pdf_pages=settings.max_pdf_pages,
            max_extracted_chars=settings.max_extracted_chars,
            max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
            max_docx_entries=settings.max_docx_entries,
            max_compression_ratio=settings.max_compression_ratio,
            docling_version=DOCLING_VERSION,
        )
        parsed = parser.parse(pdf, MIME_PDF, language_hint="en", timeout_seconds=300)
    finally:
        socket.socket = original_socket  # type: ignore[misc]
    chunks = TokenAwareChunker(tokenizer).chunk(parsed, extraction_id=EXTRACTION)
    _assert_chunks(parsed, chunks, raw_tokenizer)
    assert any(c.page_start == 2 and PAGE2_HEADING in c.content for c in chunks)
    assert all(c.page_start in (None, 1, 2) for c in chunks)
    assert any(c.source_locator.get("bboxes") for c in chunks)
    assert SPANISH_PHRASE in parsed.canonical_text


# Filled from the first real run (see docs/contracts.md, Chunking MVP-019). Changing the chunker or
# tokenizer changes these digests on purpose; update them only with a new algorithm version.
GOLDEN_TEXT: dict[str, tuple[int, str]] = {
    "spanish.txt": (1, "be987fadd19da5bd"),
    "combining.txt": (1, "8720ff1f2a7ead48"),
    "code.md": (1, "cd1eba9966e06d52"),
}
