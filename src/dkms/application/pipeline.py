"""Pipeline identity fingerprint for processing jobs (plan 5.1, 8.3).

``processing_jobs.pipeline_fingerprint`` binds a job to the parser, limits, chunker, embedding
model revision and preprocessing that produced its output. The value is a SHA-256 over canonical
JSON of exactly these inputs, so it changes whenever any of them changes and never otherwise.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

from dkms.config import Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.indexing import CHUNK_SPECIAL_TOKEN_OVERHEAD, CHUNKER_ALGORITHM_VERSION
from dkms.model_artifacts.manifest import find_manifest_file, load_manifest

PIPELINE_SCHEMA_VERSION: Final = 1
CHUNK_MAX_TOKENS: Final = 512
CHUNK_OVERLAP_TOKENS: Final = 64
CHUNK_TOKENIZER_FILE: Final = "tokenizer.json"
EMBEDDING_DIMENSIONS: Final = 1024


def pipeline_identity(settings: Settings) -> dict[str, Any]:
    """The exact structure hashed by :func:`compute_pipeline_fingerprint` (for inspection).

    The tokenizer digest is read from the configured manifest. A manifest that cannot be read or
    does not list ``tokenizer.json`` raises ``ManifestError``; there is no default digest.
    """
    tokenizer = find_manifest_file(
        load_manifest(settings.embedding_manifest_path), CHUNK_TOKENIZER_FILE
    )
    return {
        "schema": PIPELINE_SCHEMA_VERSION,
        "parser_backend": settings.parser_backend,
        "limits": {
            "max_pdf_pages": settings.max_pdf_pages,
            "max_docx_uncompressed": settings.max_docx_uncompressed_bytes,
            "max_docx_entries": settings.max_docx_entries,
            "max_compression_ratio": settings.max_compression_ratio,
            "max_extracted_chars": settings.max_extracted_chars,
            "max_chunks": settings.max_chunks,
        },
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
    }


def compute_pipeline_fingerprint(settings: Settings) -> str:
    """Lowercase 64-character hex SHA-256 of the canonical pipeline identity."""
    encoded = json.dumps(
        pipeline_identity(settings),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
