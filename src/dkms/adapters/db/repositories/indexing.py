"""Private generation staging for the worker pipeline (plan 5.1, 5.3, 8.3; MVP-021a).

Every write in this repository first takes the job row lock and re-checks the lease fence
(``lock_fenced_job``): owner, ``claim_generation``, ``status = 'LEASED'`` and ``lease_until >
clock_timestamp()``. A mismatch raises ``LeaseLost`` and writes nothing. The one exception is
``mark_generation_failed``, which is fence-free by design (see its docstring).

Staged rows are never visible to search: they belong to a BUILDING generation that is not the
active generation of any version. Repositories never begin, commit or roll back; the caller owns
the transaction and should keep each batch in its own short transaction (no object IO, parsing or
model call inside one).

Input validation (batch size, language, vectors) runs before any SQL, so an invalid argument never
touches the database.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Collection, Sequence
from typing import Any, Final, cast

from sqlalchemy import CursorResult, insert, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from dkms.adapters.db.models.indexing import EMBEDDING_DIMENSIONS, ChunkEmbeddingRow
from dkms.adapters.db.repositories.jobs import JobRepository
from dkms.application.job_queue import LeaseLost
from dkms.domain.identifiers import IdentifierKind, extract_identifiers, normalize_identifier
from dkms.domain.indexing import IndexedChunk
from dkms.domain.jobs import JobLease

__all__ = [
    "MAX_BATCH_ROWS",
    "MAX_IDENTIFIER_CHARS",
    "NORM_TOLERANCE",
    "GenerationAlreadyStaged",
    "IndexingRepository",
    "identifier_rows_for_batch",
    "language_config_for",
    "lexical_config_for",
    "validate_embedding_vector",
]

# Staging batch cap (plan 8.3 suggests batches of about 100; the hard cap is 200 rows).
MAX_BATCH_ROWS: Final = 200
# Same tolerance as the embedding provider output contract (adapters/embeddings/bge_m3.py).
NORM_TOLERANCE: Final = 1e-3
# chunk_identifiers.identifier_raw and identifier_norm bound (migration 0008; titles are 512 long).
MAX_IDENTIFIER_CHARS: Final = 512

# Fixed allowlist: the regconfig name is a constant from this table, never client text.
# chunks.language_config keeps these values (CHECK in migration 0003).
_LANGUAGE_CONFIG: Final = {"en": "english", "es": "spanish", "und": "simple"}
_EXTRACTION_LANGUAGES: Final = frozenset(_LANGUAGE_CONFIG)
# search_vector is built with the accent-folding configurations of migration 0008 (design 7.6).
# search_vector_simple uses the literal 'dkms_simple' in the SQL text (never interpolated).
_LEXICAL_CONFIG: Final = {"en": "dkms_en", "es": "dkms_es", "und": "dkms_simple"}
_CONTROL_CHARS: Final = re.compile(r"[\x01-\x1f\x7f]")
# Lower-case SHA-256 hex, the form stored in index_generations.lexical_fingerprint (migration 0009).
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")


class GenerationAlreadyStaged(RuntimeError):
    """A generation already exists for this job claim. Each claim stages exactly one generation."""

    def __init__(self, job_id: uuid.UUID, claim_generation: int) -> None:
        super().__init__(f"job {job_id} claim {claim_generation} already has a staged generation")
        self.job_id = job_id
        self.claim_generation = claim_generation


def language_config_for(language: str) -> str:
    """Map an extraction language to its PostgreSQL text search configuration (plan 5.1).

    ``en`` -> ``english``, ``es`` -> ``spanish``, ``und`` -> ``simple``. Anything else raises
    ``ValueError``; the result is always one of the three allowlisted constants.
    """
    if not isinstance(language, str) or language not in _LANGUAGE_CONFIG:
        raise ValueError("language must be one of en, es, und")
    return _LANGUAGE_CONFIG[language]


def lexical_config_for(language: str) -> str:
    """Map an extraction language to the text search configuration of ``search_vector``.

    ``en`` -> ``dkms_en``, ``es`` -> ``dkms_es``, ``und`` -> ``dkms_simple`` (design 7.6). These are
    the accent-folding configurations of migration 0008. Anything else raises ``ValueError``; the
    result is always one of the three allowlisted constants.
    """
    if not isinstance(language, str) or language not in _LEXICAL_CONFIG:
        raise ValueError("language must be one of en, es, und")
    return _LEXICAL_CONFIG[language]


def identifier_rows_for_batch(
    *,
    chunks: Sequence[IndexedChunk],
    kinds: Collection[IdentifierKind],
    document_title: str,
    reference_ids: Sequence[str],
) -> list[tuple[uuid.UUID, str, str, str]]:
    """``(chunk_id, identifier_kind, identifier_raw, identifier_norm)`` rows for one chunk batch.

    Pure: no database and no logging (identifier values never leave this function except as rows).
    Every pattern match of an enabled kind in each chunk's content becomes a row of that chunk.
    The document title (``TITLE``) and each ``document_references.ref_id`` (``DOCUMENT_REF``) are
    attached to the ordinal-0 chunk only, so each generation holds them once. A batch without the
    ordinal-0 chunk yields no title or reference rows. Empty norms are skipped, and so is any value
    whose raw or norm exceeds ``MAX_IDENTIFIER_CHARS`` or contains a control character. Duplicate
    ``(chunk, kind, norm)`` keys keep their first raw value.
    """
    found: dict[tuple[uuid.UUID, str, str], str] = {}

    def add(chunk_id: uuid.UUID, kind: str, raw: str, norm: str) -> None:
        if not norm or len(raw) > MAX_IDENTIFIER_CHARS or len(norm) > MAX_IDENTIFIER_CHARS:
            return
        if _CONTROL_CHARS.search(raw) is not None:
            return
        found.setdefault((chunk_id, kind, norm), raw)

    for chunk in chunks:
        for match in extract_identifiers(chunk.content, kinds=kinds):
            add(chunk.id, match.kind.value, match.raw, match.norm)
    anchor = next((chunk for chunk in chunks if chunk.ordinal == 0), None)
    if anchor is not None:
        add(
            anchor.id,
            IdentifierKind.TITLE.value,
            document_title,
            normalize_identifier(document_title),
        )
        for ref_id in reference_ids:
            add(
                anchor.id,
                IdentifierKind.DOCUMENT_REF.value,
                ref_id,
                normalize_identifier(ref_id),
            )
    return [(chunk_id, kind, raw, norm) for (chunk_id, kind, norm), raw in found.items()]


def validate_embedding_vector(vector: Sequence[float], *, index: int = 0) -> list[float]:
    """Check one vector against the plan 8.3 contract and return it as floats.

    Exactly 1024 finite values, nonzero, with Euclidean norm within ``NORM_TOLERANCE`` of 1.
    Nothing is repaired; any violation raises ``ValueError``.
    """
    values: list[float] = []
    for value in vector:
        if isinstance(value, bool):
            raise ValueError(f"embedding {index} contains a non-numeric value")
        try:
            values.append(float(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"embedding {index} contains a non-numeric value") from exc
    if len(values) != EMBEDDING_DIMENSIONS:
        raise ValueError(
            f"embedding {index} has {len(values)} dimensions, expected {EMBEDDING_DIMENSIONS}"
        )
    if not all(math.isfinite(x) for x in values):
        raise ValueError(f"embedding {index} contains non-finite values")
    norm = math.sqrt(sum(x * x for x in values))
    if norm == 0.0 or abs(norm - 1.0) > NORM_TOLERANCE:
        raise ValueError(f"embedding {index} is not unit-normalized")
    return values


def _check_batch_size(count: int) -> None:
    if count > MAX_BATCH_ROWS:
        raise ValueError(f"batch has {count} rows; the maximum is {MAX_BATCH_ROWS}")


_INSERT_GENERATION_SQL: Final = """
INSERT INTO index_generations (
    id, tenant_id, document_id, document_version_id, job_id, claim_generation,
    pipeline_fingerprint, embedding_profile_id, status, lexical_fingerprint
) VALUES (
    :id, :tenant_id, :document_id, :version_id, :job_id, :claim_generation,
    :pipeline_fingerprint, :embedding_profile_id, 'BUILDING', :lexical_fingerprint
)
"""

_INSERT_EXTRACTION_SQL: Final = """
INSERT INTO extractions (
    id, tenant_id, index_generation_id, document_id, document_version_id,
    parser_id, parser_version, options_hash, structured_json_object_key,
    page_count, language_detected, status
) VALUES (
    :id, :tenant_id, :generation_id, :document_id, :version_id,
    :parser_id, :parser_version, :options_hash, :structured_json_object_key,
    :page_count, :language_detected, 'BUILDING'
)
"""

_LOAD_SOURCE_VERSION_SQL: Final = """
SELECT v.id AS version_id,
       v.document_id,
       v.object_key,
       v.sha256,
       v.size_bytes,
       v.mime_type,
       d.language,
       d.title
