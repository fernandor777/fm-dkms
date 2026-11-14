"""Pure scoring helpers for the MVP-031 retrieval evaluation (no I/O, no third-party imports).

The runner (``eval.runner``) converts API responses and database rows into these value objects.
Everything here is deterministic and can be unit-tested without Pillow, models or PostgreSQL.

Definitions (also written into ``report.md``):

- **Document result**: a distinct ``(document_id, version_id)`` pair in the order the search API
  returned its chunks. ``Recall@5`` looks at the first five distinct document results.
- **Recall@5** of a query: fraction of its labelled relevant versions found in those five results.
  The overall value is the mean over queries that have relevant targets (isolation queries have
  none and are excluded).
- **Evidence accuracy**: for a hit query, the highest-ranked returned chunk of a found relevant
  version must contain the evidence phrase (normalised: case-insensitive, whitespace-collapsed,
  accent-sensitive), or its page range must contain the labelled page.
- **Exact-ID pass**: an ``exact_id`` query whose relevant version is the first document result and
  whose evidence check is not false.
- **Unauthorized hit**: any returned chunk whose version belongs to another tenant (or to no known
  tenant) or whose version is listed in the query's ``must_not_return``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_K = 5
RECALL_THRESHOLD = 0.80
OCR_PHRASE_MIN_RATE = 0.80
OCR_LANGUAGES: tuple[str, ...] = ("en", "es")
EXACT_ID_CATEGORY = "exact_id"
ISOLATION_CATEGORY = "isolation"
# S11-014f: Recall@10 for the Stage 1.1 gates (document results, not chunks).
LONG_K = 10
IDENTIFIER_EXACT_CATEGORY = "identifier_exact"
ACCENT_CATEGORY = "accent"
ENGLISH_REGRESSION_CATEGORY = "english_regression"
IDENTIFIER_NEGATIVE_CATEGORY = "identifier_negative"
BEYOND_TOKEN_CATEGORIES = frozenset({"cross_language", "semantic_en", "semantic_es"})
SEMANTIC_MODES = frozenset({"semantic", "hybrid"})


@dataclass(frozen=True)
class ReturnedHit:
    """One chunk returned by the search API, plus what the runner knows about its version."""

    chunk_id: str
    document_id: str
    version_id: str
    page_start: int | None
    page_end: int | None
    content: str
    owner_tenant: str | None


@dataclass(frozen=True)
class RelevantTarget:
    version_id: str
    page: int | None
    evidence_phrase: str | None


@dataclass(frozen=True)
class QueryCase:
    """The labelled expectation for one query, with IDs already mapped to version UUIDs."""

    query_id: str
    category: str
    mode: str
    tenant: str
    relevant: tuple[RelevantTarget, ...]
    forbidden_version_ids: frozenset[str] = field(default_factory=frozenset)
    expect_empty: bool = False
    # S11-014f: versions that carry the same normalised identifier (tie group for identifier_exact).
    equivalent_version_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class QueryScore:
    query_id: str
    category: str
    mode: str
    result_count: int
    recall: float | None
    hit: bool
    rank: int | None
    evidence_checked: bool
    evidence_ok: bool | None
    unauthorized: int
    exact_pass: bool | None
    isolation_ok: bool | None
    returned_versions: tuple[str, ...]
    # S11-014f: Recall@10 (document results), None without relevant targets.
    recall_at_10: float | None = None


def normalise_text(text: str) -> str:
    """Case-insensitive, whitespace-collapsed form. Accents are kept (accent-sensitive)."""
    return " ".join(text.split()).lower()


def phrase_present(phrase: str, text: str) -> bool:
    needle = normalise_text(phrase)
    if not needle:
        return False
    return needle in normalise_text(text)


def page_covered(page: int | None, page_start: int | None, page_end: int | None) -> bool:
    if page is None or page_start is None:
        return False
    end = page_end if page_end is not None else page_start
    return page_start <= page <= end


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Nearest-rank percentile. Empty input gives None; N=1 gives the single value."""
    if not 0 <= pct <= 100:
        raise ValueError("percentile must be between 0 and 100")
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return float(ordered[rank - 1])


def document_results(hits: Iterable[ReturnedHit], k: int = DEFAULT_K) -> list[tuple[str, str]]:
    """First ``k`` distinct ``(document_id, version_id)`` pairs in result order."""
    seen: list[tuple[str, str]] = []
    for hit in hits:
        pair = (hit.document_id, hit.version_id)
        if pair not in seen:
            seen.append(pair)
            if len(seen) == k:
                break
    return seen


