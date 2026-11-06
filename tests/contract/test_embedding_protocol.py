"""Structural check: a frozen dataclass satisfies the EmbeddingProvider Protocol.

This module is type-checked explicitly (``uv run mypy tests/contract/test_embedding_protocol.py``)
because the project mypy target covers ``src/dkms`` only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from dkms.ports.embeddings import EmbeddingProvider


@dataclass(frozen=True)
class FrozenEmbeddingFixture:
    model_id: str
    model_revision: str
    dimensions: int
    preprocessing_hash: str

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        raise NotImplementedError("type-check fixture only")

    def embed_query(self, query: str) -> list[float]:
        raise NotImplementedError("type-check fixture only")


_PROVIDER: EmbeddingProvider = FrozenEmbeddingFixture(
    model_id="BAAI/bge-m3",
    model_revision="5617a9f61b028005a4858fdac845db406aefb181",
    dimensions=1024,
    preprocessing_hash="c" * 64,
)


def test_frozen_fixture_exposes_identity_attributes() -> None:
    assert _PROVIDER.model_id == "BAAI/bge-m3"
    assert _PROVIDER.dimensions == 1024
    assert len(_PROVIDER.preprocessing_hash) == 64