FROM document_versions v
JOIN documents d
  ON d.tenant_id = v.tenant_id
 AND d.id = v.document_id
WHERE v.tenant_id = :tenant_id
  AND v.document_id = :document_id
  AND v.id = :version_id
  AND d.purge_state IS NULL
"""

# Reference IDs are per document (document_references has no version column).
_LOAD_REFERENCE_IDS_SQL: Final = """
SELECT DISTINCT ref_id
FROM document_references
WHERE tenant_id = :tenant_id
  AND document_id = :document_id
ORDER BY ref_id
"""

_LOAD_ACTIVE_PROFILE_SQL: Final = """
SELECT id, model_id, model_revision, dimensions, preprocessing_hash
FROM embedding_profiles
WHERE tenant_id = :tenant_id
  AND active
"""

_EXISTING_CLAIM_GENERATION_SQL: Final = """
SELECT id
FROM index_generations
WHERE tenant_id = :tenant_id
  AND job_id = :job_id
  AND claim_generation = :claim_generation
"""

# The generation must belong to this exact claim and still be BUILDING. Anything else means the
# attempt no longer owns the output, which is reported as a lost lease.
_OWNED_BUILDING_GENERATION_SQL: Final = """
SELECT 1
FROM index_generations
WHERE tenant_id = :tenant_id
  AND id = :generation_id
  AND job_id = :job_id
  AND claim_generation = :claim_generation
  AND status = 'BUILDING'
