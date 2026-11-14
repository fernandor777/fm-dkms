"""In-process, thread-safe metrics registry with a label guard (MVP-028a).

No new dependency and no HTTP exposition: :meth:`MetricsRegistry.snapshot` returns a plain
JSON-serialisable dict. Every metric declares its label names and the closed set of allowed values
per label, so the number of series is bounded by construction. Identifier-like label names (tenant,
user, document, version, job, request, id) are rejected, as are undeclared names and values outside
the declared sets.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from math import prod
from typing import Any, Final

logger = logging.getLogger(__name__)

FORBIDDEN_LABEL_TOKENS: Final[frozenset[str]] = frozenset(
    {"tenant", "user", "document", "version", "job", "request", "id"}
)
MAX_SERIES_PER_METRIC: Final = 64

LabelSet = Mapping[str, str]
_SeriesKey = tuple[tuple[str, str], ...]


def _label_name_is_forbidden(name: str) -> bool:
    tokens = name.lower().replace("-", "_").split("_")
    return any(token in FORBIDDEN_LABEL_TOKENS for token in tokens)


@dataclass(frozen=True)
class LabelSpec:
    """Declared label names and their closed value sets. Frozen at metric creation."""

    allowed: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, values in self.allowed.items():
            if not name or not name.replace("_", "").isalnum() or not name[0].isalpha():
                raise ValueError(f"invalid label name {name!r}")
            if _label_name_is_forbidden(name):
                raise ValueError(f"label name {name!r} is identifier-like and not allowed")
            if not values:
                raise ValueError(f"label {name!r} declares no allowed values")
        cardinality = prod((len(v) for v in self.allowed.values()), start=1)
        if cardinality > MAX_SERIES_PER_METRIC:
            raise ValueError(f"label cardinality {cardinality} exceeds {MAX_SERIES_PER_METRIC}")

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self.allowed))

    def validate(self, labels: LabelSet | None) -> _SeriesKey:
        """Return the canonical series key or raise ValueError."""
        supplied = dict(labels or {})
        for name in supplied:
            if _label_name_is_forbidden(name):
                raise ValueError(f"label name {name!r} is identifier-like and not allowed")
            if name not in self.allowed:
                raise ValueError(f"undeclared label name {name!r}")
        missing = set(self.allowed) - set(supplied)
        if missing:
            raise ValueError(f"missing label(s): {', '.join(sorted(missing))}")
        for name, value in supplied.items():
            if not isinstance(value, str) or value not in self.allowed[name]:
                raise ValueError(f"value {value!r} is not allowed for label {name!r}")
        return tuple(sorted(supplied.items()))

    def all_combinations(self) -> Iterable[dict[str, str]]:
        """Every label combination the metric can emit (for cardinality checks)."""
        combos: list[dict[str, str]] = [{}]
        for name in self.names:
            combos = [
                {**combo, name: value} for combo in combos for value in sorted(self.allowed[name])
            ]
        return combos


class _Metric:
    kind: str = "metric"

    def __init__(self, name: str, help_text: str, labels: LabelSpec, lock: threading.Lock) -> None:
        if not name.startswith("dkms_"):
            raise ValueError("metric names must start with dkms_")
        self.name = name
        self.help = help_text
        self.labels = labels
        self._lock = lock

    def _zero(self) -> Any:
        raise NotImplementedError

    def _reset(self) -> None:
        raise NotImplementedError

    def _series(self) -> list[dict[str, Any]]:
        raise NotImplementedError


class Counter(_Metric):
    """Monotonic counter."""

    kind = "counter"

    def __init__(self, name: str, help_text: str, labels: LabelSpec, lock: threading.Lock) -> None:
        super().__init__(name, help_text, labels, lock)
        self._values: dict[_SeriesKey, float] = {}

    def inc(self, labels: LabelSet | None = None, amount: float = 1.0) -> None:
        key = self.labels.validate(labels)
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("counter increments must be finite and non-negative")
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, labels: LabelSet | None = None) -> float:
        key = self.labels.validate(labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def _reset(self) -> None:
        self._values.clear()

    def _series(self) -> list[dict[str, Any]]:
        return [
            {"labels": dict(key), "value": value} for key, value in sorted(self._values.items())
        ]


class Gauge(_Metric):
    """Settable gauge."""

    kind = "gauge"

    def __init__(self, name: str, help_text: str, labels: LabelSpec, lock: threading.Lock) -> None:
        super().__init__(name, help_text, labels, lock)
        self._values: dict[_SeriesKey, float] = {}

    def set(self, value: float, labels: LabelSet | None = None) -> None:
        key = self.labels.validate(labels)
        if not math.isfinite(value):
            raise ValueError("gauge values must be finite")
        with self._lock:
            self._values[key] = float(value)

    def value(self, labels: LabelSet | None = None) -> float:
        key = self.labels.validate(labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def _reset(self) -> None:
        self._values.clear()

    def _series(self) -> list[dict[str, Any]]:
        return [
            {"labels": dict(key), "value": value} for key, value in sorted(self._values.items())
        ]


class Histogram(_Metric):
    """Histogram with fixed, strictly increasing upper bounds (plus an implicit +Inf bucket)."""

    kind = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str,
        labels: LabelSpec,
        lock: threading.Lock,
        buckets: Sequence[float],
    ) -> None:
        super().__init__(name, help_text, labels, lock)
        bounds = tuple(float(b) for b in buckets)
        if not bounds or any(not math.isfinite(b) for b in bounds):
            raise ValueError("histogram buckets must be finite and non-empty")
        if any(later <= earlier for earlier, later in zip(bounds, bounds[1:], strict=False)):
            raise ValueError("histogram buckets must be strictly increasing")
        self.buckets: tuple[float, ...] = bounds
        self._state: dict[_SeriesKey, dict[str, Any]] = {}

    def observe(self, value: float, labels: LabelSet | None = None) -> None:
        key = self.labels.validate(labels)
        if not math.isfinite(value) or value < 0:
            raise ValueError("histogram observations must be finite and non-negative")
        with self._lock:
            state = self._state.setdefault(
                key, {"counts": [0] * (len(self.buckets) + 1), "sum": 0.0, "count": 0}
            )
            index = next(
                (i for i, bound in enumerate(self.buckets) if value <= bound), len(self.buckets)
            )
            state["counts"][index] += 1
            state["sum"] += value
            state["count"] += 1

    def _reset(self) -> None:
        self._state.clear()

    def _series(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for key, state in sorted(self._state.items()):
            cumulative: dict[str, int] = {}
            running = 0
            for bound, count in zip(self.buckets, state["counts"], strict=False):
                running += count
                cumulative[repr(bound)] = running
            cumulative["+Inf"] = state["count"]
            out.append(
                {
                    "labels": dict(key),
                    "buckets": cumulative,
                    "sum": state["sum"],
                    "count": state["count"],
                }
            )
        return out


class MetricsRegistry:
    """Thread-safe owner of metric declarations and their current values."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, _Metric] = {}

    def _register(self, metric: _Metric) -> None:
        with self._lock:
            if metric.name in self._metrics:
                raise ValueError(f"metric {metric.name!r} already registered")
            self._metrics[metric.name] = metric

    def counter(self, name: str, help_text: str, labels: LabelSpec | None = None) -> Counter:
        metric = Counter(name, help_text, labels or LabelSpec(), self._lock)
        self._register(metric)
        return metric

    def gauge(self, name: str, help_text: str, labels: LabelSpec | None = None) -> Gauge:
        metric = Gauge(name, help_text, labels or LabelSpec(), self._lock)
        self._register(metric)
        return metric

    def histogram(
        self,
        name: str,
        help_text: str,
        buckets: Sequence[float],
        labels: LabelSpec | None = None,
    ) -> Histogram:
        metric = Histogram(name, help_text, labels or LabelSpec(), self._lock, buckets)
        self._register(metric)
        return metric

    def metrics(self) -> dict[str, _Metric]:
        with self._lock:
            return dict(self._metrics)

    def snapshot(self) -> dict[str, Any]:
        """A plain dict of every declared metric and its series. JSON-serialisable."""
        with self._lock:
            result: dict[str, Any] = {}
            for name, metric in sorted(self._metrics.items()):
                entry: dict[str, Any] = {
                    "type": metric.kind,
                    "help": metric.help,
                    "series": metric._series(),
                }
                if isinstance(metric, Histogram):
                    entry["buckets"] = [repr(b) for b in metric.buckets]
                result[name] = entry
            return result

    def reset(self) -> None:
        """Zero every series. Declarations are kept. Intended for tests."""
        with self._lock:
            for metric in self._metrics.values():
                metric._reset()


