"""Narrow SQL repositories for the upload path (plan 6, MVP-012a).

Every repository takes an injected ``Session`` and never begins, commits or rolls back. The
application service owns the transaction boundary (``dkms.application.unit_of_work``).
"""

from dkms.adapters.db.repositories.audit import AuditRepository
from dkms.adapters.db.repositories.collections import CollectionRepository
from dkms.adapters.db.repositories.documents import DocumentRepository
from dkms.adapters.db.repositories.jobs import JobRepository
from dkms.adapters.db.repositories.uploads import (
    LeaseState,
    UploadOperationRepository,
    database_now,
)

__all__ = [
    "AuditRepository",
    "CollectionRepository",
    "DocumentRepository",
    "JobRepository",
    "LeaseState",
    "UploadOperationRepository",
    "database_now",
]
