"""S11-014f: Stage 1.1 gates (eval.stage_1_1), lexical label rules (eval.loader), metrics.

Host unit tests: no network, Docker, weights, PostgreSQL or Pillow. The keyword evaluation on
PostgreSQL is tests/integration/test_eval_lexical_s11_014f.py.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from eval import loader, metrics, stage_1_1

from dkms.domain.identifiers import normalize_identifier

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTED_MANIFEST = REPO_ROOT / "eval" / "corpus" / "manifest.json"
COMMITTED_QUERIES = REPO_ROOT / "eval" / "queries.json"
COMMITTED_BASELINE = REPO_ROOT / "eval" / "baseline_stage1.json"
EVAL_REPORT = REPO_ROOT / "docs" / "evaluation-report.json"
CORPUS_SHA = "c" * 64

# Pins of the MVP-031 Stage 1 content (eval/queries.json and eval/corpus/manifest.json at commit
# a65b149). The Stage 1 cases must stay byte-for-byte equal in meaning: no weakening.
STAGE_1_QUERY_IDS = (
    "exact-01 exact-02 exact-03 exact-04 exact-05 exact-06 exact-07 exact-08 sem-en-01 sem-en-02 "
    "sem-en-03 sem-en-04 sem-en-05 sem-es-01 sem-es-02 sem-es-03 sem-es-04 sem-es-05 xl-01 xl-02 "
    "xl-03 xl-04 fs-01 fs-02 fs-03 hist-01 hist-02 hist-03 hist-04 iso-01 iso-02 iso-03"
).split()
STAGE_1_QUERIES_SHA256 = "0a749a7c669a88e5cf88db61fa62c427382ddb022a83f5b9774462f28ec3a744"
STAGE_1_DOCUMENTS_SHA256 = "d2ef19b1e2c1157a769025b8bcb3fb9a217a4dadd7a919f358ebec64ae4d81ea"


def _version(name: str) -> str:
    return f"{name}-v1"


def _entry(
    query_id: str,
    category: str,
    relevant: tuple[str, ...],
    returned: tuple[str, ...],
    *,
    equivalent: tuple[str, ...] = (),
    forbidden: tuple[str, ...] = (),
) -> stage_1_1.Entry:
    """A query case and its hits. Each returned name is its own document, in result order."""
    case = metrics.QueryCase(
        query_id=query_id,
        category=category,
        mode="keyword",
        tenant="tenant-a",
        relevant=tuple(metrics.RelevantTarget(_version(v), None, None) for v in relevant),
        forbidden_version_ids=frozenset(_version(v) for v in forbidden),
        equivalent_version_ids=frozenset(_version(v) for v in equivalent),
    )
    hits = [
        metrics.ReturnedHit(
            chunk_id=f"chunk-{query_id}-{index}",
            document_id=f"doc-{name}",
            version_id=_version(name),
            page_start=None,
            page_end=None,
            content="",
            owner_tenant="tenant-a",
        )
        for index, name in enumerate(returned)
    ]
    return case, hits


def _clean_run() -> list[stage_1_1.Entry]:
    """Every gate holds: 20 exact IDs at rank 1, 12 accent hits, 6 English hits, one clean decoy."""
    entries: list[stage_1_1.Entry] = []
    for n in range(20):
        entries.append(_entry(f"id-{n}", "identifier_exact", (f"t{n}",), (f"t{n}", "x")))
    for n in range(12):
        entries.append(_entry(f"acc-{n}", "accent", (f"a{n}",), ("p", "q", f"a{n}")))
    for n in range(6):
        entries.append(_entry(f"en-{n}", "english_regression", (f"e{n}",), (f"e{n}",)))
    entries.append(_entry("neg-1", "identifier_negative", ("g",), ("g",), forbidden=("d",)))
    return entries


def _baseline(
    entries: list[stage_1_1.Entry],
    *,
    recall: float | None = 0.5,
    miss_english: bool = False,
) -> stage_1_1.Stage1Baseline:
    scored = frozenset(case.query_id for case, _ in entries if case.relevant)
    hits = stage_1_1.per_query_hit_at_10(entries)
    if miss_english:
        hits = {qid: (qid != "en-0" and value) for qid, value in hits.items()}
    return stage_1_1.Stage1Baseline(
        corpus_sha256=CORPUS_SHA, query_ids=scored, recall_at_10=recall, hit_at_10=hits
    )


def _evaluate(entries: list[stage_1_1.Entry], baseline: stage_1_1.Stage1Baseline | None) -> Any:
    return stage_1_1.evaluate(entries, corpus_sha256=CORPUS_SHA, baseline=baseline)


# -- gates -----------------------------------------------------------------------------------


def test_clean_run_passes_every_gate() -> None:
    entries = _clean_run()
    report = _evaluate(entries, _baseline(entries, recall=1.0))
    assert report["passed"] is True
    assert report["gates"]["exact_id_accuracy"]["value"] == 1.0
    assert report["gates"]["accent_recall_at_10"]["value"] == 1.0
    assert report["gates"]["english_regression"]["passed"] is True
    assert report["gates"]["identifier_negative_clean"]["passed"] is True


def test_exact_id_threshold_is_inclusive_at_095_and_fails_at_090() -> None:
    others = [e for e in _clean_run() if e[0].category != "identifier_exact"]
    nineteen = [_entry(f"id-{n}", "identifier_exact", (f"t{n}",), (f"t{n}",)) for n in range(19)]
    nineteen.append(_entry("id-19", "identifier_exact", ("t19",), ("other",)))
    gate = _evaluate(others + nineteen, None)["gates"]["exact_id_accuracy"]
    assert gate["value"] == 0.95
    assert gate["passed"] is True
    assert gate["misses"] == ["id-19"]

    eighteen = nineteen[:-2] + [
        _entry("id-18", "identifier_exact", ("t18",), ("other",)),
        _entry("id-19", "identifier_exact", ("t19",), ("other",)),
    ]
    gate = _evaluate(others + eighteen, None)["gates"]["exact_id_accuracy"]
    assert gate["value"] == 0.9
    assert gate["passed"] is False


def test_exact_id_tie_group_counts_an_equivalent_document_as_first() -> None:
    tied = _entry("gp-1", "identifier_exact", ("primary",), ("spaced",), equivalent=("spaced",))
    other = _entry("gp-2", "identifier_exact", ("primary",), ("decoy", "primary"))
    gate = _evaluate([tied, other], None)["gates"]["exact_id_accuracy"]
    assert gate["value"] == 0.5
    assert gate["misses"] == ["gp-2"]


def test_exact_id_gate_is_not_passed_without_identifier_queries() -> None:
    gate = _evaluate([_entry("acc-0", "accent", ("a",), ("a",))], None)["gates"]
    assert gate["exact_id_accuracy"]["passed"] is False
    assert gate["exact_id_accuracy"]["value"] is None


def test_accent_gate_fails_on_nine_of_ten() -> None:
    entries = [_entry(f"acc-{n}", "accent", (f"a{n}",), (f"a{n}",)) for n in range(9)]
    entries.append(_entry("acc-9", "accent", ("a9",), ("nothing",)))
    gate = _evaluate(entries, None)["gates"]["accent_recall_at_10"]
    assert gate["value"] == 0.9
    assert gate["passed"] is False
    assert gate["misses"] == ["acc-9"]


def test_accent_recall_counts_a_top_ten_hit_not_only_rank_one() -> None:
    returned = tuple(f"x{n}" for n in range(9)) + ("a0",)  # rank 10
    entries = [_entry("acc-0", "accent", ("a0",), returned)]
    assert _evaluate(entries, None)["gates"]["accent_recall_at_10"]["value"] == 1.0


def test_english_regression_flags_a_query_that_was_hit_and_now_misses() -> None:
    entries = _clean_run()
    baseline = _baseline(entries)
    entries = [
        _entry("en-0", "english_regression", ("e0",), ("nothing",))
        if case.query_id == "en-0"
        else (case, hits)
        for case, hits in entries
    ]
    gate = _evaluate(entries, baseline)["gates"]["english_regression"]
    assert gate["violations"] == ["en-0"]
    assert gate["passed"] is False


def test_english_regression_allows_a_query_that_was_a_miss_in_stage_1() -> None:
    entries = _clean_run()
    gate = _evaluate(entries, _baseline(entries, miss_english=True))["gates"]["english_regression"]
    assert gate["violations"] == []
    assert gate["passed"] is True


def test_english_regression_is_not_evaluable_without_a_baseline() -> None:
    gate = _evaluate(_clean_run(), None)["gates"]["english_regression"]
    assert gate["passed"] is None
    assert gate["reason"]


def test_recall_gate_is_not_evaluable_without_a_stage_1_value() -> None:
    report = _evaluate(_clean_run(), None)
    assert report["gates"]["recall_at_10_not_below_stage_1"]["passed"] is None
    assert report["passed"] is False


def test_recall_gate_fails_below_the_stage_1_value_and_passes_at_it() -> None:
    entries = [
        _entry("acc-0", "accent", ("a",), ("a",)),
        _entry("acc-1", "accent", ("b",), ("nothing",)),
    ]
    baseline = _baseline(entries, recall=0.5)
    assert _evaluate(entries, baseline)["gates"]["recall_at_10_not_below_stage_1"]["passed"] is True
    higher = dataclasses.replace(baseline, recall_at_10=0.75)
    gate = _evaluate(entries, higher)["gates"]["recall_at_10_not_below_stage_1"]
    assert gate["value"] == 0.5
    assert gate["passed"] is False


def test_recall_gate_refuses_a_baseline_for_another_query_set_or_corpus() -> None:
    entries = _clean_run()
    baseline = _baseline(entries, recall=1.0)
    other_set = dataclasses.replace(baseline, query_ids=frozenset({"only-one"}))
    gate = _evaluate(entries, other_set)["gates"]["recall_at_10_not_below_stage_1"]
    assert gate["passed"] is None
    assert "query set" in gate["reason"]
    other_corpus = dataclasses.replace(baseline, corpus_sha256="d" * 64)
    gate = _evaluate(entries, other_corpus)["gates"]["recall_at_10_not_below_stage_1"]
    assert gate["passed"] is None
    assert "corpus" in gate["reason"]


def test_recall_gate_refuses_a_baseline_without_recall_at_10() -> None:
    entries = _clean_run()
    gate = _evaluate(entries, _baseline(entries, recall=None))
    assert gate["gates"]["recall_at_10_not_below_stage_1"]["passed"] is None


def test_identifier_negative_fails_when_a_decoy_is_returned_at_any_rank() -> None:
    entries = [
        _entry(
            "neg-1",
            "identifier_negative",
            ("g",),
            ("g", "x", "y", "decoy"),
            forbidden=("decoy",),
        )
    ]
    gate = _evaluate(entries, None)["gates"]["identifier_negative_clean"]
    assert gate["violations"] == ["neg-1"]
    assert gate["passed"] is False


def test_identifier_partial_is_information_only() -> None:
    report = _evaluate([_entry("p-1", "identifier_partial", ("g",), ("x",))], None)
    assert report["information"]["identifier_partial_recall_at_10"] == 0.0
    assert "identifier_partial_recall_at_10" not in report["gates"]


def test_baseline_for_scope_reads_one_scope_and_ignores_missing_ones() -> None:
    raw = {
        "measurements": {
            "keyword_text_subset": {
                "corpus_sha256": CORPUS_SHA,
                "query_ids": ["q1", "q2"],
                "recall_at_10": 0.5,
                "hit_at_10": {"q1": True, "q2": False},
            }
        }
    }
    assert stage_1_1.baseline_for_scope(raw, stage_1_1.SCOPE_KEYWORD_TEXT_SUBSET) == (
        stage_1_1.Stage1Baseline(
            corpus_sha256=CORPUS_SHA,
            query_ids=frozenset({"q1", "q2"}),
            recall_at_10=0.5,
            hit_at_10={"q1": True, "q2": False},
        )
    )
    assert stage_1_1.baseline_for_scope(raw, stage_1_1.SCOPE_REAL_MODEL_FULL) is None


# -- metrics helpers -------------------------------------------------------------------------


def test_recall_at_10_sees_a_document_that_recall_at_5_misses() -> None:
    returned = tuple(f"x{n}" for n in range(6)) + ("a",)  # the labelled document is the 7th
    case, hits = _entry("q", "accent", ("a",), returned)
    assert metrics.recall_within(case, hits, 5) == 0.0
    assert metrics.recall_within(case, hits, 10) == 1.0
    assert metrics.hit_within(case, hits, 10) is True


def test_first_result_labelled_uses_the_equivalent_tie_group_only_at_rank_one() -> None:
    case, hits = _entry("q", "identifier_exact", ("p",), ("e", "p"), equivalent=("e",))
    assert metrics.first_result_labelled(case, hits) is True
    case2, hits2 = _entry("q", "identifier_exact", ("p",), ("x", "p"), equivalent=("e",))
    assert metrics.first_result_labelled(case2, hits2) is False


def test_forbidden_returned_checks_every_hit() -> None:
    case, hits = _entry("q", "identifier_negative", ("g",), ("g", "x", "d"), forbidden=("d",))
    assert metrics.forbidden_returned(case, hits) is True
    case2, hits2 = _entry("q", "identifier_negative", ("g",), ("g", "x"), forbidden=("d",))
    assert metrics.forbidden_returned(case2, hits2) is False


# -- label rules -----------------------------------------------------------------------------


def _committed() -> tuple[loader.Corpus, tuple[loader.Query, ...]]:
    return loader.load_corpus(COMMITTED_MANIFEST), loader.load_queries(COMMITTED_QUERIES)


def _replace_query(queries: tuple[loader.Query, ...], qid: str, **changes: Any) -> tuple[Any, ...]:
    return tuple(dataclasses.replace(q, **changes) if q.id == qid else q for q in queries)


_IDENTIFIER_LABEL_CASES: list[tuple[str, str, dict[str, Any], str]] = [
    ("exact query names another permit", "id-exact-gp-01", {"text": "GP-2026-0143"}, "query norm"),
    ("partial input not a prefix", "id-partial-01", {"text": "GP 2026/09"}, "must be a prefix"),
    ("partial input too short", "id-partial-01", {"text": "GP 20"}, "must be a prefix"),
    (
        "tie member does not carry the identifier",
        "id-exact-gp-01",
        {"equivalent_doc_ids": ("id-boe-es-md",)},
        "does not carry",
    ),
    (
        "tie member is the primary document",
        "id-exact-gp-01",
        {"equivalent_doc_ids": ("id-gp-canonical-es-md",)},
        "also the relevant",
    ),
]


@pytest.mark.parametrize(("case", "qid", "changes", "message"), _IDENTIFIER_LABEL_CASES)
def test_identifier_labels_are_checked_against_the_identifier_rule(
    case: str, qid: str, changes: dict[str, Any], message: str
) -> None:
    corpus, queries = _committed()
    with pytest.raises(ValueError, match=message):
        loader.validate(corpus, _replace_query(queries, qid, **changes), regenerate=False)


_CATEGORY_RULE_CASES: list[tuple[str, str, dict[str, Any], str]] = [
    ("accent query in English", "acc-01", {"language": "en"}, "accent queries are Spanish"),
    (
        "accent target in English",
        "acc-01",
        {"relevant": (loader.Relevant("en-variance-txt", 1, None, None),)},
        "accent target must be Spanish",
    ),
    (
        "english query in Spanish",
        "en-reg-01",
        {"language": "es"},
        "english_regression queries are English",
    ),
    ("lexical query in semantic mode", "acc-01", {"mode": "semantic"}, "run in keyword mode"),
    (
        "tie group on a non-identifier query",
        "acc-01",
        {"equivalent_doc_ids": ("acc-tecnico-es-txt",)},
        "only for identifier_exact",
    ),
    (
        "expect_identifier_hit on a positive query",
        "acc-01",
        {"expect_identifier_hit": False},
        "only for identifier_negative",
    ),
    (
        "date negative without the expectation",
        "id-neg-04",
        {"expect_identifier_hit": None},
        "needs at least one relevant entry",
    ),
]


@pytest.mark.parametrize(("case", "qid", "changes", "message"), _CATEGORY_RULE_CASES)
def test_lexical_categories_have_their_own_label_rules(
    case: str, qid: str, changes: dict[str, Any], message: str
) -> None:
    corpus, queries = _committed()
    with pytest.raises(ValueError, match=message):
        loader.validate(corpus, _replace_query(queries, qid, **changes), regenerate=False)


def test_committed_labels_pass_the_identifier_rule_and_the_index_norm() -> None:
    corpus, queries = _committed()
    loader.validate(corpus, queries, regenerate=False)
    for doc in corpus.documents:
        assert loader.identifier_norm(doc.identifier) == normalize_identifier(doc.identifier)
    for sample in (
        "GP-2026-0142",
        "GP 2026/0142",
        "gp–2026–0142",
        "artículo 12",
        "art. 12.3",
        "1234567VK3413E0001JH.",
        "BOE–A–2015–10565",
        "EXP/7KQ/93",
        "2026-05-12",
        "ñandú 😀",
    ):
        assert loader.identifier_norm(sample) == normalize_identifier(sample), sample


def test_committed_queries_per_lexical_category_meet_the_plan_minimums() -> None:
    _, queries = _committed()
    counts = {name: sum(q.category == name for q in queries) for name in loader.LEXICAL_CATEGORIES}
    assert counts["accent"] >= 8
    assert counts["identifier_exact"] >= 20
    assert counts["identifier_partial"] >= 4
    assert counts["identifier_negative"] >= 4
    assert counts["english_regression"] >= 6


def test_stage_1_queries_are_unchanged_by_the_extension() -> None:
    """The 32 MVP-031 query objects are byte-equal in canonical form (pinned hash)."""
    raw = json.loads(COMMITTED_QUERIES.read_text(encoding="utf-8"))["queries"]
    by_id = {q["id"]: q for q in raw}
    stage_1 = [by_id[q_id] for q_id in STAGE_1_QUERY_IDS]
    canonical = json.dumps(stage_1, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == STAGE_1_QUERIES_SHA256


def test_stage_1_documents_are_unchanged_by_the_extension() -> None:
    """The 10 MVP-031 documents keep their bytes (manifest sha256 pinned)."""
    manifest = json.loads(COMMITTED_MANIFEST.read_text(encoding="utf-8"))["documents"]
    stage_1 = sorted(
        (d["id"], d["sha256"]) for d in manifest if not d["id"].startswith(("acc-", "id-", "en-"))
    )
    assert len(stage_1) == 10
    digest = hashlib.sha256(json.dumps(stage_1, separators=(",", ":")).encode("utf-8"))
    assert digest.hexdigest() == STAGE_1_DOCUMENTS_SHA256


# -- committed Stage 1 references -----------------------------------------------------------


def test_committed_baseline_is_pinned_to_the_committed_corpus_and_queries() -> None:
    corpus, queries = _committed()
    raw = json.loads(COMMITTED_BASELINE.read_text(encoding="utf-8"))
    pinned = stage_1_1.baseline_for_scope(raw, stage_1_1.SCOPE_KEYWORD_TEXT_SUBSET)
    assert pinned is not None
    assert pinned.corpus_sha256 == corpus.corpus_sha256
    known = {q.id for q in queries}
    assert pinned.query_ids <= known
    assert set(pinned.hit_at_10) <= known


def test_baseline_real_model_provenance_matches_the_mvp_031_report() -> None:
    raw = json.loads(COMMITTED_BASELINE.read_text(encoding="utf-8"))
    report = json.loads(EVAL_REPORT.read_text(encoding="utf-8"))
    recorded = raw["provenance"]["recorded_real_model"]
    assert recorded["corpus_sha256"] == report["corpus_sha256"]
    assert recorded["recall_at_5"] == report["metrics"]["overall"]["recall_at_5"]
    assert recorded["scored_query_count"] == report["metrics"]["overall"]["scored_query_count"]
    assert recorded["recall_at_10"] is None  # not recorded by the MVP-031 run


def test_real_model_full_entry_is_pinned_to_the_committed_corpus_and_scored_queries() -> None:
    """S11-017e: the measured real-model Stage 1 entry matches today's corpus and queries.

    A changed corpus, query set or query version makes the gate not evaluable by design, so this
    test fails first and names the stale part. The values themselves are not re-derived here.
    """
    corpus, queries = _committed()
    raw = json.loads(COMMITTED_BASELINE.read_text(encoding="utf-8"))
    entry = stage_1_1.baseline_for_scope(raw, stage_1_1.SCOPE_REAL_MODEL_FULL)
    assert entry is not None
    manifest_sha = json.loads(COMMITTED_MANIFEST.read_text(encoding="utf-8"))["corpus_sha256"]
    assert entry.corpus_sha256 == manifest_sha == corpus.corpus_sha256
    scored = frozenset(q.id for q in queries if q.relevant)
    assert len(scored) == 74
    assert entry.query_ids == scored
    assert set(entry.hit_at_10) == scored
    assert all(isinstance(hit, bool) for hit in entry.hit_at_10.values())
    # Every scored query has one labelled version, so Recall@10 is the share of hits.
    assert all(len(q.relevant) == 1 for q in queries if q.relevant)
    assert entry.recall_at_10 == round(sum(entry.hit_at_10.values()) / len(scored), 6)

    raw_entry = raw["measurements"]["real_model_full"]
    assert raw_entry["scope"] == stage_1_1.SCOPE_REAL_MODEL_FULL
    queries_raw = json.loads(COMMITTED_QUERIES.read_text(encoding="utf-8"))
    assert raw_entry["queries_version"] == queries_raw["queries_version"]
    assert raw_entry["query_ids"] == sorted(scored)
    provenance = raw_entry["provenance"]
    assert provenance["commit"] == "f05e781"
    assert provenance["scored_query_count"] == 74
    assert provenance["harness_adaptations"] == []
    assert provenance["corpus_sha256_source"] == "eval/corpus/manifest.json"
    models_path = REPO_ROOT / "models" / "manifest.json"
    manifest_models = json.loads(models_path.read_text(encoding="utf-8"))
    assert provenance["model_revision"] == manifest_models["model"]["revision"]
    assert provenance["model_id"] == manifest_models["model"]["id"]
    assert date.fromisoformat(provenance["measured_on"])


def test_overall_aggregate_reports_recall_at_10_next_to_recall_at_5() -> None:
    labelled_at_7 = _entry("q1", "accent", ("a",), tuple(f"x{n}" for n in range(6)) + ("a",))
    labelled_at_1 = _entry("q2", "accent", ("b",), ("b",))
    scores = [metrics.score_query(case, hits) for case, hits in (labelled_at_7, labelled_at_1)]
    block = metrics.breakdown(scores)["overall"]
    assert block["recall_at_5"] == 0.5
    assert block["recall_at_10"] == 1.0
    assert metrics.aggregate([])["recall_at_10"] is None