REGISTRY: Final = MetricsRegistry()

DURATION_BUCKETS: Final[tuple[float, ...]] = (
    0.1,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
    3600.0,
)
LATENCY_BUCKETS: Final[tuple[float, ...]] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)


def _labels(**values: frozenset[str] | tuple[str, ...]) -> LabelSpec:
    return LabelSpec({name: frozenset(allowed) for name, allowed in values.items()})


JOBS_GAUGE: Final = REGISTRY.gauge(
    "dkms_jobs",
    "Processing jobs by state, sampled from the database.",
    _labels(state=("queued", "dead")),
)
LEASE_LOST_TOTAL: Final = REGISTRY.counter(
    "dkms_lease_lost_total", "Worker leases lost before publication."
)
PIPELINE_DURATION_SECONDS: Final = REGISTRY.histogram(
    "dkms_pipeline_duration_seconds",
    "Indexing pipeline duration per claimed job.",
    DURATION_BUCKETS,
    _labels(outcome=("success", "failure", "lease_lost")),
)
UPLOAD_FAILURES_TOTAL: Final = REGISTRY.counter(
    "dkms_upload_failures_total",
    "Upload requests that failed, by reason class.",
    _labels(reason=("validation", "storage", "conflict", "internal")),
)
SEARCH_FAILURES_TOTAL: Final = REGISTRY.counter(
    "dkms_search_failures_total",
    "Search requests that failed, by reason class.",
    _labels(reason=("embedding_unavailable", "invalid", "internal")),
)
SEARCH_LATENCY_SECONDS: Final = REGISTRY.histogram(
    "dkms_search_latency_seconds",
    "Search request latency by mode.",
    LATENCY_BUCKETS,
    _labels(mode=("keyword", "semantic", "hybrid")),
)
AUDIT_WRITE_FAILURES_TOTAL: Final = REGISTRY.counter(
    "dkms_audit_write_failures_total", "Audit writes that failed on a read or search path."
)

