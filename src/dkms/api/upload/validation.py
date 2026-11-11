"""Format validation for received uploads (MVP-011, plan 7.2).

Runs after streaming and before any 202. The file type is decided from BOTH the sanitized
extension and the content signature; the declared part Content-Type must agree or be generic.

Allowlist: ``.txt`` (text/plain), ``.md`` (text/markdown), ``.pdf`` (application/pdf),
``.docx`` (OOXML WordprocessingML).

Outcomes:
- 415 ``UNSUPPORTED_FILE_TYPE``: unknown extension; declared Content-Type conflicts with the
  extension; or the content is a different supported binary format (PDF or ZIP) than the
  extension claims.
- 422 ``INVALID_DOCUMENT``: empty file; disguised content (no PDF/ZIP signature for a PDF/DOCX
  extension); NUL bytes or invalid UTF-8 or control characters in text; malformed PDF; encrypted
  PDF (best effort); unsafe or non-DOCX package.
- 413 ``UPLOAD_LIMIT_EXCEEDED``: text longer than ``max_extracted_chars`` characters.

PDF checks are bounded and structural only (no object or xref parsing): the ``%PDF-N.N`` header
in the first 1 KiB; ``%%EOF`` as the final token (only PDF whitespace after it, within the last
4 KiB); a ``startxref`` in the last 4 KiB with an integer offset where 0 < offset < file size; an
indirect ``/Root N G R`` reference and either a ``trailer <<`` dictionary or an ``/Type /XRef``
stream marker, searched in the first 4 KiB and the last 64 KiB; no indirect ``/Encrypt N G R``
reference in those same windows.

Best-effort or deferred to the worker (not validated here): PDF page count (``max_pdf_pages``),
whether xref offsets point at real objects or the xref table is consistent, linearization hint
tables, encryption in object streams (the scan covers only the first 4 KiB and last 64 KiB),
DOCX document XML well-formedness, and every parser/OCR result.
Parsing, OCR and embedding never run in the upload route.
"""

from __future__ import annotations

import codecs
import re
from enum import StrEnum
from pathlib import Path
from typing import Final

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.upload.docx import validate_docx_package
from dkms.api.upload.receiver import ReceivedUpload
from dkms.config import Settings
from dkms.domain.documents import ValidatedUpload

__all__ = ["UploadKind", "validate_received_upload"]

_READ_CHUNK_BYTES: Final = 64 * 1024
_HEAD_BYTES: Final = 1024
_PDF_TAIL_BYTES: Final = 4096
_PDF_TRAILER_SCAN_BYTES: Final = 64 * 1024
_PDF_HEAD_SCAN_BYTES: Final = 4096
# An indirect reference to an encryption dictionary, as used by trailers, xref streams and
# linearized first-page trailers. A bare "/Encrypt" in content or strings does not match.
_PDF_ENCRYPT_REF: Final = re.compile(rb"/Encrypt\s+\d+\s+\d+\s+R")
_PDF_ROOT_REF: Final = re.compile(rb"/Root\s+\d+\s+\d+\s+R")
_PDF_TRAILER: Final = re.compile(rb"\btrailer\s*<<")
_PDF_XREF_STREAM: Final = re.compile(rb"/Type\s*/XRef(?![A-Za-z])")
_PDF_STARTXREF: Final = re.compile(rb"startxref\s+(\d{1,18})(?!\d)")
# Whitespace the PDF grammar allows after the final %%EOF (NUL, TAB, LF, FF, CR, SPACE).
_PDF_TRAILING_WHITESPACE: Final = b"\x00\t\n\x0c\r "
_PDF_HEADER: Final = re.compile(rb"%PDF-\d\.\d")
_ZIP_SIGNATURE: Final = b"PK\x03\x04"
# Rejected: C0 controls other than TAB, LF, FF and CR; DEL; C1 controls U+0080-U+009F except
# U+0085 (NEL), which is allowed in text content. NUL is checked on raw bytes before decoding.
_TEXT_CONTROL: Final = re.compile("[\x01-\x08\x0b\x0e-\x1f\x7f-\x84\x86-\x9f]")
_GENERIC_DECLARED: Final = frozenset({"", "application/octet-stream"})


