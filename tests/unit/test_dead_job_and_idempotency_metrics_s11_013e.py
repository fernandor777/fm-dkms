"""S11-013e: dead-job and idempotency-conflict counters (registry and label guard, no database).

The registry is process-global, so every assertion reads a delta or a fresh series. The
integration tests cover the real reaper, the worker-reported terminal failure and the reserve
conflict on PostgreSQL.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

import pytest

from dkms.adapters.parsing.text import ParseErrorCode
from dkms.application import upload_protocol as up
from dkms.application.job_queue import LEASE_EXPIRED_CODE, WORKER_CRASH_LOOP_CODE
from dkms.application.publication_service import PUBLICATION_DENIAL_CODES
from dkms.telemetry import metrics as m
from dkms.worker.handlers import PIPELINE_NOT_IMPLEMENTED_CODE
from dkms.worker.parsing_step import PARSE_INTERRUPTED_CODE
from dkms.worker.pipeline import LEASE_LOST_CODE, PUBLICATION_PENDING_CODE
from dkms.worker.scheduler import HANDLER_RETURNED_CODE, INTERNAL_ERROR_CODE

REASONS = (
    "IDEMPOTENCY_KEY_REUSED",
    "UPLOAD_IN_PROGRESS",
    "UPLOAD_KEY_ABANDONED",
    "VALIDATION_ERROR",
)


def _dead(code: str) -> float:
    return m.DEAD_JOBS_TOTAL.value({"error_code": code})


def _conflicts(reason: str) -> float:
    return m.IDEMPOTENCY_CONFLICTS_TOTAL.value({"reason": reason})


# --- dead jobs by error_code ---------------------------------------------------------------


def test_dead_job_counter_is_labelled_by_error_code_only() -> None:
    assert m.DEAD_JOBS_TOTAL.labels.names == ("error_code",)
    assert m.DEAD_JOBS_TOTAL.kind == "counter"


def test_count_dead_job_increments_the_recorded_code_once() -> None:
    before = _dead(WORKER_CRASH_LOOP_CODE)
    other_before = _dead("PARSE_TIMEOUT")
    m.count_dead_job(WORKER_CRASH_LOOP_CODE)
    assert _dead(WORKER_CRASH_LOOP_CODE) - before == 1
    assert _dead("PARSE_TIMEOUT") - other_before == 0


def test_unknown_codes_are_counted_as_other_and_never_raise() -> None:
    before_other = _dead(m.DEAD_JOB_OTHER_CODE)
    m.count_dead_job("SOME_NEW_CODE_NOBODY_DECLARED")
    m.count_dead_job("3f2504e0-4f89-41d3-9a0c-0305e82c3301")
    assert _dead(m.DEAD_JOB_OTHER_CODE) - before_other == 2


def test_dead_job_label_mapping_is_identity_for_declared_codes() -> None:
    for code in m.DEAD_JOB_ERROR_CODES:
        assert m.dead_job_error_label(code) == code
    assert m.dead_job_error_label("UNDECLARED") == m.DEAD_JOB_OTHER_CODE


@pytest.mark.parametrize(
    "code",
    [
        WORKER_CRASH_LOOP_CODE,
        LEASE_EXPIRED_CODE,
        PARSE_INTERRUPTED_CODE,
        PIPELINE_NOT_IMPLEMENTED_CODE,
        LEASE_LOST_CODE,
        PUBLICATION_PENDING_CODE,
        HANDLER_RETURNED_CODE,
        INTERNAL_ERROR_CODE,
    ],
)
def test_literal_worker_codes_are_declared(code: str) -> None:
    assert code in m.DEAD_JOB_ERROR_CODES


def test_every_parse_error_code_is_declared() -> None:
    for code in ParseErrorCode:
        assert code.value in m.DEAD_JOB_ERROR_CODES


def test_every_publication_denial_is_declared_with_its_prefix() -> None:
    for denial in PUBLICATION_DENIAL_CODES:
        if denial == LEASE_LOST_CODE:
            continue  # retryable: surfaces as the bare LEASE_LOST code, declared above
        assert f"PUBLICATION_{denial}" in m.DEAD_JOB_ERROR_CODES


def test_dead_job_label_set_is_bounded_and_identifier_free() -> None:
    values = m.DEAD_JOB_ERROR_CODES | {m.DEAD_JOB_OTHER_CODE}
    assert len(values) <= m.MAX_SERIES_PER_METRIC
    typed = re.compile(r"[A-Z][A-Z0-9_]*")
    for value in values:
        assert typed.fullmatch(value), value
        assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", value)


# --- idempotency conflicts ----------------------------------------------------------------


def test_conflict_counter_is_labelled_by_reason_with_the_four_codes() -> None:
    assert m.IDEMPOTENCY_CONFLICTS_TOTAL.labels.names == ("reason",)
    assert set(m.IDEMPOTENCY_CONFLICTS_TOTAL.labels.allowed["reason"]) == set(REASONS)


def test_count_idempotency_conflict_increments_one_reason() -> None:
    before = {reason: _conflicts(reason) for reason in REASONS}
    m.count_idempotency_conflict("UPLOAD_IN_PROGRESS")
    assert _conflicts("UPLOAD_IN_PROGRESS") - before["UPLOAD_IN_PROGRESS"] == 1
    for reason in REASONS:
        if reason != "UPLOAD_IN_PROGRESS":
            assert _conflicts(reason) == before[reason]


def test_undeclared_conflict_reason_is_dropped_without_raising() -> None:
    before = {reason: _conflicts(reason) for reason in REASONS}
    m.count_idempotency_conflict("NOT_A_REASON")
    m.count_idempotency_conflict("")
    assert {reason: _conflicts(reason) for reason in REASONS} == before


def test_factories_count_their_own_conflict_once_each() -> None:
    before = {reason: _conflicts(reason) for reason in REASONS}
    assert up.key_reused_error().code == "IDEMPOTENCY_KEY_REUSED"
    assert up.in_progress_error(timedelta(seconds=3)).code == "UPLOAD_IN_PROGRESS"
    assert up.key_abandoned_error().code == "UPLOAD_KEY_ABANDONED"
    assert up.digest_mismatch_error().code == "VALIDATION_ERROR"
    for reason in REASONS:
        assert _conflicts(reason) - before[reason] == 1


# --- non-raising guard --------------------------------------------------------------------


def test_inc_bounded_swallows_a_bad_label_and_logs_only_the_metric_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    counter = m.REGISTRY.metrics()["dkms_upload_failures_total"]
    assert isinstance(counter, m.Counter)
    secret_value = "tenant-acme-secret-value"
    with caplog.at_level(logging.DEBUG, logger="dkms.telemetry.metrics"):
        m.inc_bounded(counter, {"reason": secret_value})
    records = [r for r in caplog.records if r.name == "dkms.telemetry.metrics"]
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG
    assert "dkms_upload_failures_total" in records[0].getMessage()
    assert secret_value not in caplog.text


def test_inc_bounded_keeps_counting_good_labels() -> None:
    before = m.UPLOAD_FAILURES_TOTAL.value({"reason": "internal"})
    m.inc_bounded(m.UPLOAD_FAILURES_TOTAL, {"reason": "internal"})
    assert m.UPLOAD_FAILURES_TOTAL.value({"reason": "internal"}) - before == 1


def test_other_metrics_still_raise_on_bad_labels() -> None:
    with pytest.raises(ValueError):
        m.UPLOAD_FAILURES_TOTAL.inc({"reason": "not-declared"})
