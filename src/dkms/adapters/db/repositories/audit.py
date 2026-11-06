"""audit_events inserts. The table is append-only and has no foreign keys on resource IDs."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from dkms.adapters.db.models import AuditEventRow


class AuditRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def insert(
        self,
        *,
        event_id: uuid.UUID,
        tenant_id: str,
        actor_user_id: str,
        request_id: str,
        action: str,
        outcome: str,
        document_id: uuid.UUID | None,
        document_version_id: uuid.UUID | None,
        collection_id: uuid.UUID | None,
        metadata: dict[str, Any],
    ) -> None:
        self._session.add(
            AuditEventRow(
                id=event_id,
                tenant_id=tenant_id,
                document_id=document_id,
                collection_id=collection_id,
                document_version_id=document_version_id,
                actor_user_id=actor_user_id,
                request_id=request_id,
                action=action,
                outcome=outcome,
                metadata_json=metadata,
                occurred_at=func.clock_timestamp(),
            )
        )
        self._session.flush()
