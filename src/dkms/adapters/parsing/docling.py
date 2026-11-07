"""Docling native-text PDF and DOCX parser (MVP-018a; plan sections 6, 8.3 and MVP-018).

``DoclingDocumentParser`` implements the ``DocumentParser`` port for ``application/pdf`` and the
DOCX MIME type. It is an in-process adapter: MVP-018c runs it in a killable child process.

Guarantees enforced here:

- Offline. Before any conversion the Docling artifacts are verified against
  ``models/manifest.json`` (``ModelArtifactError`` if missing or corrupt; nothing is downloaded).
  Docling is pointed at that explicit local directory, remote services, enrichment and picture
  description are disabled, and ``HF_HUB_OFFLINE``/``TRANSFORMERS_OFFLINE`` are set for the
  duration of the call.
- OCR (MVP-018b). PDF pages are OCR'd by Docling's Tesseract CLI engine with ``eng`` and ``spa``
  from the system tessdata directory. The traineddata and the Tesseract version are checked
  against the pins in ``adapters/parsing/tesseract.py`` before every PDF conversion. OCR only
  feeds regions Docling already selects (bitmaps and regions without text); see ADR 009.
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
import logging
import math
import os
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from dkms.adapters.parsing.tesseract import (
    OCR_LANGUAGES,
    OCR_SCALE,
    SYSTEM_TESSDATA_DIR,
    TESSERACT_BINARY,
    ocr_options_payload,
    probe_tesseract,
    verify_traineddata,
)
from dkms.adapters.parsing.text import (
    TEXT_CONTROL_PATTERN,
    BlockPiece,
    ParseError,
    ParseErrorCode,
    assemble_blocks,
    is_allocation_failure,
    is_allocation_failure_text,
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
    "DOCLING_VERSION",
    "PARSER_ID",
    "DoclingDocumentParser",
    "SourceItem",
    "TableCellRecord",
    "build_parsed_document",
    "classify_conversion_failure",
    "docling_parser_identity",
    "linearize_table",
    "scan_docx_package",
]

_log = logging.getLogger(__name__)
# Docling's own logger for the Tesseract CLI engine. It logs ERROR and skips the region when a
# Tesseract run fails (its message carries stderr and paths, so it is never surfaced).
_TESSERACT_CLI_LOGGER: Final = "docling.models.stages.ocr.tesseract_ocr_cli_model"
_TESSERACT_FAILURE_PREFIX: Final = "tesseract OCR failed"
PARSER_ID: Final = "docling"
# The Docling release this adapter is written and pinned against (pyproject.toml `docling==`). It is
# the static identity recorded in the pipeline fingerprint, so the fingerprint never needs Docling
# installed. A unit test compares it with pyproject.toml and the constructor compares it with the
# installed package.
DOCLING_VERSION: Final = "2.147.0"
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
    ``ocr`` is True when Docling ran OCR on the first provenance page (MVP-018b); it is recorded
    as ``"ocr": true`` in the locator of a PDF block.
    """

    kind: SourceKind
    text: str
    level: int = 1
    pages: tuple[int, ...] = ()
    bbox: tuple[float, float, float, float] | None = None
    origin: str | None = None
    ocr: bool = False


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
    # Docling catches MemoryError inside its pipeline and reports a failed conversion. Under the
    # isolated child's address-space cap that is a resource limit, not a corrupt file (MVP-018c).
    if is_allocation_failure_text(text):
        return ParseErrorCode.PARSE_RESOURCE_LIMIT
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
                if item.ocr:
                    locator["ocr"] = True
        pieces.append(
            BlockPiece(
                text=text,
                section_path=section_path,
                page_start=page_start,
                page_end=page_end,
                locator=locator,
            )
        )
    if any(piece.locator.get("ocr") is True for piece in pieces) and ("ocr_used" not in warnings):
        warnings.append("ocr_used")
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
        "do_ocr": True,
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
        "ocr": ocr_options_payload(),
        "table_structure": "tableformer-accurate",
    }


def options_hash_for(payload: dict[str, JsonValue]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    ).hexdigest()


