"""Pure metric helpers of the MVP-031 evaluation (eval.metrics). No Pillow, models or I/O."""

from __future__ import annotations

import pytest
from eval import metrics
from eval.metrics import QueryCase, RelevantTarget, ReturnedHit

pytestmark = pytest.mark.unit

TENANT = "tenant-a"
V1 = "11111111-1111-4111-8111-111111111111"
V2 = "22222222-2222-4222-8222-222222222222"
V3 = "33333333-3333-4333-8333-333333333333"
D1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
D2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
D3 = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def _hit(
    version: str,
    *,
    document: str | None = None,
    content: str = "",
    pages: tuple[int | None, int | None] = (None, None),
    owner: str | None = TENANT,
    chunk: str | None = None,
) -> ReturnedHit:
    return ReturnedHit(
        chunk_id=chunk or f"chunk-{version[:4]}-{abs(hash(content)) % 10_000}",
        document_id=document or D1,
        version_id=version,
        page_start=pages[0],
        page_end=pages[1],
        content=content,
        owner_tenant=owner,
    )


def _case(
    *,
    relevant: tuple[RelevantTarget, ...] = (),
    category: str = "semantic_en",
    mode: str = "hybrid",
    forbidden: frozenset[str] = frozenset(),
    expect_empty: bool = False,
    tenant: str = TENANT,
) -> QueryCase:
    return QueryCase(
        query_id="q",
        category=category,
        mode=mode,
        tenant=tenant,
        relevant=relevant,
        forbidden_version_ids=forbidden,
        expect_empty=expect_empty,
    )


# -- text matching ---------------------------------------------------------------------------


def test_phrase_match_is_case_insensitive_and_whitespace_normalised() -> None:
    text = "Plan review\n usually   takes\tten business days"
    assert metrics.phrase_present("PLAN REVIEW usually takes ten business days", text)


def test_phrase_match_is_accent_sensitive() -> None:
    assert metrics.phrase_present("construcción", "Solicitud de construcción")
    assert not metrics.phrase_present("construccion", "Solicitud de construcción")


def test_empty_phrase_never_matches() -> None:
    assert not metrics.phrase_present("   ", "anything")


# -- percentiles -------------------------------------------------------------------------------


def test_percentile_of_one_value_is_that_value() -> None:
    assert metrics.percentile([12.5], 50) == 12.5
    assert metrics.percentile([12.5], 95) == 12.5


def test_percentile_of_no_values_is_none() -> None:
    assert metrics.percentile([], 50) is None


def test_percentile_nearest_rank_with_ties() -> None:
    values = [5.0, 5.0, 5.0, 10.0]
    assert metrics.percentile(values, 50) == 5.0
    assert metrics.percentile(values, 95) == 10.0
    assert metrics.percentile(values, 0) == 5.0


def test_percentile_rejects_out_of_range_percent() -> None:
    with pytest.raises(ValueError):
        metrics.percentile([1.0], 101)


# -- document results and recall -----------------------------------------------------------------


def test_document_results_collapse_chunks_and_keep_first_order() -> None:
    hits = [_hit(V1, document=D1), _hit(V1, document=D1), _hit(V2, document=D2)]
    assert metrics.document_results(hits, 5) == [(D1, V1), (D2, V2)]


def test_recall_hit_at_rank_one() -> None:
    case = _case(relevant=(RelevantTarget(V1, 1, "alpha"),))
    score = metrics.score_query(case, [_hit(V1, content="alpha beta", pages=(1, 1))])
    assert score.hit and score.rank == 1 and score.recall == 1.0


def test_relevant_beyond_top_five_documents_is_a_miss() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, None),))
    others = [_hit(f"0000000{i}-0000-4000-8000-000000000000") for i in range(5)]
    score = metrics.score_query(case, [*others, _hit(V1)])
    assert not score.hit and score.rank is None and score.recall == 0.0


def test_relevant_at_rank_five_is_a_hit() -> None:
    case = _case(relevant=(RelevantTarget(V3, None, None),))
    hits = [
        _hit(V1),
        _hit(V2, document=D2),
        _hit("44444444-4444-4444-8444-444444444444"),
        _hit("55555555-5555-4555-8555-555555555555"),
        _hit(V3, document=D3),
    ]
    score = metrics.score_query(case, hits)
    assert score.hit and score.rank == 5


