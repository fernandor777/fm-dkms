"""S11-014e2: JobLease carries the job kind, the worker dispatches by kind (ADR-014).

Pure checks: lease validation, the dispatch map, the unknown-kind refusal, cancel delegation, the
placeholder that stands in for REFRESH_LEXICAL until S11-014e3, the setting and the dead-job codes.
The claim, cap, reaper and end-to-end behaviour on PostgreSQL is in
tests/integration/test_refresh_lexical_claim_s11_014e2.py.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from dkms.application.job_queue import JobQueue
from dkms.config import Settings
from dkms.domain import ValidationError
from dkms.domain.jobs import JobKind, JobLease
from dkms.telemetry import metrics as m
from dkms.worker.dispatch import (
    REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE,
    UNSUPPORTED_JOB_KIND_CODE,
    KindDispatchHandler,
    RefreshLexicalPlaceholderHandler,
)
from dkms.worker.handlers import AbandonableJobHandler, TerminalJobError

FINGERPRINT = "a" * 64


def _lease(kind: object = JobKind.INDEX_VERSION) -> JobLease:
    return JobLease(
        job_id=uuid4(),
        kind=kind,  # type: ignore[arg-type]
        tenant_id="tenant-a",
        document_id=uuid4(),
        version_id=uuid4(),
        worker_id="worker-1",
        claim_generation=1,
        lease_until=datetime(2030, 1, 1, tzinfo=UTC),
        pipeline_fingerprint=FINGERPRINT,
        attempt=1,
    )


class Recorder:
    """A handler that records each call and the ``should_stop`` it was given."""

    def __init__(self) -> None:
        self.calls: list[tuple[JobKind, Callable[[], bool]]] = []

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        self.calls.append((lease.kind, should_stop))


class AbandonableRecorder(Recorder):
    def __init__(self) -> None:
        super().__init__()
        self.cancelled = 0

    def cancel(self) -> None:
        self.cancelled += 1


# --- JobLease.kind ------------------------------------------------------------------------------


def test_job_lease_requires_a_kind() -> None:
    with pytest.raises(TypeError):
        JobLease(  # type: ignore[call-arg]
            job_id=uuid4(),
            tenant_id="tenant-a",
            document_id=uuid4(),
            version_id=uuid4(),
            worker_id="worker-1",
            claim_generation=1,
            lease_until=datetime(2030, 1, 1, tzinfo=UTC),
            pipeline_fingerprint=FINGERPRINT,
            attempt=1,
        )


@pytest.mark.parametrize("kind", list(JobKind))
def test_job_lease_accepts_every_job_kind(kind: JobKind) -> None:
    assert _lease(kind).kind is kind


@pytest.mark.parametrize("kind", ["INDEX_VERSION", "", None, 1])
def test_job_lease_rejects_a_kind_that_is_not_a_job_kind(kind: object) -> None:
    with pytest.raises(ValidationError) as caught:
        _lease(kind)
    assert caught.value.field == "kind"


# --- dispatch map -------------------------------------------------------------------------------


def test_index_and_reindex_kinds_dispatch_to_the_same_pipeline_handler() -> None:
    pipeline = Recorder()
    dispatch = KindDispatchHandler(
        {JobKind.INDEX_VERSION: pipeline, JobKind.REINDEX_VERSION: pipeline}
    )
    stop = threading.Event().is_set
    dispatch.handle(_lease(JobKind.INDEX_VERSION), stop)
    dispatch.handle(_lease(JobKind.REINDEX_VERSION), stop)
    assert [kind for kind, _ in pipeline.calls] == [
        JobKind.INDEX_VERSION,
        JobKind.REINDEX_VERSION,
    ]


def test_should_stop_is_passed_to_the_inner_handler_unchanged() -> None:
    inner = Recorder()
    dispatch = KindDispatchHandler({JobKind.INDEX_VERSION: inner})
    stop = threading.Event().is_set
    dispatch.handle(_lease(JobKind.INDEX_VERSION), stop)
    assert inner.calls[0][1] is stop


def test_refresh_lexical_dispatches_to_the_placeholder_which_fails_terminally() -> None:
    dispatch = KindDispatchHandler({JobKind.REFRESH_LEXICAL: RefreshLexicalPlaceholderHandler()})
    with pytest.raises(TerminalJobError) as caught:
        dispatch.handle(_lease(JobKind.REFRESH_LEXICAL), threading.Event().is_set)
    assert (
        caught.value.code
        == REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE
        == ("REFRESH_LEXICAL_NOT_IMPLEMENTED")
    )
    assert caught.value.retryable is False


def test_a_kind_without_a_handler_fails_terminally_as_unsupported() -> None:
    dispatch = KindDispatchHandler({JobKind.INDEX_VERSION: Recorder()})
    with pytest.raises(TerminalJobError) as caught:
        dispatch.handle(_lease(JobKind.REFRESH_LEXICAL), threading.Event().is_set)
    assert caught.value.code == UNSUPPORTED_JOB_KIND_CODE == "UNSUPPORTED_JOB_KIND"
    assert caught.value.retryable is False


def test_an_empty_dispatch_map_refuses_every_kind() -> None:
    dispatch = KindDispatchHandler({})
    for kind in JobKind:
        with pytest.raises(TerminalJobError) as caught:
            dispatch.handle(_lease(kind), threading.Event().is_set)
        assert caught.value.code == "UNSUPPORTED_JOB_KIND"


def test_handler_for_reports_the_registered_handler_or_none() -> None:
    pipeline = Recorder()
    placeholder = RefreshLexicalPlaceholderHandler()
    dispatch = KindDispatchHandler(
        {JobKind.INDEX_VERSION: pipeline, JobKind.REFRESH_LEXICAL: placeholder}
    )
    assert dispatch.handler_for(JobKind.INDEX_VERSION) is pipeline
    assert dispatch.handler_for(JobKind.REFRESH_LEXICAL) is placeholder
    assert dispatch.handler_for(JobKind.REINDEX_VERSION) is None


# --- cancel delegation --------------------------------------------------------------------------


def test_cancel_is_forwarded_to_the_running_abandonable_handler() -> None:
    inner = AbandonableRecorder()
    dispatch = KindDispatchHandler({JobKind.INDEX_VERSION: inner})
    assert isinstance(dispatch, AbandonableJobHandler)
    dispatch.handle(_lease(JobKind.INDEX_VERSION), threading.Event().is_set)
    dispatch.cancel()
    assert inner.cancelled == 1


def test_cancel_before_any_job_is_a_no_op() -> None:
    dispatch = KindDispatchHandler({JobKind.INDEX_VERSION: AbandonableRecorder()})
    dispatch.cancel()


def test_cancel_with_a_handler_that_cannot_be_abandoned_is_a_no_op() -> None:
    dispatch = KindDispatchHandler({JobKind.REFRESH_LEXICAL: RefreshLexicalPlaceholderHandler()})
    with pytest.raises(TerminalJobError):
        dispatch.handle(_lease(JobKind.REFRESH_LEXICAL), threading.Event().is_set)
    dispatch.cancel()


# --- Settings and queue constructor -------------------------------------------------------------


def test_refresh_cap_defaults_to_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DKMS_REFRESH_LEXICAL_MAX_LEASED", raising=False)
    assert Settings(_env_file=None).refresh_lexical_max_leased == 1


@pytest.mark.parametrize("raw", ["0", "1", "4"])
def test_refresh_cap_reads_the_environment(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("DKMS_REFRESH_LEXICAL_MAX_LEASED", raw)
    assert Settings(_env_file=None).refresh_lexical_max_leased == int(raw)


@pytest.mark.parametrize("raw", ["-1", "1.5", "many"])
def test_refresh_cap_refuses_negative_or_non_integer_values(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("DKMS_REFRESH_LEXICAL_MAX_LEASED", raw)
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_job_queue_refuses_a_negative_refresh_cap() -> None:
    with pytest.raises(ValueError):
        JobQueue(object(), refresh_lexical_max_leased=-1)  # type: ignore[arg-type]


# --- dead-job metrics ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE, UNSUPPORTED_JOB_KIND_CODE])
def test_kind_dispatch_codes_are_declared_so_they_are_not_counted_as_other(code: str) -> None:
    assert code in m.DEAD_JOB_ERROR_CODES
    assert m.dead_job_error_label(code) == code


def test_dead_job_counter_labels_the_kind_dispatch_codes_under_their_own_value() -> None:
    before_refresh = m.DEAD_JOBS_TOTAL.value({"error_code": REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE})
    before_other = m.DEAD_JOBS_TOTAL.value({"error_code": m.DEAD_JOB_OTHER_CODE})
    m.count_dead_job(REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE)
    assert (
        m.DEAD_JOBS_TOTAL.value({"error_code": REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE})
        - before_refresh
        == 1
    )
    assert m.DEAD_JOBS_TOTAL.value({"error_code": m.DEAD_JOB_OTHER_CODE}) == before_other
