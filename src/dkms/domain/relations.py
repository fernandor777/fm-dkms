"""Document relations vocabulary (design v0.3.0 section 5.2 ``document_relations``, S11-015c).

Pure values and rules. A relation is a directed, typed link between two documents of one tenant. It
never grants access: the read and write rules live in ``dkms.adapters.db.scope`` and are applied by
the relation service. The enum values are persisted by migration 0010's CHECK, so they must not be
renamed.
"""

from __future__ import annotations

from enum import StrEnum
from uuid import UUID

from dkms.domain import ValidationError

__all__ = ["RelationDirection", "RelationType", "validate_relation_ends"]


class RelationType(StrEnum):
    SUPERSEDES = "SUPERSEDES"
    AMENDS = "AMENDS"
    REPEALS = "REPEALS"
    RELATED = "RELATED"


class RelationDirection(StrEnum):
    """Seen from the document in the path: ``OUTGOING`` when it is the source of the relation."""

    OUTGOING = "OUTGOING"
    INCOMING = "INCOMING"


def validate_relation_ends(source_document_id: UUID, target_document_id: UUID) -> None:
    """A document cannot be related to itself (the table also refuses it: no-self CHECK)."""
    if source_document_id == target_document_id:
        raise ValidationError("a document cannot be related to itself", field="target_document_id")
