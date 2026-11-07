"""Token-aware chunker (MVP-019): packing, windows, provenance, guards and identity.

Host unit tests use the deterministic fake tokenizers in tests/fixtures/tokenizers.py. The real
BGE-M3 tokenizer is exercised only by tests/ml/test_chunker_real_tokenizer.py.
"""

from __future__ import annotations

import hashlib
import random
import uuid
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.indexing import ChunkingError, ChunkingErrorCode, TokenAwareChunker
from dkms.adapters.parsing import parse_text_bytes
from dkms.adapters.parsing.text import BlockPiece, assemble_blocks
from dkms.domain.indexing import ExtractedBlock, IndexedChunk, ParsedDocument
from fixtures.tokenizers import PhantomStartTokenizer, WordTokenizer

EXTRACTION = uuid.UUID("00000000-0000-4000-8000-00000000e001")
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "parsing"
SHA = "b" * 64


def _doc(pieces: list[BlockPiece]) -> ParsedDocument:
    canonical, blocks = assemble_blocks(pieces)
    return ParsedDocument(
        blocks=blocks,
        canonical_text=canonical,
        page_count=None,
        language="en",
        parser_id="test",
        parser_version="1",
        options_hash=SHA,
        warnings=(),
    )


def _para(text: str, section: tuple[str, ...] = (), **locator: Any) -> BlockPiece:
    return BlockPiece(text, section, None, None, dict(locator))


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def _chunk(doc: ParsedDocument, **kwargs: int) -> tuple[IndexedChunk, ...]:
    return TokenAwareChunker(WordTokenizer()).chunk(doc, extraction_id=EXTRACTION, **kwargs)


def _assert_invariants(doc: ParsedDocument, chunks: tuple[IndexedChunk, ...]) -> None:
    tokenizer = WordTokenizer()
    for position, chunk in enumerate(chunks):
        assert chunk.ordinal == position
        assert chunk.content == doc.canonical_text[chunk.char_start : chunk.char_end]
        assert chunk.content_hash == hashlib.sha256(chunk.content.encode("utf-8")).hexdigest()
        assert chunk.token_count == tokenizer.encode(chunk.content).count + 2
        assert chunk.id == uuid.uuid5(EXTRACTION, str(position))


def _uncovered_non_whitespace(doc: ParsedDocument, chunks: tuple[IndexedChunk, ...]) -> list[int]:
    covered = [False] * len(doc.canonical_text)
    for chunk in chunks:
        for i in range(chunk.char_start, chunk.char_end):
            covered[i] = True
    return [i for i, ch in enumerate(doc.canonical_text) if not ch.isspace() and not covered[i]]


def test_same_inputs_give_identical_ids_hashes_and_offsets() -> None:
    doc = _doc([_para(_words("a", 30), ("S",)), _para(_words("b", 200), ("T",))])
    first = _chunk(doc, max_tokens=40, overlap_tokens=5)
    second = _chunk(doc, max_tokens=40, overlap_tokens=5)
    assert first == second
    assert len(first) > 3


def test_new_extraction_id_changes_ids_but_not_content() -> None:
    doc = _doc([_para(_words("a", 80))])
    original = _chunk(doc, max_tokens=20, overlap_tokens=4)
    other = TokenAwareChunker(WordTokenizer()).chunk(
        doc, extraction_id=uuid.UUID(int=99), max_tokens=20, overlap_tokens=4
    )
    assert [c.id for c in original] != [c.id for c in other]
    assert [c.content for c in original] == [c.content for c in other]
    assert [c.content_hash for c in original] == [c.content_hash for c in other]


def test_budget_is_never_exceeded_including_special_tokens() -> None:
    doc = _doc(
        [
            _para(_words("p", 300), ("A",)),
            _para("Short one.", ("A",)),
            _para(_words("q", 25), ("B",)),
        ]
    )
    chunks = _chunk(doc, max_tokens=24, overlap_tokens=6)
    assert chunks
    assert all(chunk.token_count <= 24 for chunk in chunks)
    _assert_invariants(doc, chunks)


def test_long_paragraph_windows_have_exact_overlap_and_progress() -> None:
    # 60 one-token words, budget = 12 - 2 = 10 content tokens, overlap 3: window steps of 7.
    doc = _doc([_para(_words("w", 60))])
    chunks = _chunk(doc, max_tokens=12, overlap_tokens=3)
    words = [f"w{i}" for i in range(60)]
    starts = list(range(0, 57, 7))  # 0, 7, ..., 56: the last window is 56..59
    assert len(chunks) == len(starts) == 9
    for chunk, start in zip(chunks[:-1], starts[:-1], strict=True):
        assert chunk.content == " ".join(words[start : start + 10])
        assert chunk.token_count == 12
    assert chunks[-1].content == "w56 w57 w58 w59"
    assert chunks[-1].token_count == 6
    assert chunks[-1].source_locator["window"] == {"index": 9, "count": 9}
    _assert_invariants(doc, chunks)