def docling_parser_identity(
    manifest: ModelManifest,
    *,
    max_pdf_pages: int,
    max_extracted_chars: int,
    max_docx_uncompressed_bytes: int,
    max_docx_entries: int,
    max_compression_ratio: int,
) -> dict[str, JsonValue]:
    """The Docling parser identity from static pins only. Pure: imports no Docling code.

    ``options_hash`` is the same value ``DoclingDocumentParser`` records for a document parsed with
    ``DOCLING_VERSION``. It covers the manifest digest (which lists the pinned Docling artifacts),
    the caps, and the OCR options (Tesseract version line, traineddata pins, scale).
    """
    return {
        "id": PARSER_ID,
        "version": DOCLING_VERSION,
        "options_hash": options_hash_for(
            _options_payload(
                manifest=manifest,
                docling_version=DOCLING_VERSION,
                max_pdf_pages=max_pdf_pages,
                max_extracted_chars=max_extracted_chars,
                max_docx_uncompressed_bytes=max_docx_uncompressed_bytes,
                max_docx_entries=max_docx_entries,
                max_compression_ratio=max_compression_ratio,
            )
        ),
    }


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
        tessdata_dir: Path = SYSTEM_TESSDATA_DIR,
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
        if not docling_version:
            installed = _docling_version()
            if installed != DOCLING_VERSION:
                # A deploy problem, not a document problem: the recorded pipeline fingerprint
                # names DOCLING_VERSION, so the installed parser must be that same release.
                raise ModelArtifactError(
                    f"installed Docling {installed} does not match the pinned {DOCLING_VERSION}"
                )
            docling_version = installed
        self._parser_version = docling_version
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
        self._tessdata_dir = tessdata_dir
        self._ocr_verified = False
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
        else:
            self._ensure_ocr_ready()
        items, page_count = self._extract(input_file, mime_type)
        return build_parsed_document(
            items,
            page_count=page_count,
            language_hint=language_hint,
            parser_version=self._parser_version,
            options_hash=self._options_hash,
            max_chars=self._max_extracted_chars,
        )

    def _ensure_ocr_ready(self) -> None:
        """Verify the Tesseract binary, its version and the traineddata pins once per parser.

        Raises ``ParseError(OCR_UNAVAILABLE)`` for a missing binary or data (not retryable) or a
        failing binary (retryable), and ``ModelArtifactError`` when an installed file or the
        version differs from the pin. Nothing is downloaded or repaired.
        """
        if self._ocr_verified:
            return
        verify_traineddata(self._tessdata_dir)
        probe_tesseract(TESSERACT_BINARY)
        self._ocr_verified = True

    def _extract(self, input_file: Path, mime_type: str) -> tuple[list[SourceItem], int | None]:
        status_module = importlib.import_module("docling.datamodel.base_models")

        failures = _TesseractFailureCounter()
        allocations = _AllocationFailureWatcher()
        tesseract_logger = logging.getLogger(_TESSERACT_CLI_LOGGER)
        docling_logger = logging.getLogger("docling")
        with _offline_scope(self._artifacts_dir):
            converter = self._get_converter()
            if mime_type == MIME_PDF:
                tesseract_logger.addHandler(failures)
            docling_logger.addHandler(allocations)
            try:
                if mime_type == MIME_PDF:
                    result = converter.convert(
                        input_file,
                        raises_on_error=False,
                        max_num_pages=self._max_pdf_pages,
                    )
                else:
                    result = converter.convert(input_file, raises_on_error=False)
            except Exception as exc:
                # Allocation failure under the isolated child's address-space cap (MVP-018c), or
                # Docling raised instead of returning a status: the input is treated as unreadable.
                if is_allocation_failure(exc):
                    raise ParseError(ParseErrorCode.PARSE_RESOURCE_LIMIT) from None
                raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT) from None
            finally:
                tesseract_logger.removeHandler(failures)
                docling_logger.removeHandler(allocations)
        if allocations.seen:
            # Partial output after an allocation failure is never indexed (MVP-018c).
            raise ParseError(ParseErrorCode.PARSE_RESOURCE_LIMIT)
        if result.status != status_module.ConversionStatus.SUCCESS or result.document is None:
            messages = [str(error.error_message) for error in result.errors]
            raise ParseError(classify_conversion_failure(messages))
        document = result.document
        page_count: int | None = None
        ocr_pages: frozenset[int] = frozenset()
        if mime_type == MIME_PDF:
            page_count = len(document.pages)
            if page_count > self._max_pdf_pages:
                raise ParseError(ParseErrorCode.TOO_MANY_PAGES)
            if page_count < 1:
                raise ParseError(ParseErrorCode.CORRUPT_DOCUMENT)
            if failures.failed_regions:
                # A Tesseract run failed, so some regions were skipped. Fail the whole document
                # rather than index a silently incomplete text; the failure is retryable.
                _log.error(
                    "OCR failed for %d region(s); document not indexed", failures.failed_regions
                )
                raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=True)
            ocr_pages = _ocr_pages(result)
        return _items_from_document(document, ocr_pages), page_count

    def _get_converter(self) -> Any:
        if self._converter is None:
            try:
                self._converter = _build_converter(self._artifacts_dir, self._tessdata_dir)
            except ParseError:
                raise
            except Exception as exc:
                if is_allocation_failure(exc):
                    raise ParseError(ParseErrorCode.PARSE_RESOURCE_LIMIT) from None
                # Docling refuses to build a pipeline when Tesseract cannot run. The reason is
                # logged privately and never surfaced; the configuration is not retryable.
                _log.exception("document converter could not be built")
                raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=False) from None
        return self._converter


