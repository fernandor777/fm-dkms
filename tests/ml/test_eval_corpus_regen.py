"""Corpus regeneration checks (MVP-031a). Need Pillow, which only the ml image has (marker `ml`)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from eval import loader
from eval.corpus import build

pytestmark = pytest.mark.ml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTED_MANIFEST = REPO_ROOT / "eval" / "corpus" / "manifest.json"
COMMITTED_QUERIES = REPO_ROOT / "eval" / "queries.json"


@pytest.fixture(scope="module")
def regenerated(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("corpus-a")
    manifest = build.write_corpus(out)
    (out / "manifest.json").write_text(build.render_manifest_json(manifest), encoding="utf-8")
    return {"dir": out, "manifest": manifest}


def test_committed_manifest_matches_regenerated_manifest(regenerated: dict[str, Any]) -> None:
    committed = json.loads(COMMITTED_MANIFEST.read_text(encoding="utf-8"))
    assert committed == regenerated["manifest"]


def test_file_sha256_matches_manifest(regenerated: dict[str, Any]) -> None:
    corpus = loader.load_corpus(COMMITTED_MANIFEST)
    for doc in corpus.documents:
        data = (regenerated["dir"] / doc.filename).read_bytes()
        assert hashlib.sha256(data).hexdigest() == doc.sha256, doc.id


def test_build_is_deterministic(tmp_path: Path, regenerated: dict[str, Any]) -> None:
    second = tmp_path / "second"
    build.write_corpus(second)
    names = sorted(p.name for p in regenerated["dir"].iterdir() if p.name != "manifest.json")
    assert names == sorted(p.name for p in second.iterdir())
    for name in names:
        assert (regenerated["dir"] / name).read_bytes() == (second / name).read_bytes(), name


def test_corpus_meets_document_mix(regenerated: dict[str, Any]) -> None:
    docs = regenerated["manifest"]["documents"]
    kinds = [d["kind"] for d in docs]
    assert len(docs) >= 9
    assert kinds.count("native_pdf") == 2
    assert kinds.count("scan_pdf") == 2
    assert kinds.count("docx") == 1
    # Stage 1 (MVP-031): 2 TXT and 3 MD (two fee versions, one plan). S11-014f adds 10 TXT and
    # 15 MD (lexical cases, eval/corpus/build.py _lexical_specs).
    assert kinds.count("txt") == 12
    assert kinds.count("md") == 18
    assert {d["folder"] for d in docs} == {
        "permits-en",
        "licencias-es",
        "shared",
        "acentos-es",
        "identificadores",
        "english-lexical",
    }
    assert any(d["supersedes"] for d in docs)


def test_validate_passes_on_committed_files() -> None:
    corpus = loader.load_corpus(COMMITTED_MANIFEST)
    queries = loader.load_queries(COMMITTED_QUERIES)
    loader.validate(corpus, queries)


def test_validate_rejects_sha256_mismatch() -> None:
    import dataclasses
    from typing import cast

    corpus = loader.load_corpus(COMMITTED_MANIFEST)
    first = corpus.documents[0]
    docs = (dataclasses.replace(first, sha256="0" * 64), *corpus.documents[1:])
    shas = sorted(d.sha256 for d in docs)
    aggregate = hashlib.sha256("\n".join(shas).encode()).hexdigest()
    bad = dataclasses.replace(corpus, documents=docs, corpus_sha256=cast(str, aggregate))
    with pytest.raises(ValueError, match="sha256 mismatch"):
        loader.validate(bad, loader.load_queries(COMMITTED_QUERIES))
