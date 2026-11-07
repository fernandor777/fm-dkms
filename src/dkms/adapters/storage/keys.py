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


def derived_artifact_key(
    tenant_id: str,
    document_id: UUID | str,
    version_id: UUID | str,
    generation_id: UUID | str,
) -> str:
    """Return the private key of one generation's structured extraction JSON (MVP-021a)."""
    return (
        f"{DERIVED_PREFIX}{_tenant_segment(tenant_id)}/"
        f"{_uuid_segment(document_id, 'document_id')}/"
        f"{_uuid_segment(version_id, 'version_id')}/"
        f"{_uuid_segment(generation_id, 'generation_id')}/"
        f"{DERIVED_EXTRACTION_FILENAME}"
    )