def test_short_blocks_pack_within_a_section_but_not_across_sections() -> None:
    doc = _doc(
        [
            _para("Alpha one.", ("Intro",)),
            _para("Alpha two.", ("Intro",)),
            _para("Beta one.", ("Body",)),
        ]
    )
    chunks = _chunk(doc)
    assert [c.content for c in chunks] == ["Alpha one.\n\nAlpha two.", "Beta one."]
    assert [c.section_path for c in chunks] == [("Intro",), ("Body",)]
    assert chunks[0].source_locator["block_ordinals"] == [0, 1]
    assert chunks[1].source_locator["block_ordinals"] == [2]
    _assert_invariants(doc, chunks)


def test_packing_respects_budget_between_blocks() -> None:
    doc = _doc([_para(_words("a", 8), ("S",)), _para(_words("b", 8), ("S",))])
    chunks = _chunk(doc, max_tokens=14, overlap_tokens=2)
    assert len(chunks) == 2
    assert chunks[0].content == _words("a", 8)
    assert chunks[1].content == _words("b", 8)


def test_heading_only_block_is_a_chunk_and_packs_with_its_section_body() -> None:
    doc = _doc(
        [
            _para("Permit Guide", ("Permit Guide",)),
            _para("Body text.", ("Permit Guide",)),
            _para("Appendix", ("Appendix",)),
        ]
    )
    chunks = _chunk(doc)
    assert [c.content for c in chunks] == ["Permit Guide\n\nBody text.", "Appendix"]
    assert chunks[1].section_path == ("Appendix",)


def test_empty_and_whitespace_blocks_are_skipped() -> None:
    doc = _doc([_para("   \t "), _para("Real text."), _para("\n  "), _para("More text.")])
    chunks = _chunk(doc)
    assert len(chunks) == 1
    assert chunks[0].content == "Real text.\n\n\n  \n\nMore text."
    assert chunks[0].source_locator["block_ordinals"] == [1, 3]
    assert all(chunk.content.strip() for chunk in chunks)


def test_document_without_non_whitespace_text_is_an_error() -> None:
    doc = _doc([_para("   "), _para("\t")])
    with pytest.raises(ChunkingError) as info:
        _chunk(doc)
    assert info.value.code == ChunkingErrorCode.NO_EXTRACTABLE_TEXT


def test_too_many_chunks_is_rejected_not_truncated() -> None:
    doc = _doc([_para(f"Block {i}.", (f"S{i}",)) for i in range(5)])
    chunker = TokenAwareChunker(WordTokenizer(), max_chunks=4)
    with pytest.raises(ChunkingError) as info:
        chunker.chunk(doc, extraction_id=EXTRACTION)
    assert info.value.code == ChunkingErrorCode.TOO_MANY_CHUNKS
    assert (
        len(TokenAwareChunker(WordTokenizer(), max_chunks=5).chunk(doc, extraction_id=EXTRACTION))
        == 5
    )


def test_budget_and_overlap_guards_raise_value_error() -> None:
    doc = _doc([_para("Some text here.")])
    chunker = TokenAwareChunker(WordTokenizer())
    with pytest.raises(ValueError):
        chunker.chunk(doc, extraction_id=EXTRACTION, max_tokens=10, overlap_tokens=8)
    with pytest.raises(ValueError):
        chunker.chunk(doc, extraction_id=EXTRACTION, max_tokens=2, overlap_tokens=0)


def test_coverage_holds_for_random_documents() -> None:
    rng = random.Random(20260306)
    alphabet = ["alpha", "beta", "γάμμα", "café", "naïve", ",", ".", "(x)", "9", "ñu"]
    for _ in range(40):
        pieces = []
        for _block in range(rng.randint(1, 12)):
            words = [rng.choice(alphabet) for _ in range(rng.randint(1, 180))]
            section = (f"S{rng.randint(0, 2)}",)
            pieces.append(_para(" ".join(words), section))
        doc = _doc(pieces)
        chunks = _chunk(doc, max_tokens=rng.choice([8, 16, 40]), overlap_tokens=2)
        assert _uncovered_non_whitespace(doc, chunks) == []
        _assert_invariants(doc, chunks)


def test_single_word_windows_shrink_when_re_tokenized_slices_cost_more() -> None:
    doc = _doc([_para(_words("wd", 90))])
    chunks = TokenAwareChunker(PhantomStartTokenizer()).chunk(
        doc, extraction_id=EXTRACTION, max_tokens=14, overlap_tokens=3
    )
    assert chunks
    assert all(chunk.token_count <= 14 for chunk in chunks)
    assert _uncovered_non_whitespace(doc, chunks) == []


def test_parsed_text_fixtures_keep_content_equal_to_canonical_slices() -> None:
    samples = [
        ("spanish.txt", False),
        ("combining.txt", False),
        ("crlf.txt", False),
        ("lone_cr.txt", False),
        ("bom.txt", False),
        ("blank_lines.txt", False),
        ("code.md", True),
        ("links.md", True),
        ("nested.md", True),
        ("setext.md", True),
    ]
    for name, markdown in samples:
        parsed = parse_text_bytes(
            (FIXTURES / name).read_bytes(), markdown=markdown, language_hint="es"
        )
        chunks = _chunk(parsed, max_tokens=16, overlap_tokens=3)
        assert chunks, name
        _assert_invariants(parsed, chunks)
        assert _uncovered_non_whitespace(parsed, chunks) == [], name