"""

_INSERT_CHUNK_SQL: Final = """
INSERT INTO chunks (
    id, tenant_id, document_id, document_version_id, index_generation_id, extraction_id,
    ordinal, content, content_hash, page_start, page_end, section_path,
    char_start, char_end, token_count, source_locator, language_config,
    search_vector, identifier_vector, search_vector_simple
) VALUES (
    :id, :tenant_id, :document_id, :version_id, :generation_id, :extraction_id,
    :ordinal, :content, :content_hash, :page_start, :page_end,
    CAST(:section_path AS jsonb),
    :char_start, :char_end, :token_count, CAST(:source_locator AS jsonb), :language_config,
    to_tsvector(CAST(:search_config AS regconfig), :content),
    to_tsvector('simple', :content),
    to_tsvector(CAST('dkms_simple' AS regconfig), :content)
)
"""

# Identifier rows of this batch's chunks (design 5.2). Immutable. The trigger accepts rows only for
# a BUILDING generation, and the composite foreign key ties each row to its chunk's tenant.
_INSERT_IDENTIFIER_SQL: Final = """
INSERT INTO chunk_identifiers (
    tenant_id, chunk_id, identifier_kind, identifier_raw, identifier_norm
) VALUES (
    :tenant_id, :chunk_id, :kind, :raw, :norm
)
ON CONFLICT DO NOTHING
"""

# Chunks of this attempt's BUILDING generation only. The join keeps a worker from attaching a
# vector to a chunk staged by another job or another claim of the same tenant.
_OWNED_CHUNK_HASHES_SQL: Final = """
SELECT c.id, c.content_hash
FROM chunks c
JOIN index_generations g
  ON g.tenant_id = c.tenant_id
 AND g.id = c.index_generation_id
