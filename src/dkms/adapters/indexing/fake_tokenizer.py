"""Deterministic word tokenizer for the test environment only (MVP-030a, ADR 013).

The test image carries neither the ``tokenizers`` package nor the BGE-M3 ``tokenizer.json``, so a
worker process started with ``DKMS_ENVIRONMENT=test`` and ``DKMS_EMBEDDING_BACKEND=fake`` uses this
tokenizer instead (``wiring.build_tokenizer`` makes that choice; nothing else does). One content
token per word or punctuation mark, with exact character offsets. It says nothing about BGE-M3
token counts and is never used for retrieval-quality claims.
"""

from __future__ import annotations

import re
from typing import Final

from dkms.domain.indexing import CHUNK_SPECIAL_TOKEN_OVERHEAD
from dkms.ports.tokenizer import TokenizedText

__all__ = ["FAKE_TOKENIZER_IDENTITY", "FakeWordTokenizer"]

FAKE_TOKENIZER_IDENTITY: Final = "fake-word-tokenizer-v1"
_TOKEN: Final = re.compile(r"\w+|[^\w\s]")


class FakeWordTokenizer:
    """``TokenizerPort`` with word-level content tokens and exact character offsets."""

    @property
    def identity(self) -> str:
        return FAKE_TOKENIZER_IDENTITY

    @property
    def special_token_overhead(self) -> int:
        return CHUNK_SPECIAL_TOKEN_OVERHEAD

    def encode(self, text: str) -> TokenizedText:
        return TokenizedText(tuple((m.start(), m.end()) for m in _TOKEN.finditer(text)))
