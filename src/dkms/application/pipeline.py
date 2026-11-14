"""Pipeline identity fingerprint for processing jobs (plan 5.1, 8.3).

``processing_jobs.pipeline_fingerprint`` binds a job to the parsers (text and Docling, including
the Docling release, OCR pins and manifest digest), limits, chunker, embedding model revision and
preprocessing that produced its output. The value is a SHA-256 over canonical JSON of exactly these
inputs, so it changes whenever any of them changes and never otherwise. Every input is a static pin
or a settings value: the fingerprint is computed in the API, which has no Docling or Tesseract.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

from dkms.adapters.parsing import text as text_parser
from dkms.adapters.parsing.docling import docling_parser_identity
from dkms.config import Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.identifiers import parse_identifier_kinds, pattern_set_fingerprint
from dkms.domain.indexing import CHUNK_SPECIAL_TOKEN_OVERHEAD, CHUNKER_ALGORITHM_VERSION
from dkms.model_artifacts.manifest import find_manifest_file, load_manifest

# Version 2 added the ``parsers`` block (text and Docling identity). Every job fingerprint changes
# with it; there is no deployed data to migrate (pre-release).
# Version 3 added the ``lexical`` block (S11-014c): the accent-folding configurations, the enabled
# identifier kinds and the identifier pattern set. Every job fingerprint changes with it.
# Pre-release, so there is no deployed data to migrate. Existing READY generations are refreshed
# by REFRESH_LEXICAL (S11-014e), which rebuilds their lexical artifacts without re-embedding.
PIPELINE_SCHEMA_VERSION: Final = 3
LEXICAL_VERSION: Final = "lexical-v1"
# The text search configurations of migration 0008 (design 7.6), in the order they are hashed.
LEXICAL_CONFIGS: Final = ("dkms_es", "dkms_en", "dkms_simple")
CHUNK_MAX_TOKENS: Final = 512
CHUNK_OVERLAP_TOKENS: Final = 64
CHUNK_TOKENIZER_FILE: Final = "tokenizer.json"
EMBEDDING_DIMENSIONS: Final = 1024


def pipeline_identity(settings: Settings) -> dict[str, Any]:
    """The exact structure hashed by :func:`compute_pipeline_fingerprint` (for inspection).

    The tokenizer digest and the Docling identity are read from the configured manifest, which is
    loaded once. A manifest that cannot be read or does not list ``tokenizer.json`` raises
    ``ManifestError``; there is no default digest.
    """
    manifest = load_manifest(settings.embedding_manifest_path)
    tokenizer = find_manifest_file(manifest, CHUNK_TOKENIZER_FILE)
    limits = {
        "max_pdf_pages": settings.max_pdf_pages,
        "max_docx_uncompressed": settings.max_docx_uncompressed_bytes,
        "max_docx_entries": settings.max_docx_entries,
        "max_compression_ratio": settings.max_compression_ratio,
        "max_extracted_chars": settings.max_extracted_chars,
        "max_chunks": settings.max_chunks,
    }
    return {
        "schema": PIPELINE_SCHEMA_VERSION,
        "parser_backend": settings.parser_backend,
        "parsers": {
            "text": {
                "id": text_parser.PARSER_ID,
                "version": text_parser.PARSER_VERSION,
            },
            "docling": docling_parser_identity(
                manifest,
                max_pdf_pages=settings.max_pdf_pages,
                max_extracted_chars=settings.max_extracted_chars,
                max_docx_uncompressed_bytes=settings.max_docx_uncompressed_bytes,
                max_docx_entries=settings.max_docx_entries,
                max_compression_ratio=settings.max_compression_ratio,
            ),
        },
        "limits": limits,
        "chunking": {
            "algorithm_version": CHUNKER_ALGORITHM_VERSION,
            "max_tokens": CHUNK_MAX_TOKENS,
            "overlap_tokens": CHUNK_OVERLAP_TOKENS,
            "special_token_overhead": CHUNK_SPECIAL_TOKEN_OVERHEAD,
            "tokenizer": {"file": CHUNK_TOKENIZER_FILE, "sha256": tokenizer.sha256},
        },
        "embedding": {
            "model_id": settings.embedding_model_id,
            "revision": settings.embedding_model_revision,
            "dimensions": EMBEDDING_DIMENSIONS,
            "preprocessing_hash": preprocessing_hash(),
        },
        "lexical": lexical_identity(settings),
    }


def lexical_identity(settings: Settings) -> dict[str, Any]:
    """The ``lexical`` block of :func:`pipeline_identity` (S11-014e1).

    Reads only the identifier pattern setting and the static lexical pins. It never loads the
    embedding manifest, so it can run wherever the settings are available.
    """
    return {
        "version": LEXICAL_VERSION,
        "configs": list(LEXICAL_CONFIGS),
        "identifier_kinds": sorted(
            kind.value for kind in parse_identifier_kinds(settings.identifier_patterns)
        ),
        "patterns": pattern_set_fingerprint(),
    }


def _canonical_sha256(identity: dict[str, Any]) -> str:
    """Lowercase hex SHA-256 of the canonical JSON (sorted keys, compact, UTF-8) of ``identity``."""
    encoded = json.dumps(
        identity,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_pipeline_fingerprint(settings: Settings) -> str:
    """Lowercase 64-character hex SHA-256 of the canonical pipeline identity."""
    return _canonical_sha256(pipeline_identity(settings))


def compute_lexical_fingerprint(settings: Settings) -> str:
    """Lowercase 64-character hex SHA-256 of the canonical ``lexical`` identity block.

    This is the value stored in ``index_generations.lexical_fingerprint`` for every new generation
    (S11-014e1). It is pure: it does not read the embedding manifest, so it does not depend on the
    model or parser pins. It equals the SHA-256 of ``pipeline_identity(settings)["lexical"]`` in the
    same canonical form as the pipeline fingerprint.
    """
    return _canonical_sha256(lexical_identity(settings))
