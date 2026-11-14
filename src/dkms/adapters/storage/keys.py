"""Server-generated object keys for originals (plan sections 6, 8.1).

Layout: ``originals/<sha256(tenant_id)>/<document_id>/<version_id>``.

Derived extraction artifacts (MVP-021a) use ``derived/<sha256(tenant)>/<document_id>/<version_id>/
<generation_id>/extraction.json``. The generation ID is unique per claim, so an attempt never
overwrites another attempt's artifact.

Only the SHA-256 of the opaque tenant identifier and the generated document/version UUIDs
appear in a key. Raw tenant IDs, subject IDs, user filenames, collection IDs and any other
user-derived text never reach an object key. There are no "directories" that represent
collections: collection membership lives only in the database.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from uuid import UUID

ORIGINALS_PREFIX = "originals/"
DERIVED_PREFIX = "derived/"
DERIVED_EXTRACTION_FILENAME = "extraction.json"


def _tenant_segment(tenant_id: str) -> str:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id must be a non-empty string")
    return hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()


def _uuid_segment(value: UUID | str, name: str) -> str:
    try:
        parsed = value if isinstance(value, UUID) else UUID(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a UUID") from exc
    return str(parsed)


def object_key_prefix_for_cleanup(tenant_id: str, document_id: UUID | str | None = None) -> str:
    """Return the listing prefix covering one tenant (or one document of that tenant).

    The trailing slash is part of the prefix so that a document UUID cannot match a longer
    sibling UUID by string prefix.
    """
    prefix = f"{ORIGINALS_PREFIX}{_tenant_segment(tenant_id)}/"
    if document_id is None:
        return prefix
    return f"{prefix}{_uuid_segment(document_id, 'document_id')}/"


def original_object_key(tenant_id: str, document_id: UUID | str, version_id: UUID | str) -> str:
    """Return the immutable server key for one original version."""
    return (
        f"{ORIGINALS_PREFIX}{_tenant_segment(tenant_id)}/"
        f"{_uuid_segment(document_id, 'document_id')}/"
        f"{_uuid_segment(version_id, 'version_id')}"
    )


def derived_document_prefix(tenant_id: str, document_id: UUID | str) -> str:
    """Return the prefix covering every derived object of one document (S11-016d, F-08).

    ``derived/<sha256(tenant)>/<document_id>/``. It spans all versions and generations, so a
    listing under it finds derived objects that no database row locates (for example an object
    written before a crash, before its generation row). The trailing slash is part of the prefix.
    """
    return (
        f"{DERIVED_PREFIX}{_tenant_segment(tenant_id)}/{_uuid_segment(document_id, 'document_id')}/"
    )


def derived_generation_prefix(
    tenant_id: str,
    document_id: UUID | str,
    version_id: UUID | str,
    generation_id: UUID | str,
) -> str:
    """Return the prefix covering every derived object of one generation (MVP-029a).

    ``derived/<sha256(tenant)>/<document_id>/<version_id>/<generation_id>/``. The trailing slash
    is part of the prefix, so a generation UUID cannot match a longer sibling by string prefix.
    """
    return (
        f"{DERIVED_PREFIX}{_tenant_segment(tenant_id)}/"
        f"{_uuid_segment(document_id, 'document_id')}/"
        f"{_uuid_segment(version_id, 'version_id')}/"
        f"{_uuid_segment(generation_id, 'generation_id')}/"
    )


def derived_artifact_key(
    tenant_id: str,
    document_id: UUID | str,
    version_id: UUID | str,
    generation_id: UUID | str,
) -> str:
    """Return the private key of one generation's structured extraction JSON (MVP-021a)."""
    return (
        derived_generation_prefix(tenant_id, document_id, version_id, generation_id)
        + DERIVED_EXTRACTION_FILENAME
    )


@dataclass(frozen=True)
class ParsedOriginalKey:
    """The components of a server-generated original key (MVP-029a).

    ``tenant_hash`` is the lowercase SHA-256 hex of the opaque tenant ID, as stored in the key.
    The raw tenant ID is never recoverable from a key, so a sweep compares by builder output.
    """

    tenant_hash: str
    document_id: UUID
    version_id: UUID


# Canonical text only: lowercase hex, hyphenated UUIDs, exactly four segments. ``fullmatch`` leaves
# no room for a trailing newline, a trailing slash, an extra segment, ``..`` or whitespace.
_CANONICAL_ORIGINAL_KEY = re.compile(
    r"originals/"
    r"(?P<tenant>[0-9a-f]{64})/"
    r"(?P<document>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/"
    r"(?P<version>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)


def parse_original_key(key: str) -> ParsedOriginalKey | None:
    """Parse ``originals/<64 lowercase hex>/<uuid>/<uuid>`` exactly, else return None.

    Any other shape is None: other prefixes, derived keys, wrong hash length, uppercase hex or
    UUIDs, extra or empty segments, traversal, trailing slash and whitespace. A key that parses
    here may still be foreign to an operation; use ``original_key_matches`` for that check.
    """
    if not isinstance(key, str):
        return None
    match = _CANONICAL_ORIGINAL_KEY.fullmatch(key)
    if match is None:
        return None
    return ParsedOriginalKey(
        tenant_hash=match.group("tenant"),
        document_id=UUID(match.group("document")),
        version_id=UUID(match.group("version")),
    )


def original_key_matches(
    key: str,
    tenant_id: str,
    document_id: UUID | str,
    version_id: UUID | str,
) -> bool:
    """True only when ``key`` equals the builder output for these inputs (MVP-029a).

    Invalid inputs raise nothing and simply do not match.
    """
    if not isinstance(key, str):
        return False
    try:
        expected = original_object_key(tenant_id, document_id, version_id)
    except ValueError:
        return False
    return key == expected
