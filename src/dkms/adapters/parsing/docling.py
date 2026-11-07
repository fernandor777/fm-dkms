"""Docling native-text PDF and DOCX parser (MVP-018a; plan sections 6, 8.3 and MVP-018).

``DoclingDocumentParser`` implements the ``DocumentParser`` port for ``application/pdf`` and the
DOCX MIME type. It is an in-process adapter: MVP-018c runs it in a killable child process.

Guarantees enforced here:

- Offline. Before any conversion the Docling artifacts are verified against
  ``models/manifest.json`` (``ModelArtifactError`` if missing or corrupt; nothing is downloaded).
  Docling is pointed at that explicit local directory, OCR is off, remote services, enrichment
  and picture description are disabled, and ``HF_HUB_OFFLINE``/``TRANSFORMERS_OFFLINE`` are set
  for the duration of the call.
- DOCX expansion is checked from the ZIP central directory (and a bounded streamed read) before
  Docling sees the file.
- Typed failures only (``ParseError`` codes, fixed messages, no document content).
- Text is normalized and assembled by the same code as the TXT/Markdown parser (NFC, LF, blocks
  joined by ``\\n\\n``, character offsets). Blocks never invent values: table cells are joined as
  they are, and missing page numbers stay ``null``.

Pure conversion (``build_parsed_document``, ``linearize_table``, ``scan_docx_package``,
``classify_conversion_failure``) imports no Docling code, so it is unit-tested without the ML
extra. Docling is imported lazily inside the converter and the item extraction only.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from dkms.adapters.parsing.text import (
    TEXT_CONTROL_PATTERN,
    BlockPiece,
    ParseError,
    ParseErrorCode,
    assemble_blocks,
    language_from_hint,
    normalize_text,
)
from dkms.domain import JsonValue
from dkms.domain.indexing import ParsedDocument
from dkms.model_artifacts.manifest import (
    ModelArtifactError,
    ModelManifest,
    dump_manifest,
    require_docling_verified,
)

__all__ = [
    "MIME_DOCX",
    "MIME_PDF",
    "PARSER_ID",
    "DoclingDocumentParser",
    "SourceItem",
    "TableCellRecord",
    "build_parsed_document",
    "classify_conversion_failure",
    "linearize_table",
    "scan_docx_package",
]

PARSER_ID: Final = "docling"
MIME_PDF: Final = "application/pdf"
MIME_DOCX: Final = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TABLE_CELL_SEPARATOR: Final = " | "
ZIP_ENCRYPTED_FLAG: Final = 0x1
_READ_CHUNK_BYTES: Final = 1024 * 1024

SourceKind = Literal["heading", "paragraph", "list_item", "table"]


@dataclass(frozen=True)
class SourceItem:
    """One Docling element, already reduced to plain values.

    ``pages`` are 1-based page numbers from provenance, in provenance order (empty for DOCX).
    ``bbox`` and ``origin`` belong to the first provenance entry, which is the one whose page is
    recorded in the locator. ``level`` is the heading level for headings (1 is the top level).
    """

    kind: SourceKind
    text: str
    level: int = 1
    pages: tuple[int, ...] = ()
    bbox: tuple[float, float, float, float] | None = None
    origin: str | None = None


@dataclass(frozen=True)
class TableCellRecord:
    """A cell at its start row and column (a merged cell appears once, at its start)."""

    start_row: int
    start_col: int
    text: str


def linearize_table(cells: Sequence[TableCellRecord]) -> str:
    """Rows as lines, cells in each row as ``" | "``-separated text, in column order.

    Empty cells stay empty (no values are invented). A newline inside a cell becomes a space so
    that the one-row-per-line structure holds. Rows whose cells are all empty are dropped.
    """
    rows: dict[int, list[TableCellRecord]] = {}
    for cell in cells:
        rows.setdefault(cell.start_row, []).append(cell)
    lines: list[str] = []
    for row_index in sorted(rows):
        row = sorted(rows[row_index], key=lambda cell: cell.start_col)
        texts = [" ".join(cell.text.split("\n")) for cell in row]
        if any(text.strip() for text in texts):
            lines.append(TABLE_CELL_SEPARATOR.join(texts))
    return "\n".join(lines)


def classify_conversion_failure(messages: Sequence[str]) -> ParseErrorCode:
    """Map Docling's failure messages to a public code. Unknown failures are CORRUPT_DOCUMENT."""
    text = " ".join(messages).lower()
    if "exceeding the max_num_pages" in text:
        return ParseErrorCode.TOO_MANY_PAGES
    if "encrypted" in text or "password" in text:
        return ParseErrorCode.ENCRYPTED_DOCUMENT
    return ParseErrorCode.CORRUPT_DOCUMENT


