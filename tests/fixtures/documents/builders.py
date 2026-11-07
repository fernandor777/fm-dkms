"""Deterministic in-code PDF and DOCX builders for parser tests (MVP-018a). No binary fixtures.

Everything here is pure: bytes in, bytes out. The PDFs are hand-written PDF 1.4 with a Helvetica
font (WinAnsi, so accented Spanish letters are encoded) and a classic xref table. They are valid
native-text documents, not scans.
"""

from __future__ import annotations

import io
import zipfile
import zlib
from collections.abc import Sequence

from fixtures.uploads.builders import CONTENT_TYPES_XML, ROOT_RELS_XML, make_zip

ENGLISH_PHRASE = "The applicant must submit a site plan with the building permit request."
SPANISH_PHRASE = "La solicitud incluye el nombre del niño y una canción de referencia."
PAGE1_HEADING = "Residential Permit Guide"
PAGE2_HEADING = "Fee Schedule"
PAGE2_PARAGRAPH = "The following fees apply to each permit type."
TABLE_ROWS: tuple[tuple[str, str], ...] = (
    ("Permit type", "Fee (USD)"),
    ("Building", "150"),
    ("Electrical", "75"),
)

_PDF_HEADER = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"


def _pdf_text(text: str) -> bytes:
    """Escape a string for a PDF literal string; WinAnsi keeps accented Latin letters."""
    raw = text.encode("cp1252")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _show(x: int, y: int, size: int, text: str) -> bytes:
    return b"BT /F1 %d Tf %d %d Td (%s) Tj ET\n" % (size, x, y, _pdf_text(text))


def _page1_content() -> bytes:
    return (
        _show(72, 720, 20, PAGE1_HEADING)
        + _show(72, 680, 12, ENGLISH_PHRASE)
        + _show(72, 660, 12, SPANISH_PHRASE)
    )


def _page2_content() -> bytes:
    body = _show(72, 720, 20, PAGE2_HEADING) + _show(72, 690, 12, PAGE2_PARAGRAPH)
    top = 650
    row_height = 22
    col_x = (72, 272, 472)
    for row_index, row in enumerate(TABLE_ROWS):
        y_top = top - row_index * row_height
        for col_index, cell in enumerate(row):
            x0 = col_x[col_index]
            x1 = col_x[col_index + 1]
            body += b"%d %d %d %d re S\n" % (x0, y_top - row_height, x1 - x0, row_height)
            body += _show(x0 + 6, y_top - row_height + 7, 11, cell)
    return body


def _stream(content: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"


def _assemble_pdf(objects: Sequence[bytes], trailer_extra: bytes = b"") -> bytes:
    """``objects[i]`` is the body of object ``i + 1``. Builds header, xref and trailer."""
    out = bytearray(_PDF_HEADER)
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref_offset = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R %s>>\n" % (len(objects) + 1, trailer_extra)
    out += b"startxref\n%d\n%%%%EOF\n" % xref_offset
    return bytes(out)


def _pages_objects(contents: Sequence[bytes]) -> list[bytes]:
    """Catalog, Pages, one Page + content stream per entry, then the Helvetica font object."""
    count = len(contents)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(count))
    font_number = 3 + 2 * count
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids.encode(), count),
    ]
    for index, content in enumerate(contents):
        page_number = 3 + 2 * index
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
            % (font_number, page_number + 1)
        )
        objects.append(_stream(content))
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    )
    return objects


def build_native_pdf() -> bytes:
    """Two native-text pages: page 1 heading and two paragraphs (EN, ES); page 2 heading,
    paragraph and a ruled 3x2 table."""
    return _assemble_pdf(_pages_objects([_page1_content(), _page2_content()]))


def build_blank_pdf() -> bytes:
    """One page with no text operators: extraction must come back empty."""
    return _assemble_pdf(_pages_objects([b""]))


