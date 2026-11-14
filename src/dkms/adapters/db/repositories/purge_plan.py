"""Read-only SQL for the purge plan (S11-016d, data inventory section 2).

Every statement here is a SELECT. The caller opens the session in a READ ONLY, REPEATABLE READ
transaction (``dkms.application.purge_plan.read_only_session``) and never commits a write through
it. The statements select KEY COLUMNS ONLY: identifiers, status and state codes, and object keys.
No statement selects a title, filename, description, metadata, chunk text, identifier text, an
embedding, a digest of user data, an external reference ID, an error text or a user identifier.
The unit test ``test_purge_plan_sql_selects_no_content_column`` scans the ``*_SQL`` constants for
those names, so a future edit that adds one fails the build.

Every statement filters by ``tenant_id`` as well as by the document ID (a document ID alone is
never trusted). Tables that have no ``document_id`` are reached by the join the inventory names.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

__all__ = [
    "METADATA_LOCATOR_KEYS",
    "PLACE_NAMES",
    "DocumentFacts",
    "DocumentNotFoundError",
    "ObjectRef",
    "PlaceFacts",
    "PurgePlanRepository",
]

# Place names. The application's inventory mapping uses the same strings; a unit test checks that
# both sets are equal, so a place cannot be added on one side only.
PLACE_ALEMBIC_VERSION = "alembic_version"
PLACE_DOCUMENTS = "documents"
PLACE_DOCUMENT_VERSIONS = "document_versions"
PLACE_DOCUMENT_REFERENCES = "document_references"
PLACE_UPLOAD_OPERATIONS = "upload_operations"
PLACE_AUDIT_EVENTS = "audit_events"
PLACE_AUDIT_UNATTRIBUTED = "audit_events (document_id IS NULL)"
PLACE_AUDIT_OTHER_DOCUMENT = "audit_events (other document_id, names this document)"
PLACE_COLLECTIONS = "collections"
PLACE_COLLECTION_DOCUMENTS = "collection_documents"
PLACE_EMBEDDING_PROFILES = "embedding_profiles"
PLACE_PROCESSING_JOBS = "processing_jobs"
PLACE_INDEX_GENERATIONS = "index_generations"
PLACE_EXTRACTIONS = "extractions"
PLACE_CHUNKS = "chunks"
PLACE_CHUNK_EMBEDDINGS = "chunk_embeddings"
PLACE_CHUNK_IDENTIFIERS = "chunk_identifiers"
PLACE_GENERATION_EMBEDDING_STATUS = "generation_embedding_status"
PLACE_DOCUMENT_RELATIONS = "document_relations"

PLACE_NAMES: tuple[str, ...] = (
    PLACE_ALEMBIC_VERSION,
    PLACE_DOCUMENTS,
    PLACE_DOCUMENT_VERSIONS,
    PLACE_DOCUMENT_REFERENCES,
    PLACE_UPLOAD_OPERATIONS,
    PLACE_AUDIT_EVENTS,
    PLACE_AUDIT_UNATTRIBUTED,
    PLACE_AUDIT_OTHER_DOCUMENT,
    PLACE_COLLECTIONS,
    PLACE_COLLECTION_DOCUMENTS,
    PLACE_EMBEDDING_PROFILES,
    PLACE_PROCESSING_JOBS,
    PLACE_INDEX_GENERATIONS,
    PLACE_EXTRACTIONS,
    PLACE_CHUNKS,
    PLACE_CHUNK_EMBEDDINGS,
    PLACE_CHUNK_IDENTIFIERS,
    PLACE_GENERATION_EMBEDDING_STATUS,
    PLACE_DOCUMENT_RELATIONS,
)


class DocumentNotFoundError(Exception):
    """No document with this ID exists in this tenant. The message is fixed and generic."""


@dataclass(frozen=True)
class PlaceFacts:
    """Rows found for one inventory place. ``keys`` holds key columns only, never content.

    ``count`` is None for a place with no document locator (the inventory says NONE). ``withheld``
    is set when the place's rows cannot be listed by key without printing content or external
    identifiers; then ``keys`` is empty and only ``count`` and ``details`` are reported.
    """

    place: str
    count: int | None
    key_columns: tuple[str, ...] = ()
    keys: tuple[tuple[str, ...], ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)
    withheld: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class ObjectRef:
    """One object key stored in the database for this document, and the column that stores it."""

    key: str
    source: str


@dataclass(frozen=True)
class DocumentFacts:
    tenant_id: str
    document_id: UUID
    purge_state: str | None
    legal_hold: bool
    tenant_purge_states: tuple[tuple[str, str], ...]
    places: Mapping[str, PlaceFacts]
    object_refs: tuple[ObjectRef, ...]


# -- statements (SELECT only; see the module docstring) -----------------------------------------

DOCUMENT_SQL = """
SELECT id, purge_state, legal_hold FROM documents
WHERE tenant_id = :tenant_id AND id = :document_id
"""

TENANT_PURGE_STATES_SQL = """
SELECT id, purge_state FROM documents
WHERE tenant_id = :tenant_id AND purge_state IS NOT NULL ORDER BY id
"""

VERSIONS_SQL = """
SELECT id, object_key FROM document_versions
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY id
"""

EXTRACTIONS_SQL = """
SELECT id, structured_json_object_key, extracted_text_object_key FROM extractions
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY id
"""

GENERATIONS_SQL = """
SELECT id, status FROM index_generations
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY id
"""

GENERATION_EMBEDDING_STATUS_SQL = """
SELECT ges.index_generation_id, ges.embedding_profile_id
FROM generation_embedding_status AS ges
JOIN index_generations AS g
  ON g.id = ges.index_generation_id AND g.tenant_id = ges.tenant_id