# Closed set of error codes a job can be dead-lettered with (S11-013e). Every value a producer can
# record must be listed here or it is counted as OTHER. Producers: the reaper (WORKER_CRASH_LOOP,
# LEASE_EXPIRED), parsing (ParseErrorCode), indexing and worker handlers, and publication
# (PUBLICATION_<denial code>). Keep this in sync with those modules; tests check the coverage.
DEAD_JOB_OTHER_CODE: Final = "OTHER"
DEAD_JOB_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "WORKER_CRASH_LOOP",
        "LEASE_EXPIRED",
        # Parsing (adapters/parsing/text.py ParseErrorCode)
        "UNSUPPORTED_MIME_TYPE",
        "INVALID_UTF8",
        "NUL_BYTE",
        "CONTROL_CHARACTER",
        "EMPTY_TEXT",
        "TEXT_TOO_LARGE",
        "ENCRYPTED_DOCUMENT",
        "CORRUPT_DOCUMENT",
        "TOO_MANY_PAGES",
        "DOCX_LIMIT_EXCEEDED",
        "NO_EXTRACTABLE_TEXT",
        "OCR_UNAVAILABLE",
        "PARSE_TIMEOUT",
        "PARSE_RESOURCE_LIMIT",
        "PARSE_CHILD_FAILED",
        "MODEL_ARTIFACT_UNAVAILABLE",
        "PARSE_INTERRUPTED",
        # Indexing and worker handlers
        "SOURCE_UNAVAILABLE",
        "SOURCE_HASH_MISMATCH",
        "STORAGE_UNAVAILABLE",
        "ARTIFACT_WRITE_FAILED",
        "JOB_INTERRUPTED",
        "EMBEDDING_PROFILE_MISSING",
        "EMBEDDING_PROFILE_MISMATCH",
        "EMBEDDING_UNAVAILABLE",
        "EMBEDDING_INPUT_INVALID",
        "EMBEDDING_OUTPUT_INVALID",
        "TOO_MANY_CHUNKS",
        "STAGING_COUNT_MISMATCH",
        "PIPELINE_NOT_IMPLEMENTED",
        # Kind dispatch (S11-014e2): REFRESH_LEXICAL has no handler until S11-014e3.
        "REFRESH_LEXICAL_NOT_IMPLEMENTED",
        "UNSUPPORTED_JOB_KIND",
        # REFRESH_LEXICAL copy path (S11-014e3, application/refresh_lexical_service.py)
        "REFRESH_SOURCE_INVALID",
        "REFRESH_SOURCE_CHANGED",
        "DATABASE_ERROR",
        "LEASE_LOST",
        "PUBLICATION_PENDING",
        "HANDLER_RETURNED",
        "INTERNAL_ERROR",
        # Publication denials (application/publication_service.py), prefixed PUBLICATION_
        "PUBLICATION_GENERATION_MISMATCH",
        "PUBLICATION_COUNT_MISMATCH",
        "PUBLICATION_PROFILE_MISMATCH",
        "PUBLICATION_HASH_MISMATCH",
        "PUBLICATION_FINGERPRINT_MISMATCH",
        "PUBLICATION_VERSION_STATE",
        "PUBLICATION_INTEGRITY",
    }
)
DEAD_JOBS_TOTAL: Final = REGISTRY.counter(
    "dkms_dead_jobs_total",
    "Processing jobs marked DEAD, by the error code recorded on the job.",
    _labels(error_code=tuple(sorted(DEAD_JOB_ERROR_CODES | {DEAD_JOB_OTHER_CODE}))),
)
# Reasons are the public idempotency error codes produced by upload_protocol (S11-013e). Successful
# replays are never counted here.
IDEMPOTENCY_CONFLICTS_TOTAL: Final = REGISTRY.counter(
    "dkms_idempotency_conflicts_total",
    "Idempotent upload requests refused with a conflict or digest mismatch, by reason.",
    _labels(
        reason=(
            "IDEMPOTENCY_KEY_REUSED",
            "UPLOAD_IN_PROGRESS",
            "UPLOAD_KEY_ABANDONED",
            "VALIDATION_ERROR",
        )
    ),
)