def scan_docx_package(
    path: Path,
    *,
    max_entries: int,
    max_uncompressed_bytes: int,
    max_compression_ratio: int,
) -> None:
    """Reject a DOCX (ZIP) package that would expand beyond the limits. Runs before Docling.

    Checks the central directory (entry count, declared sizes, per-entry and total ratio, the
    encryption flag), then streams every member to confirm the real decompressed total stays within
    ``max_uncompressed_bytes`` even when declared sizes lie. Raises ``ParseError``.
    """
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT) from None
    with archive:
        infos = archive.infolist()
        if len(infos) > max_entries:
            raise ParseError(ParseErrorCode.DOCX_LIMIT_EXCEEDED)
        declared_total = 0
        for info in infos:
            if info.flag_bits & ZIP_ENCRYPTED_FLAG:
                raise ParseError(ParseErrorCode.ENCRYPTED_DOCUMENT)
            declared_total += info.file_size
            if info.file_size > max_compression_ratio * max(info.compress_size, 1):
                raise ParseError(ParseErrorCode.DOCX_LIMIT_EXCEEDED)
        if declared_total > max_uncompressed_bytes:
            raise ParseError(ParseErrorCode.DOCX_LIMIT_EXCEEDED)
        compressed_total = sum(info.compress_size for info in infos)
        if declared_total > max_compression_ratio * max(compressed_total, 1):
            raise ParseError(ParseErrorCode.DOCX_LIMIT_EXCEEDED)
        actual_total = 0
        for info in infos:
            try:
                with archive.open(info) as member:
                    while chunk := member.read(_READ_CHUNK_BYTES):
                        actual_total += len(chunk)
                        if actual_total > max_uncompressed_bytes:
                            raise ParseError(ParseErrorCode.DOCX_LIMIT_EXCEEDED)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError):
                raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT) from None


def build_parsed_document(
    items: Sequence[SourceItem],
    *,
    page_count: int | None,
    language_hint: str,
    parser_version: str,
    options_hash: str,
    max_chars: int,
) -> ParsedDocument:
    """Normalize, assemble and validate extracted items into a ``ParsedDocument``. Pure."""
    if max_chars < 1:
        raise ValueError("max_chars must be >= 1")
    warnings: list[str] = []
    stack: list[tuple[int, str]] = []
    pieces: list[BlockPiece] = []
    for item in items:
        text = normalize_text(item.text)
        if "\x00" in text or TEXT_CONTROL_PATTERN.search(text) is not None:
            # NUL and other control characters cannot be stored; they become spaces.
            text = TEXT_CONTROL_PATTERN.sub(" ", text.replace("\x00", " "))
            if "control_characters_replaced" not in warnings:
                warnings.append("control_characters_replaced")
        text = text.strip()
        if not text:
            continue
        if item.kind == "heading":
            level = max(1, item.level)
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, text))
        section_path = tuple(title for _, title in stack)
        page_start: int | None = None
        page_end: int | None = None
        locator: dict[str, JsonValue] = {}
        if item.pages:
            page_start = item.pages[0]
            page_end = max(item.pages)
            if page_start < 1:
                raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT)
            if item.bbox is not None and item.origin is not None:
                left, top, right, bottom = item.bbox
                locator = {
                    "page": page_start,
                    "bbox": [left, top, right, bottom],
                    "origin": item.origin,
                }
        pieces.append(
            BlockPiece(
                text=text,
                section_path=section_path,
                page_start=page_start,
                page_end=page_end,
                locator=locator,
            )
        )
    canonical_text, blocks = assemble_blocks(pieces)
    if not canonical_text.strip():
        raise ParseError(ParseErrorCode.NO_EXTRACTABLE_TEXT)
    if len(canonical_text) > max_chars:
        raise ParseError(ParseErrorCode.TEXT_TOO_LARGE)
    return ParsedDocument(
        blocks=tuple(blocks),
        canonical_text=canonical_text,
        page_count=page_count,
        language=language_from_hint(language_hint),
        parser_id=PARSER_ID,
        parser_version=parser_version,
        options_hash=options_hash,
        warnings=tuple(warnings),
    )


def _docling_version() -> str:
    return importlib.metadata.version("docling")


