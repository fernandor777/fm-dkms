"""Hugging Face fast tokenizer adapter for the chunker (MVP-019; ADR 010).

Loads the pinned BGE-M3 ``tokenizer.json`` with the ``tokenizers`` library, which is imported
only inside ``load_bge_m3_tokenizer`` (the ``ml`` extra). Import of this module is ML-free.

Before loading, the file is checked against ``models/manifest.json`` (presence, size and
SHA-256) with ``check_file``. Only this one file is hashed; the 2 GB weights are not read. Nothing
is downloaded. Offsets come from ``Encoding.offsets`` of the library. They are converted to
Python character indices if the library reports UTF-8 byte offsets; a probe with multi-byte
characters decides which, and a probe that fits neither raises ``ModelArtifactError``.
Subword strings are never joined to rebuild text.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Final

from dkms.config import Settings
from dkms.domain.indexing import CHUNK_SPECIAL_TOKEN_OVERHEAD
from dkms.model_artifacts.manifest import (
    ModelArtifactError,
    ModelManifest,
    check_file,
    default_model_dir,
    find_manifest_file,
    load_manifest,
)
from dkms.ports.tokenizer import TokenizedText

__all__ = ["TOKENIZER_FILE", "HfTokenizer", "load_bge_m3_tokenizer", "load_tokenizer_from_settings"]

TOKENIZER_FILE: Final = "tokenizer.json"
_PROBE: Final = "ñ😀xyz"


class HfTokenizer:
    """``TokenizerPort`` over a loaded ``tokenizers.Tokenizer`` (content tokens only)."""

    def __init__(self, backend: Any, *, identity: str, byte_offsets: bool) -> None:
        self._backend = backend
        self._identity = identity
        self._byte_offsets = byte_offsets

    @property
    def identity(self) -> str:
        return self._identity

    @property
    def special_token_overhead(self) -> int:
        return CHUNK_SPECIAL_TOKEN_OVERHEAD

    def encode(self, text: str) -> TokenizedText:
        raw = self._backend.encode(text, add_special_tokens=False).offsets
        if not self._byte_offsets:
            return TokenizedText(offsets=tuple((int(a), int(b)) for a, b in raw))
        to_char = _byte_to_char(text)
        return TokenizedText(offsets=tuple((to_char[int(a)], to_char[int(b)]) for a, b in raw))


def _byte_to_char(text: str) -> list[int]:
    """Map each UTF-8 byte index to the character index that contains it (end: exclusive)."""
    mapping: list[int] = []
    for index, char in enumerate(text):
        mapping.extend([index] * len(char.encode("utf-8")))
    mapping.append(len(text))
    return mapping


def _offsets_mode(backend: Any) -> bool:
    """True when the library reports UTF-8 byte offsets, False for character offsets."""
    probe_end = backend.encode(_PROBE, add_special_tokens=False).offsets[-1][1]
    if probe_end == len(_PROBE):
        return False
    if probe_end == len(_PROBE.encode("utf-8")):
        return True
    raise ModelArtifactError("tokenizer offsets are neither character nor byte offsets")


def _check_overhead(backend: Any) -> None:
    with_specials = len(backend.encode("x", add_special_tokens=True).ids)
    without = len(backend.encode("x", add_special_tokens=False).ids)
    if with_specials - without != CHUNK_SPECIAL_TOKEN_OVERHEAD:
        raise ModelArtifactError("tokenizer special-token overhead does not match the chunker")


def load_bge_m3_tokenizer(manifest: ModelManifest, model_dir: Path) -> HfTokenizer:
    """Verify ``tokenizer.json`` against the manifest, then load it from ``model_dir``."""
    entry = find_manifest_file(manifest, TOKENIZER_FILE)
    problem = check_file(model_dir, entry)
    if problem is not None:
        raise ModelArtifactError(
            f"tokenizer artifact failed verification ({problem.kind.value})", (problem,)
        )
    # Lazy import: only the ml extra provides this package (absent from the host environment).
    tokenizers: Any = importlib.import_module("tokenizers")
    backend = tokenizers.Tokenizer.from_file(str(model_dir / entry.path))
    _check_overhead(backend)
    return HfTokenizer(
        backend,
        identity=entry.sha256,
        byte_offsets=_offsets_mode(backend),
    )


def load_tokenizer_from_settings(settings: Settings) -> HfTokenizer:
    """Load the tokenizer named by the configured manifest and models directory."""
    manifest = load_manifest(settings.embedding_manifest_path)
    return load_bge_m3_tokenizer(manifest, default_model_dir(settings.models_dir, manifest))
