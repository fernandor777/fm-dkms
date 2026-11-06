"""Display filename sanitization and Content-Disposition helpers (MVP-011, used by MVP-014).

Display names are metadata only. They are never used as disk paths: temporary files get
server-generated names and object keys never contain user-supplied text.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final
from urllib.parse import quote

from dkms.domain.documents import MAX_FILENAME_CHARS

__all__ = ["content_disposition_attachment", "sanitize_display_filename"]

MAX_EXTENSION_CHARS: Final = 16
_DRIVE_PREFIX: Final = re.compile(r"^[A-Za-z]:")
_SEPARATORS: Final = re.compile(r"[\\/]")
_LINE_CONTROLS: Final = re.compile(r"[\t\n\r\f\v]")
_WHITESPACE: Final = re.compile(r"\s+")
# Control, format (bidi marks/overrides, ZWJ), surrogate, line/paragraph separators and
# private-use/unassigned code points are removed rather than displayed.
_DROPPED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp", "Co", "Cn"})


def sanitize_display_filename(raw: str) -> str:
    """Return a safe display filename or raise ``ValueError``.

    Steps: NFC; keep only the last path component (both separators) and drop a Windows drive
    prefix; remove control/format/bidi characters; collapse whitespace; reject empty, ``.``
    and ``..`` results; cap at ``MAX_FILENAME_CHARS`` while preserving a short extension.
    """
    if not isinstance(raw, str):  # pragma: no cover - defensive; callers pass str
        raise ValueError("filename must be text")
    text = unicodedata.normalize("NFC", raw)
    text = _LINE_CONTROLS.sub(" ", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in _DROPPED_CATEGORIES)
    name = _SEPARATORS.split(text)[-1]
    name = _DRIVE_PREFIX.sub("", name)
    name = _WHITESPACE.sub(" ", name).strip(" ")
    if name.strip(". ") == "":
        raise ValueError("filename is empty or a relative directory marker")
    if len(name) > MAX_FILENAME_CHARS:
        name = _truncate_keeping_extension(name)
    return name


def _truncate_keeping_extension(name: str) -> str:
    dot = name.rfind(".")
    extension = name[dot:] if dot > 0 and len(name) - dot <= MAX_EXTENSION_CHARS else ""
    stem = name[: MAX_FILENAME_CHARS - len(extension)].rstrip(" .")
    result = (stem + extension)[:MAX_FILENAME_CHARS]
    if result.strip(". ") == "":
        raise ValueError("filename is empty after truncation")
    return result


def content_disposition_attachment(filename: str) -> str:
    """Build a ``Content-Disposition: attachment`` value that is safe for any display name.

    The output is ASCII only. ``filename`` carries an ASCII fallback (non-ASCII, quotes,
    backslashes and controls replaced by underscores) and ``filename*`` carries the full
    sanitized name as RFC 5987 UTF-8 percent-encoding. No CR, LF or unescaped quote can reach
    the header. Raises ``ValueError`` when the name is unusable.
    """
    safe = sanitize_display_filename(filename)
    fallback = "".join(
        ch if ch.isascii() and ch.isprintable() and ch not in '"\\;' else "_" for ch in safe
    ).strip(" ")
    if fallback.strip("._ ") == "":
        fallback = "download"
    encoded = quote(safe, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"
