"""UTF-8 text and Markdown parser (MVP-017; plan sections 6 and 8.3).

Stdlib only and deterministic: no language detection, no remote fetches, no HTML or Markdown
rendering, no front-matter interpretation. Links, images and HTML are kept as literal text.

Normalization (plan 8.3), applied in this order: strict UTF-8 decode (one leading BOM is
stripped), NFC, then CRLF and lone CR to LF. Block offsets are computed on the normalized text,
so ``canonical_text[char_start:char_end] == block.text`` holds for every block. Lines are split
on ``\\n`` only; ``str.splitlines`` is deliberately not used (it also splits on NEL, FF, VT and
U+2028/U+2029, which are content here).

Heading path rule (Markdown): a heading at level ``n`` pops every open heading at level ``>= n``
and then pushes itself. A heading block's ``section_path`` includes its own title. A body block
(paragraph or fenced code) carries the path of the nearest preceding heading, including that
heading. TXT blocks always have ``section_path == ()``.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

from dkms.domain import JsonValue
from dkms.domain.indexing import ExtractedBlock, ParsedDocument

__all__ = [
    "DEFAULT_MAX_CHARS",
    "NORMALIZATION_FORM",
    "PARSER_ID",
    "PARSER_VERSION",
    "TEXT_CONTROL_PATTERN",
    "BlockPiece",
    "ParseError",
    "ParseErrorCode",
    "TextDocumentParser",
    "ALLOCATION_FAILURE_MARKERS",
    "assemble_blocks",
    "is_allocation_failure",
    "is_allocation_failure_text",
    "language_from_hint",
    "normalize_text",
    "parse_text_bytes",
]

PARSER_ID: Final = "dkms-text"
PARSER_VERSION: Final = "1"
NORMALIZATION_FORM: Final = "NFC"
DEFAULT_MAX_CHARS: Final = 1_000_000

MIME_TEXT_PLAIN: Final = "text/plain"
MIME_TEXT_MARKDOWN: Final = "text/markdown"

_BOM_BYTES: Final = b"\xef\xbb\xbf"
# Maximum UTF-8 bytes per code point; a text of N code points needs at least N/4 bytes.
_MAX_UTF8_BYTES_PER_CHAR: Final = 4
# Mirrors ``_TEXT_CONTROL`` in ``dkms/api/upload/validation.py`` (MVP-011). Kept as a copy so the
# adapter does not import the HTTP layer; ``tests/unit/test_text_parser.py`` asserts equality.
# NUL is rejected on raw bytes before decoding (``NUL_BYTE``).
_TEXT_CONTROL: Final = re.compile("[\x01-\x08\x0b\x0e-\x1f\x7f-\x84\x86-\x9f]")
# Public name for the same pattern so the PDF/DOCX adapter (MVP-018a) shares one definition.
TEXT_CONTROL_PATTERN: Final = _TEXT_CONTROL

_ATX_HEADING: Final = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$)(.*)$")
_ATX_CLOSING: Final = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_SETEXT_H1: Final = re.compile(r"^ {0,3}=+[ \t]*$")
_SETEXT_H2: Final = re.compile(r"^ {0,3}-+[ \t]*$")
_FENCE_OPEN: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")

_SUPPORTED_HINTS: Final = frozenset({"en", "es", "und"})


class ParseErrorCode(StrEnum):
    UNSUPPORTED_MIME_TYPE = "UNSUPPORTED_MIME_TYPE"
    INVALID_UTF8 = "INVALID_UTF8"
    NUL_BYTE = "NUL_BYTE"
    CONTROL_CHARACTER = "CONTROL_CHARACTER"
    EMPTY_TEXT = "EMPTY_TEXT"
    TEXT_TOO_LARGE = "TEXT_TOO_LARGE"
    # Office and PDF parsing (MVP-018a). Public codes only; messages never echo content.
    ENCRYPTED_DOCUMENT = "ENCRYPTED_DOCUMENT"
    CORRUPT_DOCUMENT = "CORRUPT_DOCUMENT"
    TOO_MANY_PAGES = "TOO_MANY_PAGES"
    DOCX_LIMIT_EXCEEDED = "DOCX_LIMIT_EXCEEDED"
    NO_EXTRACTABLE_TEXT = "NO_EXTRACTABLE_TEXT"
    # OCR (MVP-018b). Retryable only when the Tesseract process failed at run time.
    OCR_UNAVAILABLE = "OCR_UNAVAILABLE"
    # Isolated parsing (MVP-018c). Produced by the parent around the child process only.
    PARSE_TIMEOUT = "PARSE_TIMEOUT"
    PARSE_RESOURCE_LIMIT = "PARSE_RESOURCE_LIMIT"
    PARSE_CHILD_FAILED = "PARSE_CHILD_FAILED"
    MODEL_ARTIFACT_UNAVAILABLE = "MODEL_ARTIFACT_UNAVAILABLE"


# Fixed messages only: a parse error never echoes document content or offsets.
_MESSAGES: Final[dict[ParseErrorCode, str]] = {
    ParseErrorCode.UNSUPPORTED_MIME_TYPE: "The MIME type is not supported by the text parser.",
    ParseErrorCode.INVALID_UTF8: "The text is not valid UTF-8.",
    ParseErrorCode.NUL_BYTE: "The text contains a NUL byte.",
    ParseErrorCode.CONTROL_CHARACTER: "The text contains a control character.",
    ParseErrorCode.EMPTY_TEXT: "The text contains no non-whitespace characters.",
    ParseErrorCode.TEXT_TOO_LARGE: "The text exceeds the extracted-character limit.",
    ParseErrorCode.ENCRYPTED_DOCUMENT: "The document is encrypted or password protected.",
    ParseErrorCode.CORRUPT_DOCUMENT: "The document is corrupt or cannot be read.",
    ParseErrorCode.TOO_MANY_PAGES: "The document exceeds the page limit.",
    ParseErrorCode.DOCX_LIMIT_EXCEEDED: "The DOCX package exceeds an expansion limit.",
    ParseErrorCode.NO_EXTRACTABLE_TEXT: "The document contains no extractable text.",
    ParseErrorCode.OCR_UNAVAILABLE: "Optical character recognition is unavailable.",
    ParseErrorCode.PARSE_TIMEOUT: "Parsing exceeded the time limit.",
    ParseErrorCode.PARSE_RESOURCE_LIMIT: "Parsing exceeded a resource limit.",
    ParseErrorCode.PARSE_CHILD_FAILED: "The parsing process failed.",
    ParseErrorCode.MODEL_ARTIFACT_UNAVAILABLE: "Required model artifacts are unavailable.",
}


class ParseError(Exception):
    """Typed parse failure. ``code`` is a public upper-snake code; the message is fixed.

    ``retryable`` is False unless the caller knows a later attempt may succeed (MVP-018b uses it
    for a Tesseract process that failed at run time; a missing binary or data is not retryable).
    """

    def __init__(self, code: ParseErrorCode, *, retryable: bool = False) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code
        self.retryable = retryable


# Allocator messages from the Python and torch stacks. Used to classify a failure as a resource
# limit (MVP-018c); shared here so the child can check it without importing Docling.
ALLOCATION_FAILURE_MARKERS: Final = (
    "can't allocate memory",
    "cannot allocate memory",
    "out of memory",
    "memoryerror",
)


def is_allocation_failure_text(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in ALLOCATION_FAILURE_MARKERS)


def is_allocation_failure(exc: BaseException) -> bool:
    """True for MemoryError, or when the exception or any chained cause/context carries an
    allocator message. Torch often wraps the allocator error in a generic RuntimeError."""
    if isinstance(exc, MemoryError):
        return True
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        if is_allocation_failure_text(f"{type(current).__name__}: {current}"):
            return True
        current = current.__cause__ or current.__context__
    return False


@dataclass(frozen=True)
class _RawBlock:
    text: str
    section_path: tuple[str, ...]
    line_start: int  # 1-based, inclusive, in the normalized source
    line_end: int  # 1-based, inclusive


class TextDocumentParser:
    """``DocumentParser`` for ``text/plain`` and ``text/markdown`` input files."""

    def __init__(self, *, max_chars: int = DEFAULT_MAX_CHARS) -> None:
        if max_chars < 1:
            raise ValueError("max_chars must be >= 1")
        self._max_chars = max_chars

    def parse(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        timeout_seconds: int,
    ) -> ParsedDocument:
        # Pure CPU work bounded by max_chars; the timeout is accepted for the port signature.
        del timeout_seconds
        if mime_type == MIME_TEXT_PLAIN:
            markdown = False
        elif mime_type == MIME_TEXT_MARKDOWN:
            markdown = True
        else:
            raise ParseError(ParseErrorCode.UNSUPPORTED_MIME_TYPE)
        limit_bytes = _byte_limit(self._max_chars)
        with input_file.open("rb") as handle:
            data = handle.read(limit_bytes + 1)
        return parse_text_bytes(
            data, markdown=markdown, language_hint=language_hint, max_chars=self._max_chars
        )


def parse_text_bytes(
    data: bytes,
    *,
    markdown: bool,
    language_hint: str,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> ParsedDocument:
    """Parse raw file bytes into a ``ParsedDocument``. Raises ``ParseError`` on rejection."""
    if max_chars < 1:
        raise ValueError("max_chars must be >= 1")
    if len(data) > _byte_limit(max_chars):
        raise ParseError(ParseErrorCode.TEXT_TOO_LARGE)

    warnings: list[str] = []
    if data.startswith(_BOM_BYTES):
        data = data[len(_BOM_BYTES) :]
        warnings.append("bom_stripped")
    if b"\x00" in data:
        raise ParseError(ParseErrorCode.NUL_BYTE)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ParseError(ParseErrorCode.INVALID_UTF8) from None
    if TEXT_CONTROL_PATTERN.search(text) is not None:
        raise ParseError(ParseErrorCode.CONTROL_CHARACTER)
    if len(text) > max_chars:
        raise ParseError(ParseErrorCode.TEXT_TOO_LARGE)
    if not text.strip():
        raise ParseError(ParseErrorCode.EMPTY_TEXT)

    normalized = normalize_text(text)
    if "\r" in text:
        warnings.append("line_endings_normalized")
    # NFC can lengthen a string (for example U+0344 decomposes to two code points).
    if len(normalized) > max_chars:
        raise ParseError(ParseErrorCode.TEXT_TOO_LARGE)

    lines = normalized.split("\n")
    raw_blocks = _markdown_blocks(lines) if markdown else _txt_blocks(lines)
    canonical_text, blocks = _assemble(raw_blocks)

    options: dict[str, JsonValue] = {
        "markdown": markdown,
        "max_chars": max_chars,
        "normalization": NORMALIZATION_FORM,
        "parser_version": PARSER_VERSION,
    }
    options_hash = hashlib.sha256(
        json.dumps(options, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    ).hexdigest()
    return ParsedDocument(
        blocks=blocks,
        canonical_text=canonical_text,
        page_count=None,
        language=language_from_hint(language_hint),
        parser_id=PARSER_ID,
        parser_version=PARSER_VERSION,
        options_hash=options_hash,
        warnings=tuple(warnings),
    )


def _byte_limit(max_chars: int) -> int:
    # A BOM adds 3 bytes that are not characters; every character needs at most 4 bytes.
    return _MAX_UTF8_BYTES_PER_CHAR * max_chars + len(_BOM_BYTES)


def normalize_text(text: str) -> str:
    """NFC, then CRLF and lone CR to LF (plan 8.3). Shared by every parser."""
    text = unicodedata.normalize(NORMALIZATION_FORM, text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def language_from_hint(hint: str) -> Literal["en", "es", "und"]:
    if hint == "en":
        return "en"
    if hint == "es":
        return "es"
    return "und"


def _txt_blocks(lines: list[str]) -> list[_RawBlock]:
    """Paragraphs are maximal runs of non-blank lines; blank means empty or whitespace-only."""
    raw: list[_RawBlock] = []
    run_start: int | None = None
    for index, line in enumerate(lines):
        if line.strip():
            if run_start is None:
                run_start = index
        elif run_start is not None:
            raw.append(_make_block(lines, run_start, index - 1, ()))
            run_start = None
    if run_start is not None:
        raw.append(_make_block(lines, run_start, len(lines) - 1, ()))
    return raw


def _markdown_blocks(lines: list[str]) -> list[_RawBlock]:
    raw: list[_RawBlock] = []
    stack: list[tuple[int, str]] = []
    paragraph: list[int] = []  # 0-based indices of the open paragraph; always contiguous

    def path() -> tuple[str, ...]:
        return tuple(title for _, title in stack)

    def flush_paragraph() -> None:
        if paragraph:
            raw.append(_make_block(lines, paragraph[0], paragraph[-1], path()))
            paragraph.clear()

    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip():
            flush_paragraph()
            index += 1
            continue

        fence = _fence_open(line)
        if fence is not None:
            flush_paragraph()
            end = _fence_end(lines, index, fence)
            raw.append(_make_block(lines, index, end, path()))
            index = end + 1
            continue

        heading = _atx_heading(line)
        if heading is not None:
            flush_paragraph()
            level, title = heading
            _push_heading(stack, level, title)
            raw.append(_make_block(lines, index, index, path()))
            index += 1
            continue

        if paragraph and (_SETEXT_H1.match(line) or _SETEXT_H2.match(line)):
            level = 1 if line.lstrip().startswith("=") else 2
            title = " ".join(lines[j].strip() for j in paragraph)
            first = paragraph[0]
            paragraph.clear()
            _push_heading(stack, level, title)
            raw.append(_make_block(lines, first, index, path()))
            index += 1
            continue

        paragraph.append(index)
        index += 1
    flush_paragraph()
    return raw


def _atx_heading(line: str) -> tuple[int, str] | None:
    match = _ATX_HEADING.match(line)
    if match is None:
        return None
    content = match.group(2).strip(" \t")
    content = _ATX_CLOSING.sub("", content).strip(" \t")
    return len(match.group(1)), content


def _push_heading(stack: list[tuple[int, str]], level: int, title: str) -> None:
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, title))


def _fence_open(line: str) -> tuple[str, int] | None:
    match = _FENCE_OPEN.match(line)
    if match is None:
        return None
    marker, info = match.group(1), match.group(2)
    # Backtick fence info strings may not contain backticks (CommonMark).
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _fence_end(lines: list[str], start: int, fence: tuple[str, int]) -> int:
    """Index of the closing fence line, or the last non-blank line if the fence is unclosed."""
    marker_char, marker_len = fence
    for index in range(start + 1, len(lines)):
        match = _FENCE_CLOSE.match(lines[index])
        if match is not None and match.group(1)[0] == marker_char:
            if len(match.group(1)) >= marker_len:
                return index
    last = len(lines) - 1
    while last > start and not lines[last].strip():
        last -= 1
    return last


def _make_block(
    lines: list[str], first: int, last: int, section_path: tuple[str, ...]
) -> _RawBlock:
    # First and last lines are non-blank by construction, so strip() only trims their edges.
    text = "\n".join(lines[first : last + 1]).strip()
    return _RawBlock(text=text, section_path=section_path, line_start=first + 1, line_end=last + 1)


@dataclass(frozen=True)
class BlockPiece:
    """One block before offsets are assigned. ``locator`` holds the parser's own keys only."""

    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    locator: dict[str, JsonValue]


