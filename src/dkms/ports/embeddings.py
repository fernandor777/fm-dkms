"""Embedding provider port (plan sections 2, 6, 8.3).

Identity attributes are read-only properties so that frozen dataclasses (and other
immutable implementations) satisfy the Protocol structurally.
"""

from collections.abc import Sequence
from typing import Protocol


class EmbeddingProvider(Protocol):
    @property
    def model_id(self) -> str: ...

    @property
    def model_revision(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    @property
    def preprocessing_hash(self) -> str: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...
