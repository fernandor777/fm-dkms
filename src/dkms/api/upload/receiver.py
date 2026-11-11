"""Bounded streaming multipart receiver (MVP-011, plan 7.2 and 8.1 step 1).

``receive_upload`` parses ``multipart/form-data`` from an async byte stream with python-multipart's
low-level ``MultipartParser``. Starlette's ``request.form()`` is deliberately not used: it spools
unbounded file parts. Exactly two parts are accepted:

- ``file``: one file part, streamed into a private temporary file while hashing (SHA-256) and
  counting bytes, aborted at ``max_upload_bytes``.
- ``metadata``: one plain form field (JSON), buffered up to ``metadata_max_bytes``.

Every temporary artifact lives in a private ``mkdtemp`` directory that is removed when the
``async with`` block exits, on success, error, client disconnect or cancellation.

Format validation (``validation.py``) runs after this step and before any 202 response.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import IO, Final

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.requests import ClientDisconnect, Request
from starlette.types import Message, Receive

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.upload.filenames import sanitize_display_filename
from dkms.api.upload.limits import upload_max_body_bytes
from dkms.config import Settings

__all__ = [
    "ReceivedUpload",
    "UploadClientDisconnected",
    "asgi_body_chunks",
    "multipart_boundary",
    "parse_content_digest_sha256",
    "parse_metadata_json",
    "receive_upload",
    "request_body_chunks",
]

TEMP_DIR_PREFIX: Final = "dkms-upload-"
CHUNK_BYTES: Final = 64 * 1024
FILE_PART_NAME: Final = "file"
METADATA_PART_NAME: Final = "metadata"
MAX_PARTS: Final = 2
MAX_PART_HEADER_COUNT: Final = 4
MAX_PART_HEADER_BYTES: Final = 4096
MAX_BOUNDARY_BYTES: Final = 70
_ALLOWED_PART_HEADERS: Final = frozenset({b"content-disposition", b"content-type"})
_METADATA_MEDIA_TYPES: Final = frozenset({b"application/json", b"text/plain"})
_HEADER_CONTROL: Final = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
# RFC 9530 byte sequence of a 32-byte sha-256 digest: 43 base64 characters and one '='.
_CONTENT_DIGEST_SHA256: Final = re.compile(r":([A-Za-z0-9+/]{43}=):")
_UNKNOWN_FIELD: Final = "unknown field"
# Server-owned names: reported by name when a client sends them (fixed list, never user text).
_RESERVED_METADATA_FIELDS: Final = frozenset(
    {
        "tenant_id",
        "owner_user_id",
        "owner",
        "current_version_id",
        "search_version_id",
        "parent_id",
        "object_key",
        "version_number",
        "document_id",
        "version_id",
        "id",
    }
)


class UploadClientDisconnected(Exception):
    """The client closed the connection before the upload was complete."""


@dataclass(frozen=True)
class ReceivedUpload:
    """A streamed, hashed file in a private temp directory plus the raw metadata field.

    ``file_path`` and ``temp_dir`` are only valid inside the ``receive_upload`` block; the
    directory is removed on exit. ``display_filename`` is already sanitized.
    """

    temp_dir: Path
    file_path: Path
    display_filename: str
    declared_content_type: str | None
    size_bytes: int
    sha256: str
    metadata: bytes
    # sha-256 of every byte of the request body as streamed, multipart framing included (S11-013c).
    body_sha256: str


class _Kind(StrEnum):
    FILE = "file"
    METADATA = "metadata"


def _malformed(detail: str) -> ProblemError:
    return ProblemError(ErrorCode.VALIDATION_ERROR, detail)


def _too_large(detail: str) -> ProblemError:
    return ProblemError(ErrorCode.UPLOAD_LIMIT_EXCEEDED, detail)


def parse_content_digest_sha256(value: str | None) -> str | None:
    """Return the ``sha-256`` member of an RFC 9530 ``Content-Digest`` header as lowercase hex.

    None when the header is absent or has no ``sha-256`` member. Other algorithms are ignored.
    A ``sha-256`` member that is not a 32-byte base64 byte sequence, or a second ``sha-256``
    member, is a 422 ``VALIDATION_ERROR``. The submitted value is never echoed back.
    """
    if value is None:
        return None
    digests: list[str] = []
    for member in value.split(","):
        name, _, rest = member.strip().partition("=")
        if name.strip() != "sha-256":
            continue
        match = _CONTENT_DIGEST_SHA256.fullmatch(rest.strip())
        if match is None:
            raise _malformed_digest()
        try:
            digests.append(base64.b64decode(match.group(1), validate=True).hex())
        except ValueError:
            raise _malformed_digest() from None
    if len(digests) > 1:
        raise _malformed_digest()
    return digests[0] if digests else None


def _malformed_digest() -> ProblemError:
    return ProblemError(ErrorCode.VALIDATION_ERROR, "The Content-Digest header is malformed.")


def multipart_boundary(content_type: str | None) -> bytes:
    """Return the multipart boundary, or raise 415 (wrong media) / 422 (bad boundary)."""
    unsupported = ProblemError(
        ErrorCode.UNSUPPORTED_FILE_TYPE, "The request body must be multipart/form-data."
    )
    if not content_type:
        raise unsupported
    try:
        media, params = parse_options_header(content_type)
    except (ValueError, UnicodeError, TypeError, IndexError):
        raise unsupported from None
    if media.strip().lower() != b"multipart/form-data":
        raise unsupported
    boundary = params.get(b"boundary", b"")
    if not boundary or len(boundary) > MAX_BOUNDARY_BYTES:
        raise _malformed("The multipart boundary is missing or invalid.")
    return boundary


async def asgi_body_chunks(receive: Receive) -> AsyncIterator[bytes]:
    """Yield request body chunks from an ASGI ``receive`` callable.

    Raises ``UploadClientDisconnected`` on ``http.disconnect`` so the receiver can clean up.
    """
    while True:
        message: Message = await receive()
        kind = message["type"]
        if kind == "http.disconnect":
            raise UploadClientDisconnected()
        if kind != "http.request":
            continue
        body = message.get("body", b"")
        if body:
            yield body
        if not message.get("more_body", False):
            return


async def request_body_chunks(request: Request) -> AsyncIterator[bytes]:
    """Yield request body chunks; a client disconnect raises ``UploadClientDisconnected``."""
    try:
        async for chunk in request.stream():
            yield chunk
    except ClientDisconnect:
        raise UploadClientDisconnected() from None


@asynccontextmanager
async def receive_upload(
    chunks: AsyncIterator[bytes],
    *,
    content_type: str | None,
    settings: Settings,
    temp_root: Path | None = None,
) -> AsyncIterator[ReceivedUpload]:
    """Stream one multipart upload into a private temp directory.

    Usage::

        async with receive_upload(asgi_body_chunks(receive), content_type=ct, settings=s) as up:
            ...  # validate and hand off while the temp file still exists

    The temp directory is removed in ``finally``, including on exceptions and cancellation.
    """
    boundary = multipart_boundary(content_type)
    temp_dir = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX, dir=temp_root))
    collector = _UploadCollector(
        boundary=boundary,
        temp_dir=temp_dir,
        max_upload_bytes=settings.max_upload_bytes,
        max_metadata_bytes=settings.metadata_max_bytes,
        max_body_bytes=upload_max_body_bytes(settings),
    )
    try:
        await collector.consume(chunks)
        yield collector.finish()
    finally:
        collector.close()
        shutil.rmtree(temp_dir, ignore_errors=True)


class _UploadCollector:
    """python-multipart callbacks that enforce part rules, sizes and hashing."""

    def __init__(
        self,
        *,
        boundary: bytes,
        temp_dir: Path,
        max_upload_bytes: int,
        max_metadata_bytes: int,
        max_body_bytes: int,
    ) -> None:
        self._boundary = boundary
        self._temp_dir = temp_dir
        self._max_upload = max_upload_bytes
        self._max_metadata = max_metadata_bytes
        self._max_body = max_body_bytes
        self._body_bytes = 0
        self._body_hasher = hashlib.sha256()
        self._part_count = 0
        self._seen: set[str] = set()
        self._headers: dict[bytes, bytes] = {}
        self._kind: _Kind | None = None
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._file: IO[bytes] | None = None
        self._file_path: Path | None = None
        self._hasher = hashlib.sha256()
        self._file_size = 0
        self._display_filename: str | None = None
        self._declared_content_type: str | None = None
        self._metadata = bytearray()
        # Set by python-multipart's on_end, i.e. only once the closing boundary was seen.
        self._ended = False

    # -- driving the parser -------------------------------------------------------------

    async def consume(self, chunks: AsyncIterator[bytes]) -> None:
        parser = MultipartParser(
            self._boundary,
            {
                "on_part_begin": self._on_part_begin,
                "on_header_begin": self._on_header_begin,
                "on_header_field": self._on_header_field,
                "on_header_value": self._on_header_value,
                "on_header_end": self._on_header_end,
                "on_headers_finished": self._on_headers_finished,
                "on_part_data": self._on_part_data,
                "on_part_end": self._on_part_end,
                "on_end": self._on_end,
            },
            max_header_count=MAX_PART_HEADER_COUNT,
            max_header_size=MAX_PART_HEADER_BYTES,
        )
        try:
            async for chunk in chunks:
                self._body_bytes += len(chunk)
                if self._body_bytes > self._max_body:
                    raise _too_large("The request body exceeds the upload limit.")
                # Every body byte, including the framing, is covered by the Content-Digest.
                self._body_hasher.update(chunk)
                parser.write(chunk)
            parser.finalize()
        except FormParserError:
            raise _malformed("The multipart body is malformed.") from None

    def finish(self) -> ReceivedUpload:
        if not self._ended or self._file is not None:
            raise _malformed("The multipart body is incomplete.")
        if self._seen != {FILE_PART_NAME, METADATA_PART_NAME}:
            raise _malformed("The request must contain exactly one file and one metadata part.")
        if self._file_path is None or self._display_filename is None:  # pragma: no cover
            raise _malformed("The request must contain exactly one file and one metadata part.")
        return ReceivedUpload(
            temp_dir=self._temp_dir,
            file_path=self._file_path,
            display_filename=self._display_filename,
            declared_content_type=self._declared_content_type,
            size_bytes=self._file_size,
            sha256=self._hasher.hexdigest(),
            metadata=bytes(self._metadata),
            body_sha256=self._body_hasher.hexdigest(),
        )

    def close(self) -> None:
        if self._file is not None:
            with suppress(OSError):
                self._file.close()
            self._file = None

    # -- part callbacks -----------------------------------------------------------------

    def _on_part_begin(self) -> None:
        self._part_count += 1
        if self._part_count > MAX_PARTS:
            raise _malformed("The multipart body has more parts than allowed.")
        self._headers = {}
        self._kind = None

    def _on_header_begin(self) -> None:
        self._header_name = bytearray()
        self._header_value = bytearray()

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name.extend(data[start:end])
        if len(self._header_name) > MAX_PART_HEADER_BYTES:
            raise _malformed("A part header is too long.")

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value.extend(data[start:end])
        if len(self._header_value) > MAX_PART_HEADER_BYTES:
            raise _malformed("A part header is too long.")

    def _on_header_end(self) -> None:
        name = bytes(self._header_name).strip().lower()
        value = bytes(self._header_value).strip()
        if name not in _ALLOWED_PART_HEADERS:
            raise _malformed("A part header is not allowed.")
        if _HEADER_CONTROL.search(value) is not None:
            raise _malformed("A part header contains control characters.")
        if name in self._headers:
            raise _malformed("A part header is duplicated.")
        self._headers[name] = value

    def _on_headers_finished(self) -> None:
        disposition = self._headers.get(b"content-disposition")
        if disposition is None:
            raise _malformed("A part has no Content-Disposition header.")
        disposition_type, params = _parse_header_params(disposition)
        if disposition_type.strip().lower() != b"form-data":
            raise _malformed("A part is not form-data.")
        raw_name = params.get(b"name")
        if raw_name is None:
            raise _malformed("A part has no name.")
        name = _decode_text(raw_name)
        media = self._headers.get(b"content-type", b"").split(b";")[0].strip().lower()
        if not media.isascii():
            raise _malformed("A part media type is not ASCII.")
        if media.startswith(b"multipart/"):
            raise _malformed("Nested multipart parts are not accepted.")
        if name in self._seen:
            raise _malformed("A multipart part is duplicated.")

        raw_filename = params.get(b"filename")
        if name == FILE_PART_NAME:
            if raw_filename is None:
                raise _malformed("The file part has no filename.")
            try:
                self._display_filename = sanitize_display_filename(_decode_text(raw_filename))
            except ValueError:
                raise _malformed("The file part has an unusable filename.") from None
            self._declared_content_type = media.decode("ascii") if media else None
            self._open_file()
            self._kind = _Kind.FILE
        elif name == METADATA_PART_NAME:
            if raw_filename is not None:
                raise _malformed("The metadata part must be a form field, not a file.")
            if media and media not in _METADATA_MEDIA_TYPES:
                raise _malformed("The metadata part has an unsupported content type.")
            self._kind = _Kind.METADATA
        else:
            raise _malformed("The multipart body has an unknown part.")
        self._seen.add(name)

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if self._kind is _Kind.FILE:
            self._file_size += len(chunk)
            if self._file_size > self._max_upload:
                raise _too_large("The file exceeds the upload size limit.")
            if self._file is None:  # pragma: no cover - set by _open_file
                raise _malformed("The multipart body is malformed.")
            self._hasher.update(chunk)
            self._file.write(chunk)
        elif self._kind is _Kind.METADATA:
            if len(self._metadata) + len(chunk) > self._max_metadata:
                raise _too_large("The metadata field exceeds the size limit.")
            self._metadata.extend(chunk)
        else:  # pragma: no cover - data is only delivered after classification
            raise _malformed("The multipart body is malformed.")

    def _on_part_end(self) -> None:
        if self._kind is _Kind.FILE:
            self.close()
        self._kind = None

    def _on_end(self) -> None:
        self._ended = True

    def _open_file(self) -> None:
        # Server-generated name inside the private directory; the client filename is never used.
        descriptor, raw_path = tempfile.mkstemp(
            dir=self._temp_dir, prefix="upload-", suffix=".part"
        )
        self._file = os.fdopen(descriptor, "wb")
        self._file_path = Path(raw_path)


def _parse_header_params(value: bytes) -> tuple[bytes, dict[bytes, bytes]]:
    """Parse ``type; key="value"`` header parameters; malformed input is a 422.

    Raw UTF-8 in parameter values (for example ``filename="ñ.txt"``) is allowed and decoded
    later with strict UTF-8.
    """
    try:
        return parse_options_header(value)
    except (ValueError, UnicodeError, TypeError, IndexError):
        raise _malformed("A part header could not be parsed.") from None


def _decode_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _malformed("A multipart header value is not valid UTF-8.") from None


def parse_metadata_json[ModelT: BaseModel](
    raw: bytes, model: type[ModelT], settings: Settings
) -> ModelT:
    """Parse the multipart ``metadata`` field into a strict request model.

    Failures are 413 for size (``UPLOAD_LIMIT_EXCEEDED``) and 422 ``VALIDATION_ERROR`` for
    everything else. Details name only known field names or "unknown field"; submitted values
    are never echoed.
    """
    if len(raw) > settings.metadata_max_bytes:
        raise _too_large("The metadata field exceeds the size limit.")
    invalid = ProblemError(ErrorCode.VALIDATION_ERROR, "Metadata must be a UTF-8 JSON object.")
    try:
        text = raw.decode("utf-8").removeprefix("﻿")
    except UnicodeDecodeError:
        raise invalid from None
    try:
        payload = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject)
    except (ValueError, RecursionError):
        raise invalid from None
    if not isinstance(payload, dict):
        raise invalid
    try:
        return model.model_validate(payload)
    except PydanticValidationError as exc:
        known = set(model.model_fields) | _RESERVED_METADATA_FIELDS
        problems: list[str] = []
        for error in exc.errors(include_input=False, include_context=False, include_url=False):
            loc = error["loc"]
            field = str(loc[0]) if loc and str(loc[0]) in known else _UNKNOWN_FIELD
            reason = "is not allowed" if error["type"] == "extra_forbidden" else "is invalid"
            if error["type"] == "missing":
                reason = "is required"
            problems.append(f"{field} {reason}")
        detail = "Metadata failed validation: " + "; ".join(sorted(set(problems)))
        raise ProblemError(ErrorCode.VALIDATION_ERROR, detail[:500]) from None


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject(_: str) -> object:
    raise ValueError("non-finite number")