def assemble_blocks(pieces: Sequence[BlockPiece]) -> tuple[str, tuple[ExtractedBlock, ...]]:
    """Join block texts with exactly ``\\n\\n`` and record half-open character offsets.

    Each block locator gets ``char_start``/``char_end`` first, then the piece's own keys. Every
    piece text must be non-empty, already normalized (NFC, LF) and stripped.
    """
    blocks: list[ExtractedBlock] = []
    parts: list[str] = []
    position = 0
    for ordinal, piece in enumerate(pieces):
        if ordinal:
            position += 2
        start = position
        end = start + len(piece.text)
        locator: dict[str, JsonValue] = {"char_start": start, "char_end": end}
        locator.update(piece.locator)
        blocks.append(
            ExtractedBlock(
                text=piece.text,
                section_path=piece.section_path,
                page_start=piece.page_start,
                page_end=piece.page_end,
                source_locator=locator,
            )
        )
        parts.append(piece.text)
        position = end
    return "\n\n".join(parts), tuple(blocks)


def _assemble(raw_blocks: list[_RawBlock]) -> tuple[str, tuple[ExtractedBlock, ...]]:
    return assemble_blocks(
        [
            BlockPiece(
                text=raw.text,
                section_path=raw.section_path,
                page_start=None,
                page_end=None,
                locator={"line_start": raw.line_start, "line_end": raw.line_end},
            )
            for raw in raw_blocks
        ]
    )