def _options_payload(
    *,
    manifest: ModelManifest,
    docling_version: str,
    max_pdf_pages: int,
    max_extracted_chars: int,
    max_docx_uncompressed_bytes: int,
    max_docx_entries: int,
    max_compression_ratio: int,
) -> dict[str, JsonValue]:
    manifest_sha = hashlib.sha256(dump_manifest(manifest).encode("utf-8")).hexdigest()
    return {
        "adapter": "dkms-docling-native",
        "artifacts_manifest_sha256": manifest_sha,
        "caps": {
            "max_compression_ratio": max_compression_ratio,
            "max_docx_entries": max_docx_entries,
            "max_docx_uncompressed_bytes": max_docx_uncompressed_bytes,
            "max_extracted_chars": max_extracted_chars,
            "max_pdf_pages": max_pdf_pages,
        },
        "do_ocr": False,
        "docling_version": docling_version,
        "enable_remote_services": False,
        "enrichment": {
            "code": False,
            "formula": False,
            "picture_classification": False,
            "picture_description": False,
        },
        "linearization": "rows-newline; cells-space-pipe-space",
        "normalization": "NFC",
        "table_structure": "tableformer-accurate",
    }


def options_hash_for(payload: dict[str, JsonValue]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    ).hexdigest()


@contextmanager
def _offline_scope(artifacts_dir: Path) -> Iterator[None]:
    """Force offline Hugging Face and Docling behavior for one conversion call."""
    names = {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "DOCLING_ARTIFACTS_PATH": str(artifacts_dir),
    }
    previous = {name: os.environ.get(name) for name in names}
    os.environ.update(names)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class DoclingDocumentParser:
    """``DocumentParser`` for native-text PDF and DOCX through pinned local Docling artifacts."""

    def __init__(
        self,
        *,
        manifest: ModelManifest,
        artifacts_dir: Path,
        max_pdf_pages: int,
        max_extracted_chars: int,
        max_docx_uncompressed_bytes: int,
        max_docx_entries: int,
        max_compression_ratio: int,
        docling_version: str | None = None,
    ) -> None:
        for name, value in (
            ("max_pdf_pages", max_pdf_pages),
            ("max_extracted_chars", max_extracted_chars),
            ("max_docx_uncompressed_bytes", max_docx_uncompressed_bytes),
            ("max_docx_entries", max_docx_entries),
            ("max_compression_ratio", max_compression_ratio),
        ):
            if value < 1:
                raise ValueError(f"{name} must be >= 1")
        self._manifest = manifest
        self._artifacts_dir = artifacts_dir
        self._max_pdf_pages = max_pdf_pages
        self._max_extracted_chars = max_extracted_chars
        self._max_docx_uncompressed_bytes = max_docx_uncompressed_bytes
        self._max_docx_entries = max_docx_entries
        self._max_compression_ratio = max_compression_ratio
        self._parser_version = docling_version or _docling_version()
        self._options_hash = options_hash_for(
            _options_payload(
                manifest=manifest,
                docling_version=self._parser_version,
                max_pdf_pages=max_pdf_pages,
                max_extracted_chars=max_extracted_chars,
                max_docx_uncompressed_bytes=max_docx_uncompressed_bytes,
                max_docx_entries=max_docx_entries,
                max_compression_ratio=max_compression_ratio,
            )
        )
        self._converter: Any | None = None

    @property
    def parser_version(self) -> str:
        return self._parser_version

    @property
    def options_hash(self) -> str:
        return self._options_hash

    def parse(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        timeout_seconds: int,
    ) -> ParsedDocument:
        # The timeout is enforced by the child process in MVP-018c; accepted for the port here.
        del timeout_seconds
        if mime_type not in (MIME_PDF, MIME_DOCX):
            raise ParseError(ParseErrorCode.UNSUPPORTED_MIME_TYPE)
        # Raises ModelArtifactError when artifacts are missing or corrupt. Never downloads.
        if not self._manifest.docling:
            raise ModelArtifactError("the manifest declares no Docling artifacts")
        require_docling_verified(self._manifest, self._artifacts_dir)
        if mime_type == MIME_DOCX:
            scan_docx_package(
                input_file,
                max_entries=self._max_docx_entries,
                max_uncompressed_bytes=self._max_docx_uncompressed_bytes,
                max_compression_ratio=self._max_compression_ratio,
            )
        items, page_count = self._extract(input_file, mime_type)
        return build_parsed_document(
            items,
            page_count=page_count,
            language_hint=language_hint,
            parser_version=self._parser_version,
            options_hash=self._options_hash,
            max_chars=self._max_extracted_chars,
        )

    def _extract(self, input_file: Path, mime_type: str) -> tuple[list[SourceItem], int | None]:
        status_module = importlib.import_module("docling.datamodel.base_models")

        with _offline_scope(self._artifacts_dir):
            converter = self._get_converter()
            try:
                if mime_type == MIME_PDF:
                    result = converter.convert(
                        input_file,
                        raises_on_error=False,
                        max_num_pages=self._max_pdf_pages,
                    )
                else:
                    result = converter.convert(input_file, raises_on_error=False)
            except Exception:
                # Docling raised instead of returning a status: treat the input as unreadable.
                raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT) from None
        if result.status != status_module.ConversionStatus.SUCCESS or result.document is None:
            messages = [str(error.error_message) for error in result.errors]
            raise ParseError(classify_conversion_failure(messages))
        document = result.document
        page_count: int | None = None
        if mime_type == MIME_PDF:
            page_count = len(document.pages)
            if page_count > self._max_pdf_pages:
                raise ParseError(ParseErrorCode.TOO_MANY_PAGES)
            if page_count < 1:
                raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT)
        return _items_from_document(document), page_count

    def _get_converter(self) -> Any:
        if self._converter is None:
            self._converter = _build_converter(self._artifacts_dir)
        return self._converter


