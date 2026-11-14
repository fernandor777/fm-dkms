"""Stage 1.1 golden-corpus gates (S11-014f, design DKMS-014 acceptance). Pure: no I/O.

The runner (``eval.runner``, real models) and the keyword integration test
(``tests/integration/test_eval_lexical_s11_014f.py``) both call :func:`evaluate` with the same
kind of input: one ``(QueryCase, returned hits)`` pair per query of the run. The result is the
``stage_1_1`` section of the evaluation report.

Gates (documented in ``docs/evaluation.md``):

1. ``recall_at_10_not_below_stage_1``: Recall@10 over the scored queries of the run is at least the
   Stage 1 value for the same query set and corpus. The value comes from
   ``eval/baseline_stage1.json`` under the run's scope. Not evaluable (``passed`` None) when no
   such baseline exists.
2. ``exact_id_accuracy`` >= 0.95: share of ``identifier_exact`` queries whose first document result
   is labelled, with the tie rule of :func:`metrics.first_result_labelled`.
3. ``accent_recall_at_10`` >= 0.95: share of ``accent`` queries whose labelled document is in the
   first 10 document results.
4. ``english_regression``: no ``english_regression`` query that was hit at Recall@10 in the Stage 1
   baseline may miss now. Not evaluable without a per-query Stage 1 baseline for each such query.
5. ``identifier_negative_clean``: no document listed in ``must_not_return`` of an
   ``identifier_negative`` query is returned by the run (any rank).

Information only (no gate): Recall@10 of ``identifier_partial`` queries.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from eval import metrics

SCHEMA_VERSION = 1
EXACT_ID_MIN = 0.95
ACCENT_RECALL_MIN = 0.95
# Baseline scopes in eval/baseline_stage1.json. The runner has no keyword-only baseline and the
# keyword test has no real-model baseline, so each scope is only ever used by its own caller.
SCOPE_KEYWORD_TEXT_SUBSET = "keyword_text_subset"
SCOPE_REAL_MODEL_FULL = "real_model_full"
PARTIAL_CATEGORY = "identifier_partial"

Entry = tuple[metrics.QueryCase, Sequence[metrics.ReturnedHit]]


@dataclass(frozen=True)
class Stage1Baseline:
    """Stage 1 values measured on one corpus and one scored query set."""

    corpus_sha256: str
    query_ids: frozenset[str]
    recall_at_10: float | None
    hit_at_10: Mapping[str, bool]


def baseline_for_scope(raw: Mapping[str, Any], scope: str) -> Stage1Baseline | None:
    """The measurement for ``scope`` from a parsed baseline file, or None when there is none."""
    measurements = raw.get("measurements")
    if not isinstance(measurements, dict):
        return None
    entry = measurements.get(scope)
    if not isinstance(entry, dict):
        return None
    recall = entry.get("recall_at_10")
    return Stage1Baseline(
        corpus_sha256=str(entry["corpus_sha256"]),
        query_ids=frozenset(str(q) for q in entry.get("query_ids", [])),
        recall_at_10=None if recall is None else float(recall),
        hit_at_10={str(k): bool(v) for k, v in dict(entry.get("hit_at_10", {})).items()},
    )


def per_query_hit_at_10(entries: Sequence[Entry]) -> dict[str, bool]:
    """Hit at Recall@10 for every scored query (a labelled relevant version in the top 10)."""
    return {
        case.query_id: metrics.hit_within(case, hits, metrics.LONG_K)
        for case, hits in entries
        if case.relevant
    }


def _gate(**fields: Any) -> dict[str, Any]:
    return dict(fields)


def _baseline_problem(
    baseline: Stage1Baseline | None, corpus_sha256: str, scored_ids: frozenset[str]
) -> str | None:
    if baseline is None:
        return "no Stage 1 baseline recorded for this scope in eval/baseline_stage1.json"
    if baseline.corpus_sha256 != corpus_sha256:
        return "Stage 1 baseline was measured on a different corpus"
    if baseline.query_ids != scored_ids:
        return "Stage 1 baseline was measured on a different scored query set"
    return None


def evaluate(
    entries: Sequence[Entry],
    *,
    corpus_sha256: str,
    baseline: Stage1Baseline | None,
) -> dict[str, Any]:
    """The ``stage_1_1`` report section for one run.

    ``passed`` is True only when every gate holds.
    """
    scored = [(case, hits) for case, hits in entries if case.relevant]
    scored_ids = frozenset(case.query_id for case, _ in scored)
    recalls = [metrics.recall_within(case, hits, metrics.LONG_K) for case, hits in scored]
    recall_value = _rate([r for r in recalls if r is not None])

    gates: dict[str, Any] = {}

    problem = _baseline_problem(baseline, corpus_sha256, scored_ids)
    if problem is None and baseline is not None and baseline.recall_at_10 is None:
        problem = "Stage 1 Recall@10 is not recorded for this scope"
    if problem is None and baseline is not None and baseline.recall_at_10 is not None:
        passed: bool | None = recall_value is not None and recall_value >= baseline.recall_at_10
        gates["recall_at_10_not_below_stage_1"] = _gate(
            value=recall_value,
            baseline=baseline.recall_at_10,
            scored_query_count=len(scored),
            passed=passed,
        )
    else:
        gates["recall_at_10_not_below_stage_1"] = _gate(
            value=recall_value,
            baseline=None,
            scored_query_count=len(scored),
            passed=None,
            reason=problem,
        )

    identifier = [(c, h) for c, h in entries if c.category == metrics.IDENTIFIER_EXACT_CATEGORY]
    first_ok = [metrics.first_result_labelled(c, h) is True for c, h in identifier]
    exact_value = _rate(first_ok)
    gates["exact_id_accuracy"] = _gate(
        value=exact_value,
        threshold=EXACT_ID_MIN,
        query_count=len(identifier),
        misses=[c.query_id for (c, _), ok in zip(identifier, first_ok, strict=True) if not ok],
        tie_rule=(
            "first document result must be labelled or in the query's equivalent tie group; "
            "equal-identifier documents are ordered by the API's chunk-id tie-break"
        ),
        passed=bool(identifier) and exact_value is not None and exact_value >= EXACT_ID_MIN,
    )

    accent = [(c, h) for c, h in entries if c.category == metrics.ACCENT_CATEGORY and c.relevant]
    accent_recalls = [metrics.recall_within(c, h, metrics.LONG_K) for c, h in accent]
    accent_value = _rate([r for r in accent_recalls if r is not None])
    gates["accent_recall_at_10"] = _gate(
        value=accent_value,
        threshold=ACCENT_RECALL_MIN,
        query_count=len(accent),
        misses=[c.query_id for (c, _), r in zip(accent, accent_recalls, strict=True) if r != 1.0],
        passed=bool(accent) and accent_value is not None and accent_value >= ACCENT_RECALL_MIN,
    )

    gates["english_regression"] = _english_gate(entries, corpus_sha256, baseline)

    negatives = [
        (c, h)
        for c, h in entries
        if c.category == metrics.IDENTIFIER_NEGATIVE_CATEGORY and c.forbidden_version_ids
    ]
    forbidden = [c.query_id for c, h in negatives if metrics.forbidden_returned(c, h)]
    gates["identifier_negative_clean"] = _gate(
        query_count=len(negatives),
        violations=forbidden,
        passed=bool(negatives) and not forbidden,
    )

    partial = [
        metrics.recall_within(c, h, metrics.LONG_K)
        for c, h in entries
        if c.category == PARTIAL_CATEGORY and c.relevant
    ]
    information = {
        "identifier_partial_recall_at_10": _rate([r for r in partial if r is not None]),
        "identifier_partial_query_count": len(partial),
    }

    passed = all(gate.get("passed") is True for gate in gates.values())
    return {
        "schema_version": SCHEMA_VERSION,
        "corpus_sha256": corpus_sha256,
        "scored_query_count": len(scored),
        "passed": passed,
        "gates": gates,
        "information": information,
    }


def _english_gate(
    entries: Sequence[Entry], corpus_sha256: str, baseline: Stage1Baseline | None
) -> dict[str, Any]:
    english = [(c, h) for c, h in entries if c.category == metrics.ENGLISH_REGRESSION_CATEGORY]
    ids = [c.query_id for c, _ in english]
    if baseline is None or baseline.corpus_sha256 != corpus_sha256:
        reason = (
            "no Stage 1 baseline recorded for this scope"
            if baseline is None
            else "Stage 1 baseline was measured on a different corpus"
        )
        return _gate(checked=len(ids), violations=[], passed=None, reason=reason)
    missing = [i for i in ids if i not in baseline.hit_at_10]
    if missing:
        return _gate(
            checked=len(ids),
            violations=[],
            passed=None,
            reason=f"no Stage 1 per-query result for {len(missing)} english_regression queries",
        )
    violations = [
        c.query_id
        for c, h in english
        if baseline.hit_at_10[c.query_id] and not metrics.hit_within(c, h, metrics.LONG_K)
    ]
    return _gate(
        checked=len(ids),
        violations=violations,
        passed=bool(ids) and not violations,
    )


def _rate(values: Sequence[float | bool]) -> float | None:
    if not values:
        return None
    return round(sum(float(v) for v in values) / len(values), 6)