def score_query(case: QueryCase, hits: Sequence[ReturnedHit], k: int = DEFAULT_K) -> QueryScore:
    top_versions = [version for _, version in document_results(hits, k)]
    returned_versions = tuple(dict.fromkeys(hit.version_id for hit in hits))
    unauthorized = sum(
        1
        for hit in hits
        if hit.owner_tenant is None
        or hit.owner_tenant != case.tenant
        or hit.version_id in case.forbidden_version_ids
    )

    isolation_ok: bool | None = None
    if case.expect_empty:
        isolation_ok = len(hits) == 0

    if not case.relevant:
        return QueryScore(
            query_id=case.query_id,
            category=case.category,
            mode=case.mode,
            result_count=len(hits),
            recall=None,
            hit=False,
            rank=None,
            evidence_checked=False,
            evidence_ok=None,
            unauthorized=unauthorized,
            exact_pass=None,
            isolation_ok=isolation_ok,
            returned_versions=returned_versions,
            recall_at_10=None,
        )

    found = [target for target in case.relevant if target.version_id in top_versions]
    recall = len(found) / len(case.relevant)
    hit = bool(found)
    rank: int | None = None
    if hit:
        rank = min(top_versions.index(target.version_id) + 1 for target in found)

    evidence_checked = False
    evidence_ok: bool | None = None
    if hit:
        for target in found:
            evidence_hit = next((h for h in hits if h.version_id == target.version_id), None)
            if evidence_hit is None:  # pragma: no cover - found implies a returned chunk
                continue
            checkable = target.evidence_phrase is not None or target.page is not None
            if not checkable:
                break
            evidence_checked = True
            evidence_ok = (
                target.evidence_phrase is not None
                and phrase_present(target.evidence_phrase, evidence_hit.content)
            ) or page_covered(target.page, evidence_hit.page_start, evidence_hit.page_end)
            break

    exact_pass: bool | None = None
    if case.category == EXACT_ID_CATEGORY:
        exact_pass = hit and rank == 1 and evidence_ok is not False

    return QueryScore(
        query_id=case.query_id,
        category=case.category,
        mode=case.mode,
        result_count=len(hits),
        recall=recall,
        hit=hit,
        rank=rank,
        evidence_checked=evidence_checked,
        evidence_ok=evidence_ok,
        unauthorized=unauthorized,
        exact_pass=exact_pass,
        isolation_ok=isolation_ok,
        returned_versions=returned_versions,
        recall_at_10=recall_within(case, hits, LONG_K),
    )


def _top_versions(hits: Sequence[ReturnedHit], k: int) -> set[str]:
    return {version for _, version in document_results(hits, k)}


def recall_within(case: QueryCase, hits: Sequence[ReturnedHit], k: int = LONG_K) -> float | None:
    """Fraction of the labelled relevant versions among the first ``k`` document results.

    None for a query without relevant targets (isolation and date or version negatives).
    """
    if not case.relevant:
        return None
    top = _top_versions(hits, k)
    found = sum(1 for target in case.relevant if target.version_id in top)
    return found / len(case.relevant)


def hit_within(case: QueryCase, hits: Sequence[ReturnedHit], k: int = LONG_K) -> bool:
    """True when any labelled relevant version is among the first ``k`` document results."""
    if not case.relevant:
        return False
    top = _top_versions(hits, k)
    return any(target.version_id in top for target in case.relevant)


def first_result_labelled(case: QueryCase, hits: Sequence[ReturnedHit]) -> bool | None:
    """Tie-aware first-result check for identifier_exact (S11-014f).

    True when the first document result is a labelled relevant version or one of the query's
    equivalent versions. Equivalent versions carry the same normalised identifier, so the search
    cannot separate them by identifier, and their order is decided by the search API's documented
    tie-break (chunk id ascending on equal identifier rank). None without relevant targets.
    """
    if not case.relevant:
        return None
    first = document_results(hits, 1)
    if not first:
        return False
    labelled = {target.version_id for target in case.relevant} | set(case.equivalent_version_ids)
    return first[0][1] in labelled


def forbidden_returned(case: QueryCase, hits: Sequence[ReturnedHit]) -> bool:
    """True when any returned chunk belongs to a version listed in ``must_not_return``."""
    return any(hit.version_id in case.forbidden_version_ids for hit in hits)


def _rate(numerator: int, denominator: int) -> float | None:
    return None if denominator == 0 else round(numerator / denominator, 6)


