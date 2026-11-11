"""Unit tests for the in-process metrics registry and label guard (MVP-028a)."""

from __future__ import annotations

import json
import math
import re
import threading
from collections.abc import Iterator
from math import prod

import pytest

from dkms.telemetry import metrics as m

ID_LIKE_NAMES = [
    "tenant",
    "tenant_id",
    "user",
    "user_id",
    "document",
    "document_id",
    "version",
    "version_id",
    "job",
    "job_id",
    "request",
    "request_id",
    "id",
    "ID",
    "owner_user_id",
]


@pytest.fixture
def registry() -> m.MetricsRegistry:
    return m.MetricsRegistry()


@pytest.fixture
def reset_global() -> Iterator[None]:
    m.REGISTRY.reset()
    yield
    m.REGISTRY.reset()


def _spec(**values: tuple[str, ...]) -> m.LabelSpec:
    return m.LabelSpec({k: frozenset(v) for k, v in values.items()})


# --- label guard -----------------------------------------------------------------------------


def test_counter_rejects_undeclared_label_name(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_t_total", "t", _spec(reason=("a", "b")))
    with pytest.raises(ValueError, match="undeclared"):
        counter.inc({"mode": "a"})


def test_counter_rejects_value_outside_closed_set(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_t_total", "t", _spec(reason=("a", "b")))
    with pytest.raises(ValueError, match="not allowed"):
        counter.inc({"reason": "c"})
    with pytest.raises(ValueError, match="not allowed"):
        counter.inc({"reason": "A"})


def test_missing_declared_label_is_rejected(registry: m.MetricsRegistry) -> None:
    gauge = registry.gauge("dkms_t", "t", _spec(state=("queued", "dead")))
    with pytest.raises(ValueError, match="missing"):
        gauge.set(1.0)


def test_labelless_metric_rejects_any_label(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_plain_total", "plain")
    counter.inc()
    with pytest.raises(ValueError, match="undeclared"):
        counter.inc({"reason": "x"})


@pytest.mark.parametrize("name", ID_LIKE_NAMES)
def test_identifier_like_label_names_are_rejected_at_declaration(
    registry: m.MetricsRegistry, name: str
) -> None:
    with pytest.raises(ValueError, match="identifier-like"):
        registry.counter("dkms_t_total", "t", m.LabelSpec({name: frozenset({"x"})}))


@pytest.mark.parametrize("name", ID_LIKE_NAMES)
def test_identifier_like_label_names_are_rejected_at_use(name: str) -> None:
    # Even if a spec were built by hand, use with an id-like label is refused by validate().
    spec = m.LabelSpec({"state": frozenset({"queued"})})
    with pytest.raises(ValueError):
        spec.validate({"state": "queued", name: "x"})


def test_label_values_must_be_strings(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_t_total", "t", _spec(reason=("a",)))
    with pytest.raises(ValueError):
        counter.inc({"reason": 1})  # type: ignore[dict-item]


def test_empty_value_set_is_rejected_at_declaration() -> None:
    with pytest.raises(ValueError):
        m.LabelSpec({"reason": frozenset()})


def test_cardinality_above_bound_is_rejected_at_declaration() -> None:
    big = {f"l{i}": frozenset(str(v) for v in range(4)) for i in range(4)}  # 256 series
    with pytest.raises(ValueError, match="cardinality"):
        m.LabelSpec(big)


def test_metric_name_must_use_dkms_prefix(registry: m.MetricsRegistry) -> None:
    with pytest.raises(ValueError):
        registry.counter("other_total", "t")


def test_duplicate_metric_name_is_rejected(registry: m.MetricsRegistry) -> None:
    registry.counter("dkms_dup_total", "t")
    with pytest.raises(ValueError, match="already registered"):
        registry.gauge("dkms_dup_total", "t")


# --- value semantics -------------------------------------------------------------------------


def test_counter_is_monotonic_and_accumulates(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_c_total", "c", _spec(reason=("a", "b")))
    counter.inc({"reason": "a"})
    counter.inc({"reason": "a"}, amount=2)
    assert counter.value({"reason": "a"}) == 3
    assert counter.value({"reason": "b"}) == 0
    with pytest.raises(ValueError):
        counter.inc({"reason": "a"}, amount=-1)
    with pytest.raises(ValueError):
        counter.inc({"reason": "a"}, amount=math.nan)


def test_gauge_set_and_non_finite_rejected(registry: m.MetricsRegistry) -> None:
    gauge = registry.gauge("dkms_g", "g", _spec(state=("queued", "dead")))
    gauge.set(7, {"state": "queued"})
    assert gauge.value({"state": "queued"}) == 7
    with pytest.raises(ValueError):
        gauge.set(math.inf, {"state": "dead"})


def test_histogram_uses_fixed_buckets_and_rejects_bad_observations(
    registry: m.MetricsRegistry,
) -> None:
    hist = registry.histogram("dkms_h", "h", (1.0, 5.0), _spec(outcome=("success", "failure")))
    hist.observe(0.5, {"outcome": "success"})
    hist.observe(3.0, {"outcome": "success"})
    hist.observe(100.0, {"outcome": "success"})
    series = registry.snapshot()["dkms_h"]["series"]
    assert series == [
        {
            "labels": {"outcome": "success"},
            "buckets": {"1.0": 1, "5.0": 2, "+Inf": 3},
            "sum": 103.5,
            "count": 3,
        }
    ]
    with pytest.raises(ValueError):
        hist.observe(-1.0, {"outcome": "success"})
    with pytest.raises(ValueError):
        hist.observe(math.nan, {"outcome": "success"})


def test_histogram_buckets_must_be_strictly_increasing(registry: m.MetricsRegistry) -> None:
    with pytest.raises(ValueError):
        registry.histogram("dkms_h2", "h", (5.0, 1.0))
    with pytest.raises(ValueError):
        registry.histogram("dkms_h3", "h", ())


def test_reset_zeroes_values_but_keeps_declarations(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_r_total", "r", _spec(reason=("a",)))
    counter.inc({"reason": "a"})
    registry.reset()
    assert counter.value({"reason": "a"}) == 0
    assert "dkms_r_total" in registry.snapshot()
    counter.inc({"reason": "a"})
    assert counter.value({"reason": "a"}) == 1


def test_concurrent_increments_are_not_lost(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_conc_total", "c", _spec(reason=("a",)))

    def worker() -> None:
        for _ in range(500):
            counter.inc({"reason": "a"})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert counter.value({"reason": "a"}) == 4000


# --- snapshot --------------------------------------------------------------------------------


def test_snapshot_is_plain_json_serialisable_and_stable(registry: m.MetricsRegistry) -> None:
    counter = registry.counter("dkms_s_total", "s", _spec(reason=("a",)))
    gauge = registry.gauge("dkms_s_gauge", "g", _spec(state=("queued",)))
    hist = registry.histogram("dkms_s_hist", "h", (0.1, 1.0), _spec(mode=("keyword",)))
    counter.inc({"reason": "a"})
    gauge.set(2, {"state": "queued"})
    hist.observe(0.2, {"mode": "keyword"})

    snap = registry.snapshot()
    encoded = json.dumps(snap, sort_keys=True)
    assert json.loads(encoded) == snap
    assert snap["dkms_s_total"]["type"] == "counter"
    assert snap["dkms_s_total"]["series"] == [{"labels": {"reason": "a"}, "value": 1.0}]
    assert snap["dkms_s_hist"]["type"] == "histogram"
    assert snap["dkms_s_hist"]["series"][0]["buckets"]["+Inf"] == 1


def test_snapshot_of_predefined_registry_is_serialisable(reset_global: None) -> None:
    m.JOBS_GAUGE.set(3, {"state": "queued"})
    m.PIPELINE_DURATION_SECONDS.observe(1.5, {"outcome": "success"})
    snap = m.REGISTRY.snapshot()
    json.dumps(snap)
    assert set(snap) >= {
        "dkms_jobs",
        "dkms_lease_lost_total",
        "dkms_pipeline_duration_seconds",
        "dkms_upload_failures_total",
        "dkms_search_failures_total",
        "dkms_search_latency_seconds",
        "dkms_audit_write_failures_total",
        "dkms_dead_jobs_total",
        "dkms_idempotency_conflicts_total",
    }


# --- predefined metrics and cardinality ------------------------------------------------------

EXPECTED_PREDEFINED: dict[str, dict[str, tuple[str, ...]]] = {
    "dkms_jobs": {"state": ("queued", "dead")},
    "dkms_lease_lost_total": {},
    "dkms_pipeline_duration_seconds": {"outcome": ("success", "failure", "lease_lost")},
    "dkms_upload_failures_total": {"reason": ("validation", "storage", "conflict", "internal")},
    "dkms_search_failures_total": {
        "reason": ("embedding_unavailable", "invalid", "internal"),
    },
    "dkms_search_latency_seconds": {"mode": ("keyword", "semantic", "hybrid")},
    "dkms_audit_write_failures_total": {},
    "dkms_dead_jobs_total": {"error_code": tuple(sorted(m.DEAD_JOB_ERROR_CODES | {"OTHER"}))},
    "dkms_idempotency_conflicts_total": {
        "reason": (
            "IDEMPOTENCY_KEY_REUSED",
            "UPLOAD_IN_PROGRESS",
            "UPLOAD_KEY_ABANDONED",
            "VALIDATION_ERROR",
        ),
    },
}


def test_predefined_metrics_match_the_specified_names_and_labels() -> None:
    metrics = m.REGISTRY.metrics()
    assert set(metrics) == set(EXPECTED_PREDEFINED)
    for name, labels in EXPECTED_PREDEFINED.items():
        spec = metrics[name].labels
        assert set(spec.allowed) == set(labels)
        for label, values in labels.items():
            assert spec.allowed[label] == frozenset(values)


@pytest.mark.parametrize("name", sorted(EXPECTED_PREDEFINED))
def test_predefined_label_combinations_are_small_and_id_free(name: str) -> None:
    metric = m.REGISTRY.metrics()[name]
    combos = list(metric.labels.all_combinations())
    assert 1 <= len(combos) <= m.MAX_SERIES_PER_METRIC
    for combo in combos:
        for label in combo:
            assert not m._label_name_is_forbidden(label)
    assert len(combos) == prod((len(v) for v in metric.labels.allowed.values()), start=1)


def test_no_predefined_label_name_is_identifier_like() -> None:
    for metric in m.REGISTRY.metrics().values():
        for label in metric.labels.allowed:
            assert label not in m.FORBIDDEN_LABEL_TOKENS
            assert not m._label_name_is_forbidden(label)


def test_predefined_label_values_contain_no_uuid_like_strings() -> None:
    uuid_like = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-", re.IGNORECASE)
    for metric in m.REGISTRY.metrics().values():
        for values in metric.labels.allowed.values():
            for value in values:
                assert not uuid_like.search(value)


def test_predefined_metric_rejects_tenant_style_values() -> None:
    with pytest.raises(ValueError):
        m.UPLOAD_FAILURES_TOTAL.inc({"reason": "3f2504e0-4f89-41d3-9a0c-0305e82c3301"})
    with pytest.raises(ValueError):
        m.SEARCH_LATENCY_SECONDS.observe(0.1, {"mode": "tenant-acme"})


def test_predefined_lease_and_audit_counters_are_unlabelled(reset_global: None) -> None:
    m.LEASE_LOST_TOTAL.inc()
    m.AUDIT_WRITE_FAILURES_TOTAL.inc()
    assert m.LEASE_LOST_TOTAL.value() == 1
    assert m.AUDIT_WRITE_FAILURES_TOTAL.value() == 1