# Scanned (image-only) PDFs, MVP-018b -------------------------------------------------------
# Rendered with Pillow into an 8-bit grayscale raster at
# 300 DPI on US Letter, and embedded as a Flate-compressed image XObject. The PDF bytes are
# deterministic (no timestamps, fixed zlib level): two builds of the same input are identical.

OCR_ENGLISH_PHRASE = "The quarterly permit review was approved"
OCR_SPANISH_PHRASE = "La licencia de construcción fue aprobada para el niño"
MIXED_PAGE1_PHRASE = ENGLISH_PHRASE
_SCAN_DPI = 300
_SCAN_WIDTH_PX = 2550  # 8.5 in at 300 DPI
_SCAN_HEIGHT_PX = 3300  # 11 in at 300 DPI
_SCAN_FONT_PX = 84  # about 20 pt at 300 DPI: a clean, legible body size
# DejaVu Sans (fonts-dejavu-core, present in the ML images from the dated Debian snapshot). It has
# the Latin-1 glyphs the Spanish fixture needs; Pillow's bundled default font does not (ó and ñ
# render as boxes). A missing font fails the fixture loudly rather than changing the glyphs.
_SCAN_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_SCAN_TEXT_XY = (200, 400)
_SCAN_DRAW = b"q 612 0 0 792 0 0 cm /Im0 Do Q\n"


def _render_scan(text: str | None) -> bytes:
    """Grayscale raster of one page at 300 DPI (white page when ``text`` is None)."""
    from PIL import Image, ImageDraw, ImageFont  # Pillow ships with the ml extra (Docling)

    image = Image.new("L", (_SCAN_WIDTH_PX, _SCAN_HEIGHT_PX), 255)
    if text is not None:
        font = ImageFont.truetype(_SCAN_FONT_PATH, _SCAN_FONT_PX)
        ImageDraw.Draw(image).text(_SCAN_TEXT_XY, text, fill=0, font=font)
    return image.tobytes()


def _image_stream(raw: bytes) -> bytes:
    compressed = zlib.compress(raw, 9)
    header = (
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n"
        % (_SCAN_WIDTH_PX, _SCAN_HEIGHT_PX, len(compressed))
    )
    return header + compressed + b"\nendstream"


def build_scanned_pdf(text: str) -> bytes:
    """One image-only page: ``text`` rendered as pixels, with no text layer at all."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>",
        _image_stream(_render_scan(text)),
        _stream(_SCAN_DRAW),
    ]
    return _assemble_pdf(objects)


def build_blank_scan_pdf() -> bytes:
    """One image-only page with a white raster: OCR finds no text, so extraction is empty."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>",
        _image_stream(_render_scan(None)),
        _stream(_SCAN_DRAW),
    ]
    return _assemble_pdf(objects)


