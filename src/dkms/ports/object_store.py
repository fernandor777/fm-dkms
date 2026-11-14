"""Object store port for immutable originals (plan sections 6, 8.1)."""

from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Protocol


class StorageError(Exception):
    """Base for typed object-store failures. Messages never carry endpoints, buckets,
    credentials or object keys."""


class StorageNotFound(StorageError):
    """The requested object does not exist."""


class StorageUnavailable(StorageError):
    """The store cannot be reached or refused the request temporarily (retryable)."""


class StorageConflict(StorageError):
    """An object already exists at the key with different content. Never overwritten."""


class StorageVersionsNotListable(StorageError):
    """Object versions cannot be listed: the store does not implement the call, or the credential
    may not list versions. ``reason`` is a fixed token (``unsupported`` or ``access_denied``)."""

    def __init__(self, reason: str) -> None:
        super().__init__("object versions cannot be listed by this store")
        self.reason = reason


@dataclass(frozen=True)
class StoredObject:
    key: str
    checksum_sha256: str
    size_bytes: int
    content_type: str


@dataclass(frozen=True)
class ListedObject:
    """One current object from a prefix listing (no metadata read, no HEAD)."""

    key: str
    size_bytes: int


@dataclass(frozen=True)
class ListedVersion:
    """One entry of a version listing: a stored version or a delete marker (S11-016d)."""

    key: str
    version_id: str
    is_latest: bool
    is_delete_marker: bool
    size_bytes: int  # 0 for a delete marker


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

    def list_objects(self, prefix: str) -> Iterator[ListedObject]:
        """Every current object under ``prefix``, all ages, no metadata check (S11-016d).

        Unlike ``iter_objects`` this does not filter by age and does not skip objects without
        DKMS metadata, so a dry-run plan can see every object it would have to account for.
        """
        ...

    def list_object_versions(self, prefix: str) -> Iterator[ListedVersion]:
        """Every stored version and delete marker under ``prefix`` (S11-016d).

        Raises ``StorageVersionsNotListable`` when the store or the credential cannot list
        versions. The caller reports that explicitly; it never reads it as "no versions".
        """
        ...

    def delete(self, key: str) -> None: ...  # internal cleanup only

    def ping(self) -> None:
        """Bounded reachability check of the bucket (readiness, MVP-028c).

        Returns when the store answers; raises ``StorageUnavailable`` otherwise. Never returns
        object data and never includes endpoints or bucket names in the error.
        """
        ...
