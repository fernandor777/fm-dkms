"""ORM mappings for the migration-owned schema. Migrations own the DDL (MVP-006)."""

from dkms.adapters.db.models.audit import AuditEventRow
from dkms.adapters.db.models.base import Base
from dkms.adapters.db.models.collections import CollectionDocumentRow, CollectionRow
from dkms.adapters.db.models.documents import (
    DocumentReferenceRow,
    DocumentRelationRow,
    DocumentRow,
    DocumentVersionRow,
)
from dkms.adapters.db.models.indexing import (
    ChunkEmbeddingRow,
    ChunkIdentifierRow,
    ChunkRow,
    EmbeddingProfileRow,
    ExtractionRow,
    IndexGenerationRow,
)
from dkms.adapters.db.models.jobs import ProcessingJobRow
from dkms.adapters.db.models.uploads import UploadOperationRow

__all__ = [
    "AuditEventRow",
    "Base",
    "ChunkEmbeddingRow",
    "ChunkIdentifierRow",
    "ChunkRow",
    "CollectionDocumentRow",
    "CollectionRow",
    "DocumentReferenceRow",
    "DocumentRelationRow",
    "DocumentRow",
    "DocumentVersionRow",
    "EmbeddingProfileRow",
    "ExtractionRow",
    "IndexGenerationRow",
    "ProcessingJobRow",
    "UploadOperationRow",
]