WHERE c.tenant_id = :tenant_id
  AND c.id = ANY(:chunk_ids)
  AND g.job_id = :job_id
  AND g.claim_generation = :claim_generation
  AND g.status = 'BUILDING'
"""

_FAIL_GENERATION_SQL: Final = """
UPDATE index_generations
SET status = 'FAILED'
WHERE tenant_id = :tenant_id
  AND id = :generation_id
  AND job_id = :job_id
  AND claim_generation = :claim_generation
  AND status = 'BUILDING'
RETURNING id
"""

_FAIL_EXTRACTION_SQL: Final = """
UPDATE extractions
SET status = 'FAILED'
WHERE tenant_id = :tenant_id
  AND index_generation_id = :generation_id
  AND status = 'BUILDING'
"""

_COUNT_CHUNKS_SQL: Final = """
SELECT count(*)
FROM chunks
WHERE tenant_id = :tenant_id
  AND index_generation_id = :generation_id
"""

_COUNT_EMBEDDINGS_SQL: Final = """
SELECT count(*)
FROM chunk_embeddings e
JOIN chunks c
  ON c.tenant_id = e.tenant_id
 AND c.id = e.chunk_id
WHERE e.tenant_id = :tenant_id
  AND c.index_generation_id = :generation_id
"""


# -- REFRESH_LEXICAL (S11-014e3) -------------------------------------------------------------
# The source of a refresh is the version's active generation. It is read with the tenant, the
# document and the version predicates, never by generation id alone. The left joins keep a source
# without an extraction or a status row visible, so the handler can refuse it with one code.
_READ_REFRESH_SOURCE_SQL: Final = """
SELECT g.id AS generation_id,
       g.status AS generation_status,
       g.pipeline_fingerprint,
       g.embedding_profile_id,
       g.lexical_fingerprint,
       g.chunk_count,
       e.id AS extraction_id,
       e.status AS extraction_status,
       e.parser_id,
       e.parser_version,
       e.options_hash,
       e.structured_json_object_key,
       e.page_count,
       e.language_detected,
       s.state AS embedding_state
FROM document_versions v
JOIN index_generations g
  ON g.tenant_id = v.tenant_id
 AND g.document_id = v.document_id
 AND g.document_version_id = v.id
 AND g.id = v.active_index_generation_id
JOIN documents d
  ON d.tenant_id = v.tenant_id
 AND d.id = v.document_id
LEFT JOIN extractions e
  ON e.tenant_id = g.tenant_id
 AND e.index_generation_id = g.id
LEFT JOIN generation_embedding_status s
  ON s.tenant_id = g.tenant_id
 AND s.index_generation_id = g.id
 AND s.embedding_profile_id = g.embedding_profile_id
WHERE v.tenant_id = :tenant_id
  AND v.document_id = :document_id
  AND v.id = :version_id
  AND d.purge_state IS NULL
"""

# Chunk count, and how many distinct text search configurations the source holds. A generation is
# staged with one language, so a refresh copies one language and refuses a mixed source.
_SUMMARIZE_SOURCE_CHUNKS_SQL: Final = """
SELECT count(*) AS chunk_count,
       count(DISTINCT c.language_config) AS config_count,
       min(c.language_config) AS language_config
FROM chunks c
WHERE c.tenant_id = :tenant_id
  AND c.index_generation_id = :generation_id
"""

# One page of the source chunks in ordinal order (keyset on ordinal, served by
# ix_chunks_generation_ordinal). Only the fields that a copy needs are read.
_READ_SOURCE_CHUNKS_SQL: Final = """
SELECT c.ordinal,
       c.content,
       c.content_hash,
       c.page_start,
       c.page_end,
       c.section_path,
       c.char_start,
       c.char_end,
       c.token_count,
       c.source_locator
FROM chunks c
WHERE c.tenant_id = :tenant_id
  AND c.index_generation_id = :generation_id
  AND c.ordinal > :after_ordinal
