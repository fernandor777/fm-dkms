"""HF tokenizer adapter without the ml extra: offset conversion, overhead check and verification
before load (MVP-019). The `tokenizers` package is never imported here; real files are ml tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.indexing.hf_tokenizer import (
    HfTokenizer,
    _byte_to_char,
    load_bge_m3_tokenizer,
)
from dkms.model_artifacts.manifest import ModelArtifactError, load_manifest


class _Enc:
    def __init__(self, offsets: list[tuple[int, int]], ids: list[int]) -> None:
        self.offsets = offsets
        self.ids = ids


class _FakeBackend:
    """Reports the offsets it is given, for either the probe or the test string."""

    def __init__(self, offsets_for: dict[str, list[tuple[int, int]]], specials: int = 2) -> None:
        self._offsets_for = offsets_for
        self._specials = specials

    def encode(self, text: str, add_special_tokens: bool = True) -> _Enc:
        offsets = self._offsets_for.get(text, [(0, len(text))])
        count = len(offsets) + (self._specials if add_special_tokens else 0)
        return _Enc(offsets, list(range(count)))


def test_byte_offsets_are_converted_to_character_indices() -> None:
    text = "ñ😀xy"  # chars: ñ(0) 😀(1) x(2) y(3); bytes: 2 + 4 + 1 + 1 = 8
    backend = _FakeBackend({text: [(0, 2), (2, 6), (6, 7), (7, 8)]})
    tokenizer = HfTokenizer(backend, identity="a" * 64, byte_offsets=True)
    assert tokenizer.encode(text).offsets == ((0, 1), (1, 2), (2, 3), (3, 4))


def test_character_offsets_pass_through_unchanged() -> None:
    text = "a😀b"
    backend = _FakeBackend({text: [(0, 1), (1, 2), (2, 3)]})
    tokenizer = HfTokenizer(backend, identity="a" * 64, byte_offsets=False)
    assert tokenizer.encode(text).offsets == ((0, 1), (1, 2), (2, 3))


def test_byte_to_char_maps_every_byte_to_its_character() -> None:
    mapping = _byte_to_char("é😀")  # bytes 0-1 = é, 2-5 = 😀
    assert mapping == [0, 0, 1, 1, 1, 1, 2]


def test_special_overhead_and_identity_are_exposed() -> None:
    tokenizer = HfTokenizer(_FakeBackend({}), identity="c" * 64, byte_offsets=False)
    assert tokenizer.special_token_overhead == 2
    assert tokenizer.identity == "c" * 64


def test_loader_refuses_a_missing_or_corrupt_tokenizer_before_import(tmp_path: Path) -> None:
    manifest = load_manifest(Path("models/manifest.json"))
    with pytest.raises(ModelArtifactError):
        load_bge_m3_tokenizer(manifest, tmp_path)
    (tmp_path / "tokenizer.json").write_bytes(b"{}")
    with pytest.raises(ModelArtifactError) as info:
        load_bge_m3_tokenizer(manifest, tmp_path)
    assert info.value.problems[0].path == "tokenizer.json"


def test_manifest_fixture_pins_the_tokenizer_file() -> None:
    data: Any = json.loads(Path("models/manifest.json").read_text(encoding="utf-8"))
    entry = next(f for f in data["files"] if f["path"] == "tokenizer.json")
    assert entry["sha256"] == "21106b6d7dab2952c1d496fb21d5dc9db75c28ed361a05f5020bbba27810dd08"
