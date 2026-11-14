"""Audit vocabulary written to ``audit_events.action`` / ``audit_events.outcome`` (MVP-028b1).

These strings are persisted and form the audit contract: never rename or re-value one. Services
import the constants instead of writing literals.

``query_hash`` is the only derivative of search text that may reach the audit table: a keyed,
tenant-scoped HMAC over the normalised query. The query text itself is never stored or logged.
"""

from __future__ import annotations

import hashlib
import hmac
import unicodedata
from typing import Final
from uuid import UUID

# Outcomes
SUCCESS: Final = "SUCCESS"
FAILURE: Final = "FAILURE"
DENIED: Final = "DENIED"

# Mutations (same transaction as the change)
DOCUMENT_CREATED: Final = "DOCUMENT_CREATED"
VERSION_APPENDED: Final = "VERSION_APPENDED"
COLLECTION_CREATED: Final = "COLLECTION_CREATED"
COLLECTION_UPDATED: Final = "COLLECTION_UPDATED"
COLLECTION_ARCHIVED: Final = "COLLECTION_ARCHIVED"
COLLECTION_DOCUMENT_ATTACHED: Final = "COLLECTION_DOCUMENT_ATTACHED"
COLLECTION_DOCUMENT_DETACHED: Final = "COLLECTION_DOCUMENT_DETACHED"
# Visibility changes (S11-011c). Metadata holds the old and new value only, never a title.
DOCUMENT_VISIBILITY_CHANGED: Final = "DOCUMENT_VISIBILITY_CHANGED"
COLLECTION_VISIBILITY_CHANGED: Final = "COLLECTION_VISIBILITY_CHANGED"
# Validity dates (S11-015c). Metadata holds {"old": {valid_from, valid_to}, "new": {...}} as ISO
# dates or null. No title.
DOCUMENT_VALIDITY_CHANGED: Final = "DOCUMENT_VALIDITY_CHANGED"
# Relations (S11-015c). Audit row document_id is the source. Metadata holds the target document ID
# and the relation type only.
DOCUMENT_RELATION_ADDED: Final = "DOCUMENT_RELATION_ADDED"
DOCUMENT_RELATION_REMOVED: Final = "DOCUMENT_RELATION_REMOVED"
REINDEX_REQUESTED: Final = "REINDEX_REQUESTED"
INDEX_PUBLISHED: Final = "INDEX_PUBLISHED"

# Reads and downloads (short separate transactions)
DOCUMENT_READ: Final = "DOCUMENT_READ"
DOCUMENT_LISTED: Final = "DOCUMENT_LISTED"
VERSION_LISTED: Final = "VERSION_LISTED"
PROCESSING_READ: Final = "PROCESSING_READ"
EXTRACTION_READ: Final = "EXTRACTION_READ"
CHUNKS_READ: Final = "CHUNKS_READ"
COLLECTION_READ: Final = "COLLECTION_READ"
COLLECTION_LISTED: Final = "COLLECTION_LISTED"
VERSION_DOWNLOADED: Final = "VERSION_DOWNLOADED"
DOWNLOAD_FAILED: Final = "DOWNLOAD_FAILED"
ACCESS_DENIED: Final = "ACCESS_DENIED"

# Upload rejections (short separate transactions; metadata carries the error code only)
UPLOAD_REJECTED: Final = "UPLOAD_REJECTED"

# Search (MVP-028b2): one row per search request that reached the service
SEARCH_EXECUTED: Final = "SEARCH_EXECUTED"

# Worker terminalization (same transaction as the job transition, actor system:worker)
JOB_DEAD: Final = "JOB_DEAD"

# Upload reconciliation (MVP-029b; actor system:reconcile, same transaction as the DB change).
# UPLOAD_ABANDONED is written with the IN_PROGRESS -> ABANDONED transition. ORIGINAL_ORPHAN_DELETED
# is written in its own transaction after an unreferenced original was deleted from storage.
UPLOAD_ABANDONED: Final = "UPLOAD_ABANDONED"
ORIGINAL_ORPHAN_DELETED: Final = "ORIGINAL_ORPHAN_DELETED"

# Generation reconciliation (MVP-029c; actor system:reconcile). GENERATION_ABANDONED is written with
# the BUILDING -> FAILED transition (metadata carries the error code). GENERATION_OUTPUT_DELETED is
# written in its own transaction after the derived objects of a FAILED generation were deleted.
GENERATION_ABANDONED: Final = "GENERATION_ABANDONED"
GENERATION_OUTPUT_DELETED: Final = "GENERATION_OUTPUT_DELETED"

# REFRESH_LEXICAL backfill (S11-014e4; actor system:reconcile, the operator CLI identity). One row
# per tenant and per committed wave, in the same transaction as the inserted jobs. Metadata holds
# counts and the retry flag only: no document, version, generation or job identifiers.
REFRESH_LEXICAL_ENQUEUED: Final = "REFRESH_LEXICAL_ENQUEUED"

_QUERY_HASH_CONTEXT: Final = b"dkms-audit-query-v1|"


def normalise_query(query: str) -> str:
    """NFKC, whitespace collapsed to single spaces and trimmed, then casefolded."""
    collapsed = " ".join(unicodedata.normalize("NFKC", query).split())
    return collapsed.casefold()


def query_hash(key: bytes, tenant_id: str | UUID, query: str) -> str:
    """Keyed, tenant-scoped digest of a normalised search query (hex, 64 characters).

    The per-tenant subkey is ``HMAC-SHA256(key, context || tenant)``, so the same query in two
    tenants yields different digests, and the digest cannot be computed without ``key``. Tenants
    are opaque strings (plan 5.1), so the tenant is hashed as its UTF-8 text; a ``UUID`` is
    hashed as its canonical text form.
    """
    if not key:
        raise ValueError("audit hash key must not be empty")
    tenant_text = str(tenant_id)
    subkey = hmac.new(key, _QUERY_HASH_CONTEXT + tenant_text.encode("utf-8"), hashlib.sha256)
    query_digest = hmac.new(subkey.digest(), normalise_query(query).encode("utf-8"), hashlib.sha256)
    return query_digest.hexdigest()
