"""Embedding preprocessing identity (plan 5.1, 8.3): pure, standard library only.

This neutral module gives the domain pipeline identity and the CLI profile seeding one shared
definition. It must not import third-party packages or adapters (checked by import isolation).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Final

# Documented preprocessing contract. Its SHA-256 is stored as embedding_profiles.preprocessing_hash.
# Changing this text changes the hash, so every existing profile must be replaced by a new one.
# The text carries no instruction prefix: BGE-M3 dense passages and queries are embedded raw.
PREPROCESSING_SPEC: Final = (
    "dkms-embedding-preprocessing v1\n"
    "unicode: NFC normalization of the input text\n"
    "whitespace: CRLF and CR become LF; each run of whitespace becomes one ASCII space;\n"
    "    leading and trailing whitespace is removed\n"
    "instruction prefix: none, for passages and queries alike\n"
    "tokenizer: BGE-M3 tokenizer, max_length 512 tokens including special tokens\n"
    "pooling: CLS token; output is L2-normalized to unit norm (tolerance 1e-3); float32\n"
)


def preprocessing_hash() -> str:
    """Lowercase hex SHA-256 of PREPROCESSING_SPEC (UTF-8, NFC-normalized)."""
    normalized_spec = unicodedata.normalize("NFC", PREPROCESSING_SPEC)
    return hashlib.sha256(normalized_spec.encode("utf-8")).hexdigest()


_WHITESPACE_RUN: Final = re.compile(r"\s+")


def normalize_embedding_text(text: str) -> str:
    """Apply the PREPROCESSING_SPEC text rules (NFC; whitespace runs to one space; trimmed).

    Pure and shared by documents and queries. The result may be empty; callers reject that.
    """
    nfc = unicodedata.normalize("NFC", text)
    return _WHITESPACE_RUN.sub(" ", nfc).strip(" ")
