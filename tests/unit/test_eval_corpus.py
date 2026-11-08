"""Golden corpus generator, manifest and labelled-query validation (MVP-031a).

Host unit tests: no network, Docker, model weights or PostgreSQL. Scanned PDFs need Pillow.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from eval import loader

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTED_MANIFEST = REPO_ROOT / "eval" / "corpus" / "manifest.json"
COMMITTED_QUERIES = REPO_ROOT / "eval" / "queries.json"


def test_committed_query_counts_meet_minimums() -> None:
    queries = loader.load_queries(COMMITTED_QUERIES)
    for category, minimum in loader.CATEGORY_MINIMUMS.items():
        assert sum(q.category == category for q in queries) >= minimum, category


# Negative cases: each mutates a copy of the committed corpus or queries.


def _corpus() -> loader.Corpus:
    return loader.load_corpus(COMMITTED_MANIFEST)


def _queries() -> tuple[loader.Query, ...]:
    return loader.load_queries(COMMITTED_QUERIES)


def _replace_doc(corpus: loader.Corpus, doc_id: str, **changes: Any) -> loader.Corpus:
    docs = tuple(
        dataclasses.replace(d, **changes) if d.id == doc_id else d for d in corpus.documents
    )
    return dataclasses.replace(corpus, documents=docs)


def _with_query(
    queries: tuple[loader.Query, ...], query_id: str, **changes: Any
) -> tuple[Any, ...]:
    return tuple(dataclasses.replace(q, **changes) if q.id == query_id else q for q in queries)


def _bad_corpus_cases() -> list[tuple[str, loader.Corpus, str]]:
    base = _corpus()
    first = base.documents[0]
    too_few = dataclasses.replace(base, documents=base.documents[:7])
    duplicate = dataclasses.replace(base, documents=base.documents + (first,))
    no_licence = _replace_doc(
        base, first.id, provenance=dataclasses.replace(first.provenance, licence="")
    )
    not_cc0 = _replace_doc(
        base, first.id, provenance=dataclasses.replace(first.provenance, licence="All rights")
    )
    return [
        ("fewer than 8 documents", too_few, "has 7 documents"),
        ("duplicate document id", duplicate, "duplicate document ids"),
        ("missing licence", no_licence, "missing or non-CC0 licence"),
        ("non-CC0 licence", not_cc0, "missing or non-CC0 licence"),
    ]


@pytest.mark.parametrize(("case", "corpus", "message"), _bad_corpus_cases())
def test_validate_rejects_bad_corpus(case: str, corpus: loader.Corpus, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        loader.validate(corpus, _queries(), regenerate=False)


def _bad_query_cases() -> list[tuple[str, tuple[Any, ...], str]]:
    base = _queries()
    unknown_doc = _with_query(
        base,
        "exact-01",
        relevant=(loader.Relevant("no-such-doc", 1, None, None),),
    )
    duplicate_id = base + (base[0],)
    no_exact = _with_query(base, "exact-01", category="exact_id", mode="semantic")
    too_few_exact = tuple(q for q in base if q.category != "exact_id" or q.id == "exact-01")
    isolation_with_relevant = _with_query(
        base, "iso-01", relevant=(loader.Relevant("permit-guide-en-pdf", 1, 1, None),)
    )
    wrong_version = _with_query(
        base, "hist-02", relevant=(loader.Relevant("fee-schedule-en-md-v2", 1, None, None),)
    )
    return [
        ("query references unknown document", unknown_doc, "unknown document"),
        ("duplicate query id", duplicate_id, "duplicate query ids"),
        ("exact_id in semantic mode", no_exact, "exact_id must be keyword or hybrid"),
        ("category below minimum", too_few_exact, "category 'exact_id' has"),
        ("isolation with relevant entries", isolation_with_relevant, "no relevant entries"),
        ("relevant version mismatch", wrong_version, "version 1 != 2"),
    ]


@pytest.mark.parametrize(
    ("case", "queries", "message"),
    _bad_query_cases(),
)
def test_validate_rejects_bad_queries(case: str, queries: tuple[Any, ...], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        loader.validate(_corpus(), queries, regenerate=False)