WHERE ges.tenant_id = :tenant_id AND g.document_id = :document_id
ORDER BY 1, 2
"""

CHUNKS_SQL = """
SELECT id FROM chunks
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY id
"""

CHUNK_EMBEDDINGS_SQL = """
SELECT ce.chunk_id, ce.embedding_profile_id
FROM chunk_embeddings AS ce
JOIN chunks AS c ON c.id = ce.chunk_id AND c.tenant_id = ce.tenant_id
WHERE ce.tenant_id = :tenant_id AND c.document_id = :document_id
ORDER BY 1, 2
"""

CHUNK_IDENTIFIERS_SQL = """
SELECT ci.chunk_id, ci.identifier_kind, count(*)
FROM chunk_identifiers AS ci
JOIN chunks AS c ON c.id = ci.chunk_id AND c.tenant_id = ci.tenant_id
WHERE ci.tenant_id = :tenant_id AND c.document_id = :document_id
GROUP BY ci.chunk_id, ci.identifier_kind
ORDER BY 1, 2
"""

DOCUMENT_REFERENCES_COUNT_SQL = """
SELECT count(*) FROM document_references
WHERE tenant_id = :tenant_id AND document_id = :document_id
"""

COLLECTION_DOCUMENTS_SQL = """
SELECT collection_id FROM collection_documents
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY collection_id
"""

COLLECTIONS_SQL = """
SELECT id FROM collections
WHERE tenant_id = :tenant_id
  AND id IN (SELECT collection_id FROM collection_documents
             WHERE tenant_id = :tenant_id AND document_id = :document_id)
ORDER BY id
"""

PROCESSING_JOBS_SQL = """
SELECT id FROM processing_jobs
WHERE tenant_id = :tenant_id
  AND (document_id = :document_id
       OR document_version_id IN (SELECT id FROM document_versions
                                  WHERE tenant_id = :tenant_id AND document_id = :document_id))
