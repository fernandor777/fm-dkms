"""In-code builders for upload tests (MVP-011). No binary fixtures are committed.

Everything here is pure: bytes in, bytes out. Tests write temporary files with ``tmp_path`` when
they need a path on disk.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Iterable, Sequence

from dkms.config import Settings

BOUNDARY = "dkmsTestBoundary"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
CRLF = b"\r\n"

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PDF_MIME = "application/pdf"

CONTENT_TYPES_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'  # noqa: E501
    b'<Default Extension="xml" ContentType="application/xml"/>'
    b'<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'  # noqa: E501
    b"</Types>"
)
ROOT_RELS_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'  # noqa: E501
    b"</Relationships>"
)
DOCUMENT_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    b"<w:body><w:p><w:r><w:t>Building permit procedure</w:t></w:r></w:p></w:body>"
    b"</w:document>"
)


def settings_for_tests(**overrides: object) -> Settings:
    """Settings with small, explicit limits (no environment or .env influence)."""
    values: dict[str, object] = {
        "max_upload_bytes": 4096,
        "metadata_max_bytes": 1024,
        "upload_multipart_overhead_bytes": 2048,
        "max_extracted_chars": 100_000,
        "max_docx_entries": 50,
        "max_docx_uncompressed_bytes": 4 * 1024 * 1024,
        "max_compression_ratio": 100,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def part(
    name: str,
    data: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    extra_headers: Sequence[bytes] = (),
    disposition_extra: bytes = b"",
) -> bytes:
    """One multipart part with raw header lines (``extra_headers`` are written verbatim)."""
    disposition = b'Content-Disposition: form-data; name="' + name.encode() + b'"'
    if filename is not None:
        disposition += b'; filename="' + filename.encode("utf-8") + b'"'
    disposition += disposition_extra
    lines = [disposition]
    if content_type is not None:
        lines.append(b"Content-Type: " + content_type.encode("latin-1"))
    lines.extend(extra_headers)
    header_block = CRLF.join(lines) + CRLF + CRLF
    return b"--" + BOUNDARY.encode() + CRLF + header_block + data + CRLF


def multipart_body(parts: Iterable[bytes]) -> bytes:
    return b"".join(parts) + b"--" + BOUNDARY.encode() + b"--" + CRLF


def upload_body(
    file_bytes: bytes,
    *,
    filename: str = "permit.txt",
    file_content_type: str | None = None,
    metadata: bytes | None = None,
) -> bytes:
    """Standard two-part body: ``file`` then ``metadata`` (valid by default)."""
    return multipart_body(
        [
            part("file", file_bytes, filename=filename, content_type=file_content_type),
            part("metadata", metadata if metadata is not None else valid_create_metadata()),
        ]
    )


def valid_create_metadata(**overrides: object) -> bytes:
    body: dict[str, object] = {"title": "Building permit procedure", "language": "en"}
    body.update(overrides)
    return json.dumps(body).encode("utf-8")


def make_zip(
    entries: Sequence[tuple[str, bytes]], *, compression: int = zipfile.ZIP_DEFLATED
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def make_docx(
    *,
    extra: Sequence[tuple[str, bytes]] = (),
    replace: dict[str, bytes] | None = None,
    omit: Sequence[str] = (),
) -> bytes:
    """Minimal valid DOCX package; ``replace``/``omit``/``extra`` tweak it for negative tests."""
    entries: dict[str, bytes] = {
        "[Content_Types].xml": CONTENT_TYPES_XML,
        "_rels/.rels": ROOT_RELS_XML,
        "word/document.xml": DOCUMENT_XML,
    }
    entries.update(replace or {})
    for name in omit:
        entries.pop(name, None)
    ordered = list(entries.items()) + list(extra)
    return make_zip(ordered)


def make_pdf(*, trailer_extra: bytes = b"", drop_eof: bool = False) -> bytes:
    """Minimal classic-xref PDF (no NUL bytes). Not a renderable document.

    Structure: header, two objects, an xref table with correct byte offsets, a trailer with
    ``/Root``, and a ``startxref`` pointing at the xref table. ``trailer_extra`` is placed inside
    the trailer dictionary; ``drop_eof`` omits the final ``%%EOF`` line.
    """
    header = b"%PDF-1.4\n"
    obj1 = b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    obj2 = b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    obj1_offset = len(header)
    obj2_offset = obj1_offset + len(obj1)
    xref_offset = obj2_offset + len(obj2)
    xref = (
        b"xref\n0 3\n"
        b"0000000000 65535 f \n"
        + f"{obj1_offset:010d} 00000 n \n".encode()
        + f"{obj2_offset:010d} 00000 n \n".encode()
    )
    trailer = b"trailer\n<< /Size 3 /Root 1 0 R " + trailer_extra + b" >>\n"
    body = (
        header + obj1 + obj2 + xref + trailer + b"startxref\n" + str(xref_offset).encode() + b"\n"
    )
    if not drop_eof:
        body += b"%%EOF\n"
    return body


def set_flag_bits(archive_bytes: bytes, name: str, flag: int) -> bytes:
    """Set a general-purpose flag bit on one entry in both local and central headers."""
    data = bytearray(archive_bytes)
    name_bytes = name.encode("utf-8")
    search = 0
    while True:
        index = data.find(b"PK\x03\x04", search)
        if index < 0:
            break
        header_name = data[index + 30 : index + 30 + len(name_bytes)]
        if header_name == name_bytes:
            data[index + 6] |= flag
        search = index + 4
    search = 0
    while True:
        index = data.find(b"PK\x01\x02", search)
        if index < 0:
            break
        name_length = int.from_bytes(data[index + 28 : index + 30], "little")
        header_name = data[index + 46 : index + 46 + name_length]
        if header_name == name_bytes:
            data[index + 8] |= flag
        search = index + 4
    return bytes(data)
