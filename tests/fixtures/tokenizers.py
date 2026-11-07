"""Deterministic fake tokenizers for host unit tests (MVP-019). Never a substitute for BGE-M3.

``WordTokenizer`` makes one content token per word or punctuation mark with exact character
offsets, so window boundaries are predictable. ``PhantomStartTokenizer`` adds one extra token for
any text that starts with a lowercase letter, which mimics a re-tokenized slice costing more than
the same tokens inside the full text. That exercises the chunker's shrink path.
"""

from __future__ import annotations

import re

from dkms.ports.tokenizer import TokenizedText

_TOKEN: re.Pattern[str] = re.compile(r"\w+|[^\w\s]")


class WordTokenizer:
    identity: str = "fake-word-tokenizer-v1"
    special_token_overhead: int = 2

    def encode(self, text: str) -> TokenizedText:
        return TokenizedText(tuple((m.start(), m.end()) for m in _TOKEN.finditer(text)))


class PhantomStartTokenizer(WordTokenizer):
    identity: str = "fake-phantom-start-tokenizer-v1"

    def encode(self, text: str) -> TokenizedText:
        base = super().encode(text)
        if text[:1].islower():
            return TokenizedText(((0, 0), *base.offsets))
        return base