def aggregate(scores: Sequence[QueryScore]) -> dict[str, Any]:
    scored = [s for s in scores if s.recall is not None]
    recall = (
        round(sum(s.recall for s in scored if s.recall is not None) / len(scored), 6)
        if scored
        else None
    )
    recall_10 = [s.recall_at_10 for s in scored if s.recall_at_10 is not None]
    hits = [s for s in scored if s.hit]
    evidence = [s for s in hits if s.evidence_checked]
    exact = [s for s in scores if s.exact_pass is not None]
    isolation = [s for s in scores if s.isolation_ok is not None]
    return {
        "query_count": len(scores),
        "scored_query_count": len(scored),
        "recall_at_5": recall,
        "recall_at_10": round(sum(recall_10) / len(recall_10), 6) if recall_10 else None,
        "hit_count": len(hits),
        "hit_rate": _rate(len(hits), len(scored)),
        "evidence_checked_count": len(evidence),
        "evidence_accuracy": _rate(sum(1 for s in evidence if s.evidence_ok), len(evidence)),
        "exact_id_count": len(exact),
        "exact_id_pass_count": sum(1 for s in exact if s.exact_pass),
        "exact_id_pass_rate": _rate(sum(1 for s in exact if s.exact_pass), len(exact)),
        "unauthorized_hits": sum(s.unauthorized for s in scores),
        "isolation_query_count": len(isolation),
        "isolation_zero_result_count": sum(1 for s in isolation if s.isolation_ok),
    }


def breakdown(scores: Sequence[QueryScore]) -> dict[str, Any]:
    """Overall, per-category and per-mode aggregates."""
    categories = sorted({s.category for s in scores})
    modes = sorted({s.mode for s in scores})
    return {
        "overall": aggregate(scores),
        "by_category": {c: aggregate([s for s in scores if s.category == c]) for c in categories},
        "by_mode": {m: aggregate([s for s in scores if s.mode == m]) for m in modes},
    }


def beyond_token_overlap(
    rows: Iterable[tuple[str, str, bool, bool]],
) -> int:
    """Count queries found by semantic/hybrid but not by keyword for the same text.

    Each row is ``(category, mode, found_in_requested_mode, found_by_keyword)``. Only semantic and
    hybrid rows in the cross-language and semantic categories are counted.
    """
    return sum(
        1
        for category, mode, found, by_keyword in rows
        if category in BEYOND_TOKEN_CATEGORIES
        and mode in SEMANTIC_MODES
        and found
        and not by_keyword
    )


def ocr_phrases_ok(
    per_language: Mapping[str, tuple[int, int]],
    *,
    languages: Sequence[str] = OCR_LANGUAGES,
    min_rate: float = OCR_PHRASE_MIN_RATE,
) -> bool:
    """True when every language has expected OCR phrases and enough of them were found.

    ``per_language`` maps a language to ``(found, expected)`` phrase counts from scanned documents.
    """
    for language in languages:
        found, expected = per_language.get(language, (0, 0))
        if expected == 0 or found / expected < min_rate:
            return False
    return True


def evaluate_acceptance(
    *,
    recall_at_5: float | None,
    exact_id_count: int,
    exact_id_pass_count: int,
    unauthorized_hits: int,
    isolation_query_count: int,
    isolation_zero_result_count: int,
    vectors_1024: bool,
    ocr_phrases_both_languages: bool,
    recall_threshold: float = RECALL_THRESHOLD,
) -> dict[str, Any]:
    """Boolean acceptance block. Empty evidence never passes: no queries means no pass."""
    recall_ok = recall_at_5 is not None and recall_at_5 >= recall_threshold
    exact_ok = exact_id_count > 0 and exact_id_pass_count == exact_id_count
    unauthorized_ok = unauthorized_hits == 0
    isolation_ok = (
        isolation_query_count > 0 and isolation_zero_result_count == isolation_query_count
    )
    block: dict[str, Any] = {
        "recall_at_5_threshold": recall_threshold,
        "recall_at_5_ge_threshold": recall_ok,
        "exact_id_all_pass": exact_ok,
        "zero_unauthorized": unauthorized_ok,
        "isolation_zero_results": isolation_ok,
        "vectors_1024": bool(vectors_1024),
        "ocr_phrases_both_languages": bool(ocr_phrases_both_languages),
    }
    block["passed"] = all(
        value for key, value in block.items() if isinstance(value, bool) and key != "passed"
    )
    return block