def build_mixed_pdf() -> bytes:
    """Page 1 native text (no image); page 2 image-only scan of ``OCR_ENGLISH_PHRASE``."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 6 0 R >> >> /Contents 4 0 R >>",
        _stream(_show(72, 720, 14, MIXED_PAGE1_PHRASE)),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /XObject << /Im0 7 0 R >> >> /Contents 8 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        _image_stream(_render_scan(OCR_ENGLISH_PHRASE)),
        _stream(_SCAN_DRAW),
    ]
    return _assemble_pdf(objects)


def build_encrypted_looking_pdf() -> bytes:
    """A native PDF whose trailer carries a standard security dictionary (no password)."""
    objects = _pages_objects([_page1_content()])
    zeros = b"<" + b"00" * 32 + b">"
    objects.append(b"<< /Filter /Standard /V 1 /R 2 /O %s /U %s /P -4 >>" % (zeros, zeros))
    trailer = b"/Encrypt %d 0 R " % len(objects)
    return _assemble_pdf(objects, trailer_extra=trailer)


def build_truncated_pdf() -> bytes:
    """The native PDF cut in the middle of its body: no xref, no EOF."""
    complete = build_native_pdf()
    return complete[: len(complete) // 2]


def build_garbage_pdf() -> bytes:
    """Starts with a PDF header but is otherwise not a PDF."""
    return b"%PDF-1.7\n" + bytes(range(256)) * 4


# DOCX ---------------------------------------------------------------------------------------

_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_DOCX_CONTENT_TYPES = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'  # noqa: E501
    b'<Default Extension="xml" ContentType="application/xml"/>'
    b'<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'  # noqa: E501
    b'<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'  # noqa: E501
    b"</Types>"
)
_DOCX_DOC_RELS = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'  # noqa: E501
    b"</Relationships>"
)
_DOCX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    f"<w:styles {_W_NS}>"
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'  # noqa: E501
    '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
    '<w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>'
    '<w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
    "</w:styles>"
).encode()

DOCX_HEADING_1 = "Permit Procedure"
DOCX_HEADING_2 = "Required Documents"
DOCX_PARAGRAPH_1 = "Applicants submit the completed form to the planning office."
DOCX_PARAGRAPH_2 = "La solicitud debe incluir una canción del niño y el plano del sitio."
DOCX_TABLE_ROWS: tuple[tuple[str, str], ...] = (
    ("Document", "Required"),
    ("Site plan", "Yes"),
    ("Survey", "No"),
)


def _xml_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _para(text: str, style: str | None = None) -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{_xml_text(text)}</w:t></w:r></w:p>'


def _table(rows: Sequence[Sequence[str]]) -> str:
    grid = "".join('<w:gridCol w:w="3000"/>' for _ in rows[0])
    body = f"<w:tbl><w:tblGrid>{grid}</w:tblGrid>"
    for row in rows:
        body += "<w:tr>" + "".join(f"<w:tc>{_para(cell)}</w:tc>" for cell in row) + "</w:tr>"
    return body + "</w:tbl>"


def build_structured_docx() -> bytes:
    """DOCX with two heading levels, two paragraphs (EN, ES) and one 3x2 table."""
    body = (
        _para(DOCX_HEADING_1, "Heading1")
        + _para(DOCX_PARAGRAPH_1)
        + _para(DOCX_HEADING_2, "Heading2")
        + _para(DOCX_PARAGRAPH_2)
        + _table(DOCX_TABLE_ROWS)
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<w:document {_W_NS}><w:body>{body}</w:body></w:document>"
    ).encode()
    return make_zip(
        [
            ("[Content_Types].xml", _DOCX_CONTENT_TYPES),
            ("_rels/.rels", ROOT_RELS_XML),
            ("word/_rels/document.xml.rels", _DOCX_DOC_RELS),
            ("word/document.xml", document),
            ("word/styles.xml", _DOCX_STYLES),
        ]
    )


def build_bomb_docx(*, uncompressed_mib: int = 24) -> bytes:
    """A valid-looking DOCX whose document part is a few MiB of one repeated character.

    Deflate shrinks it by far more than the default 100:1 ratio, so the pre-scan must reject it.
    """
    padding = "A" * (uncompressed_mib * 1024 * 1024)
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<w:document {_W_NS}><w:body>"
        f"<w:p><w:r><w:t>{padding}</w:t></w:r></w:p>"
        "</w:body></w:document>"
    ).encode("ascii")
    return make_zip(
        [
            ("[Content_Types].xml", CONTENT_TYPES_XML),
            ("_rels/.rels", ROOT_RELS_XML),
            ("word/document.xml", document),
        ]
    )


def build_many_entries_docx(entries: int) -> bytes:
    """A ZIP with ``entries`` small members (exceeds a small ``max_docx_entries``)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        archive.writestr("word/document.xml", b"<w:document/>")
        for index in range(entries):
            archive.writestr(f"word/extra{index}.xml", b"<x/>")
    return buffer.getvalue()