ORDER BY c.ordinal
LIMIT :limit
"""

# Embeddings of the copied chunks, from the source generation, in one INSERT ... SELECT. The new
# chunk is joined to its source chunk by ordinal, and the source embedding must belong to the same
# profile and carry the same content hash as the source chunk. The new generation must be this
# claim's BUILDING generation (the join), so the trigger on chunk_embeddings sees BUILDING. No model
# call and no object IO. This is a separate statement from the chunk insert, not a CTE.
_COPY_EMBEDDINGS_SQL: Final = """
INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id, embedding, content_hash)
SELECT n.tenant_id,
       n.id,
       :embedding_profile_id,
       se.embedding,
       se.content_hash
FROM chunks n
JOIN index_generations g
  ON g.tenant_id = n.tenant_id
 AND g.id = n.index_generation_id
JOIN chunks s
  ON s.tenant_id = n.tenant_id
 AND s.index_generation_id = :source_generation_id
 AND s.ordinal = n.ordinal
JOIN chunk_embeddings se
  ON se.tenant_id = s.tenant_id
 AND se.chunk_id = s.id
 AND se.embedding_profile_id = :embedding_profile_id
 AND se.content_hash = s.content_hash
WHERE n.tenant_id = :tenant_id
  AND n.id = ANY(:chunk_ids)
  AND g.job_id = :job_id
  AND g.claim_generation = :claim_generation
  AND g.status = 'BUILDING'
