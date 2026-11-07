"""Token-aware chunker with deterministic provenance (MVP-019; plan 8.3; ADR 010).

Pure logic: the only external dependency is ``TokenizerPort``. Chunk offsets are half-open
character indices into ``document.canonical_text``, so ``content == canonical_text[char_start:
char_end]`` always holds. ``token_count`` is the real embedding input size of that content:
its content tokens plus the special-token overhead.

Algorithm (blocks in document order; blocks whose text is whitespace-only are skipped):

1. Content budget = ``max_tokens - special_token_overhead``. ``overlap_tokens`` must be smaller
   than the budget, otherwise ``ValueError``.
2. A block that fits on its own (count <= ``max_tokens``) joins the open pack while the pack and
   the block share the same ``section_path`` and ``canonical_text[pack.start:block.end]`` still
   fits. The ``\\n\\n`` separators between packed blocks are part of the chunk, so every chunk is
   one canonical slice. Section path is metadata only and packing never crosses sections.
3. A block that does not fit on its own closes the open pack and is split into token windows.
   Window ``k`` takes up to ``budget`` content tokens; the next window starts ``overlap_tokens``
   tokens before the previous one ends. Boundaries come from tokenizer offsets, so no token is
   split. Each window is re-counted on its real text and shrunk by whole tokens when the
   re-tokenized slice is larger than the budget. Windows are never packed with other blocks.
4. Ordinals are contiguous from 0 in emission order. ``id = uuid5(extraction_id, str(ordinal))``
   and ``content_hash`` is the SHA-256 of the UTF-8 content.
5. Guards: no non-whitespace text raises ``NO_EXTRACTABLE_TEXT``; more than ``max_chunks`` chunks
   raises ``TOO_MANY_CHUNKS`` (never truncated); every non-whitespace character of the canonical
   text must lie inside a chunk (``COVERAGE_VIOLATION``). Lack of progress or a single token that
   cannot fit raise ``NO_PROGRESS`` and ``TOKEN_LIMIT_EXCEEDED``.
"""

from __future__ import annotations

import bisect
import hashlib
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid5

from dkms.domain import JsonValue
from dkms.domain.indexing import (
    CHUNKER_ALGORITHM_VERSION,
    IndexedChunk,
    ParsedDocument,
)
from dkms.ports.tokenizer import TokenizerPort

__all__ = [
    "CHUNKER_ALGORITHM_VERSION",
    "DEFAULT_MAX_CHUNKS",
    "ChunkingError",
    "ChunkingErrorCode",
    "TokenAwareChunker",
]

DEFAULT_MAX_CHUNKS: Final = 5000
_NON_WHITESPACE: Final = re.compile(r"\S+")


class ChunkingErrorCode(StrEnum):
    NO_EXTRACTABLE_TEXT = "NO_EXTRACTABLE_TEXT"
    TOO_MANY_CHUNKS = "TOO_MANY_CHUNKS"
    TOKEN_LIMIT_EXCEEDED = "TOKEN_LIMIT_EXCEEDED"
    NO_PROGRESS = "NO_PROGRESS"
    COVERAGE_VIOLATION = "COVERAGE_VIOLATION"
    OFFSET_MISMATCH = "OFFSET_MISMATCH"


_MESSAGES: Final[dict[ChunkingErrorCode, str]] = {
    ChunkingErrorCode.NO_EXTRACTABLE_TEXT: "The document contains no non-whitespace text.",
    ChunkingErrorCode.TOO_MANY_CHUNKS: "The document produces more chunks than the limit allows.",
    ChunkingErrorCode.TOKEN_LIMIT_EXCEEDED: "A single token does not fit within the token limit.",
    ChunkingErrorCode.NO_PROGRESS: "Token windowing could not make progress.",
    ChunkingErrorCode.COVERAGE_VIOLATION: "Non-whitespace text is not covered by any chunk.",
    ChunkingErrorCode.OFFSET_MISMATCH: "A block offset does not match the canonical text.",
}


class ChunkingError(Exception):
    """Typed chunking failure. ``code`` is a ChunkingErrorCode; messages are fixed strings."""

    def __init__(self, code: ChunkingErrorCode) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code