def dead_job_error_label(code: str) -> str:
    """The bounded ``error_code`` label for a recorded job code. Unknown codes map to OTHER."""
    return code if code in DEAD_JOB_ERROR_CODES else DEAD_JOB_OTHER_CODE


def inc_bounded(counter: Counter, labels: LabelSet) -> None:
    """Increment a counter and never raise. A label the guard rejects is logged at debug level.

    Only the metric name is logged: the rejected value is never written to a log line.
    """
    try:
        counter.inc(labels)
    except ValueError:
        logger.debug("metric label rejected metric=%s", counter.name)


def count_dead_job(code: str) -> None:
    """Count one job marked DEAD with ``code``. Call only after the DEAD transition committed."""
    inc_bounded(DEAD_JOBS_TOTAL, {"error_code": dead_job_error_label(code)})


def count_idempotency_conflict(reason: str) -> None:
    """Count one refused idempotent upload request with a bounded ``reason``."""
    inc_bounded(IDEMPOTENCY_CONFLICTS_TOTAL, {"reason": reason})


def flat_snapshot(registry: MetricsRegistry | None = None) -> dict[str, float]:
    """Scalar view for the structured ``metrics_snapshot`` log line (MVP-028b2).

    Counters and gauges become ``<name>[_<label values>]``. Histograms become ``<name>_count`` and
    ``<name>_sum`` (with label values), so every value is a plain number at the top level and the
    log redaction filter never has to truncate nested buckets.
    """
    source = REGISTRY if registry is None else registry
    flat: dict[str, float] = {}
    for name, metric in sorted(source.metrics().items()):
        for series in metric._series():
            suffix = "_".join(str(series["labels"][k]) for k in sorted(series["labels"]))
            base = f"{name}_{suffix}" if suffix else name
            if isinstance(metric, Histogram):
                flat[f"{base}_count"] = float(series["count"])
                flat[f"{base}_sum"] = float(series["sum"])
            else:
                flat[base] = float(series["value"])
    return flat