ORDER BY id
"""

UPLOAD_OPERATIONS_SQL = """
SELECT id, status, object_key FROM upload_operations
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY id
"""

AUDIT_DOCUMENT_SQL = """
SELECT id, action FROM audit_events
WHERE tenant_id = :tenant_id AND document_id = :document_id ORDER BY id
"""

AUDIT_UNATTRIBUTED_SQL = """
SELECT action, count(*) FROM audit_events
WHERE tenant_id = :tenant_id AND document_id IS NULL GROUP BY action ORDER BY action
"""

# S11-016f (F-30). Audit rows name artifacts in their metadata, not only in document_id. The writers
# (application/*.py, pinned by tests/unit/test_purge_plan_s11_016f.py) put these keys in metadata.
# The value says which table holds the named id; None means the id is a document id. A row whose
# document_id is another document (or NULL) and whose metadata or document_version_id names one of
# this document's artifacts is listed here. Only the audit row's id, action and document_id
# are read.
METADATA_LOCATOR_KEYS: Final[Mapping[str, str | None]] = {
    "target_document_id": None,  # relation rows: the other end of the relation
    "version_id": "document_versions",  # DOCUMENT_CREATED, VERSION_APPENDED, REINDEX_REQUESTED
    "job_id": "processing_jobs",  # job-scoped rows (upload, append, reindex, publication)
    "generation_id": "index_generations",  # INDEX_PUBLISHED
}


def _other_document_clauses() -> tuple[str, ...]:
    clauses: list[str] = []
    for key, table in METADATA_LOCATOR_KEYS.items():
        if table is None:
            clauses.append(f"metadata ->> '{key}' = :document_text")
        else:
            clauses.append(
                f"metadata ->> '{key}' IN (SELECT id::text FROM {table} "
                "WHERE tenant_id = :tenant_id AND document_id = :document_id)"
            )
    clauses.append(
        "document_version_id IN (SELECT id FROM document_versions "
        "WHERE tenant_id = :tenant_id AND document_id = :document_id)"
    )
    return tuple(clauses)


OTHER_DOCUMENT_AUDIT_SQL = (
    "SELECT id, action, document_id FROM audit_events "
    "WHERE tenant_id = :tenant_id AND document_id IS DISTINCT FROM :document_id AND ("
    + " OR ".join(_other_document_clauses())
    + ") ORDER BY id"
)

DOCUMENT_RELATIONS_SQL = """
SELECT source_document_id, target_document_id FROM document_relations
WHERE tenant_id = :tenant_id
  AND (source_document_id = :document_id OR target_document_id = :document_id)
