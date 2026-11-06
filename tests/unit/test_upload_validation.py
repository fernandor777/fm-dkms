"""Format validation through the real streaming receiver (MVP-011)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
import re
import tempfile
import zipfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.upload.receiver import receive_upload
from dkms.api.upload.validation import validate_received_upload
from dkms.config import Settings
from dkms.domain.documents import ValidatedUpload
from fixtures.uploads.builders import (
    CONTENT_TYPE,
    CONTENT_TYPES_XML,
    DOCX_MIME,
    PDF_MIME,
    make_docx,
    make_pdf,
    make_zip,
    set_flag_bits,
    settings_for_tests,
    upload_body,
)

MIB = 1024 * 1024


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for offset in range(0, len(data), 7000):
        yield data[offset : offset + 7000]


def _outcome(body: bytes, settings: Settings, *, temp_root: Path | None = None) -> ValidatedUpload:
    """Stream ``body`` through the receiver, validate it, and return the ValidatedUpload."""

    async def run() -> ValidatedUpload:
        async with receive_upload(
            _chunks(body), content_type=CONTENT_TYPE, settings=settings, temp_root=temp_root
        ) as received:
            return validate_received_upload(received, settings)

    return asyncio.run(run())


def _file_body(data: bytes, filename: str, *, file_content_type: str | None = None) -> bytes:
    return upload_body(data, filename=filename, file_content_type=file_content_type)


def _expect(code: ErrorCode, status: int, body: bytes, settings: Settings | None = None) -> None:
    with pytest.raises(ProblemError) as info:
        _outcome(body, settings or _roomy())
    assert info.value.code is code
    assert info.value.status == status


def _roomy(**overrides: object) -> Settings:
    values: dict[str, object] = {"max_upload_bytes": 8 * MIB, "metadata_max_bytes": 8192}
    values.update(overrides)
    return settings_for_tests(**values)


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    yield root
    assert list(root.iterdir()) == []


# -- text ----------------------------------------------------------------------------------


def test_valid_txt_returns_validated_upload_with_hash_and_size(temp_root: Path) -> None:
    data = "Requisitos para cerca de humedal.\nLínea dos.\n".encode()
    result = _outcome(_file_body(data, "req.txt"), _roomy())
    assert result.mime_type == "text/plain"
    assert result.original_filename == "req.txt"
    assert result.size_bytes == len(data)
    assert result.sha256 == hashlib.sha256(data).hexdigest()


def test_valid_markdown_uses_markdown_mime(temp_root: Path) -> None:
    data = b"# Title\n\n- item\n"
    result = _outcome(_file_body(data, "notes.MD", file_content_type="text/markdown"), _roomy())
    assert result.mime_type == "text/markdown"


def test_utf8_bom_is_accepted(temp_root: Path) -> None:
    data = "\ufeffHola".encode()
    result = _outcome(_file_body(data, "bom.txt"), _roomy())
    assert result.size_bytes == len(data)


def test_tabs_newlines_carriage_returns_and_form_feed_are_allowed(temp_root: Path) -> None:
    data = b"col1\tcol2\r\nrow\x0cnext\n"
    assert _outcome(_file_body(data, "ok.txt"), _roomy()).size_bytes == len(data)


def test_text_with_nul_byte_is_rejected(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"hello\x00world", "bin.txt"))


def test_invalid_utf8_is_rejected(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"ok \xc3\x28 bad", "bad.txt"))


def test_truncated_multibyte_sequence_at_end_is_rejected(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"abc\xe2\x82", "cut.txt"))


def test_utf16_bom_file_is_rejected(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body("hi".encode("utf-16"), "u16.txt"))


@pytest.mark.parametrize("data", [b"", b"   \n\t  "])
def test_empty_or_blank_text_is_rejected(temp_root: Path, data: bytes) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "empty.txt"))


def test_control_character_is_rejected(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"bell\x07here", "ctrl.txt"))


@pytest.mark.parametrize("char", ["\x7f", "\x80", "\x84", "\x86", "\x9f", "\x01", "\x1b"])
def test_delete_and_c1_controls_except_nel_are_rejected(temp_root: Path, char: str) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(f"a{char}b".encode(), "c1.txt"))


def test_nel_u0085_is_allowed_in_text_content(temp_root: Path) -> None:
    data = "línea\u0085siguiente\n".encode()
    assert _outcome(_file_body(data, "nel.txt"), _roomy()).size_bytes == len(data)


def test_text_length_over_extracted_char_limit_is_413(temp_root: Path) -> None:
    settings = _roomy(max_extracted_chars=10)
    body = _file_body(b"x" * 11, "long.txt")
    with pytest.raises(ProblemError) as info:
        _outcome(body, settings)
    assert info.value.code is ErrorCode.UPLOAD_LIMIT_EXCEEDED
    assert info.value.status == 413


def test_text_exactly_at_char_limit_is_accepted(temp_root: Path) -> None:
    settings = _roomy(max_extracted_chars=10)
    assert _outcome(_file_body(b"x" * 10, "edge.txt"), settings).size_bytes == 10


def test_multibyte_text_counts_characters_not_bytes(temp_root: Path) -> None:
    settings = _roomy(max_extracted_chars=4)
    # Four characters, eight bytes.
    assert _outcome(_file_body("ñññé".encode(), "u.txt"), settings).size_bytes == 8


# -- extension, declared type and disguise --------------------------------------------------


@pytest.mark.parametrize("name", ["tool.exe", "legacy.doc", "noextension", "x.TXT.bin"])
def test_unknown_extension_is_415(temp_root: Path, name: str) -> None:
    _expect(ErrorCode.UNSUPPORTED_FILE_TYPE, 415, _file_body(b"plain text", name))


@pytest.mark.parametrize("declared", ["application/pdf", DOCX_MIME, "image/png"])
def test_declared_type_conflicting_with_extension_is_415(temp_root: Path, declared: str) -> None:
    _expect(
        ErrorCode.UNSUPPORTED_FILE_TYPE,
        415,
        _file_body(b"plain text", "notes.txt", file_content_type=declared),
    )


@pytest.mark.parametrize("declared", [None, "application/octet-stream", "text/plain"])
def test_generic_or_matching_declared_type_is_accepted(
    temp_root: Path, declared: str | None
) -> None:
    assert _outcome(_file_body(b"text", "ok.txt", file_content_type=declared), _roomy())


def test_fake_pdf_with_text_is_422(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"just words here", "fake.pdf"))


def test_zip_content_named_pdf_is_415(temp_root: Path) -> None:
    _expect(ErrorCode.UNSUPPORTED_FILE_TYPE, 415, _file_body(make_docx(), "really.pdf"))


def test_fake_docx_that_is_not_zip_is_422(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"not a zip at all", "fake.docx"))


def test_pdf_content_named_docx_is_415(temp_root: Path) -> None:
    _expect(ErrorCode.UNSUPPORTED_FILE_TYPE, 415, _file_body(make_pdf(), "really.docx"))


def test_declared_docx_mime_on_docx_is_accepted(temp_root: Path) -> None:
    body = _file_body(make_docx(), "ok.docx", file_content_type=DOCX_MIME)
    assert _outcome(body, _roomy()).mime_type == DOCX_MIME


def test_empty_file_is_422_for_every_type(temp_root: Path) -> None:
    for name in ("a.txt", "a.md", "a.pdf", "a.docx"):
        _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(b"", name))


# -- PDF ---------------------------------------------------------------------------------


def test_minimal_pdf_is_accepted_with_correct_hash(temp_root: Path) -> None:
    data = make_pdf()
    result = _outcome(_file_body(data, "permit.pdf", file_content_type=PDF_MIME), _roomy())
    assert result.mime_type == PDF_MIME
    assert result.sha256 == hashlib.sha256(data).hexdigest()
    assert result.size_bytes == len(data)


def test_pdf_with_leading_junk_before_header_is_accepted(temp_root: Path) -> None:
    assert _outcome(_file_body(b"junk\n" + make_pdf(), "j.pdf"), _roomy())


def test_pdf_without_eof_marker_is_422(temp_root: Path) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(make_pdf(drop_eof=True), "cut.pdf"))


def test_encrypted_pdf_marker_in_trailer_is_422(temp_root: Path) -> None:
    body = _file_body(make_pdf(trailer_extra=b"/Encrypt 3 0 R"), "enc.pdf")
    _expect(ErrorCode.INVALID_DOCUMENT, 422, body)


def _xref_stream_pdf() -> bytes:
    """Cross-reference stream instead of a classic table; no real stream data (not parsed)."""
    head = (
        b"%PDF-1.5\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    )
    xref_stream = (
        b"3 0 obj\n<< /Type /XRef /Size 4 /W [1 1 1] /Root 1 0 R /Length 0 >>\n"
        b"stream\n\nendstream\nendobj\n"
    )
    return head + xref_stream + b"startxref\n" + str(len(head)).encode() + b"\n%%EOF\n"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"%PDF-1.7\n%%EOF", id="header-and-eof-only"),
        pytest.param(re.sub(rb"startxref\s+\d+\n", b"", make_pdf()), id="no-startxref"),
        pytest.param(
            re.sub(rb"startxref\s+\d+", b"startxref\n999999", make_pdf()), id="offset-past-eof"
        ),
        pytest.param(re.sub(rb"startxref\s+\d+", b"startxref\n0", make_pdf()), id="offset-zero"),
        pytest.param(make_pdf().replace(b"/Root 1 0 R", b"/Info 1 0 R"), id="no-root"),
        pytest.param(make_pdf() + b"junk\n", id="data-after-eof"),
        pytest.param(make_pdf() + b"%%EOF junk\n", id="second-eof-with-text"),
    ],
)
def test_malformed_pdf_structure_is_422(temp_root: Path, data: bytes) -> None:
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "bad.pdf"))


def test_classic_xref_and_trailer_pdf_is_accepted(temp_root: Path) -> None:
    data = make_pdf()
    assert _outcome(_file_body(data, "classic.pdf"), _roomy()).size_bytes == len(data)


def test_xref_stream_pdf_is_accepted(temp_root: Path) -> None:
    data = _xref_stream_pdf()
    assert _outcome(_file_body(data, "xrefstm.pdf"), _roomy()).size_bytes == len(data)


@pytest.mark.parametrize(
    "suffix",
    [b"\r\n", b"\n\n", b" \t\x00\n", b"\r"],
    ids=["crlf", "blank-lines", "mixed-whitespace-with-nul", "bare-cr"],
)
def test_trailing_whitespace_after_eof_is_accepted(temp_root: Path, suffix: bytes) -> None:
    data = make_pdf()[: -len(b"\n")] + suffix
    assert _outcome(_file_body(data, "ws.pdf"), _roomy()).size_bytes == len(data)


# -- DOCX --------------------------------------------------------------------------------


def test_minimal_docx_is_accepted_with_correct_hash(temp_root: Path) -> None:
    data = make_docx()
    result = _outcome(_file_body(data, "permit.docx"), _roomy())
    assert result.mime_type == DOCX_MIME
    assert result.sha256 == hashlib.sha256(data).hexdigest()
    assert result.size_bytes == len(data)


def test_zip_without_word_document_is_422(temp_root: Path) -> None:
    data = make_docx(omit=["word/document.xml"])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "nodoc.docx"))


def test_zip_without_content_types_is_422(temp_root: Path) -> None:
    data = make_docx(omit=["[Content_Types].xml"])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "plainzip.docx"))


def test_plain_zip_archive_is_422(temp_root: Path) -> None:
    data = make_zip([("a.txt", b"hello")])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "archive.docx"))


def test_zip_bomb_by_compression_ratio_is_422(temp_root: Path) -> None:
    bomb = make_docx(extra=[("word/media/zeros.bin", b"\x00" * (3 * MIB))])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(bomb, "bomb.docx"))


def test_declared_uncompressed_total_over_limit_is_422(temp_root: Path) -> None:
    settings = _roomy(max_docx_uncompressed_bytes=1000, max_compression_ratio=10_000)
    big = make_docx(extra=[("word/extra.xml", b"<a>" + bytes(range(65, 91)) * 60 + b"</a>")])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(big, "big.docx"), settings)


def test_too_many_entries_is_422(temp_root: Path) -> None:
    settings = _roomy(max_docx_entries=4)
    extra = [(f"word/part{i}.xml", b"<x/>") for i in range(5)]
    _expect(
        ErrorCode.INVALID_DOCUMENT, 422, _file_body(make_docx(extra=extra), "many.docx"), settings
    )


@pytest.mark.parametrize(
    "entry_name",
    ["../evil.xml", "word/../../evil.xml", "/abs/evil.xml", "word\\evil.xml", "C:/evil.xml"],
)
def test_path_traversal_and_absolute_entry_names_are_422(temp_root: Path, entry_name: str) -> None:
    data = make_docx(extra=[(entry_name, b"<x/>")])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "trav.docx"))


def test_macro_part_is_422(temp_root: Path) -> None:
    data = make_docx(extra=[("word/vbaProject.bin", b"macro bytes")])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "macro.docx"))


def test_macro_enabled_content_type_is_422(temp_root: Path) -> None:
    types = (
        b'<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Override PartName="/word/document.xml" ContentType="application/vnd.ms-word.document.macroEnabled.main+xml"/>'  # noqa: E501
        b"</Types>"
    )
    data = make_docx(replace={"[Content_Types].xml": types})
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "docm.docx"))


def test_external_oleobject_relationship_is_422(temp_root: Path) -> None:
    rels = (
        b'<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject" '  # noqa: E501
        b'Target="http://evil.example/payload.bin" TargetMode="External"/></Relationships>'
    )
    data = make_docx(extra=[("word/_rels/document.xml.rels", rels)])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "ole.docx"))


def test_external_attached_template_relationship_is_422(temp_root: Path) -> None:
    rels = (
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/attachedTemplate" '  # noqa: E501
        b'Target="https://evil.example/t.dotm" TargetMode="External"/></Relationships>'
    )
    data = make_docx(extra=[("word/_rels/settings.xml.rels", rels)])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "tmpl.docx"))


def test_external_hyperlink_relationship_is_accepted(temp_root: Path) -> None:
    rels = (
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '  # noqa: E501
        b'Target="https://www.example.org/guia" TargetMode="External"/></Relationships>'
    )
    data = make_docx(extra=[("word/_rels/document.xml.rels", rels)])
    assert _outcome(_file_body(data, "links.docx"), _roomy()).size_bytes == len(data)


def test_doctype_in_content_types_is_422(temp_root: Path) -> None:
    types = (
        b'<?xml version="1.0"?><!DOCTYPE Types [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'  # noqa: E501
        b"</Types>"
    )
    data = make_docx(replace={"[Content_Types].xml": types})
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "xxe.docx"))


def test_entity_declaration_in_rels_is_422(temp_root: Path) -> None:
    rels = b'<!ENTITY a "b"><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
    data = make_docx(extra=[("word/_rels/document.xml.rels", rels)])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "ent.docx"))


def test_encrypted_entry_is_422(temp_root: Path) -> None:
    data = set_flag_bits(make_docx(), "word/document.xml", 0x1)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.getinfo("word/document.xml").flag_bits & 0x1
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "enc.docx"))


def test_unsafe_relationship_target_is_422(temp_root: Path) -> None:
    rels = (
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '  # noqa: E501
        b'Target="//server/share/x.png"/></Relationships>'
    )
    data = make_docx(extra=[("word/_rels/document.xml.rels", rels)])
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "unc.docx"))


def test_relative_parent_relationship_target_is_accepted(temp_root: Path) -> None:
    rels = (
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId5" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/customXml" '  # noqa: E501
        b'Target="../customXml/item1.xml"/></Relationships>'
    )
    data = make_docx(extra=[("word/_rels/document.xml.rels", rels)])
    assert _outcome(_file_body(data, "rel.docx"), _roomy()).size_bytes == len(data)


# -- review fixes: package XML parsing, PDF encryption, per-entry ratio -----------------------

ROOT_NS = b'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
OLE = b"http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject"
HYPERLINK = b"http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"


def _rels_docx(rels: bytes) -> bytes:
    return make_docx(extra=[("word/_rels/document.xml.rels", rels)])


def test_utf16_relationships_part_is_422(temp_root: Path) -> None:
    rels = f"<Relationships {ROOT_NS.decode()}/>".encode("utf-16")
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(_rels_docx(rels), "u16.docx"))


def test_utf16_content_types_part_is_422(temp_root: Path) -> None:
    data = make_docx(replace={"[Content_Types].xml": CONTENT_TYPES_XML.decode().encode("utf-16")})
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "u16ct.docx"))


def test_undecodable_bytes_in_package_xml_are_422(temp_root: Path) -> None:
    broken = CONTENT_TYPES_XML.replace(b"application/xml", b"application/\xffxml")
    data = make_docx(replace={"[Content_Types].xml": broken})
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "bad8.docx"))


def test_prefixed_external_oleobject_relationship_is_422(temp_root: Path) -> None:
    rels = (
        b'<r:Relationships xmlns:r="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<r:Relationship Id="rId1" Type="' + OLE + b'" Target="http://x.example/a.bin" '
        b'TargetMode="External"/></r:Relationships>'
    )
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(_rels_docx(rels), "pfx.docx"))


@pytest.mark.parametrize(
    "element",
    [
        b'<Relationship Id="a" TargetMode="External" Target="http://x.example" Type="'
        + OLE
        + b'"/>',
        b"<Relationship Target='http://x.example' TargetMode='External' Type='"
        + OLE.replace(b"oleObject", b"frame")
        + b"'/>",
        b'<Relationship Id="a" Target="http://x.example" Type="'
        + OLE.replace(b"oleObject", b"attachedTemplate")
        + b'" TargetMode="External"/>',
    ],
)
def test_external_relationship_attribute_order_and_quotes_are_422(
    temp_root: Path, element: bytes
) -> None:
    rels = b"<Relationships " + ROOT_NS + b">" + element + b"</Relationships>"
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(_rels_docx(rels), "order.docx"))


def test_gt_inside_attribute_value_parses_and_hyperlink_is_accepted(temp_root: Path) -> None:
    rels = (
        b"<Relationships " + ROOT_NS + b'><Relationship Id="rId2" Type="' + HYPERLINK + b'" '
        b'Target="https://e.example/a>b" TargetMode="External"/></Relationships>'
    )
    data = _rels_docx(rels)
    assert _outcome(_file_body(data, "gt.docx"), _roomy()).size_bytes == len(data)


def test_billion_laughs_doctype_in_relationships_is_422(temp_root: Path) -> None:
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        b'<!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
        + b"<Relationships "
        + ROOT_NS
        + b'><Relationship Id="a" Type="x" Target="&lol1;"/>'
        b"</Relationships>"
    )
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(_rels_docx(bomb), "lolz.docx"))


def test_entity_reference_without_declaration_is_422(temp_root: Path) -> None:
    rels = b"<Relationships " + ROOT_NS + b'><Relationship Id="a" Type="x" Target="&xxe;"/>'
    rels += b"</Relationships>"
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(_rels_docx(rels), "xxe.docx"))


def test_literal_encrypt_text_in_content_stream_is_not_treated_as_encrypted(
    temp_root: Path,
) -> None:
    data = (
        b"%PDF-1.4\n1 0 obj\n<< >>\nstream\nBT (/Encrypt is just text) Tj ET\nendstream\n"
        b"endobj\ntrailer\n<< /Root 1 0 R >>\nstartxref\n9\n%%EOF\n"
    )
    assert _outcome(_file_body(data, "c.pdf"), _roomy()).size_bytes == len(data)


def test_encrypt_reference_in_linearized_head_is_422(temp_root: Path) -> None:
    data = b"%PDF-1.4\n%/Encrypt 3 0 R\n" + make_pdf()[len(b"%PDF-1.4\n") :]
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "head.pdf"))


def test_encrypt_reference_in_trailer_tail_is_422(temp_root: Path) -> None:
    data = make_pdf(trailer_extra=b"/Encrypt 12 0 R")
    _expect(ErrorCode.INVALID_DOCUMENT, 422, _file_body(data, "tail.pdf"))


def test_tiny_highly_repetitive_part_passes_per_entry_ratio_rule(temp_root: Path) -> None:
    data = make_docx(extra=[("word/media/rep.xml", b"a" * (10 * 1024))])
    assert _outcome(_file_body(data, "rep.docx"), _roomy()).size_bytes == len(data)


def test_ten_mib_zero_filled_part_fails_per_entry_ratio_rule(temp_root: Path) -> None:
    noise = random.Random(1234).randbytes(2 * MIB)  # incompressible: keeps the overall ratio low
    data = make_docx(
        extra=[("word/media/zeros.bin", b"\x00" * (10 * MIB)), ("word/media/noise.bin", noise)]
    )
    settings = _roomy(max_upload_bytes=32 * MIB, max_docx_uncompressed_bytes=100 * MIB)
    with pytest.raises(ProblemError) as info:
        _outcome(_file_body(data, "zeros.docx"), settings)
    assert info.value.code is ErrorCode.INVALID_DOCUMENT
    assert "compression ratio" in info.value.detail
