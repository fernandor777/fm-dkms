"""Object store port for immutable originals (plan sections 6, 8.1)."""

from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Protocol


@dataclass(frozen=True)
class StoredObject:
    key: str
    checksum_sha256: str
    size_bytes: int
    content_type: str


class ObjectStore(Protocol):
    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        *,
        size_bytes: int,
        sha256: str,
        content_type: str,
    ) -> StoredObject: ...

    def open_stream(self, key: str) -> AbstractContextManager[BinaryIO]: ...

    def stat(self, key: str) -> StoredObject: ...

    def iter_objects(self, prefix: str, *, older_than: datetime) -> Iterator[StoredObject]: ...

    def delete(self, key: str) -> None: ...  # internal cleanup only