class UploadKind(StrEnum):
    TXT = "txt"
    MD = "md"
    PDF = "pdf"
    DOCX = "docx"


_KIND_BY_EXTENSION: Final[dict[str, UploadKind]] = {
    ".txt": UploadKind.TXT,
    ".md": UploadKind.MD,
    ".pdf": UploadKind.PDF,
    ".docx": UploadKind.DOCX,
}
_DOCX_MIME: Final = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_CANONICAL_MIME: Final[dict[UploadKind, str]] = {
    UploadKind.TXT: "text/plain",
    UploadKind.MD: "text/markdown",
    UploadKind.PDF: "application/pdf",
    UploadKind.DOCX: _DOCX_MIME,
}
_DECLARED_MIME: Final[dict[UploadKind, frozenset[str]]] = {
    UploadKind.TXT: frozenset({"text/plain"}),
    UploadKind.MD: frozenset({"text/markdown", "text/x-markdown", "text/plain"}),
    UploadKind.PDF: frozenset({"application/pdf"}),
    UploadKind.DOCX: frozenset({_DOCX_MIME}),
}


def validate_received_upload(received: ReceivedUpload, settings: Settings) -> ValidatedUpload:
    """Validate a streamed upload and return the domain ``ValidatedUpload``.

    Synchronous file I/O: call it from a worker thread in async routes. ``local_path`` points
    into ``received.temp_dir`` and is only valid while that ``receive_upload`` block is open.
    """
    if received.size_bytes <= 0:
        raise ProblemError(ErrorCode.INVALID_DOCUMENT, "The file is empty.")
    kind = _kind_for_extension(received.display_filename)
    _check_declared_type(kind, received.declared_content_type)

    path = received.file_path
    head = _read_head(path)
    if kind is UploadKind.PDF:
        _check_pdf_signature(head)
        _validate_pdf(path, received.size_bytes)
    elif kind is UploadKind.DOCX:
        _check_zip_signature(head)
        validate_docx_package(path, settings)
    else:
        _validate_text(path, settings)

    return ValidatedUpload(
        local_path=path,
        original_filename=received.display_filename,
        mime_type=_CANONICAL_MIME[kind],
        size_bytes=received.size_bytes,
        sha256=received.sha256,
        body_sha256=received.body_sha256,
    )


def _kind_for_extension(display_filename: str) -> UploadKind:
    dot = display_filename.rfind(".")
    extension = display_filename[dot:].lower() if dot > 0 else ""
    kind = _KIND_BY_EXTENSION.get(extension)
    if kind is None:
        raise ProblemError(
            ErrorCode.UNSUPPORTED_FILE_TYPE,
            "The file type is not supported. Allowed types: txt, md, pdf, docx.",
        )
    return kind


def _check_declared_type(kind: UploadKind, declared: str | None) -> None:
    media = (declared or "").split(";")[0].strip().lower()
    if media in _GENERIC_DECLARED or media in _DECLARED_MIME[kind]:
        return
    raise ProblemError(
        ErrorCode.UNSUPPORTED_FILE_TYPE,
        "The declared content type does not match the file type.",
    )