def test_emoji_and_combining_marks_keep_character_offsets() -> None:
    data = "Café 😀 niño\n\nnaïve é 𝔘𝔫𝔦 中文 字符 done.".encode()
    parsed = parse_text_bytes(data, markdown=False, language_hint="es")
    chunks = _chunk(parsed, max_tokens=7, overlap_tokens=1)
    _assert_invariants(parsed, chunks)
    assert _uncovered_non_whitespace(parsed, chunks) == []
    assert any("😀" in chunk.content for chunk in chunks)


def test_pdf_like_blocks_keep_page_range_bboxes_and_ocr_flags() -> None:
    doc = _doc(
        [
            BlockPiece(
                "Residential Permit Guide",
                ("Residential Permit Guide",),
                1,
                1,
                {"page": 1, "bbox": [72.0, 700.0, 300.0, 720.0], "origin": "BOTTOMLEFT"},
            ),
            BlockPiece(
                "Intro paragraph.",
                ("Residential Permit Guide",),
                1,
                1,
                {
                    "page": 1,
                    "bbox": [72.0, 650.0, 500.0, 690.0],
                    "origin": "BOTTOMLEFT",
                    "ocr": True,
                },
            ),
            BlockPiece(
                _words("fee", 25),
                ("Residential Permit Guide", "Fees"),
                2,
                3,
                {"page": 2, "bbox": [72.0, 400.0, 500.0, 600.0], "origin": "BOTTOMLEFT"},
            ),
            BlockPiece("Untagged note.", ("Notes",), None, None, {}),
        ]
    )
    chunks = _chunk(doc, max_tokens=20, overlap_tokens=4)
    first = chunks[0]
    assert first.content == "Residential Permit Guide\n\nIntro paragraph."
    assert (first.page_start, first.page_end) == (1, 1)
    assert first.source_locator["ocr"] is True
    assert [b["block_ordinal"] for b in first.source_locator["bboxes"]] == [0, 1]
    assert first.source_locator["bboxes"][0] == {
        "block_ordinal": 0,
        "page": 1,
        "bbox": [72.0, 700.0, 300.0, 720.0],
        "origin": "BOTTOMLEFT",
    }
    windows = [c for c in chunks if c.section_path == ("Residential Permit Guide", "Fees")]
    assert len(windows) > 1
    for window in windows:
        assert (window.page_start, window.page_end) == (2, 3)
        assert "ocr" not in window.source_locator
        assert window.source_locator["bboxes"][0]["page"] == 2
        assert window.source_locator["window"]["count"] == len(windows)
    last = chunks[-1]
    assert last.section_path == ("Notes",)
    assert (last.page_start, last.page_end) == (None, None)
    assert "bboxes" not in last.source_locator
    assert "ocr" not in last.source_locator
    _assert_invariants(doc, chunks)


def test_text_blocks_have_no_pages_or_bboxes() -> None:
    doc = _doc([_para("Plain text one."), _para("Plain text two.", ("H",))])
    for chunk in _chunk(doc):
        assert chunk.page_start is None and chunk.page_end is None
        assert set(chunk.source_locator) <= {"block_ordinals"}


def test_locator_is_json_safe_and_block_ordinals_match_packed_blocks() -> None:
    import json

    doc = _doc([_para("One."), _para("Two.", ("X",)), _para(_words("z", 30), ("Y",))])
    chunks = _chunk(doc, max_tokens=12, overlap_tokens=2)
    for chunk in chunks:
        json.dumps(chunk.source_locator, allow_nan=False)
    assert chunks[0].source_locator["block_ordinals"] == [0]
    assert [c.source_locator["block_ordinals"] for c in chunks[1:3]] == [[1], [2]]


def test_invalid_block_offsets_are_rejected() -> None:
    bad = ExtractedBlock("Hello.", (), None, None, {"char_start": 0, "char_end": 4})
    doc = ParsedDocument(
        blocks=(bad,),
        canonical_text="Hello.",
        page_count=None,
        language="en",
        parser_id="test",
        parser_version="1",
        options_hash=SHA,
        warnings=(),
    )
    with pytest.raises(ChunkingError) as info:
        _chunk(doc)
    assert info.value.code == ChunkingErrorCode.OFFSET_MISMATCH


def test_a_single_token_that_cannot_fit_is_a_typed_error() -> None:
    from dkms.ports.tokenizer import TokenizedText

    class TwoPhantomTokenizer(WordTokenizer):
        def encode(self, text: str) -> TokenizedText:
            base = super().encode(text)
            return TokenizedText(((0, 0), (0, 0), *base.offsets))

    doc = _doc([_para(_words("v", 6))])
    chunker = TokenAwareChunker(TwoPhantomTokenizer())
    with pytest.raises(ChunkingError) as info:
        chunker.chunk(doc, extraction_id=EXTRACTION, max_tokens=4, overlap_tokens=0)
    assert info.value.code == ChunkingErrorCode.TOKEN_LIMIT_EXCEEDED