ORDER BY 1, 2
"""

NO_LOCATOR_NOTE = "no document locator (data inventory: NONE); not read by document ID"
DOCUMENT_REFERENCES_WITHHELD = (
    "external reference identifiers (EXTREF) are not listed; the count is reported"
)
CHUNK_IDENTIFIERS_WITHHELD = (
    "the primary key includes identifier text (CONTENT); chunk IDs and kinds are listed"
)
OTHER_DOCUMENT_AUDIT_NOTE = (
    "audit rows whose document_id is another document or NULL, and whose metadata or "
    "document_version_id names this document's document, version, job or generation (F-30). "
    "Identifiers and action codes only; kept with the audit trail (KEEP)"
)
AUDIT_UNATTRIBUTED_NOTE = (
    "document_id is NULL on these rows, so no document can be located from them. The count is "
    "tenant-wide, not this document's (F-13)"
)


class PurgePlanRepository:
    """Reads one document's facts through an OPEN read-only session. Never writes or commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def collect(self, tenant_id: str, document_id: UUID) -> DocumentFacts:
        params: dict[str, Any] = {"tenant_id": tenant_id, "document_id": document_id}
        row = self._session.execute(text(DOCUMENT_SQL), params).first()
        if row is None:
            raise DocumentNotFoundError("document not found in this tenant")
        purge_state = None if row[1] is None else str(row[1])
        legal_hold = bool(row[2])

        tenant_states = tuple(
            (str(r[0]), str(r[1]))
            for r in self._rows(TENANT_PURGE_STATES_SQL, {"tenant_id": tenant_id})
        )
        places: dict[str, PlaceFacts] = {}
        refs: list[ObjectRef] = []

        places[PLACE_DOCUMENTS] = PlaceFacts(
            place=PLACE_DOCUMENTS,
            count=1,
            key_columns=("id",),
            keys=((str(document_id),),),
        )

        version_rows = self._rows(VERSIONS_SQL, params)
        refs.extend(
            ObjectRef(key=str(r[1]), source="document_versions.object_key") for r in version_rows
        )
        places[PLACE_DOCUMENT_VERSIONS] = _keyed(
            PLACE_DOCUMENT_VERSIONS, [(r[0],) for r in version_rows], ("id",)
        )

        extraction_rows = self._rows(EXTRACTIONS_SQL, params)
        for r in extraction_rows:
            refs.append(ObjectRef(key=str(r[1]), source="extractions.structured_json_object_key"))
            if r[2] is not None:
                refs.append(
                    ObjectRef(key=str(r[2]), source="extractions.extracted_text_object_key")
                )
        places[PLACE_EXTRACTIONS] = _keyed(
            PLACE_EXTRACTIONS, [(r[0],) for r in extraction_rows], ("id",)
        )

        generation_rows = self._rows(GENERATIONS_SQL, params)
        places[PLACE_INDEX_GENERATIONS] = _keyed(
            PLACE_INDEX_GENERATIONS,
            [(r[0],) for r in generation_rows],
            ("id",),
            details={"by_status": _counts(str(r[1]) for r in generation_rows)},
        )
        places[PLACE_GENERATION_EMBEDDING_STATUS] = _keyed(
            PLACE_GENERATION_EMBEDDING_STATUS,
            self._rows(GENERATION_EMBEDDING_STATUS_SQL, params),
            ("index_generation_id", "embedding_profile_id"),
        )

        places[PLACE_CHUNKS] = _keyed(
            PLACE_CHUNKS, [(r[0],) for r in self._rows(CHUNKS_SQL, params)], ("id",)
        )
        places[PLACE_CHUNK_EMBEDDINGS] = _keyed(
            PLACE_CHUNK_EMBEDDINGS,
            self._rows(CHUNK_EMBEDDINGS_SQL, params),
            ("chunk_id", "embedding_profile_id"),
        )

        identifier_rows = self._rows(CHUNK_IDENTIFIERS_SQL, params)
        by_kind: dict[str, int] = {}
        for r in identifier_rows:
            by_kind[str(r[1])] = by_kind.get(str(r[1]), 0) + int(r[2])
        chunk_ids = sorted({str(r[0]) for r in identifier_rows})
        places[PLACE_CHUNK_IDENTIFIERS] = PlaceFacts(
            place=PLACE_CHUNK_IDENTIFIERS,
            count=sum(by_kind.values()),
            key_columns=("chunk_id",),
            keys=tuple((chunk_id,) for chunk_id in chunk_ids),
            details={"by_identifier_kind": dict(sorted(by_kind.items()))},
            withheld=CHUNK_IDENTIFIERS_WITHHELD,
        )

        places[PLACE_DOCUMENT_REFERENCES] = PlaceFacts(
            place=PLACE_DOCUMENT_REFERENCES,
            count=int(
                self._session.execute(text(DOCUMENT_REFERENCES_COUNT_SQL), params).scalar_one()
            ),
            withheld=DOCUMENT_REFERENCES_WITHHELD,
        )

        upload_rows = self._rows(UPLOAD_OPERATIONS_SQL, params)
        refs.extend(
            ObjectRef(key=str(r[2]), source="upload_operations.object_key") for r in upload_rows
        )
        places[PLACE_UPLOAD_OPERATIONS] = _keyed(
            PLACE_UPLOAD_OPERATIONS,
            [(r[0],) for r in upload_rows],
            ("id",),
            details={"by_status": _counts(str(r[1]) for r in upload_rows)},
        )

        audit_rows = self._rows(AUDIT_DOCUMENT_SQL, params)
        places[PLACE_AUDIT_EVENTS] = _keyed(
            PLACE_AUDIT_EVENTS,
            [(r[0],) for r in audit_rows],
            ("id",),
            details={"by_action": _counts(str(r[1]) for r in audit_rows)},
        )
        other_rows = self._rows(
            OTHER_DOCUMENT_AUDIT_SQL,
            {"tenant_id": tenant_id, "document_id": document_id, "document_text": str(document_id)},
        )
        places[PLACE_AUDIT_OTHER_DOCUMENT] = PlaceFacts(
            place=PLACE_AUDIT_OTHER_DOCUMENT,
            count=len(other_rows),
            key_columns=("id", "action", "document_id"),
            keys=tuple(
                (str(r[0]), str(r[1]), "NULL" if r[2] is None else str(r[2])) for r in other_rows
            ),
            details={"by_action": _counts(str(r[1]) for r in other_rows)},
            note=OTHER_DOCUMENT_AUDIT_NOTE,
        )
        unattributed = self._rows(AUDIT_UNATTRIBUTED_SQL, {"tenant_id": tenant_id})
        places[PLACE_AUDIT_UNATTRIBUTED] = PlaceFacts(
            place=PLACE_AUDIT_UNATTRIBUTED,
            count=sum(int(r[1]) for r in unattributed),
            details={"by_action": {str(r[0]): int(r[1]) for r in unattributed}},
            note=AUDIT_UNATTRIBUTED_NOTE,
        )

        collection_rows = self._rows(COLLECTION_DOCUMENTS_SQL, params)
        places[PLACE_COLLECTION_DOCUMENTS] = _keyed(
            PLACE_COLLECTION_DOCUMENTS, [(r[0],) for r in collection_rows], ("collection_id",)
        )
        places[PLACE_COLLECTIONS] = _keyed(
            PLACE_COLLECTIONS, [(r[0],) for r in self._rows(COLLECTIONS_SQL, params)], ("id",)
        )
        places[PLACE_EMBEDDING_PROFILES] = PlaceFacts(
            place=PLACE_EMBEDDING_PROFILES, count=None, note=NO_LOCATOR_NOTE
        )
        places[PLACE_PROCESSING_JOBS] = _keyed(
            PLACE_PROCESSING_JOBS,
            [(r[0],) for r in self._rows(PROCESSING_JOBS_SQL, params)],
            ("id",),
        )

        relation_rows = self._rows(DOCUMENT_RELATIONS_SQL, params)
        as_source = sum(1 for r in relation_rows if str(r[0]) == str(document_id))
        places[PLACE_DOCUMENT_RELATIONS] = _keyed(
            PLACE_DOCUMENT_RELATIONS,
            relation_rows,
            ("source_document_id", "target_document_id"),
            details={"as_source": as_source, "as_target": len(relation_rows) - as_source},
        )
        places[PLACE_ALEMBIC_VERSION] = PlaceFacts(
            place=PLACE_ALEMBIC_VERSION, count=None, note=NO_LOCATOR_NOTE
        )

        return DocumentFacts(
            tenant_id=tenant_id,
            document_id=document_id,
            purge_state=purge_state,
            legal_hold=legal_hold,
            tenant_purge_states=tenant_states,
            places=places,
            object_refs=tuple(refs),
        )

    def _rows(self, statement: str, params: Mapping[str, Any]) -> list[Any]:
        return list(self._session.execute(text(statement), dict(params)).all())


def _keyed(
    place: str,
    key_rows: Sequence[tuple[Any, ...]],
    key_columns: tuple[str, ...],
    *,
    details: Mapping[str, Any] | None = None,
) -> PlaceFacts:
    """Build the facts of one place from rows that hold exactly its key columns, in order."""
    keys = tuple(tuple(str(value) for value in row) for row in key_rows)
    for key in keys:
        if len(key) != len(key_columns):
            raise ValueError(f"{place}: key rows must match {len(key_columns)} key columns")
    return PlaceFacts(
        place=place,
        count=len(keys),
        key_columns=key_columns,
        keys=keys,
        details=details or {},
    )


def _counts(values: Any) -> dict[str, int]:
    tally: dict[str, int] = {}
    for value in values:
        tally[value] = tally.get(value, 0) + 1
    return dict(sorted(tally.items()))
