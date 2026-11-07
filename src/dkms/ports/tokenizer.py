"""Tokenizer port used by the chunker (plan sections 6, 8.3, MVP-019).

The chunker needs only three things from a tokenizer: per-token character offsets into the text
it was given (content tokens only, no special tokens), the number of special tokens added around
one sequence, and an identity string that names the exact tokenizer files.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class TokenizedText:
    """Content tokens of one text. ``offsets[i]`` is the half-open ``(char_start, char_end)``
    of token ``i`` in Python ``str`` character indices of the encoded text."""

    offsets: tuple[tuple[int, int], ...]

    @property
    def count(self) -> int:
        return len(self.offsets)


class TokenizerPort(Protocol):
    @property
    def identity(self) -> str:
        """Stable name of the tokenizer files (for example the tokenizer.json SHA-256)."""
        ...

    @property
    def special_token_overhead(self) -> int:
        """Special tokens added around one sequence when it is embedded."""
        ...

    def encode(self, text: str) -> TokenizedText:
        """Content tokens of ``text`` without special tokens, with character offsets."""
        ...