def _build_converter(artifacts_dir: Path) -> Any:
    accel_module = importlib.import_module("docling.datamodel.accelerator_options")
    base_module = importlib.import_module("docling.datamodel.base_models")
    options_module = importlib.import_module("docling.datamodel.pipeline_options")
    converter_module = importlib.import_module("docling.document_converter")

    accelerator = accel_module.AcceleratorOptions(device=accel_module.AcceleratorDevice.CPU)
    common: dict[str, Any] = {
        "artifacts_path": artifacts_dir,
        "accelerator_options": accelerator,
        "enable_remote_services": False,
        "do_picture_description": False,
        "do_code_enrichment": False,
        "do_formula_enrichment": False,
        "do_picture_classification": False,
    }
    input_format = base_module.InputFormat
    pdf_options = options_module.PdfPipelineOptions(
        do_ocr=False,
        do_table_structure=True,
        generate_page_images=False,
        **common,
    )
    docx_options = options_module.ConvertPipelineOptions(**common)
    return converter_module.DocumentConverter(
        allowed_formats=[input_format.PDF, input_format.DOCX],
        format_options={
            input_format.PDF: converter_module.PdfFormatOption(pipeline_options=pdf_options),
            input_format.DOCX: converter_module.WordFormatOption(pipeline_options=docx_options),
        },
    )


def _items_from_document(document: Any) -> list[SourceItem]:
    """Reading-order items from a DoclingDocument. Pictures and groups carry no text here."""
    core = importlib.import_module("docling_core.types.doc")
    doc_item_label, table_item, text_item = core.DocItemLabel, core.TableItem, core.TextItem

    items: list[SourceItem] = []
    for node, _level in document.iterate_items(with_groups=False):
        pages, bbox, origin = _provenance(node)
        if isinstance(node, table_item):
            cells = [
                TableCellRecord(
                    start_row=int(cell.start_row_offset_idx),
                    start_col=int(cell.start_col_offset_idx),
                    text=str(cell.text),
                )
                for cell in node.data.table_cells
            ]
            text = linearize_table(cells)
            if text:
                items.append(SourceItem("table", text, 1, pages, bbox, origin))
            continue
        if not isinstance(node, text_item):
            continue
        label = node.label
        if label == doc_item_label.TITLE:
            items.append(SourceItem("heading", node.text, 1, pages, bbox, origin))
        elif label == doc_item_label.SECTION_HEADER:
            level = getattr(node, "level", 1)
            items.append(SourceItem("heading", node.text, int(level or 1), pages, bbox, origin))
        elif label == doc_item_label.LIST_ITEM:
            items.append(SourceItem("list_item", node.text, 1, pages, bbox, origin))
        else:
            items.append(SourceItem("paragraph", node.text, 1, pages, bbox, origin))
    return items


def _provenance(
    node: Any,
) -> tuple[tuple[int, ...], tuple[float, float, float, float] | None, str | None]:
    provs = list(getattr(node, "prov", None) or [])
    if not provs:
        return (), None, None
    pages = tuple(int(prov.page_no) for prov in provs)
    first = provs[0].bbox
    bbox = (float(first.l), float(first.t), float(first.r), float(first.b))
    origin = str(getattr(first.coord_origin, "value", first.coord_origin))
    return pages, bbox, origin