def _read_head(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(_HEAD_BYTES)


def _check_pdf_signature(head: bytes) -> None:
    if _PDF_HEADER.search(head) is not None:
        return
    if head.startswith(_ZIP_SIGNATURE):
        raise ProblemError(
            ErrorCode.UNSUPPORTED_FILE_TYPE, "The file content does not match a PDF file."
        )
    raise ProblemError(
        ErrorCode.INVALID_DOCUMENT, "The file is not a PDF: no PDF header was found."
    )


def _check_zip_signature(head: bytes) -> None:
    if head.startswith(_ZIP_SIGNATURE):
        return
    if _PDF_HEADER.search(head) is not None:
        raise ProblemError(
            ErrorCode.UNSUPPORTED_FILE_TYPE, "The file content does not match a DOCX file."
        )
    raise ProblemError(
        ErrorCode.INVALID_DOCUMENT, "The file is not a DOCX package: it is not a ZIP archive."
    )


def _validate_pdf(path: Path, size: int) -> None:
    """Bounded structural checks on the head (first 4 KiB) and tail (last 64 KiB) windows.

    Checks, in order: ``%%EOF`` is the final token (only PDF whitespace after it, within the last
    4 KiB); an indirect ``/Encrypt N G R`` reference is absent (first 4 KiB or last 64 KiB; a
    literal ``/Encrypt`` in content is not flagged); the last ``startxref`` in the last 4 KiB is
    followed by an integer offset with 0 < offset < file size; an indirect ``/Root N G R``
    reference appears in either window; and either a ``trailer <<`` dictionary or an
    ``/Type /XRef`` stream marker appears in either window. Nothing is parsed and no offset is
    followed. Encryption referenced only from an object stream deep in the file is not detected.
    The worker (MVP-018) is authoritative for encryption, page count and structure.
    """
    with path.open("rb") as handle:
        head = handle.read(_PDF_HEAD_SCAN_BYTES)
        handle.seek(max(0, size - _PDF_TRAILER_SCAN_BYTES))
        tail_region = handle.read()
    tail = tail_region[-_PDF_TAIL_BYTES:]
    windows = (head, tail_region)

    if b"%%EOF" not in tail:
        raise ProblemError(
            ErrorCode.INVALID_DOCUMENT, "The PDF is truncated: no end-of-file marker was found."
        )
    if not tail.rstrip(_PDF_TRAILING_WHITESPACE).endswith(b"%%EOF"):
        raise ProblemError(
            ErrorCode.INVALID_DOCUMENT, "The PDF has data after its end-of-file marker."
        )
    if any(_PDF_ENCRYPT_REF.search(window) for window in windows):
        raise ProblemError(ErrorCode.INVALID_DOCUMENT, "Encrypted PDFs are not supported.")

    startxref = list(_PDF_STARTXREF.finditer(tail))
    if not startxref:
        raise ProblemError(
            ErrorCode.INVALID_DOCUMENT, "The PDF is damaged: no startxref offset was found."
        )
    offset = int(startxref[-1].group(1))
    if not 0 < offset < size:
        raise ProblemError(
            ErrorCode.INVALID_DOCUMENT, "The PDF is damaged: the startxref offset is out of range."
        )

    if not any(_PDF_ROOT_REF.search(window) for window in windows):
        raise ProblemError(
            ErrorCode.INVALID_DOCUMENT, "The PDF is damaged: no document catalog (/Root) found."
        )
    if not any(
        _PDF_TRAILER.search(window) or _PDF_XREF_STREAM.search(window) for window in windows
    ):
        raise ProblemError(
            ErrorCode.INVALID_DOCUMENT,
            "The PDF is damaged: no cross-reference table or trailer found.",
        )


def _validate_text(path: Path, settings: Settings) -> None:
    """Strict UTF-8 (BOM allowed), no NUL/control bytes, non-empty, bounded length."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    counted_chars = 0
    has_content = False
    first_text = True

    def consume(text: str) -> None:
        nonlocal counted_chars, has_content, first_text
        if first_text and text:
            first_text = False
            text = text.removeprefix("﻿")
        if _TEXT_CONTROL.search(text) is not None:
            raise ProblemError(
                ErrorCode.INVALID_DOCUMENT, "The text file contains control characters."
            )
        counted_chars += len(text)
        if counted_chars > settings.max_extracted_chars:
            raise ProblemError(
                ErrorCode.UPLOAD_LIMIT_EXCEEDED,
                "The text exceeds the extracted-character limit.",
            )
        has_content = has_content or bool(text.strip())

    invalid_utf8 = ProblemError(ErrorCode.INVALID_DOCUMENT, "The text file is not valid UTF-8.")
    with path.open("rb") as handle:
        while chunk := handle.read(_READ_CHUNK_BYTES):
            if b"\x00" in chunk:
                raise ProblemError(
                    ErrorCode.INVALID_DOCUMENT, "Binary content is not accepted in text files."
                )
            try:
                text = decoder.decode(chunk)
            except UnicodeDecodeError:
                raise invalid_utf8 from None
            consume(text)
    try:
        consume(decoder.decode(b"", final=True))
    except UnicodeDecodeError:
        raise invalid_utf8 from None
    if not has_content:
        raise ProblemError(ErrorCode.INVALID_DOCUMENT, "The file has no text content.")