def test_multiple_relevant_recall_is_fraction_found() -> None:
    case = _case(
        relevant=(
            RelevantTarget(V1, None, None),
            RelevantTarget(V2, None, None),
            RelevantTarget(V3, None, None),
        )
    )
    score = metrics.score_query(case, [_hit(V1), _hit(V2, document=D2)])
    assert score.hit and score.recall == pytest.approx(2 / 3)
    assert score.rank == 1


def test_query_without_relevant_has_no_recall() -> None:
    score = metrics.score_query(_case(expect_empty=False), [_hit(V1)])
    assert score.recall is None and not score.hit


# -- evidence ------------------------------------------------------------------------------------


def test_evidence_ok_by_phrase_in_returned_chunk() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, "Final inspection"),))
    score = metrics.score_query(case, [_hit(V1, content="Final  Inspection passed")])
    assert score.evidence_checked and score.evidence_ok is True


def test_evidence_ok_by_right_page_when_phrase_missing() -> None:
    case = _case(relevant=(RelevantTarget(V1, 2, "not in chunk"),))
    score = metrics.score_query(case, [_hit(V1, content="other", pages=(1, 2))])
    assert score.evidence_ok is True


def test_evidence_fails_when_neither_phrase_nor_page_match() -> None:
    case = _case(relevant=(RelevantTarget(V1, 3, "missing"),))
    score = metrics.score_query(case, [_hit(V1, content="other", pages=(1, 2))])
    assert score.evidence_checked and score.evidence_ok is False


def test_evidence_not_checkable_without_phrase_or_page() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, None),))
    score = metrics.score_query(case, [_hit(V1)])
    assert not score.evidence_checked and score.evidence_ok is None


# -- exact identifiers -------------------------------------------------------------------------


def test_exact_id_passes_only_at_rank_one() -> None:
    case = _case(relevant=(RelevantTarget(V2, None, "ID-1"),), category="exact_id", mode="keyword")
    first = metrics.score_query(case, [_hit(V2, content="ID-1")])
    second = metrics.score_query(case, [_hit(V1), _hit(V2, document=D2, content="ID-1")])
    assert first.exact_pass is True
    assert second.exact_pass is False


def test_exact_id_fails_on_wrong_evidence() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, "ID-1"),), category="exact_id", mode="keyword")
    score = metrics.score_query(case, [_hit(V1, content="something else")])
    assert score.hit and score.exact_pass is False


def test_exact_pass_is_none_outside_exact_category() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, None),), category="semantic_en")
    assert metrics.score_query(case, [_hit(V1)]).exact_pass is None


# -- unauthorized hits and isolation --------------------------------------------------------------


def test_result_from_other_tenant_is_unauthorized() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, None),))
    score = metrics.score_query(case, [_hit(V1, owner="tenant-b")])
    assert score.unauthorized == 1


def test_result_with_unknown_owner_is_unauthorized() -> None:
    case = _case(relevant=(RelevantTarget(V1, None, None),))
    score = metrics.score_query(case, [_hit(V1, owner=None)])
    assert score.unauthorized == 1


def test_must_not_return_version_is_unauthorized() -> None:
    case = _case(relevant=(RelevantTarget(V2, None, None),), forbidden=frozenset({V1}))
    score = metrics.score_query(case, [_hit(V2, document=D1), _hit(V1, document=D1)])
    assert score.unauthorized == 1


def test_isolation_query_expects_zero_results() -> None:
    empty = metrics.score_query(_case(expect_empty=True, tenant="tenant-b"), [])
    leaking = metrics.score_query(_case(expect_empty=True, tenant="tenant-b"), [_hit(V1)])
    assert empty.isolation_ok is True and empty.unauthorized == 0
    assert leaking.isolation_ok is False and leaking.unauthorized == 1


def test_non_isolation_query_has_no_isolation_flag() -> None:
    assert (
        metrics.score_query(_case(relevant=(RelevantTarget(V1, None, None),)), []).isolation_ok
        is None
    )


# -- aggregation -------------------------------------------------------------------------------


