"""Deterministic fake embedding provider (MVP-021c). Test and local use only.

It satisfies the ``EmbeddingProvider`` port with the same identity as the seeded BGE-M3 profile
(model id, revision, preprocessing hash, 1024 dimensions), so the relational pipeline can run end
to end without model weights. Its vectors are unit-norm and reproducible from the text, but they
carry no meaning: they prove contracts, never retrieval quality.

Construction is refused when ``DKMS_ENVIRONMENT=production``, in addition to the Settings rule
that rejects ``embedding_backend=fake`` in production.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Sequence
from typing import Final

from dkms.adapters.embeddings.bge_m3 import EMBEDDING_DIMENSIONS, prepare_texts
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import preprocessing_hash

__all__ = ["FakeEmbeddingProvider"]

_FAKE_MODEL_ID: Final = EMBEDDING_MODEL_ID
_FAKE_REVISION: Final = EMBEDDING_MODEL_REVISION


class FakeEmbeddingProvider:
    """Structural ``EmbeddingProvider`` with deterministic unit vectors."""

    def __init__(self, settings: Settings) -> None:
        if settings.environment == "production":
            raise ValueError("the fake embedding provider is not allowed in production")
        self._preprocessing_hash = preprocessing_hash()

    backend_name = "fake"

    @property
    def model_id(self) -> str:
        return _FAKE_MODEL_ID

    @property
    def model_revision(self) -> str:
        return _FAKE_REVISION

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    @property
    def preprocessing_hash(self) -> str:
        return self._preprocessing_hash

    def load(self) -> None:
        """No model to load; present so the fake can stand in for the BGE-M3 provider."""

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if len(texts) == 0:
            return []
        return [_unit_vector(text) for text in prepare_texts(texts)]

    def embed_query(self, query: str) -> list[float]:
        return _unit_vector(prepare_texts([query])[0])


def _unit_vector(text: str) -> list[float]:
    seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed)
    raw = [rng.uniform(-1.0, 1.0) for _ in range(EMBEDDING_DIMENSIONS)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]
