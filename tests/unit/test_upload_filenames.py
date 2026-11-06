from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

import pytest

from dkms.api.upload.filenames import content_disposition_attachment, sanitize_display_filename
from dkms.domain.documents import MAX_FILENAME_CHARS, ValidatedUpload


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\plan.docx", "plan.docx"),
        ("C:plan.docx", "plan.docx"),
        ("dir\\sub/file name.txt", "file name.txt"),
        ("a\u202egnp.exe", "agnp.exe"),
        ("bad\x00name\r\n.txt", "badname .txt"),
        ("evil\u2066.txt\u2069", "evil.txt"),
        ("  spaced   out  .md  ", "spaced out .md"),
        ("construccio\u0301n.pdf", "construcción.pdf"),
        ("Permiso_de_construcción_ñ.pdf", "Permiso_de_construcción_ñ.pdf"),
        ("名前.txt", "名前.txt"),
        (".hidden.txt", ".hidden.txt"),
    ],
)
def test_sanitize_table(raw: str, expected: str) -> None:
    assert sanitize_display_filename(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", ".", "..", "dir/", "\\", "../", "\u202e", "\x00\x01", "C:", "a/.."],
)
def test_sanitize_rejects_unusable_names(raw: str) -> None:
    with pytest.raises(ValueError):
        sanitize_display_filename(raw)


def test_long_name_is_capped_and_keeps_extension() -> None:
    result = sanitize_display_filename("a" * 400 + ".pdf")
    assert len(result) == MAX_FILENAME_CHARS
    assert result.endswith(".pdf")


def test_long_name_without_extension_is_capped() -> None:
    result = sanitize_display_filename("x" * 400)
    assert len(result) == MAX_FILENAME_CHARS


def test_sanitized_long_name_is_a_valid_domain_upload_name() -> None:
    name = sanitize_display_filename("b" * 300 + "/" + "c" * 300 + ".txt")
    upload = ValidatedUpload(
        local_path=Path("/tmp/x"),
        original_filename=name,
        mime_type="text/plain",
        size_bytes=1,
        sha256="0" * 64,
    )
    assert upload.original_filename == name


@pytest.mark.parametrize(
    "hostile",
    [
        'evil"; x=1\r\nSet-Cookie: a=b.pdf',
        'bad\\name".pdf',
        "line\nbreak.txt",
        "semi;colon.txt",
    ],
)
def test_content_disposition_has_no_header_injection(hostile: str) -> None:
    header = content_disposition_attachment(hostile)
    assert "\r" not in header
    assert "\n" not in header
    assert header.isascii()
    assert header.startswith('attachment; filename="')
    fallback = header.split('filename="', 1)[1].split('"; filename*=', 1)[0]
    assert '"' not in fallback and "\\" not in fallback and ";" not in fallback


def test_content_disposition_round_trips_unicode_name() -> None:
    header = content_disposition_attachment("Permiso ñandú.pdf")
    assert header.isascii()
    encoded = header.split("filename*=UTF-8''", 1)[1]
    assert unquote(encoded) == "Permiso ñandú.pdf"
    assert 'filename="Permiso _and_.pdf"' in header


def test_content_disposition_fallback_for_non_ascii_only_name() -> None:
    header = content_disposition_attachment("名前.txt")
    assert 'filename="__.txt"' in header
    assert unquote(header.split("filename*=UTF-8''", 1)[1]) == "名前.txt"


def test_content_disposition_rejects_unusable_name() -> None:
    with pytest.raises(ValueError):
        content_disposition_attachment("..")
