"""Read-only purge plan for one document (S11-016d, design 5.5 step 3, docs/data-inventory.md).

``python -m dkms.cli purge-plan --tenant-id T --document-id UUID`` lists every place that holds
data of one document and the verdict the purge must apply to it. It deletes, redacts and writes
nothing. The verdicts are copied from the data inventory by the one mapping below
(``DATABASE_RULES``, ``OBJECT_ROOT_RULES``, ``EXTERNAL_RULES``). ``tests/unit`` checks the mapping
against the inventory document, so a verdict cannot drift from it.

Two halves, with no transaction across object IO (AGENTS.md):

1. The database facts are read in ONE ``REPEATABLE READ, READ ONLY`` transaction, which ends
   before the bucket is listed (``read_only_session``, ``PurgePlanRepository``).
2. The bucket is listed under the document's two roots (``originals/`` and ``derived/``, both
   segmented by ``sha256(tenant)`` and then ``document_id``). Every object key the database stores
   for the document is compared with the listing: keys found, keys missing, listed keys that no
   row references (orphans), and non-current object versions when the store lists them.

Output privacy. The report holds identifiers, state codes, counts and object keys. A key is
printed in full only when it equals a builder output of ``dkms.adapters.storage.keys`` (for
originals and extraction artifacts these contain only the tenant hash and UUIDs). Any other key is
withheld and reported with ``canonical: false``, because it was not written by DKMS and may hold
arbitrary text. No title, filename, metadata, content, identifier text, digest or external
reference ID is ever read or printed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.repositories.purge_plan import (
    PLACE_ALEMBIC_VERSION,
    PLACE_AUDIT_EVENTS,
    PLACE_AUDIT_OTHER_DOCUMENT,
    PLACE_AUDIT_UNATTRIBUTED,
    PLACE_CHUNK_EMBEDDINGS,
    PLACE_CHUNK_IDENTIFIERS,
    PLACE_CHUNKS,
    PLACE_COLLECTION_DOCUMENTS,
    PLACE_COLLECTIONS,
    PLACE_DOCUMENT_REFERENCES,
    PLACE_DOCUMENT_RELATIONS,
    PLACE_DOCUMENT_VERSIONS,
    PLACE_DOCUMENTS,
    PLACE_EMBEDDING_PROFILES,
    PLACE_EXTRACTIONS,
    PLACE_GENERATION_EMBEDDING_STATUS,
    PLACE_INDEX_GENERATIONS,
    PLACE_PROCESSING_JOBS,
    PLACE_UPLOAD_OPERATIONS,
    DocumentFacts,
    DocumentNotFoundError,
    PlaceFacts,
    PurgePlanRepository,
)
from dkms.adapters.storage.errors import StorageObjectError
from dkms.adapters.storage.keys import (
    DERIVED_PREFIX,
    ORIGINALS_PREFIX,
    derived_artifact_key,
    derived_document_prefix,
    object_key_prefix_for_cleanup,
    original_object_key,
)
from dkms.ports.object_store import (
    ListedObject,
    ListedVersion,
    ObjectStore,
    StorageNotFound,
    StorageVersionsNotListable,
)

__all__ = [
    "COMMAND",
    "DATABASE_RULES",
    "EXTERNAL_RULES",
    "OBJECT_ROOT_RULES",
    "SCHEMA_VERSION",
    "VERDICTS",
    "BucketListing",
    "DocumentNotFoundError",
    "PlaceRule",
    "PurgePlanService",
    "build_report",
    "document_prefixes",
    "list_bucket",
    "read_only_session",
    "report_json",
]

SCHEMA_VERSION: Final = 1
COMMAND: Final = "purge-plan"
READ_ONLY_TRANSACTION_SQL: Final = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
CONSISTENCY_NOTE: Final = (
    "The database facts are read in one REPEATABLE READ, READ ONLY transaction that ends before "
    "the bucket is listed. The bucket listing is not atomic with that read: an object written or "
    "deleted during the plan can appear as an orphan or as missing. Run the plan again after a "
    "quiet period before using it as a purge list."
)

VERDICT_DELETE: Final = "DELETE"
VERDICT_REDACT: Final = "REDACT"
VERDICT_KEEP: Final = "KEEP"
VERDICT_UNLOCATABLE: Final = "UNLOCATABLE"
VERDICTS: Final = frozenset({VERDICT_DELETE, VERDICT_REDACT, VERDICT_KEEP, VERDICT_UNLOCATABLE})

ROOT_ORIGINALS: Final = "originals"
ROOT_DERIVED: Final = "derived"


@dataclass(frozen=True)
class PlaceRule:
    """One inventory place, its purge verdict and the inventory row it is copied from.

    ``row`` is the text at the start of the first cell of that row in ``docs/data-inventory.md``
    (the test matches it). ``verdict`` must equal the first word of the row's verdict cell, which
    is the last cell of the row. A rule with ``verdict_in_cell`` only requires the verdict word to
    occur in that cell (a secondary verdict such as UNLOCATABLE for part of a table). ``note`` is
    the reason printed for a place the plan cannot locate or read.
    """

    place: str
    inventory: str
    row: str
    verdict: str
    locator: str
    verdict_in_cell: bool = False
    note: str | None = None


# Section 2.1 (table index). One rule per table, plus the UNLOCATABLE part of audit_events.
DATABASE_RULES: Final[tuple[PlaceRule, ...]] = (
    PlaceRule(PLACE_ALEMBIC_VERSION, "2.1", "`alembic_version`", VERDICT_KEEP, "none"),
    PlaceRule(PLACE_DOCUMENTS, "2.1", "`documents`", VERDICT_REDACT, "id"),
    PlaceRule(PLACE_DOCUMENT_VERSIONS, "2.1", "`document_versions`", VERDICT_REDACT, "document_id"),
    PlaceRule(
        PLACE_DOCUMENT_REFERENCES, "2.1", "`document_references`", VERDICT_DELETE, "document_id"
    ),
    PlaceRule(PLACE_UPLOAD_OPERATIONS, "2.1", "`upload_operations`", VERDICT_DELETE, "document_id"),
    PlaceRule(PLACE_AUDIT_EVENTS, "2.1", "`audit_events`", VERDICT_KEEP, "document_id"),
    PlaceRule(
        PLACE_AUDIT_UNATTRIBUTED,
        "2.1",
        "`audit_events`",
        VERDICT_UNLOCATABLE,
        "none (document_id NULL)",
        verdict_in_cell=True,
        note="search rows, upload rejections and some denials carry no document_id (F-13)",
    ),
    PlaceRule(
        PLACE_AUDIT_OTHER_DOCUMENT,
        "2.1",
        "`audit_events`",
        VERDICT_KEEP,
        "metadata.target_document_id, metadata.version_id, metadata.job_id, "
        "metadata.generation_id, document_version_id",
        verdict_in_cell=True,
        note="rows of another document (or none) that name this document's artifacts (F-30); "
        "identifiers and action codes only, kept with the audit trail of the other document",
    ),
    PlaceRule(PLACE_COLLECTIONS, "2.1", "`collections`", VERDICT_KEEP, "via collection_documents"),
    PlaceRule(
        PLACE_COLLECTION_DOCUMENTS, "2.1", "`collection_documents`", VERDICT_DELETE, "document_id"
    ),
    PlaceRule(PLACE_EMBEDDING_PROFILES, "2.1", "`embedding_profiles`", VERDICT_KEEP, "none"),
    PlaceRule(PLACE_PROCESSING_JOBS, "2.1", "`processing_jobs`", VERDICT_KEEP, "document_id"),
    PlaceRule(PLACE_INDEX_GENERATIONS, "2.1", "`index_generations`", VERDICT_DELETE, "document_id"),
    PlaceRule(PLACE_EXTRACTIONS, "2.1", "`extractions`", VERDICT_DELETE, "document_id"),
    PlaceRule(PLACE_CHUNKS, "2.1", "`chunks`", VERDICT_DELETE, "document_id"),
    PlaceRule(PLACE_CHUNK_EMBEDDINGS, "2.1", "`chunk_embeddings`", VERDICT_DELETE, "chunk_id"),
    PlaceRule(PLACE_CHUNK_IDENTIFIERS, "2.1", "`chunk_identifiers`", VERDICT_DELETE, "chunk_id"),
    PlaceRule(
        PLACE_GENERATION_EMBEDDING_STATUS,
        "2.1",
        "`generation_embedding_status`",
        VERDICT_DELETE,
        "index_generation_id",
    ),
    PlaceRule(
        PLACE_DOCUMENT_RELATIONS,
        "2.1",
        "`document_relations`",
        VERDICT_DELETE,
        "source_document_id and target_document_id",
    ),
)

# Section 3.1 (object roots). The row text is the first cell of the key template.
OBJECT_ROOT_RULES: Final[tuple[PlaceRule, ...]] = (
    PlaceRule(
        ROOT_ORIGINALS,
        "3.1",
        "`originals/<sha256(tenant)>/<document_id>/<version_id>`",
        VERDICT_DELETE,
        "path segment 3 (document_id)",
    ),
    PlaceRule(
        ROOT_DERIVED,
        "3.1",
        "`derived/<sha256(tenant)>/<document_id>/<version_id>/<generation_id>/extraction.json`",
        VERDICT_DELETE,
        "path segment 3 (document_id)",
    ),
)

# Sections 4, 5, 7 and 8: the external categories. None of them can be listed by document ID.
EXTERNAL_RULES: Final[tuple[PlaceRule, ...]] = (
    PlaceRule(
        "application logs",
        "4",
        "L1 DKMS application JSON logs",
        VERDICT_KEEP,
        "version, job and generation IDs only",
        note="logs carry no document_id; the plan cannot read stdout streams",
    ),
    PlaceRule(
        "uvicorn error log",
        "4",
        "L2 uvicorn error traceback",
        VERDICT_REDACT,
        "bind values in traceback text",
        note="fixed by S11-016c (F-01): hide_parameters and the redacting handler",
    ),
    PlaceRule(
        "uvicorn access log",
        "4",
        "L3 uvicorn access log",
        VERDICT_REDACT,
        "document_id in the path",
        note="fixed by S11-016c (F-05): the path only, no query string",
    ),
    PlaceRule(
        "gateway access and error logs",
        "4",
        "L4 nginx gateway access log",
        VERDICT_REDACT,
        "document_id in the URI",
        note="user and tenant fields removed (F-06); error_log at crit (F-18, L5)",
    ),
    PlaceRule(
        "PostgreSQL server log",
        "4",
        "L6 PostgreSQL server log",
        VERDICT_REDACT,
        "object_key and IDs in DETAIL lines",
        note="log_error_verbosity=terse (F-11); STATEMENT literals remain for simple queries",
    ),
    PlaceRule(
        "CI and test logs",
        "4",
        "L9 CI and test logs",
        VERDICT_KEEP,
        "synthetic IDs",
        note="development only (F-28)",
    ),
    PlaceRule(
        "API artifact cache",
        "5",
        "`_ArtifactCache`",
        VERDICT_DELETE,
        "tenant, version, generation and extraction IDs",
        note="process memory of each API replica; the invalidate hook is not called by the plan",
    ),
    PlaceRule(
        "HTTP caches outside DKMS",
        "5",
        "HTTP caches (browsers, proxies, consumers)",
        VERDICT_KEEP,
        "outside the repository",
        note="downloads are no-store; consumers must drop cached data on document.purged.v1",
    ),
    PlaceRule(
        "PostgreSQL base backups and WAL",
        "7",
        "PostgreSQL base backups and WAL archive",
        VERDICT_KEEP,
        "every table, until the copy expires",
        note="residual copy until the ADR-015 retention window is set (F-17)",
    ),
    PlaceRule(
        "streaming or logical replicas",
        "7",
        "Streaming or logical replicas",
        VERDICT_KEEP,
        "same as the primary",
        note="residual copy until documented (F-17)",
    ),
    PlaceRule(
        "object-store replicas",
        "7",
        "Object-store replicas, versions and noncurrent objects",
        VERDICT_UNLOCATABLE,
        "the replica is not listable; versions are listed in objects.versions when enumerated",
        note="replicas are outside the store API (F-10)",
    ),
    PlaceRule(
        "audit retention (rows with no document_id)",
        "2.1",
        "`audit_events`",
        VERDICT_UNLOCATABLE,
        "none (document_id NULL)",
        verdict_in_cell=True,
        note="kept indefinitely (append-only); search, upload-rejected and some denied rows "
        "cannot be attributed to a document; the retention decision is ADR-015 (F-13)",
    ),
    PlaceRule(
        "persistent dev volume",
        "7",
        "Persistent dev volume",
        VERDICT_KEEP,
        "dev stack only",
        note="must not hold real data before S11-017",
    ),
    PlaceRule(
        "worker stage copy (local temporary file)",
        "8",
        "Stage copy of the original",
        VERDICT_DELETE,
        "full original bytes in /tmp",
        note="removed on normal exit; crash residue is swept at start (F-07)",
    ),
    PlaceRule(
        "parser call directory (local temporary file)",
        "8",
        "Parser call directory",
        VERDICT_DELETE,
        "parsed text in /tmp",
        note="removed in finally; crash residue is swept after one hour (F-07)",
    ),
    PlaceRule(
        "API upload temporary file (local temporary file)",
        "8",
        "API upload temporary file",
        VERDICT_DELETE,
        "raw upload bytes in /tmp",
        note="removed in finally; crash residue is swept at API start (F-07)",
    ),
)


@dataclass(frozen=True)
class BucketListing:
    """Object-store facts for one document. ``versions`` is None when versions are not enumerated.

    ``current`` maps a root to its current objects. ``outside_present`` names the database keys
    that lie outside both roots and exist (checked with a HEAD request).
    """

    current: Mapping[str, Sequence[ListedObject]]
    versions: Mapping[str, Sequence[ListedVersion]] | None
    versions_reason: str | None
    outside_present: frozenset[str] = frozenset()


@contextmanager
def read_only_session(sessions: sessionmaker[Session]) -> Iterator[Session]:
    """One READ ONLY, REPEATABLE READ transaction. Nothing may be written through the session.

    The statement is the first one of the transaction, so every later statement runs under it.
    PostgreSQL refuses any INSERT, UPDATE, DELETE or DDL in this transaction.
    """
    with sessions.begin() as session:
        session.execute(text(READ_ONLY_TRANSACTION_SQL))
        yield session


def document_prefixes(tenant_id: str, document_id: UUID) -> dict[str, str]:
    """The two listing prefixes of one document (builder outputs, trailing slash included)."""
    return {
        ROOT_ORIGINALS: object_key_prefix_for_cleanup(tenant_id, document_id),
        ROOT_DERIVED: derived_document_prefix(tenant_id, document_id),
    }


def list_bucket(store: ObjectStore, facts: DocumentFacts) -> BucketListing:
    """List both roots of the document, then check the keys outside them (object IO, no DB)."""
    prefixes = document_prefixes(facts.tenant_id, facts.document_id)
    current = {root: tuple(store.list_objects(prefix)) for root, prefix in prefixes.items()}
    versions: dict[str, Sequence[ListedVersion]] | None
    versions_reason: str | None = None
    try:
        versions = {
            root: tuple(store.list_object_versions(prefix)) for root, prefix in prefixes.items()
        }
    except StorageVersionsNotListable as exc:
        versions = None
        versions_reason = exc.reason
    outside: set[str] = set()
    for ref in facts.object_refs:
        if _root_of(ref.key, prefixes) is not None:
            continue
        try:
            store.stat(ref.key)
        except StorageNotFound:
            continue
        except StorageObjectError:
            pass  # present, but without DKMS metadata: it exists and the plan must count it
        outside.add(ref.key)
    return BucketListing(
        current=current,
        versions=versions,
        versions_reason=versions_reason,
        outside_present=frozenset(outside),
    )


# -- canonical key check ------------------------------------------------------------------------

_HEX = r"[0-9a-f]"
_ORIGINAL_SHAPE = re.compile(
    rf"{ORIGINALS_PREFIX}{_HEX}{{64}}/(?P<doc>[0-9a-f-]{{36}})/(?P<version>[0-9a-f-]{{36}})"
)
_DERIVED_SHAPE = re.compile(
    rf"{DERIVED_PREFIX}{_HEX}{{64}}/(?P<doc>[0-9a-f-]{{36}})/(?P<version>[0-9a-f-]{{36}})/"
    r"(?P<generation>[0-9a-f-]{36})/extraction\.json"
)


def _is_canonical(key: str, tenant_id: str, document_id: UUID) -> bool:
    """True only when ``key`` is exactly the builder output for this tenant and document."""
    if key.startswith(ORIGINALS_PREFIX):
        match = _ORIGINAL_SHAPE.fullmatch(key)
        if match is None:
            return False
        return _builds(original_object_key, tenant_id, document_id, match.group("version")) == key
    if key.startswith(DERIVED_PREFIX):
        match = _DERIVED_SHAPE.fullmatch(key)
        if match is None:
            return False
        built = _builds(
            derived_artifact_key,
            tenant_id,
            document_id,
            match.group("version"),
            match.group("generation"),
        )
        return built == key
    return False


def _builds(builder: Any, *args: str | UUID) -> str | None:
    try:
        return str(builder(*args))
    except ValueError:
        return None


def _root_of(key: str, prefixes: Mapping[str, str]) -> str | None:
    for root, prefix in prefixes.items():
        if key.startswith(prefix):
            return root
    return None


def _key_fields(key: str, tenant_id: str, document_id: UUID) -> dict[str, Any]:
    if _is_canonical(key, tenant_id, document_id):
        return {"key": key, "canonical": True}
    return {"key": None, "canonical": False, "key_withheld": "not a DKMS builder output"}


# -- report -------------------------------------------------------------------------------------


def build_report(facts: DocumentFacts, listing: BucketListing) -> dict[str, Any]:
    """The plan as a JSON-ready mapping. Pure: no IO, no clock, no randomness."""
    prefixes = document_prefixes(facts.tenant_id, facts.document_id)
    objects = _objects_section(facts, listing, prefixes)
    places = [_place_entry(rule, facts.places[rule.place]) for rule in DATABASE_RULES]
    return {
        "blocked_by_legal_hold": facts.legal_hold,
        "command": COMMAND,
        "consistency": CONSISTENCY_NOTE,
        "database_transaction": "READ ONLY, REPEATABLE READ",
        "document_id": str(facts.document_id),
        "legal_hold": facts.legal_hold,
        "mode": "dry-run",
        "not_enumerable": [_external_entry(rule) for rule in EXTERNAL_RULES],
        "objects": objects,
        "places": places,
        "purge_state": facts.purge_state,
        "schema_version": SCHEMA_VERSION,
        "summary": _summary(objects),
        "tenant_id": facts.tenant_id,
        "tenant_purge_states": [
            {"document_id": doc_id, "purge_state": state}
            for doc_id, state in sorted(facts.tenant_purge_states)
        ],
    }


def report_json(report: Mapping[str, Any]) -> str:
    """The exact stdout text: sorted keys, indent 2, UTF-8, one trailing newline."""
    return json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def _place_entry(rule: PlaceRule, facts: PlaceFacts) -> dict[str, Any]:
    if facts.place != rule.place:
        raise ValueError(f"facts for {facts.place!r} given for rule {rule.place!r}")
    return {
        "count": facts.count,
        "details": dict(facts.details),
        "inventory": rule.inventory,
        "key_columns": list(facts.key_columns),
        "keys": [list(key) for key in facts.keys],
        "keys_withheld": facts.withheld,
        "locator": rule.locator,
        "place": rule.place,
        "reason": facts.note or rule.note,
        "verdict": rule.verdict,
    }


def _external_entry(rule: PlaceRule) -> dict[str, Any]:
    return {
        "category": rule.place,
        "enumerable": False,
        "inventory": f"section {rule.inventory}, row {rule.row}",
        "reason": rule.note,
        "verdict": rule.verdict,
    }


def _objects_section(
    facts: DocumentFacts, listing: BucketListing, prefixes: Mapping[str, str]
) -> dict[str, Any]:
    tenant_id, document_id = facts.tenant_id, facts.document_id
    sources: dict[str, set[str]] = {}
    for ref in facts.object_refs:
        sources.setdefault(ref.key, set()).add(ref.source)

    current: dict[str, tuple[str, ListedObject]] = {}
    for root, objects in listing.current.items():
        for obj in objects:
            current[obj.key] = (root, obj)

    found: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for key in sorted(sources):
        referenced_by = sorted(sources[key])
        key_root = _root_of(key, prefixes)
        if key_root is None:
            if key in listing.outside_present:
                found.append(
                    {
                        "root": "outside",
                        "referenced_by": referenced_by,
                        **_key_fields(key, tenant_id, document_id),
                    }
                )
            else:
                missing.append(
                    {
                        "root": "outside",
                        "referenced_by": referenced_by,
                        **_key_fields(key, tenant_id, document_id),
                    }
                )
            continue
        if key in current:
            _, obj = current[key]
            found.append(
                {
                    "root": key_root,
                    "referenced_by": referenced_by,
                    "size_bytes": obj.size_bytes,
                    **_key_fields(key, tenant_id, document_id),
                }
            )
        else:
            missing.append(
                {
                    "root": key_root,
                    "referenced_by": referenced_by,
                    **_key_fields(key, tenant_id, document_id),
                }
            )

    orphans = [
        {
            "root": root,
            "size_bytes": obj.size_bytes,
            **_key_fields(obj.key, tenant_id, document_id),
        }
        for obj_key, (root, obj) in sorted(current.items())
        if obj_key not in sources
    ]

    versions: dict[str, Any]
    if listing.versions is None:
        versions = {
            "status": "not enumerated",
            "reason": listing.versions_reason,
            "noncurrent": [],
            "delete_markers": [],
        }
    else:
        noncurrent: list[dict[str, Any]] = []
        markers: list[dict[str, Any]] = []
        for root, entries in listing.versions.items():
            for entry in entries:
                fields = _key_fields(entry.key, tenant_id, document_id)
                if entry.is_delete_marker:
                    markers.append(
                        {
                            "root": root,
                            "version_id": entry.version_id,
                            "is_latest": entry.is_latest,
                            **fields,
                        }
                    )
                elif not entry.is_latest:
                    noncurrent.append(
                        {
                            "root": root,
                            "version_id": entry.version_id,
                            "size_bytes": entry.size_bytes,
                            **fields,
                        }
                    )
        versions = {
            "status": "enumerated",
            "reason": None,
            "noncurrent": _sorted_entries(noncurrent),
            "delete_markers": _sorted_entries(markers),
        }

    return {
        "found": _sorted_entries(found),
        "missing": _sorted_entries(missing),
        "orphans": _sorted_entries(orphans),
        "prefixes": [
            {
                "inventory": rule.inventory,
                "prefix": prefixes[rule.place],
                "root": rule.place,
                "verdict": rule.verdict,
            }
            for rule in OBJECT_ROOT_RULES
        ],
        "versions": versions,
    }


def _sorted_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        entries,
        key=lambda e: (
            str(e.get("root", "")),
            str(e.get("key") or ""),
            str(e.get("version_id") or ""),
            int(e.get("size_bytes") or 0),
        ),
    )


def _summary(objects: Mapping[str, Any]) -> dict[str, Any]:
    versions = objects["versions"]
    return {
        "delete_markers": len(versions["delete_markers"]),
        "noncurrent_versions": len(versions["noncurrent"]),
        "objects_found": len(objects["found"]),
        "objects_missing": len(objects["missing"]),
        "orphans": len(objects["orphans"]),
        "versions_status": versions["status"],
    }


# -- service ------------------------------------------------------------------------------------


class PurgePlanService:
    """Builds the plan. The database read and the bucket listing run one after the other."""

    def __init__(self, sessions: sessionmaker[Session], store: ObjectStore) -> None:
        self._sessions = sessions
        self._store = store

    def plan(self, tenant_id: str, document_id: UUID) -> dict[str, Any]:
        """Raises ``DocumentNotFoundError`` before any bucket call if the tenant has no document."""
        with read_only_session(self._sessions) as session:
            facts = PurgePlanRepository(session).collect(tenant_id, document_id)
        listing = list_bucket(self._store, facts)
        return build_report(facts, listing)
