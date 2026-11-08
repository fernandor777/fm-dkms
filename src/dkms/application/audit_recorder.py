"""Short, separate-transaction audit writes for reads and upload rejections (MVP-028b1).

Mutation audits are NOT written here: they stay in the mutation's own transaction. Everything in
this module runs in its own transaction after (or instead of) the business work, and never raises:

- ``record_read``: a SUCCESS audit for a completed read. A failure increments
  ``dkms_audit_write_failures_total`` and logs ``audit_write_failed``; the caller's response is
  unchanged.
- ``record_upload_rejected``: an UPLOAD_REJECTED audit for a rejected upload request. A failure
  only logs (the metric counts read and search audit failures only).
- ``record_denied``: an ACCESS_DENIED audit (outcome DENIED) for a read the caller may not make.
  Carries requested IDs only. A failure increments the metric and logs.
- ``record_search``: a SEARCH_EXECUTED audit for one search request (MVP-028b2). Metadata holds the
  keyed query hash (when a key is configured), the query length and the counts. Never query text.

Metadata is an allowlist: counts, page sizes, status codes and the error code only. Never titles,
text, filenames, headers, keys, query text or SQL values.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any, Final
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories import AuditRepository
from dkms.domain import audit
from dkms.domain.identity import IdentityContext
from dkms.telemetry.metrics import AUDIT_WRITE_FAILURES_TOTAL

__all__ = ["AuditRecorder", "classify_upload_rejection"]

logger = logging.getLogger("dkms.application.audit")

# Codes that mean "the caller may not see this resource": audited as DENIED, not counted as an
# upload failure. The message for each is the same uniform body the route returns.
_DENIAL_CODES: Final = frozenset({"DOCUMENT_NOT_FOUND", "COLLECTION_NOT_FOUND"})
_STORAGE_CODE: Final = "STORAGE_UNAVAILABLE"


def classify_upload_rejection(code: str, status: int) -> tuple[str, str | None]:
    """Return ``(outcome, reason)`` for a rejected upload.

    ``reason`` is one of the closed ``dkms_upload_failures_total`` values (validation, storage,
    conflict, internal), or None for a denial (which is audited but not counted as a failure).
    """
    if code in _DENIAL_CODES:
        return audit.DENIED, None
    if code == _STORAGE_CODE or status == 503:
        return audit.FAILURE, "storage"
    if status >= 500:
        return audit.FAILURE, "internal"
    if status == 409:
        return audit.FAILURE, "conflict"
    return audit.FAILURE, "validation"


class AuditRecorder:
    """Owns one sessionmaker. Each method opens its own short transaction and never raises."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def record_read(
        self,
        identity: IdentityContext,
        *,
        action: str,
        document_id: UUID | None = None,
        version_id: UUID | None = None,
        collection_id: UUID | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        """SUCCESS audit for a completed read. Failure: metric + ``audit_write_failed`` log."""
        try:
            with self._session_factory.begin() as session:
                _insert(
                    session,
                    identity,
                    action=action,
                    outcome=audit.SUCCESS,
                    document_id=document_id,
                    version_id=version_id,
                    collection_id=collection_id,
                    metadata=metadata or {},
                )
        except Exception as exc:
            AUDIT_WRITE_FAILURES_TOTAL.inc()
            logger.error(
                "audit_write_failed",
                extra={
                    "action": action,
                    "request_id": identity.request_id,
                    "error_class": type(exc).__name__,
                },
            )

    def record_denied(
        self,
        identity: IdentityContext,
        *,
        metadata: Mapping[str, str],
        document_id: UUID | None = None,
        version_id: UUID | None = None,
        collection_id: UUID | None = None,
    ) -> None:
        """ACCESS_DENIED with requested IDs and the action name only. Never raises."""
        try:
            with self._session_factory.begin() as session:
                _insert(
                    session,
                    identity,
                    action=audit.ACCESS_DENIED,
                    outcome=audit.DENIED,
                    document_id=document_id,
                    version_id=version_id,
                    collection_id=collection_id,
                    metadata=metadata,
                )
        except Exception as exc:
            AUDIT_WRITE_FAILURES_TOTAL.inc()
            logger.error(
                "audit_write_failed",
                extra={
                    "action": audit.ACCESS_DENIED,
                    "request_id": identity.request_id,
                    "error_class": type(exc).__name__,
                },
            )

    def record_search(
        self,
        identity: IdentityContext,
        *,
        mode: str,
        limit: int,
        result_count: int,
        outcome: str,
        outcome_code: str,
        query_len: int,
        query_hash: str | None,
        filter_counts: Mapping[str, int],
    ) -> None:
        """SEARCH_EXECUTED in its own short transaction. Never raises and never changes the reply.

        ``query_hash`` is omitted from metadata when it is None (no audit hash key configured).
        """
        metadata: dict[str, Any] = {
            "mode": mode,
            "limit": limit,
            "result_count": result_count,
            "outcome_code": outcome_code,
            "query_len": query_len,
            "filter_counts": {name: int(count) for name, count in filter_counts.items()},
        }
        if query_hash is not None:
            metadata["query_hash"] = query_hash
        try:
            with self._session_factory.begin() as session:
                _insert(
                    session,
                    identity,
                    action=audit.SEARCH_EXECUTED,
                    outcome=outcome,
                    document_id=None,
                    version_id=None,
                    collection_id=None,
                    metadata=metadata,
                )
        except Exception as exc:
            AUDIT_WRITE_FAILURES_TOTAL.inc()
            logger.error(
                "audit_write_failed",
                extra={
                    "action": audit.SEARCH_EXECUTED,
                    "request_id": identity.request_id,
                    "error_class": type(exc).__name__,
                },
            )

    def record_upload_rejected(self, identity: IdentityContext, *, code: str, outcome: str) -> None:
        """UPLOAD_REJECTED with ``{"code": code}`` only. No resource IDs (denials stay opaque)."""
        try:
            with self._session_factory.begin() as session:
                _insert(
                    session,
                    identity,
                    action=audit.UPLOAD_REJECTED,
                    outcome=outcome,
                    document_id=None,
                    version_id=None,
                    collection_id=None,
                    metadata={"code": code},
                )
        except Exception as exc:
            logger.error(
                "audit_write_failed",
                extra={
                    "action": audit.UPLOAD_REJECTED,
                    "request_id": identity.request_id,
                    "error_class": type(exc).__name__,
                },
            )


def _insert(
    session: Session,
    identity: IdentityContext,
    *,
    action: str,
    outcome: str,
    document_id: UUID | None,
    version_id: UUID | None,
    collection_id: UUID | None,
    metadata: Mapping[str, Any],
) -> None:
    AuditRepository(session).insert(
        event_id=uuid.uuid4(),
        tenant_id=identity.tenant_id,
        actor_user_id=identity.user_id,
        request_id=identity.request_id,
        action=action,
        outcome=outcome,
        document_id=document_id,
        document_version_id=version_id,
        collection_id=collection_id,
        metadata=dict(metadata),
    )
