"""Loader and validator for the MVP-031 golden corpus and labelled queries.

``validate`` regenerates every document in memory with ``eval.corpus.build`` (no files written)
and compares the SHA-256 values with the manifest, so it needs Pillow for the scanned PDFs.

Run ``python -m eval.loader`` from the repository root to validate the committed files.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST = EVAL_DIR / "corpus" / "manifest.json"
DEFAULT_QUERIES = EVAL_DIR / "queries.json"

MIN_DOCUMENTS = 8
MIN_QUERIES = 24
KINDS = frozenset({"native_pdf", "scan_pdf", "docx", "txt", "md"})
MODES = frozenset({"keyword", "semantic", "hybrid"})
CATEGORIES = frozenset(
    {
        "exact_id",
        "semantic_en",
        "semantic_es",
        "cross_language",
        "folder_scope",
        "history",
        "isolation",
    }
)
# category -> minimum number of labelled queries (plan MVP-031 coverage)
CATEGORY_MINIMUMS: dict[str, int] = {
    "exact_id": 5,
    "semantic_en": 5,
    "semantic_es": 5,
    "cross_language": 4,
    "folder_scope": 3,
    "history": 2,
    "isolation": 3,
}
LICENCE_PREFIX = "CC0-1.0"


@dataclass(frozen=True)
class ExpectedPhrase:
    text: str
    page: int | None


@dataclass(frozen=True)
class Provenance:
    source: str
    author: str
    licence: str


@dataclass(frozen=True)
class DocumentEntry:
    id: str
    filename: str
    mime_type: str
    language: str
    kind: str
    folder: str
    version: int
    supersedes: str | None
    identifier: str
    page_count: int | None
    expected_phrases: tuple[ExpectedPhrase, ...]
    provenance: Provenance
    sha256: str


@dataclass(frozen=True)
class Corpus:
    generator_version: str
    corpus_sha256: str
    documents: tuple[DocumentEntry, ...]

    def by_id(self) -> dict[str, DocumentEntry]:
        return {doc.id: doc for doc in self.documents}


@dataclass(frozen=True)
class Relevant:
    doc_id: str
    version: int
    page: int | None
    evidence_phrase: str | None


@dataclass(frozen=True)
class Query:
    id: str
    text: str
    language: str
    mode: str
    category: str
    collection_filter: tuple[str, ...] | None
    include_history: bool
    relevant: tuple[Relevant, ...]
    must_not_return: tuple[str, ...]
    tenant: str
    expect_empty: bool


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _document_from_json(raw: dict[str, Any]) -> DocumentEntry:
    prov = raw.get("provenance")
    _require(isinstance(prov, dict), f"document {raw.get('id')!r}: missing provenance")
    return DocumentEntry(
        id=raw["id"],
        filename=raw["filename"],
        mime_type=raw["mime_type"],
        language=raw["language"],
        kind=raw["kind"],
        folder=raw["folder"],
        version=int(raw["version"]),
        supersedes=raw.get("supersedes"),
        identifier=raw.get("identifier", ""),
        page_count=raw.get("page_count"),
        expected_phrases=tuple(
            ExpectedPhrase(text=p["text"], page=p.get("page")) for p in raw["expected_phrases"]
        ),
        provenance=Provenance(
            source=prov.get("source", ""),
            author=prov.get("author", ""),
            licence=prov.get("licence", ""),
        ),
        sha256=raw["sha256"],
    )


def load_corpus(path: Path | str = DEFAULT_MANIFEST) -> Corpus:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return Corpus(
        generator_version=raw["generator_version"],
        corpus_sha256=raw["corpus_sha256"],
        documents=tuple(_document_from_json(d) for d in raw["documents"]),
    )


def _query_from_json(raw: dict[str, Any]) -> Query:
    folders = raw.get("collection_filter")
    return Query(
        id=raw["id"],
        text=raw["text"],
        language=raw["language"],
        mode=raw["mode"],
        category=raw["category"],
        collection_filter=tuple(folders) if folders is not None else None,
        include_history=bool(raw["include_history"]),
        relevant=tuple(
            Relevant(
                doc_id=r["doc_id"],
                version=int(r["version"]),
                page=r.get("page"),
                evidence_phrase=r.get("evidence_phrase"),
            )
            for r in raw["relevant"]
        ),
        must_not_return=tuple(raw.get("must_not_return", [])),
        tenant=raw["tenant"],
        expect_empty=bool(raw["expect_empty"]),
    )


def load_queries(path: Path | str = DEFAULT_QUERIES) -> tuple[Query, ...]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return tuple(_query_from_json(q) for q in raw["queries"])


@lru_cache(maxsize=1)
def _regenerated_sha256() -> dict[str, tuple[str, str]]:
    """doc id -> (sha256 of regenerated bytes, generator version). Cached per process."""
    from eval.corpus.build import GENERATOR_VERSION, render_corpus

    return {
        spec.doc_id: (hashlib.sha256(data).hexdigest(), GENERATOR_VERSION)
        for spec, data in render_corpus()
    }


def _validate_corpus(corpus: Corpus) -> None:
    docs = corpus.documents
    _require(
        len(docs) >= MIN_DOCUMENTS,
        f"corpus has {len(docs)} documents; at least {MIN_DOCUMENTS} required",
    )
    ids = [d.id for d in docs]
    dup_ids = sorted(i for i, n in Counter(ids).items() if n > 1)
    _require(not dup_ids, f"duplicate document ids: {dup_ids}")
    filenames = [d.filename for d in docs]
    dup_files = sorted(f for f, n in Counter(filenames).items() if n > 1)
    _require(not dup_files, f"duplicate document filenames: {dup_files}")
    by_id = corpus.by_id()
    for doc in docs:
        _require(doc.kind in KINDS, f"document {doc.id!r}: unknown kind {doc.kind!r}")
        _require(
            doc.provenance.source == "synthetic" and doc.provenance.author,
            f"document {doc.id!r}: provenance must name a synthetic source and an author",
        )
        _require(
            doc.provenance.licence.startswith(LICENCE_PREFIX),
            f"document {doc.id!r}: missing or non-CC0 licence {doc.provenance.licence!r}",
        )
        _require(doc.version >= 1, f"document {doc.id!r}: version must be >= 1")
        if doc.supersedes is not None:
            _require(
                doc.supersedes in by_id,
                f"document {doc.id!r}: supersedes unknown document {doc.supersedes!r}",
            )
        if doc.kind in {"native_pdf", "scan_pdf"}:
            _require(
                doc.page_count is not None and doc.page_count >= 1,
                f"document {doc.id!r}: PDF needs page_count",
            )
        for phrase in doc.expected_phrases:
            if phrase.page is not None:
                _require(
                    doc.page_count is not None and 1 <= phrase.page <= doc.page_count,
                    f"document {doc.id!r}: phrase {phrase.text!r} on page {phrase.page} "
                    f"outside page_count {doc.page_count}",
                )
    _require(
        len({d.sha256 for d in docs}) == len(docs),
        "two documents share the same sha256 (duplicate bytes)",
    )
    _require(
        corpus.corpus_sha256
        == hashlib.sha256("\n".join(sorted(d.sha256 for d in docs)).encode("ascii")).hexdigest(),
        "corpus_sha256 does not match the sorted document sha256 values",
    )


def _validate_regeneration(corpus: Corpus) -> None:
    regenerated = _regenerated_sha256()
    from eval.corpus.build import GENERATOR_VERSION

    _require(
        corpus.generator_version == GENERATOR_VERSION,
        f"manifest generator_version {corpus.generator_version!r} != {GENERATOR_VERSION!r}",
    )
    manifest_ids = {d.id for d in corpus.documents}
    _require(
        manifest_ids == set(regenerated),
        f"manifest ids differ from generator ids: {sorted(manifest_ids ^ set(regenerated))}",
    )
    for doc in corpus.documents:
        digest, _ = regenerated[doc.id]
        _require(
            digest == doc.sha256,
            f"sha256 mismatch for {doc.id!r}: manifest {doc.sha256} != regenerated {digest}",
        )


_WORD = re.compile(r"[^\W\d_]{4,}", re.UNICODE)


def _content_words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)}


def _validate_queries(corpus: Corpus, queries: tuple[Query, ...]) -> None:
    _require(
        len(queries) >= MIN_QUERIES,
        f"{len(queries)} queries; at least {MIN_QUERIES} required",
    )
    dup_ids = sorted(i for i, n in Counter(q.id for q in queries).items() if n > 1)
    _require(not dup_ids, f"duplicate query ids: {dup_ids}")
    by_id = corpus.by_id()
    folders = {d.folder for d in corpus.documents}
    counts = Counter(q.category for q in queries)
    for category, minimum in CATEGORY_MINIMUMS.items():
        _require(
            counts[category] >= minimum,
            f"category {category!r} has {counts[category]} queries; at least {minimum} required",
        )
    for q in queries:
        where = f"query {q.id!r}"
        _require(q.category in CATEGORIES, f"{where}: unknown category {q.category!r}")
        _require(q.mode in MODES, f"{where}: unknown mode {q.mode!r}")
        _require(q.language in {"en", "es"}, f"{where}: language must be en or es")
        _require(bool(q.text.strip()), f"{where}: empty text")
        if q.category == "exact_id":
            _require(
                q.mode in {"keyword", "hybrid"}, f"{where}: exact_id must be keyword or hybrid"
            )
        if q.category == "semantic_en":
            _require(q.language == "en", f"{where}: semantic_en query must be English")
        if q.category == "semantic_es":
            _require(q.language == "es", f"{where}: semantic_es query must be Spanish")
        for folder in q.collection_filter or ():
            _require(folder in folders, f"{where}: unknown collection_filter folder {folder!r}")
        for doc_id in q.must_not_return:
            _require(doc_id in by_id, f"{where}: must_not_return unknown document {doc_id!r}")

        if q.category == "isolation":
            _require(q.tenant == "tenant-b", f"{where}: isolation queries run as tenant-b")
            _require(q.expect_empty, f"{where}: isolation queries must set expect_empty")
            _require(not q.relevant, f"{where}: isolation queries must have no relevant entries")
            continue

        _require(q.tenant == "tenant-a", f"{where}: non-isolation queries run as tenant-a")
        _require(not q.expect_empty, f"{where}: only isolation queries may expect_empty")
        _require(bool(q.relevant), f"{where}: needs at least one relevant entry")

        for rel in q.relevant:
            _require(rel.doc_id in by_id, f"{where}: relevant unknown document {rel.doc_id!r}")
            doc = by_id[rel.doc_id]
            _require(
                rel.version == doc.version,
                f"{where}: relevant {rel.doc_id!r} version {rel.version} != {doc.version}",
            )
            if rel.page is not None:
                _require(
                    doc.page_count is not None and 1 <= rel.page <= doc.page_count,
                    f"{where}: page {rel.page} not in {rel.doc_id!r}",
                )
            if rel.evidence_phrase is not None:
                phrases = [p.text for p in doc.expected_phrases]
                _require(
                    rel.evidence_phrase in phrases,
                    f"{where}: evidence_phrase {rel.evidence_phrase!r} is not an expected "
                    f"phrase of {rel.doc_id!r}",
                )
            if q.collection_filter is not None:
                _require(
                    doc.folder in q.collection_filter,
                    f"{where}: relevant {rel.doc_id!r} is outside collection_filter",
                )
            if q.category == "cross_language":
                _require(
                    doc.language != q.language,
                    f"{where}: cross_language needs a relevant document in the other language",
                )
                shared = _content_words(q.text) & _content_words(
                    " ".join(p.text for p in doc.expected_phrases)
                )
                _require(
                    not shared,
                    f"{where}: cross_language query shares content words {sorted(shared)} "
                    f"with {rel.doc_id!r}",
                )
            if q.category == "history":
                superseded = any(d.supersedes == doc.id for d in corpus.documents)
                if q.include_history:
                    _require(
                        superseded,
                        f"{where}: include_history=true must target a superseded version",
                    )
                else:
                    _require(
                        not superseded,
                        f"{where}: include_history=false must target the current version",
                    )
        if q.category == "history" and not q.include_history:
            for rel in q.relevant:
                _require(
                    rel.doc_id not in q.must_not_return,
                    f"{where}: relevant document also listed in must_not_return",
                )


def validate(
    corpus: Corpus, queries: tuple[Query, ...] | list[Query], *, regenerate: bool = True
) -> None:
    """Raise ``ValueError`` describing the first problem; return None when everything passes.

    ``regenerate=False`` skips the byte-level check, which renders the scanned PDFs and therefore
    needs Pillow (ml image only); the structural checks need no extra dependency.
    """
    queries_tuple = tuple(queries)
    _validate_corpus(corpus)
    if regenerate:
        _validate_regeneration(corpus)
    _validate_queries(corpus, queries_tuple)


__all__ = [
    "CATEGORY_MINIMUMS",
    "Corpus",
    "DocumentEntry",
    "ExpectedPhrase",
    "Provenance",
    "Query",
    "Relevant",
    "load_corpus",
    "load_queries",
    "validate",
]


def main() -> int:
    corpus = load_corpus()
    queries = load_queries()
    validate(corpus, queries)
    print(
        f"ok: {len(corpus.documents)} documents, {len(queries)} queries, "
        f"corpus_sha256={corpus.corpus_sha256}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
