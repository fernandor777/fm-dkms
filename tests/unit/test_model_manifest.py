"""Model manifest schema, canonical form and offline verification (MVP-020a). No network."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from dkms.model_artifacts.manifest import (
    DoclingSource,
    ManifestError,
    ManifestFile,
    ModelArtifactError,
    ModelIdentity,
    ModelManifest,
    ProblemKind,
    default_model_dir,
    dump_manifest,
    load_manifest,
    manifest_from_dict,
    parse_manifest,
    pinned_download_url,
    require_docling_verified,
    verify_model_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_MANIFEST = REPO_ROOT / "models" / "manifest.json"
PINNED_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
HERON_REVISION = "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"
TABLEFORMER_REVISION = "fc0f2d45e2218ea24bce5045f58a389aed16dc23"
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
        "docling_sources": [],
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
    assert REAL_MANIFEST.read_text(encoding="utf-8") == dump_manifest(manifest)
    assert {s.id: s.revision for s in manifest.docling_sources} == {
        "docling-project/docling-layout-heron": HERON_REVISION,
        "docling-project/docling-models": TABLEFORMER_REVISION,
    }
    assert {s.id: s.license for s in manifest.docling_sources} == {
        "docling-project/docling-layout-heron": "Apache-2.0",
        "docling-project/docling-models": "CDLA-Permissive-2.0",
    }
    assert {f.path for f in manifest.docling} == {
        "docling-project--docling-layout-heron/config.json",
        "docling-project--docling-layout-heron/model.safetensors",
        "docling-project--docling-layout-heron/preprocessor_config.json",
        "docling-project--docling-models/model_artifacts/tableformer/accurate/"
        "tableformer_accurate.safetensors",
        "docling-project--docling-models/model_artifacts/tableformer/accurate/tm_config.json",
    }
    assert REAL_MANIFEST.read_text(encoding="utf-8").count(PINNED_REVISION) == 1


# Docling artifacts (MVP-018a) ------------------------------------------------------------------

DOCLING_ID = "docling-project/docling-models"
DOCLING_FOLDER = "docling-project--docling-models"


def _source_doc(**overrides: object) -> dict[str, object]:
    source: dict[str, object] = {
        "id": DOCLING_ID,
        "license": "CDLA-Permissive-2.0",
        "license_source": "unit test",
        "revision": "c" * 40,
        "source_host": "huggingface.co",
    }
    source.update(overrides)
    return source


def _docling_doc(
    entries: list[dict[str, object]], sources: list[object] | None = None
) -> dict[str, object]:
    return _doc(
        [_file("a.bin", b"aaa")],
        docling=entries,
        docling_sources=[_source_doc()] if sources is None else sources,
    )


def test_docling_entries_parse_round_trip_and_keep_their_source() -> None:
    entry = _file(f"{DOCLING_FOLDER}/model_artifacts/tm_config.json", b"{}")
    manifest = manifest_from_dict(_docling_doc([entry]))
    assert [f.path for f in manifest.docling] == [entry["path"]]
    assert manifest.docling_sources[0].folder == DOCLING_FOLDER
    text = dump_manifest(manifest)
    assert dump_manifest(parse_manifest(text)) == text


@pytest.mark.parametrize(
    "doc",
    [
        # entry outside every declared folder
        lambda: _docling_doc([_file("other--repo/x.bin", b"x")]),
        # entry without any declared source
        lambda: _docling_doc([_file(f"{DOCLING_FOLDER}/x.bin", b"x")], sources=[]),
        # entry with no folder segment at all
        lambda: _docling_doc([_file("x.bin", b"x")]),
        # bad revision
        lambda: _docling_doc(
            [_file(f"{DOCLING_FOLDER}/x.bin", b"x")], [_source_doc(revision="main")]
        ),
        # wrong host
        lambda: _docling_doc(
            [_file(f"{DOCLING_FOLDER}/x.bin", b"x")], [_source_doc(source_host="example.com")]
        ),
        # unknown source key
        lambda: _docling_doc([_file(f"{DOCLING_FOLDER}/x.bin", b"x")], [_source_doc(extra=1)]),
        # duplicate source ids
        lambda: _docling_doc(
            [_file(f"{DOCLING_FOLDER}/x.bin", b"x")], [_source_doc(), _source_doc()]
        ),
        # sources not sorted by id
        lambda: _docling_doc(
            [_file(f"{DOCLING_FOLDER}/x.bin", b"x")],
            [_source_doc(id="z/z"), _source_doc(id="a/a")],
        ),
        # missing docling_sources key entirely
        lambda: {k: v for k, v in _docling_doc([]).items() if k != "docling_sources"},
    ],
)
def test_docling_section_violations_are_rejected(doc: object) -> None:
    with pytest.raises(ManifestError):
        manifest_from_dict(doc() if callable(doc) else doc)


def test_verify_covers_docling_entries_only_when_their_directory_is_given(tmp_path: Path) -> None:
    bge = tmp_path / "bge"
    bge.mkdir()
    (bge / "a.bin").write_bytes(b"aaa")
    docling_root = tmp_path / "docling"
    manifest = manifest_from_dict(_docling_doc([_file(f"{DOCLING_FOLDER}/x.bin", b"xyz")]))
    # Without a docling directory the BGE files alone are checked (readiness and provider path).
    result_without = verify_model_dir(
        ModelManifest(model=manifest.model, files=(manifest.files[0],)), bge
    )
    assert result_without.ok is True
    # With the docling directory the missing docling file is reported.
    result_with = verify_model_dir(
        ModelManifest(
            model=manifest.model,
            files=(manifest.files[0],),
            docling=manifest.docling,
            docling_sources=manifest.docling_sources,
        ),
        bge,
        docling_dest=docling_root,
    )
    assert result_with.ok is False
    assert [p.path for p in result_with.problems] == [f"{DOCLING_FOLDER}/x.bin"]
    assert result_with.files_checked == 2


def test_require_docling_verified_fails_closed_on_missing_or_corrupt_files(tmp_path: Path) -> None:
    payload = b"xyz"
    manifest = manifest_from_dict(_docling_doc([_file(f"{DOCLING_FOLDER}/x.bin", payload)]))
    with pytest.raises(ModelArtifactError, match="missing|not_a_file|file"):
        require_docling_verified(manifest, tmp_path)
    target = tmp_path / DOCLING_FOLDER / "x.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"abc")  # same size, wrong bytes
    with pytest.raises(ModelArtifactError) as caught:
        require_docling_verified(manifest, tmp_path)
    assert "sha256_mismatch" in str(caught.value)
    target.write_bytes(payload)
    require_docling_verified(manifest, tmp_path)


def test_docling_source_dataclass_derives_its_folder() -> None:
    source = DoclingSource(
        id="docling-project/docling-layout-heron",
        revision="d" * 40,
        license="Apache-2.0",
        license_source="unit test",
        source_host="huggingface.co",
    )
    assert source.folder == "docling-project--docling-layout-heron"
