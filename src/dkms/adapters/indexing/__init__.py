"""Indexing adapters: token-aware chunker (MVP-019) and its tokenizer adapter."""

from dkms.adapters.indexing.chunker import (
    DEFAULT_MAX_CHUNKS,
    ChunkingError,
    ChunkingErrorCode,
    TokenAwareChunker,
)

__all__ = [
    "DEFAULT_MAX_CHUNKS",
    "ChunkingError",
    "ChunkingErrorCode",
    "TokenAwareChunker",
]