"""


class IndexingRepository:
    """Fenced staging writes for one job attempt. Never commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

    # -- fence -------------------------------------------------------------------

    def _lock_fence(self, lease: JobLease) -> None:
        """Lock the job row first and verify the fence; ``LeaseLost`` writes nothing."""
        if JobRepository(self._session).lock_fenced_job(lease) is None:
            raise LeaseLost(lease.job_id)

    def _require_owned_building(self, lease: JobLease, generation_id: uuid.UUID) -> None:
        row = self._session.execute(
            text(_OWNED_BUILDING_GENERATION_SQL),
            {
                "tenant_id": lease.tenant_id,
                "generation_id": generation_id,
                "job_id": lease.job_id,
                "claim_generation": lease.claim_generation,
            },
        ).first()
        if row is None:
            raise LeaseLost(lease.job_id)

    # -- staging writes ------------------------------------------------------------

    def create_generation_and_extraction(
        self,
        lease: JobLease,
        *,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        embedding_profile_id: uuid.UUID,
        pipeline_fingerprint: str,
        lexical_fingerprint: str,
        parser_id: str,
        parser_version: str,
        options_hash: str,
        structured_json_object_key: str,
        page_count: int | None,
        language_detected: str,
        generation_id: uuid.UUID | None = None,
        extraction_id: uuid.UUID | None = None,
    ) -> tuple[uuid.UUID, uuid.UUID]:
        """Create the BUILDING generation and its BUILDING extraction for this claim.

        A second call for the same claim raises ``GenerationAlreadyStaged``; it never reuses the
        earlier generation. ``pipeline_fingerprint`` must equal the leased job's fingerprint.
        ``lexical_fingerprint`` is the lexical identity the generation is built with (S11-014e1,
        ``compute_lexical_fingerprint``). It is required, has no default, and is written once; it
        must be 64 lower-case hexadecimal characters.
        ``generation_id`` and ``extraction_id`` may be supplied by the caller (MVP-021b) so that
        the structured object key and the chunk IDs can be computed before this transaction; when
        omitted, fresh UUID4 values are generated here.
        """
        if language_detected not in _EXTRACTION_LANGUAGES:
            raise ValueError("language_detected must be one of en, es, und")
        if pipeline_fingerprint != lease.pipeline_fingerprint:
            raise ValueError("pipeline_fingerprint must equal the leased job's fingerprint")
        if not _SHA256_HEX.fullmatch(lexical_fingerprint):
            raise ValueError("lexical_fingerprint must be 64 lower-case hexadecimal characters")
        self._lock_fence(lease)
        existing = self._session.execute(
            text(_EXISTING_CLAIM_GENERATION_SQL),
            {
                "tenant_id": lease.tenant_id,
                "job_id": lease.job_id,
                "claim_generation": lease.claim_generation,
            },
        ).first()
        if existing is not None:
            raise GenerationAlreadyStaged(lease.job_id, lease.claim_generation)

        generation_id = generation_id if generation_id is not None else uuid.uuid4()
        extraction_id = extraction_id if extraction_id is not None else uuid.uuid4()
        self._session.execute(
            text(_INSERT_GENERATION_SQL),
            {
                "id": generation_id,
                "tenant_id": lease.tenant_id,
                "document_id": document_id,
                "version_id": version_id,
                "job_id": lease.job_id,
                "claim_generation": lease.claim_generation,
                "pipeline_fingerprint": pipeline_fingerprint,
                "embedding_profile_id": embedding_profile_id,
                "lexical_fingerprint": lexical_fingerprint,
            },
        )
        self._session.execute(
            text(_INSERT_EXTRACTION_SQL),
            {
                "id": extraction_id,
                "tenant_id": lease.tenant_id,
                "generation_id": generation_id,
                "document_id": document_id,
                "version_id": version_id,
                "parser_id": parser_id,
                "parser_version": parser_version,
                "options_hash": options_hash,
                "structured_json_object_key": structured_json_object_key,
                "page_count": page_count,
                "language_detected": language_detected,
            },
        )
        return generation_id, extraction_id

    def insert_chunks_batch(
        self,
        lease: JobLease,
        *,
        generation_id: uuid.UUID,
        extraction_id: uuid.UUID,
        document_id: uuid.UUID,
        version_id: uuid.UUID,
        language: str,
        chunks: Sequence[IndexedChunk],
        identifier_kinds: Collection[IdentifierKind],
        document_title: str,
        reference_ids: Sequence[str],
    ) -> int:
        """Stage one batch of chunks, their identifier rows and their vectors.

        Returns the chunk count. The three tsvectors are computed in SQL. ``identifier_kinds`` are
        the enabled pattern kinds (``DKMS_IDENTIFIER_PATTERNS``). ``document_title`` and
        ``reference_ids`` are attached to the ordinal-0 chunk when this batch contains it. The
        identifier rows are written in the same fenced transaction as the chunks, after the chunk
        rows.
        """
        _check_batch_size(len(chunks))
        language_config = language_config_for(language)
        lexical_config = lexical_config_for(language)
        identifiers = identifier_rows_for_batch(
            chunks=chunks,
            kinds=identifier_kinds,
            document_title=document_title,
            reference_ids=reference_ids,
        )
        self._lock_fence(lease)
        if not chunks:
            return 0
        self._require_owned_building(lease, generation_id)
        payload = [
            {
                "id": chunk.id,
                "tenant_id": lease.tenant_id,
                "document_id": document_id,
                "version_id": version_id,
                "generation_id": generation_id,
                "extraction_id": extraction_id,
                "ordinal": chunk.ordinal,
                "content": chunk.content,
                "content_hash": chunk.content_hash,
                "page_start": chunk.page_start,
                "page_end": chunk.page_end,
                "section_path": json.dumps(list(chunk.section_path), allow_nan=False),
                "char_start": chunk.char_start,
                "char_end": chunk.char_end,
                "token_count": chunk.token_count,
                "source_locator": json.dumps(chunk.source_locator, allow_nan=False),
                "language_config": language_config,
                "search_config": lexical_config,
            }
            for chunk in chunks
        ]
        self._session.execute(text(_INSERT_CHUNK_SQL), payload)
        if identifiers:
            self._session.execute(
                text(_INSERT_IDENTIFIER_SQL),
                [
                    {
                        "tenant_id": lease.tenant_id,
                        "chunk_id": chunk_id,
                        "kind": kind,
                        "raw": raw,
                        "norm": norm,
                    }
                    for chunk_id, kind, raw, norm in identifiers
                ],
            )
        return len(payload)

    def insert_embeddings_batch(
        self,
        lease: JobLease,
        *,
        embedding_profile_id: uuid.UUID,
        rows: Sequence[tuple[uuid.UUID, Sequence[float], str]],
    ) -> int:
        """Stage one batch of vectors as ``(chunk_id, vector, content_hash)`` rows.

        Every vector is validated in Python first. Each chunk must be staged by this attempt's
        BUILDING generation and its stored hash must equal the given hash. The DB trigger also
        requires the generation's embedding profile. Returns the number of rows inserted.
        """
        _check_batch_size(len(rows))
        chunk_ids = [chunk_id for chunk_id, _, _ in rows]
        if len(set(chunk_ids)) != len(chunk_ids):
            raise ValueError("a chunk may have only one embedding per batch")
        vectors = [
            validate_embedding_vector(vector, index=index)
            for index, (_, vector, _) in enumerate(rows)
        ]
        self._lock_fence(lease)
        if not rows:
            return 0
        found = {
            row[0]: row[1]
            for row in self._session.execute(
                text(_OWNED_CHUNK_HASHES_SQL),
                {
                    "tenant_id": lease.tenant_id,
                    "chunk_ids": chunk_ids,
                    "job_id": lease.job_id,
                    "claim_generation": lease.claim_generation,
                },
            ).all()
        }
        for chunk_id, _, content_hash in rows:
            stored = found.get(chunk_id)
            if stored is None:
                raise ValueError("embedding targets a chunk not staged by this attempt")
            if stored != content_hash:
                raise ValueError("embedding content_hash does not match the chunk")
        self._session.execute(
            insert(ChunkEmbeddingRow),
            [
                {
                    "tenant_id": lease.tenant_id,
                    "chunk_id": chunk_id,
                    "embedding_profile_id": embedding_profile_id,
                    "embedding": vector,
                    "content_hash": content_hash,
                }
                for (chunk_id, _, content_hash), vector in zip(rows, vectors, strict=True)
            ],
        )
        return len(rows)

    def copy_embeddings_batch(
        self,
        lease: JobLease,
        *,
        embedding_profile_id: uuid.UUID,
        source_generation_id: uuid.UUID,
        chunk_ids: Sequence[uuid.UUID],
    ) -> int:
        """Copy the source embeddings of this batch's chunks (S11-014e3). Returns rows inserted.

        ``chunk_ids`` are chunks staged by this claim's BUILDING generation in the same transaction
        (``insert_chunks_batch`` runs first). Each copied row takes the source vector and the source
        content hash. The caller compares the returned count with ``len(chunk_ids)``: a shortfall
        means the source lacks an embedding or a matching hash for one chunk, and nothing is kept.
        """
        _check_batch_size(len(chunk_ids))
        if len(set(chunk_ids)) != len(chunk_ids):
            raise ValueError("a chunk may have only one embedding per batch")
        self._lock_fence(lease)
        if not chunk_ids:
            return 0
        result = self._session.execute(
            text(_COPY_EMBEDDINGS_SQL),
            {
                "tenant_id": lease.tenant_id,
                "embedding_profile_id": embedding_profile_id,
                "source_generation_id": source_generation_id,
                "chunk_ids": list(chunk_ids),
                "job_id": lease.job_id,
                "claim_generation": lease.claim_generation,
            },
        )
        return int(cast(CursorResult[Any], result).rowcount)

    def lock_refresh_job(self, lease: JobLease) -> None:
        """Lock the job row and verify the fence (S11-014e3). ``LeaseLost`` writes nothing."""
        self._lock_fence(lease)

    def read_refresh_source(self, lease: JobLease) -> RowMapping | None:
        """The version's active generation with its extraction and embedding status (read only).

        None when the version has no active generation. The caller decides whether the source is
        usable (READY, extraction READY, embedding COMPLETE, the same pipeline fingerprint).
        """
        return (
            self._session.execute(
                text(_READ_REFRESH_SOURCE_SQL),
                {
                    "tenant_id": lease.tenant_id,
                    "document_id": lease.document_id,
                    "version_id": lease.version_id,
                },
            )
            .mappings()
            .first()
        )

    def summarize_source_chunks(self, lease: JobLease, *, generation_id: uuid.UUID) -> RowMapping:
        """Chunk count, distinct language configs and one config name of a source generation."""
        return (
            self._session.execute(
                text(_SUMMARIZE_SOURCE_CHUNKS_SQL),
                {"tenant_id": lease.tenant_id, "generation_id": generation_id},
            )
            .mappings()
            .one()
        )

    def read_source_chunks(
        self,
        lease: JobLease,
        *,
        generation_id: uuid.UUID,
        after_ordinal: int,
        limit: int,
    ) -> list[RowMapping]:
        """One page of source chunks with ordinal greater than ``after_ordinal`` (read only)."""
        if not 1 <= limit <= MAX_BATCH_ROWS:
            raise ValueError(f"limit must be between 1 and {MAX_BATCH_ROWS}")
        return list(
            self._session.execute(
                text(_READ_SOURCE_CHUNKS_SQL),
                {
                    "tenant_id": lease.tenant_id,
                    "generation_id": generation_id,
                    "after_ordinal": after_ordinal,
                    "limit": limit,
                },
            )
            .mappings()
            .all()
        )

    def complete_without_publication(self, lease: JobLease) -> None:
        """Fenced LEASED -> SUCCEEDED for a refresh whose version already has the current lexical
        fingerprint (S11-014e3). No generation is created and no pointer moves.
        """
        self._lock_fence(lease)
        if JobRepository(self._session).succeed_fenced(lease) != 1:
            raise LeaseLost(lease.job_id)

    def mark_generation_failed(self, lease: JobLease, generation_id: uuid.UUID) -> bool:
        """Mark this claim's BUILDING generation and its extraction FAILED. Returns True if changed.

        This method takes no fence lock on purpose. A worker that lost its lease must still be
        able to record its own failure, and a stale failure must not wait on a reclaimed job.
        Safety comes from the WHERE clause instead: the generation must match the job, the claim
        generation and the tenant, and must still be BUILDING. A READY or FAILED generation, and
        any other claim's generation, is never changed.
        """
        row = self._session.execute(
            text(_FAIL_GENERATION_SQL),
            {
                "tenant_id": lease.tenant_id,
                "generation_id": generation_id,
                "job_id": lease.job_id,
                "claim_generation": lease.claim_generation,
            },
        ).first()
        if row is None:
            return False
        self._session.execute(
            text(_FAIL_EXTRACTION_SQL),
            {"tenant_id": lease.tenant_id, "generation_id": generation_id},
        )
        return True

    # -- reads for the orchestration (short read transactions, no fence) ------------

    def load_source_version(self, lease: JobLease) -> RowMapping | None:
        """Version lineage and original metadata for the leased job, or None if not found."""
        return (
            self._session.execute(
                text(_LOAD_SOURCE_VERSION_SQL),
                {
                    "tenant_id": lease.tenant_id,
                    "document_id": lease.document_id,
                    "version_id": lease.version_id,
                },
            )
            .mappings()
            .first()
        )

    def load_active_embedding_profile(self, tenant_id: str) -> RowMapping | None:
        """The tenant's single ACTIVE embedding profile, or None if the tenant has none."""
        return (
            self._session.execute(text(_LOAD_ACTIVE_PROFILE_SQL), {"tenant_id": tenant_id})
            .mappings()
            .first()
        )

    def load_reference_ids(self, lease: JobLease) -> tuple[str, ...]:
        """Distinct ``document_references.ref_id`` of the leased job's document, sorted."""
        rows = (
            self._session.execute(
                text(_LOAD_REFERENCE_IDS_SQL),
                {"tenant_id": lease.tenant_id, "document_id": lease.document_id},
            )
            .scalars()
            .all()
        )
        return tuple(str(row) for row in rows)

    # -- observation -----------------------------------------------------------------

    def count_chunks(self, *, tenant_id: str, generation_id: uuid.UUID) -> int:
        value: int = self._session.execute(
            text(_COUNT_CHUNKS_SQL), {"tenant_id": tenant_id, "generation_id": generation_id}
        ).scalar_one()
        return value

    def count_embeddings(self, *, tenant_id: str, generation_id: uuid.UUID) -> int:
        value: int = self._session.execute(
            text(_COUNT_EMBEDDINGS_SQL), {"tenant_id": tenant_id, "generation_id": generation_id}
        ).scalar_one()
        return value