@dataclass
class _Draft:
    """One chunk before ordinals and metadata are assigned (block indices into the document)."""

    start: int
    end: int
    tokens: int
    section_path: tuple[str, ...]
    block_indices: list[int] = field(default_factory=list)
    window_index: int | None = None
    window_count: int | None = None


@dataclass(frozen=True)
class _Span:
    index: int
    start: int
    end: int
    section_path: tuple[str, ...]


def _content_budget(max_tokens: int, overlap_tokens: int, overhead: int) -> int:
    if overhead < 0:
        raise ValueError("special_token_overhead must be >= 0")
    if overlap_tokens < 0:
        raise ValueError("overlap_tokens must be >= 0")
    if max_tokens <= overhead:
        raise ValueError("max_tokens must exceed the special token overhead")
    budget = max_tokens - overhead
    if budget <= overlap_tokens:
        raise ValueError("overlap_tokens must be smaller than the content budget")
    return budget


def _offset(value: JsonValue) -> int:
    if type(value) is not int:
        raise ChunkingError(ChunkingErrorCode.OFFSET_MISMATCH)
    return value


def _nonempty_spans(document: ParsedDocument) -> list[_Span]:
    """Blocks with non-whitespace text, checked against the canonical text."""
    canonical = document.canonical_text
    spans: list[_Span] = []
    previous_end = 0
    for index, block in enumerate(document.blocks):
        if not block.text.strip():
            continue
        locator = block.source_locator
        if "char_start" not in locator or "char_end" not in locator:
            raise ChunkingError(ChunkingErrorCode.OFFSET_MISMATCH)
        start = _offset(locator["char_start"])
        end = _offset(locator["char_end"])
        if not previous_end <= start < end <= len(canonical):
            raise ChunkingError(ChunkingErrorCode.OFFSET_MISMATCH)
        if canonical[start:end] != block.text:
            raise ChunkingError(ChunkingErrorCode.OFFSET_MISMATCH)
        previous_end = end
        spans.append(_Span(index, start, end, block.section_path))
    return spans


def _check_coverage(canonical: str, intervals: list[tuple[int, int]]) -> None:
    """Every maximal run of non-whitespace characters must sit inside one merged interval."""
    starts: list[int] = []
    ends: list[int] = []
    for start, end in sorted(intervals):
        if ends and start <= ends[-1]:
            ends[-1] = max(ends[-1], end)
        else:
            starts.append(start)
            ends.append(end)
    for match in _NON_WHITESPACE.finditer(canonical):
        run_start, run_end = match.span()
        slot = bisect.bisect_right(starts, run_start) - 1
        if slot < 0 or ends[slot] < run_end:
            raise ChunkingError(ChunkingErrorCode.COVERAGE_VIOLATION)


def _finalize(
    document: ParsedDocument, draft: _Draft, ordinal: int, extraction_id: UUID
) -> IndexedChunk:
    blocks = [document.blocks[i] for i in draft.block_indices]
    page_starts = [b.page_start for b in blocks if b.page_start is not None]
    page_ends = [b.page_end for b in blocks if b.page_end is not None]
    locator: dict[str, JsonValue] = {"block_ordinals": list(draft.block_indices)}
    bboxes: list[JsonValue] = []
    for index in draft.block_indices:
        source = document.blocks[index].source_locator
        if "bbox" in source:
            entry: dict[str, JsonValue] = {"block_ordinal": index}
            for key in ("page", "bbox", "origin"):
                if key in source:
                    entry[key] = source[key]
            bboxes.append(entry)
    if bboxes:
        locator["bboxes"] = bboxes
    if any(b.source_locator.get("ocr") is True for b in blocks):
        locator["ocr"] = True
    if draft.window_index is not None and draft.window_count is not None:
        locator["window"] = {"index": draft.window_index, "count": draft.window_count}
    content = document.canonical_text[draft.start : draft.end]
    return IndexedChunk(
        id=uuid5(extraction_id, str(ordinal)),
        ordinal=ordinal,
        content=content,
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        section_path=draft.section_path,
        page_start=min(page_starts) if page_starts else None,
        page_end=max(page_ends) if page_ends else None,
        char_start=draft.start,
        char_end=draft.end,
        token_count=draft.tokens,
        source_locator=locator,
    )


