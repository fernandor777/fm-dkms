"""Chunker port (plan sections 6, 8.3)."""

from typing import Protocol
from uuid import UUID

from dkms.domain.indexing import IndexedChunk, ParsedDocument


class Chunker(Protocol):
    def chunk(
        self,
        document: ParsedDocument,
        *,
        extraction_id: UUID,
        max_tokens: int = 512,
        overlap_tokens: int = 64,
    ) -> tuple[IndexedChunk, ...]: ...
