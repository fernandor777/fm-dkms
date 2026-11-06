"""Adapter-level storage errors and sanitized mapping of botocore failures (MVP-010).

Port exceptions (``StorageError``, ``StorageNotFound``, ``StorageUnavailable``,
``StorageConflict``) live in ``dkms.ports.object_store``. Messages here are fixed strings:
they never include endpoints, bucket names, credentials, object keys or raw SDK text.
"""

from __future__ import annotations

import logging
from typing import Any

from botocore.exceptions import (  # type: ignore[import-untyped]
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    IncompleteReadError,
    NoCredentialsError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from botocore.exceptions import ConnectionError as BotoConnectionError

from dkms.ports.object_store import StorageError, StorageNotFound, StorageUnavailable

logger = logging.getLogger(__name__)

NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
UNAVAILABLE_CODES = frozenset(
    {
        "NoSuchBucket",
        "SlowDown",
        "Throttling",
        "ThrottlingException",
        "RequestTimeout",
        "RequestTimeoutException",
        "ServiceUnavailable",
        "InternalError",
    }
)
PRECONDITION_FAILED_CODES = frozenset({"PreconditionFailed", "412"})
# 409 on a conditional write means a concurrent write to the same key; a retry reaches the
# 412 path and compares the stored object instead of overwriting it.
CONFLICT_RETRY_CODES = frozenset({"ConditionalRequestConflict", "OperationAborted"})
# Transport failures only. Every other botocore exception is a local/client-side error
# (parameter validation, invalid headers, bad config) and is non-retryable.
CONNECTIVITY_ERRORS: tuple[type[BaseException], ...] = (
    BotoConnectionError,
    ConnectionClosedError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)


class StorageIntegrityError(StorageError):
    """Stream bytes do not match the declared size or SHA-256 (nothing was stored)."""


class StorageObjectError(StorageError):
    """A stored object is missing DKMS checksum metadata or disagrees with it (corrupt/foreign)."""


def error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def http_status(exc: ClientError) -> int:
    value: Any = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    return int(value) if isinstance(value, int) else 0


def is_precondition_failed(exc: ClientError) -> bool:
    return error_code(exc) in PRECONDITION_FAILED_CODES or http_status(exc) == 412


def is_not_found(exc: ClientError) -> bool:
    return error_code(exc) in NOT_FOUND_CODES or http_status(exc) == 404


def map_error(exc: BaseException, *, operation: str, key_ref: str | None = None) -> StorageError:
    """Translate an SDK exception into a typed, sanitized port exception.

    Object-level 404s map to ``StorageNotFound``; transport failures, timeouts, throttling,
    409 conditional-write conflicts, 5xx and a missing bucket map to ``StorageUnavailable``;
    local botocore errors (validation, headers, config) and other client errors map to a
    non-retryable ``StorageError``. Only the exception class name and error code are logged.
    """
    if isinstance(exc, ClientError):
        code = error_code(exc)
        if code == "NoSuchBucket":
            logger.warning("storage %s unavailable: bucket not found", operation)
            return StorageUnavailable("object storage is unavailable")
        if is_not_found(exc):
            logger.debug("storage %s: object not found (key ref %s)", operation, key_ref)
            return StorageNotFound("object not found")
        if (
            code in UNAVAILABLE_CODES
            or code in CONFLICT_RETRY_CODES
            or http_status(exc) == 409
            or 500 <= http_status(exc) < 600
        ):
            logger.warning("storage %s unavailable: code=%s key_ref=%s", operation, code, key_ref)
            return StorageUnavailable("object storage is unavailable")
        logger.warning("storage %s failed: code=%s key_ref=%s", operation, code, key_ref)
        return StorageError("object storage request failed")
    if isinstance(exc, NoCredentialsError):
        logger.warning("storage %s: no credentials configured", operation)
        return StorageError("object storage credentials are not configured")
    if isinstance(exc, CONNECTIVITY_ERRORS):
        logger.warning("storage %s unavailable: %s", operation, type(exc).__name__)
        return StorageUnavailable("object storage is unavailable")
    if isinstance(exc, BotoCoreError):
        logger.warning("storage %s failed locally: %s", operation, type(exc).__name__)
        return StorageError("object storage request failed")
    raise exc
