"""S11-013c: parsing of the RFC 9530 Content-Digest header (sha-256 member only)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import AsyncIterator

import pytest

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.upload.receiver import parse_content_digest_sha256, receive_upload
from dkms.config import Settings
from fixtures.uploads.builders import CONTENT_TYPE, upload_body

PAYLOAD = b"Solicitud de permiso.\n"
SHA256_HEX = hashlib.sha256(PAYLOAD).hexdigest()


def _member(name: str, digest: bytes) -> str:
    return f"{name}=:{base64.b64encode(digest).decode('ascii')}:"


def test_absent_header_means_no_claim() -> None:
    assert parse_content_digest_sha256(None) is None
    assert parse_content_digest_sha256("") is None


def test_sha256_member_is_returned_as_lowercase_hex() -> None:
    header = _member("sha-256", hashlib.sha256(PAYLOAD).digest())
    assert parse_content_digest_sha256(header) == SHA256_HEX


def test_sha256_member_is_found_among_other_algorithms_and_whitespace() -> None:
    header = ", ".join(
        [
            _member("sha-512", hashlib.sha512(PAYLOAD).digest()),
            _member("sha-256", hashlib.sha256(PAYLOAD).digest()),
        ]
    )
    assert parse_content_digest_sha256(header) == SHA256_HEX


def test_other_algorithms_only_are_ignored() -> None:
    header = _member("sha-512", hashlib.sha512(PAYLOAD).digest())
    assert parse_content_digest_sha256(header) is None


@pytest.mark.parametrize(
    "header",
    [
        "sha-256=:AAAA:",
        "sha-256=" + base64.b64encode(hashlib.sha256(PAYLOAD).digest()).decode("ascii"),
        "sha-256=:" + "A" * 43 + "=:extra",
        "sha-256=:" + "!" * 43 + "=:",
        "sha-256=:" + base64.b64encode(hashlib.sha512(PAYLOAD).digest()).decode("ascii") + ":",
        _member("sha-256", hashlib.sha256(b"a").digest())
        + ", "
        + _member("sha-256", hashlib.sha256(b"b").digest()),
    ],
)
def test_malformed_or_duplicate_sha256_member_is_422_without_echo(header: str) -> None:
    with pytest.raises(ProblemError) as raised:
        parse_content_digest_sha256(header)
    assert raised.value.code == ErrorCode.VALIDATION_ERROR
    assert raised.value.status == 422
    assert header not in raised.value.detail


def test_body_digest_covers_every_received_byte_including_multipart_framing() -> None:
    """The receiver hashes the whole body as streamed, regardless of chunk boundaries (S11-013c)."""
    body = upload_body(PAYLOAD, filename="guide.txt", metadata=b'{"title": "Permiso"}')
    chunks = [body[index : index + 7] for index in range(0, len(body), 7)]

    async def chunk_stream() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    async def receive() -> tuple[str, str]:
        async with receive_upload(
            chunk_stream(),
            content_type=CONTENT_TYPE,
            settings=Settings(_env_file=None),
        ) as received:
            return received.body_sha256, received.sha256

    body_sha256, file_sha256 = asyncio.run(receive())

    assert body_sha256 == hashlib.sha256(body).hexdigest()
    assert file_sha256 == SHA256_HEX, "the file digest still covers the file part only"
    assert body_sha256 != file_sha256
