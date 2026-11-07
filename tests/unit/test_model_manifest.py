"""Model manifest schema, canonical form and offline verification (MVP-020a). No network."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from dkms.model_artifacts.manifest import (
    ManifestError,
    ManifestFile,
    ModelIdentity,
    ModelManifest,
    ProblemKind,
    default_model_dir,
    dump_manifest,
    load_manifest,
    manifest_from_dict,
    parse_manifest,
    pinned_download_url,
    verify_model_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_MANIFEST = REPO_ROOT / "models" / "manifest.json"
PINNED_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
REQUIRED_BGE_FILES = frozenset(
    {
        "1_Pooling/config.json",
        "config.json",
        "config_sentence_transformers.json",
        "modules.json",
        "pytorch_model.bin",
        "sentence_bert_config.json",
        "sentencepiece.bpe.model",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer_config.json",
    }
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _doc(files: list[dict[str, object]], **overrides: object) -> dict[str, object]:
    doc: dict[str, object] = {
        "docling": [],
        "files": files,
        "model": {
            "id": "test/model",
            "license": "MIT",
            "license_source": "unit test",
            "revision": "a" * 40,
            "source_host": "huggingface.co",
        },
        "schema_version": 1,
    }
    doc.update(overrides)
    return doc


def _file(path: str, data: bytes) -> dict[str, object]:
    return {"path": path, "sha256": _sha(data), "size_bytes": len(data)}


def _manifest_for(dest_files: dict[str, bytes]) -> ModelManifest:
    entries = tuple(
        ManifestFile(path=p, size_bytes=len(d), sha256=_sha(d))
        for p, d in sorted(dest_files.items())
    )
    return ModelManifest(
        model=ModelIdentity(
            id="test/model",
            revision="a" * 40,
            license="MIT",
            license_source="unit test",
            source_host="huggingface.co",
        ),
        files=entries,
    )


def test_valid_document_parses_and_round_trips_canonically() -> None:
    doc = _doc([_file("a.bin", b"aaa"), _file("sub/b.json", b"{}")])
    manifest = manifest_from_dict(doc)
    assert [f.path for f in manifest.files] == ["a.bin", "sub/b.json"]
    text = dump_manifest(manifest)
    assert text.endswith("\n")
    assert list(json.loads(text).keys()) == sorted(json.loads(text).keys())
    assert dump_manifest(parse_manifest(text)) == text


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(schema_version=2),
        lambda d: d.update(schema_version=True),
        lambda d: d.update(extra=1),
        lambda d: d.update(files=[]),
        lambda d: d.update(docling=[_file("x.bin", b"x")]),
        lambda d: d["model"].update(revision="main"),  # type: ignore[index, union-attr]
        lambda d: d["model"].update(revision="A" * 40),  # type: ignore[index, union-attr]
        lambda d: d["model"].update(source_host="example.com"),  # type: ignore[index, union-attr]
        lambda d: d["model"].update(id="no-slash"),  # type: ignore[index, union-attr]
        lambda d: d["model"].update(license=""),  # type: ignore[index, union-attr]
        lambda d: d["model"].pop("license"),  # type: ignore[index, union-attr]
    ],
)
def test_document_level_violations_are_rejected(mutate: object) -> None:
    doc = _doc([_file("a.bin", b"aaa")])
    mutate(doc)  # type: ignore[operator]
    with pytest.raises(ManifestError):
        manifest_from_dict(doc)


@pytest.mark.parametrize(
    "bad_path",
    ["../x", "/abs", "a\\b", "a//b", "./a", "a/../b", "", "C:/x", "a/./b"],
)
def test_unsafe_paths_are_rejected(bad_path: str) -> None:
    doc = _doc([{"path": bad_path, "sha256": _sha(b"x"), "size_bytes": 1}])
    with pytest.raises(ManifestError):
        manifest_from_dict(doc)


def test_file_entry_violations_are_rejected() -> None:
    bad_sha = {"path": "a", "sha256": "ABC", "size_bytes": 1}
    zero_size = {"path": "a", "sha256": _sha(b"x"), "size_bytes": 0}
    bool_size = {"path": "a", "sha256": _sha(b"x"), "size_bytes": True}
    extra_key = {"path": "a", "sha256": _sha(b"x"), "size_bytes": 1, "url": "x"}
    for entry in (bad_sha, zero_size, bool_size, extra_key):
        with pytest.raises(ManifestError):
            manifest_from_dict(_doc([entry]))


def test_files_must_be_unique_and_sorted() -> None:
    unsorted = _doc([_file("b", b"b"), _file("a", b"a")])
    duplicate = _doc([_file("a", b"a"), _file("a", b"a")])
    for doc in (unsorted, duplicate):
        with pytest.raises(ManifestError):
            manifest_from_dict(doc)


def test_invalid_json_is_a_manifest_error() -> None:
    with pytest.raises(ManifestError):
        parse_manifest("{not json")


def test_pinned_url_is_built_only_from_revision_and_path() -> None:
    manifest = _manifest_for({"a.bin": b"a"})
    assert pinned_download_url(manifest, "a.bin", "https://huggingface.co") == (
        f"https://huggingface.co/test/model/resolve/{'a' * 40}/a.bin"
    )


def test_default_model_dir_uses_model_and_revision() -> None:
    manifest = _manifest_for({"a.bin": b"a"})
    assert default_model_dir(Path("models/cache"), manifest) == Path(
        "models/cache/test--model/" + "a" * 40
    )


def test_verify_ok_reports_no_problems(tmp_path: Path) -> None:
    files = {"a.bin": b"alpha", "sub/b.json": b"{}"}
    for rel, data in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(data)
    result = verify_model_dir(_manifest_for(files), tmp_path)
    assert result.ok is True
    assert result.files_checked == 2
    assert result.problems == ()


def test_verify_reports_missing_wrong_size_and_wrong_hash(tmp_path: Path) -> None:
    expected = {"missing.bin": b"0123", "size.bin": b"0123", "hash.bin": b"0123"}
    (tmp_path / "size.bin").write_bytes(b"012")
    (tmp_path / "hash.bin").write_bytes(b"ABCD")  # same size, different content
    result = verify_model_dir(_manifest_for(expected), tmp_path)
    assert result.ok is False
    by_path = {p.path: p.kind for p in result.problems}
    assert by_path == {
        "missing.bin": ProblemKind.MISSING,
        "size.bin": ProblemKind.SIZE_MISMATCH,
        "hash.bin": ProblemKind.SHA256_MISMATCH,
    }


def test_verify_flags_a_directory_where_a_file_is_expected(tmp_path: Path) -> None:
    (tmp_path / "a.bin").mkdir()
    result = verify_model_dir(_manifest_for({"a.bin": b"x"}), tmp_path)
    assert [p.kind for p in result.problems] == [ProblemKind.NOT_A_FILE]


def test_verify_ignores_extra_files(tmp_path: Path) -> None:
    (tmp_path / "a.bin").write_bytes(b"alpha")
    (tmp_path / "unlisted.txt").write_bytes(b"extra")
    result = verify_model_dir(_manifest_for({"a.bin": b"alpha"}), tmp_path)
    assert result.ok is True


def test_verify_never_writes_or_creates_files(tmp_path: Path) -> None:
    dest = tmp_path / "absent"
    result = verify_model_dir(_manifest_for({"a.bin": b"x"}), dest)
    assert result.ok is False
    assert not dest.exists()


def test_committed_manifest_is_valid_pinned_and_canonical() -> None:
    manifest = load_manifest(REAL_MANIFEST)
    assert manifest.model.id == "BAAI/bge-m3"
    assert manifest.model.revision == PINNED_REVISION
    assert manifest.model.license == "MIT"
    assert manifest.model.source_host == "huggingface.co"
    paths = {f.path for f in manifest.files}
    assert {"pytorch_model.bin", "tokenizer.json"} <= paths
    assert paths == REQUIRED_BGE_FILES
    assert manifest.docling == ()
    assert REAL_MANIFEST.read_text(encoding="utf-8") == dump_manifest(manifest)
    assert REAL_MANIFEST.read_text(encoding="utf-8").count(PINNED_REVISION) == 1
