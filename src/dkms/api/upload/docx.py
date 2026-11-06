"""Structural DOCX (OOXML ZIP) checks for uploads (MVP-011, plan 7.2).

This is a best-effort API-side gate. It never extracts entries to disk. It reads only the small
package-level parts (``[Content_Types].xml`` and ``*.rels``), each capped at
``_MAX_SMALL_PART_BYTES``, and parses them with ``xml.etree.ElementTree`` after rejecting DTDs
and entity declarations. The worker's parser remains authoritative for document content.

Rejected (all 422 ``INVALID_DOCUMENT``):
- not a ZIP; more than ``max_docx_entries`` entries;
- unsafe entry names (absolute, backslash, drive letter, ``..`` segments, control characters)
  and duplicate entries;
- encrypted entries; ``vbaProject.bin`` entries;
- declared uncompressed total above ``max_docx_uncompressed_bytes``;
- compression ratio above ``max_compression_ratio`` for the whole archive, and for any single
  entry whose uncompressed size is at least ``_PER_ENTRY_RATIO_MIN_BYTES`` (small parts are
  exempt from the per-entry rule because tiny highly repetitive XML is common);
- missing ``[Content_Types].xml`` or ``word/document.xml``;
- package XML that is not UTF-8 (UTF-16/32 BOMs, NUL bytes, undecodable bytes), contains a
  ``<!DOCTYPE`` or ``<!ENTITY`` declaration (case-insensitive) or fails to parse;
- content types that declare macro-enabled documents or no WordprocessingML main part;
- relationships with ``TargetMode="External"`` other than hyperlinks (for example ``oleObject``,
  ``attachedTemplate``, ``frame``, ``externalLink``, remote images); vbaProject relationships;
  UNC or drive-absolute internal targets.

Not checked here: nested archives inside the package (opaque data, never extracted),
``word/document.xml`` well-formedness and its full XML body (worker), and embedded object contents.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Final

from dkms.api.errors import ErrorCode, ProblemError
from dkms.config import Settings

__all__ = ["validate_docx_package"]

REQUIRED_PARTS: Final = ("[Content_Types].xml", "word/document.xml")
MACRO_PART_SUFFIX: Final = "vbaproject.bin"
_MAX_SMALL_PART_BYTES: Final = 1024 * 1024
_PER_ENTRY_RATIO_MIN_BYTES: Final = 64 * 1024
_ENCRYPTED_FLAG: Final = 0x1
_HYPERLINK_TYPE: Final = "hyperlink"
# Relationship types (local name, lower-cased) that are refused whatever their TargetMode.
_DENIED_RELATIONSHIP_TYPES: Final = frozenset({"vbaproject", "attachedtemplate", "externallink"})
_UTF16_OR_32_BOMS: Final = (b"\xff\xfe", b"\xfe\xff")
_XML_ENCODING_DECL: Final = re.compile(rb"""<\?xml[^>]*encoding\s*=\s*["']([^"']+)["']""", re.I)
_DRIVE_PREFIX: Final = re.compile(r"^[A-Za-z]:")
_NAME_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")


def _invalid(detail: str) -> ProblemError:
    return ProblemError(ErrorCode.INVALID_DOCUMENT, detail)


def validate_docx_package(path: Path, settings: Settings) -> None:
    """Raise ``ProblemError`` (422) unless ``path`` is a structurally safe DOCX package."""
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, EOFError, OSError, ValueError):
        raise _invalid("The file is not a valid DOCX package.") from None
    with archive:
        _check_archive(archive, settings)


def _check_archive(archive: zipfile.ZipFile, settings: Settings) -> None:
    infos = archive.infolist()
    if len(infos) > settings.max_docx_entries:
        raise _invalid("The DOCX package has too many entries.")
    names: set[str] = set()
    total_declared = 0
    total_compressed = 0
    for info in infos:
        name = info.filename
        _check_entry_name(name)
        if name in names:
            raise _invalid("The DOCX package has duplicate entries.")
        names.add(name)
        if info.flag_bits & _ENCRYPTED_FLAG:
            raise _invalid("Encrypted DOCX entries are not supported.")
        if name.lower().endswith(MACRO_PART_SUFFIX):
            raise _invalid("Macro-enabled DOCX content is not accepted.")
        total_declared += info.file_size
        total_compressed += info.compress_size
        if total_declared > settings.max_docx_uncompressed_bytes:
            raise _invalid("The DOCX package exceeds the uncompressed size limit.")
        if info.file_size >= _PER_ENTRY_RATIO_MIN_BYTES and (
            info.compress_size == 0
            or info.file_size > info.compress_size * settings.max_compression_ratio
        ):
            raise _invalid("The DOCX package exceeds the compression ratio limit.")
    if total_declared > 0 and (
        total_compressed == 0 or total_declared > total_compressed * settings.max_compression_ratio
    ):
        raise _invalid("The DOCX package exceeds the compression ratio limit.")

    for required in REQUIRED_PARTS:
        if required not in names:
            raise _invalid("The DOCX package is missing required parts.")

    for info in infos:
        if info.filename == "[Content_Types].xml":
            _check_content_types(_parse_package_xml(_read_small_part(archive, info)))
        elif info.filename.lower().endswith(".rels"):
            _check_relationships(_parse_package_xml(_read_small_part(archive, info)))


def _check_entry_name(name: str) -> None:
    if not name or len(name) > 1024:
        raise _invalid("The DOCX package has an unusable entry name.")
    if "\\" in name or _NAME_CONTROL.search(name) or _DRIVE_PREFIX.match(name):
        raise _invalid("The DOCX package has an unsafe entry path.")
    if name.startswith("/"):
        raise _invalid("The DOCX package has an absolute entry path.")
    segments = name.split("/")
    if any(segment in ("", "..", ".") for segment in segments[:-1]) or segments[-1] in ("..", "."):
        raise _invalid("The DOCX package has an unsafe entry path.")


def _read_small_part(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    try:
        with archive.open(info) as handle:
            data = handle.read(_MAX_SMALL_PART_BYTES + 1)
    except (
        zipfile.BadZipFile,
        NotImplementedError,
        RuntimeError,
        EOFError,
        OSError,
        ValueError,
        zlib.error,
    ):
        raise _invalid("A DOCX package part could not be read.") from None
    if len(data) > _MAX_SMALL_PART_BYTES:
        raise _invalid("A DOCX package part exceeds the package-part size limit.")
    return data


def _parse_package_xml(data: bytes) -> ET.Element:
    """Parse a package part as UTF-8 XML with DTDs and entity declarations refused first."""
    if data.startswith(_UTF16_OR_32_BOMS) or b"\x00" in data:
        raise _invalid("DOCX package XML must be UTF-8.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise _invalid("DOCX package XML must be UTF-8.") from None
    lowered = text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise _invalid("DTD or entity declarations are not accepted in DOCX package parts.")
    declaration = _XML_ENCODING_DECL.search(data[:512])
    if declaration is not None and declaration.group(1).lower() not in (b"utf-8", b"utf8"):
        raise _invalid("DOCX package XML must be UTF-8.")
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError, RecursionError):
        raise _invalid("A DOCX package part is not well-formed XML.") from None


def _local_name(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _check_content_types(root: ET.Element) -> None:
    declared: list[str] = []
    for element in root.iter():
        if _local_name(element.tag) not in ("Default", "Override"):
            continue
        content_type = element.get("ContentType", "").lower()
        if "macroenabled" in content_type:
            raise _invalid("Macro-enabled DOCX content is not accepted.")
        declared.append(content_type)
    if not any("wordprocessingml" in content_type for content_type in declared):
        raise _invalid("The DOCX package has no WordprocessingML content type.")


def _check_relationships(root: ET.Element) -> None:
    for element in root.iter():
        if _local_name(element.tag) != "Relationship":
            continue
        relationship_type = element.get("Type", "").rsplit("/", 1)[-1].lower()
        if relationship_type in _DENIED_RELATIONSHIP_TYPES:
            raise _invalid("This DOCX relationship type is not accepted.")
        target = element.get("Target", "")
        mode = element.get("TargetMode", "").strip().lower()
        if mode == "external":
            if relationship_type != _HYPERLINK_TYPE:
                raise _invalid("External DOCX relationships are not accepted.")
            continue
        # Relative targets such as "../customXml/item1.xml" are normal; UNC and drive-absolute
        # internal targets are never legitimate package references.
        if target.startswith("//") or "\\" in target or _DRIVE_PREFIX.match(target):
            raise _invalid("A DOCX relationship target is unsafe.")