class TokenAwareChunker:
    """``Chunker`` port implementation over a ``TokenizerPort``."""

    def __init__(self, tokenizer: TokenizerPort, *, max_chunks: int = DEFAULT_MAX_CHUNKS) -> None:
        if max_chunks < 1:
            raise ValueError("max_chunks must be >= 1")
        self._tokenizer = tokenizer
        self._max_chunks = max_chunks

    def chunk(
        self,
        document: ParsedDocument,
        *,
        extraction_id: UUID,
        max_tokens: int = 512,
        overlap_tokens: int = 64,
    ) -> tuple[IndexedChunk, ...]:
        budget = _content_budget(max_tokens, overlap_tokens, self._tokenizer.special_token_overhead)
        canonical = document.canonical_text
        spans = _nonempty_spans(document)
        if not spans:
            raise ChunkingError(ChunkingErrorCode.NO_EXTRACTABLE_TEXT)

        drafts: list[_Draft] = []
        pack: _Draft | None = None
        for span in spans:
            text = canonical[span.start : span.end]
            own = self._count(text)
            if own > max_tokens:
                if pack is not None:
                    drafts.append(pack)
                    pack = None
                drafts.extend(self._windows(canonical, span, budget, overlap_tokens, max_tokens))
            else:
                if pack is not None and pack.section_path == span.section_path:
                    merged = self._count(canonical[pack.start : span.end])
                    if merged <= max_tokens:
                        pack.end = span.end
                        pack.tokens = merged
                        pack.block_indices.append(span.index)
                        continue
                if pack is not None:
                    drafts.append(pack)
                pack = _Draft(span.start, span.end, own, span.section_path, [span.index])
            self._check_count(len(drafts) + (1 if pack is not None else 0))
        if pack is not None:
            drafts.append(pack)
        self._check_count(len(drafts))

        if any(draft.tokens > max_tokens for draft in drafts):
            raise ChunkingError(ChunkingErrorCode.TOKEN_LIMIT_EXCEEDED)
        _check_coverage(canonical, [(d.start, d.end) for d in drafts])
        return tuple(
            _finalize(document, draft, ordinal, extraction_id)
            for ordinal, draft in enumerate(drafts)
        )

    def _count(self, text: str) -> int:
        """Real embedding input size of ``text``: content tokens plus special tokens."""
        return self._tokenizer.encode(text).count + self._tokenizer.special_token_overhead

    def _check_count(self, count: int) -> None:
        if count > self._max_chunks:
            raise ChunkingError(ChunkingErrorCode.TOO_MANY_CHUNKS)

    def _windows(
        self,
        canonical: str,
        span: _Span,
        budget: int,
        overlap: int,
        max_tokens: int,
    ) -> list[_Draft]:
        """Token windows of one block whose own count exceeds ``max_tokens``."""
        text = canonical[span.start : span.end]
        offsets = self._tokenizer.encode(text).offsets
        total = len(offsets)
        if total == 0:
            raise ChunkingError(ChunkingErrorCode.COVERAGE_VIOLATION)
        drafts: list[_Draft] = []
        first = 0
        while True:
            last = min(first + budget, total)
            while True:
                char_start = span.start + offsets[first][0]
                char_end = span.start + offsets[last - 1][1]
                tokens = self._count(canonical[char_start:char_end])
                if tokens <= max_tokens:
                    break
                if last - first <= 1:
                    raise ChunkingError(ChunkingErrorCode.TOKEN_LIMIT_EXCEEDED)
                last -= 1
            drafts.append(
                _Draft(
                    char_start,
                    char_end,
                    tokens,
                    span.section_path,
                    [span.index],
                    window_index=len(drafts) + 1,
                )
            )
            self._check_count(len(drafts))
            if last >= total:
                break
            next_first = last - overlap
            if next_first <= first:
                raise ChunkingError(ChunkingErrorCode.NO_PROGRESS)
            first = next_first
        for draft in drafts:
            draft.window_count = len(drafts)
        return drafts