class _AllocationFailureWatcher(logging.Handler):
    """Notices allocation failures Docling logs (MemoryError or the torch CPU allocator).

    Docling catches them inside its pipeline and reports a failed or partial conversion, so the
    message never reaches ``result.errors``. The record text is inspected and never kept.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.seen = False

    def emit(self, record: logging.LogRecord) -> None:
        if self.seen:
            return
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, MemoryError) or is_allocation_failure_text(str(exc)):
            self.seen = True
        elif is_allocation_failure_text(record.getMessage()):
            self.seen = True


class _TesseractFailureCounter(logging.Handler):
    """Counts Docling's Tesseract run failures during one PDF conversion. Keeps no messages."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.failed_regions = 0

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith(_TESSERACT_FAILURE_PREFIX):
            self.failed_regions += 1


def _ocr_pages(result: Any) -> frozenset[int]:
    """1-based pages on which Docling produced OCR text (its per-page ``ocr_score`` is set)."""
    pages: set[int] = set()
    for page_no, scores in result.confidence.pages.items():
        value = getattr(scores, "ocr_score", None)
        if value is not None and not math.isnan(float(value)):
            pages.add(int(page_no))
    return frozenset(pages)


def _build_converter(artifacts_dir: Path, tessdata_dir: Path) -> Any:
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
    # OCR: Tesseract CLI with the pinned languages from the explicit system tessdata directory.
    # The default OCR mode (no full-page forcing, no broken-text-layer replacement) only feeds
    # regions that Docling selects: bitmaps and regions without visible text. Native text pages
    # with no image regions are not OCR'd. See ADR 009 (MVP-018b addendum).
    ocr_options = options_module.TesseractCliOcrOptions(
        lang=list(OCR_LANGUAGES),
        tesseract_cmd=TESSERACT_BINARY,
        path=str(tessdata_dir),
        scale=OCR_SCALE,
    )
    input_format = base_module.InputFormat
    pdf_options = options_module.PdfPipelineOptions(
        do_ocr=True,
        ocr_options=ocr_options,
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


def _items_from_document(document: Any, ocr_pages: frozenset[int]) -> list[SourceItem]:
    """Reading-order items from a DoclingDocument. Pictures and groups carry no text here.

    An item is marked OCR when its first provenance page is one Docling OCR'd. Docling does not
    tag individual text items, so every block on an OCR'd page is marked (see ADR 009).
    """
    core = importlib.import_module("docling_core.types.doc")
    doc_item_label, table_item, text_item = core.DocItemLabel, core.TableItem, core.TextItem

    items: list[SourceItem] = []
    for node, _level in document.iterate_items(with_groups=False):
        pages, bbox, origin = _provenance(node)
        ocr = bool(pages) and pages[0] in ocr_pages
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
                items.append(SourceItem("table", text, 1, pages, bbox, origin, ocr))
            continue
        if not isinstance(node, text_item):
            continue
        label = node.label
        if label == doc_item_label.TITLE:
            items.append(SourceItem("heading", node.text, 1, pages, bbox, origin, ocr))
        elif label == doc_item_label.SECTION_HEADER:
            level = getattr(node, "level", 1)
            items.append(
                SourceItem("heading", node.text, int(level or 1), pages, bbox, origin, ocr)
            )
        elif label == doc_item_label.LIST_ITEM:
            items.append(SourceItem("list_item", node.text, 1, pages, bbox, origin, ocr))
        else:
            items.append(SourceItem("paragraph", node.text, 1, pages, bbox, origin, ocr))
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