def test_aggregate_of_no_queries_is_empty_not_zero() -> None:
    block = metrics.aggregate([])
    assert block["query_count"] == 0
    assert block["recall_at_5"] is None
    assert block["evidence_accuracy"] is None
    assert block["exact_id_pass_rate"] is None
    assert block["unauthorized_hits"] == 0


def test_breakdown_splits_by_category_and_mode() -> None:
    hit = metrics.score_query(
        _case(relevant=(RelevantTarget(V1, None, None),), category="exact_id", mode="keyword"),
        [_hit(V1)],
    )
    miss = metrics.score_query(
        _case(relevant=(RelevantTarget(V2, None, None),), category="semantic_es", mode="semantic"),
        [],
    )
    block = metrics.breakdown([hit, miss])
    assert block["overall"]["recall_at_5"] == pytest.approx(0.5)
    assert block["by_category"]["exact_id"]["recall_at_5"] == 1.0
    assert block["by_category"]["semantic_es"]["hit_count"] == 0
    assert block["by_mode"]["keyword"]["exact_id_pass_rate"] == 1.0


def test_beyond_token_overlap_counts_only_semantic_found_and_keyword_missed() -> None:
    rows = [
        ("cross_language", "semantic", True, False),  # counted
        ("semantic_es", "hybrid", True, True),  # keyword also found it
        ("semantic_en", "semantic", False, False),  # not found at all
        ("exact_id", "hybrid", True, False),  # outside the categories
        ("cross_language", "keyword", True, False),  # keyword mode itself
    ]
    assert metrics.beyond_token_overlap(rows) == 1


# -- OCR and acceptance ----------------------------------------------------------------------------


def test_ocr_phrases_need_both_languages_above_rate() -> None:
    assert metrics.ocr_phrases_ok({"en": (4, 5), "es": (5, 5)})
    assert not metrics.ocr_phrases_ok({"en": (4, 5), "es": (2, 5)})
    assert not metrics.ocr_phrases_ok({"en": (5, 5)})  # Spanish missing
    assert not metrics.ocr_phrases_ok({"en": (0, 0), "es": (5, 5)})


def _passing_inputs() -> dict[str, object]:
    return {
        "recall_at_5": 0.9,
        "exact_id_count": 8,
        "exact_id_pass_count": 8,
        "unauthorized_hits": 0,
        "isolation_query_count": 3,
        "isolation_zero_result_count": 3,
        "vectors_1024": True,
        "ocr_phrases_both_languages": True,
    }


def test_acceptance_passes_when_every_threshold_holds() -> None:
    block = metrics.evaluate_acceptance(**_passing_inputs())  # type: ignore[arg-type]
    assert block["passed"] is True
    assert block["recall_at_5_ge_threshold"] is True


def test_acceptance_recall_boundary_is_inclusive() -> None:
    inputs = _passing_inputs()
    inputs["recall_at_5"] = 0.80
    assert metrics.evaluate_acceptance(**inputs)["recall_at_5_ge_threshold"] is True  # type: ignore[arg-type]
    inputs["recall_at_5"] = 0.7999
    block = metrics.evaluate_acceptance(**inputs)  # type: ignore[arg-type]
    assert block["recall_at_5_ge_threshold"] is False and block["passed"] is False


def test_acceptance_with_no_queries_does_not_pass() -> None:
    inputs = _passing_inputs()
    inputs.update(
        recall_at_5=None,
        exact_id_count=0,
        exact_id_pass_count=0,
        isolation_query_count=0,
        isolation_zero_result_count=0,
    )
    block = metrics.evaluate_acceptance(**inputs)  # type: ignore[arg-type]
    assert block["recall_at_5_ge_threshold"] is False
    assert block["exact_id_all_pass"] is False
    assert block["isolation_zero_results"] is False
    assert block["passed"] is False


def test_acceptance_fails_on_one_unauthorized_hit() -> None:
    inputs = _passing_inputs()
    inputs["unauthorized_hits"] = 1
    block = metrics.evaluate_acceptance(**inputs)  # type: ignore[arg-type]
    assert block["zero_unauthorized"] is False and block["passed"] is False


def test_acceptance_fails_on_one_exact_id_miss() -> None:
    inputs = _passing_inputs()
    inputs["exact_id_pass_count"] = 7
    assert metrics.evaluate_acceptance(**inputs)["exact_id_all_pass"] is False  # type: ignore[arg-type]
