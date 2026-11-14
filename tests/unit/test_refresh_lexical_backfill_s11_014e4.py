"""S11-014e4: pure rules of the REFRESH_LEXICAL backfill (no database, no network).

Covers the run-key derivation, the skip-reason precedence, the report shapes, the bounds, and the
guard text of the two statements. The statements themselves run on PostgreSQL in
tests/integration/test_refresh_lexical_backfill_s11_014e4.py.
"""

from __future__ import annotations

import json
import uuid
from uuid import UUID

import pytest

from dkms.adapters.db.repositories.refresh_backfill import (
    CANDIDATE_PAGE_SQL,
    COUNT_ACTIVE_GENERATIONS_SQL,
    INSERT_REFRESH_JOB_SQL,
)
from dkms.adapters.db.session import build_engine, build_sessionmaker
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.application.refresh_lexical_backfill import (
    DEFAULT_LIMIT,
    DEFAULT_PAGE_SIZE,
    MAX_LIMIT,
    MAX_PAGE_SIZE,
    REFRESH_RUN_KEY_NAMESPACE,
    SKIP_ACTIVE_JOB_EXISTS,
    SKIP_DEAD_REFRESH_EXISTS,
    SKIP_EXTRACTION_NOT_READY,
    SKIP_NO_COMPLETE_EMBEDDING,
    EnqueueReport,
    RefreshBackfillService,
    StatusReport,
    new_retry_run_key,
    refresh_run_key,
    skip_reason,
)
from dkms.config import Settings
from dkms.domain import audit
from dkms.domain.identity import SYSTEM_RECONCILE_USER_ID

SOURCE = UUID("0f0e0d0c-0b0a-4908-8706-050403020100")
FINGERPRINT = "a" * 64


# A lazy engine is built from this DSN and never connects (no server is contacted by these tests).
LAZY_DSN = "postgresql+psycopg://dkms_runtime:unused@127.0.0.1:1/unused"


def _settings() -> Settings:
    return Settings(_env_file=None, database_url=LAZY_DSN)


# ---------------------------------------------------------------- run keys


def test_the_namespace_is_pinned_so_run_keys_do_not_drift() -> None:
    assert REFRESH_RUN_KEY_NAMESPACE == UUID("1631a83b-eb3e-4c5a-92da-6e67805642ee")
    assert REFRESH_RUN_KEY_NAMESPACE.version == 4


def test_the_run_key_is_uuid5_of_source_and_fingerprint_and_is_deterministic() -> None:
    key = refresh_run_key(SOURCE, FINGERPRINT)

    assert key == uuid.uuid5(REFRESH_RUN_KEY_NAMESPACE, f"{SOURCE}:{FINGERPRINT}")
    assert key.version == 5
    assert refresh_run_key(SOURCE, FINGERPRINT) == key


@pytest.mark.parametrize(
    "other_source, other_fingerprint",
    [
        (uuid.uuid4(), FINGERPRINT),
        (SOURCE, "b" * 64),
    ],
)
def test_the_run_key_changes_with_the_source_generation_or_the_lexical_identity(
    other_source: UUID, other_fingerprint: str
) -> None:
    assert refresh_run_key(other_source, other_fingerprint) != refresh_run_key(SOURCE, FINGERPRINT)


def test_a_retry_run_key_is_a_fresh_uuid4_each_time() -> None:
    first = new_retry_run_key()
    second = new_retry_run_key()

    assert first.version == 4
    assert first != second
    assert first != refresh_run_key(SOURCE, FINGERPRINT)


# ---------------------------------------------------------------- skip reasons


def _reason(
    *,
    embedding: bool = True,
    extraction: bool = True,
    active: bool = False,
    last: str | None = None,
    retry_dead: bool = False,
) -> str | None:
    return skip_reason(
        embedding_complete=embedding,
        extraction_ready=extraction,
        active_job_exists=active,
        last_refresh_status=last,
        retry_dead=retry_dead,
    )


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({}, None),
        ({"last": "SUCCEEDED"}, None),
        ({"last": "DEAD", "retry_dead": True}, None),
        ({"last": "DEAD"}, SKIP_DEAD_REFRESH_EXISTS),
        ({"active": True}, SKIP_ACTIVE_JOB_EXISTS),
        ({"active": True, "last": "DEAD"}, SKIP_ACTIVE_JOB_EXISTS),
        ({"extraction": False}, SKIP_EXTRACTION_NOT_READY),
        ({"embedding": False}, SKIP_NO_COMPLETE_EMBEDDING),
        # The first failing check decides the reason.
        ({"embedding": False, "extraction": False, "active": True}, SKIP_NO_COMPLETE_EMBEDDING),
        ({"extraction": False, "active": True}, SKIP_EXTRACTION_NOT_READY),
    ],
)
def test_the_first_failing_check_is_the_skip_reason(
    kwargs: dict[str, object], expected: str | None
) -> None:
    assert _reason(**kwargs) == expected  # type: ignore[arg-type]


# ---------------------------------------------------------------- report shapes


def test_the_enqueue_report_has_fixed_keys_and_only_the_reasons_that_occurred() -> None:
    report = EnqueueReport(
        mode="dry-run",
        limit=100,
        retry_dead=False,
        limit_reached=True,
        scanned=5,
        eligible=2,
        enqueued=0,
        would_enqueue=2,
        waves=1,
        skipped={SKIP_DEAD_REFRESH_EXISTS: 2, SKIP_ACTIVE_JOB_EXISTS: 1},
    )

    data = report.to_dict()

    assert data == {
        "schema_version": 1,
        "command": "enqueue",
        "mode": "dry-run",
        "limit": 100,
        "retry_dead": False,
        "limit_reached": True,
        "counts": {
            "scanned": 5,
            "eligible": 2,
            "enqueued": 0,
            "would_enqueue": 2,
            "waves": 1,
            "skipped": {"active_job_exists": 1, "dead_refresh_exists": 2},
        },
    }
    assert list(data["counts"]["skipped"]) == sorted(data["counts"]["skipped"])
    assert json.loads(report.to_json()) == data


def test_the_status_report_always_lists_the_four_job_states_and_the_total() -> None:
    report = StatusReport(current=3, stale=1, refresh_jobs={"PENDING": 2, "DEAD": 1})

    data = report.to_dict()

    assert data["active_generations"] == {"current": 3, "stale": 1, "total": 4}
    assert data["refresh_jobs"] == {"dead": 1, "leased": 0, "pending": 2, "retry_wait": 0}
    assert data["command"] == "status"


# ---------------------------------------------------------------- bounds and constants


def test_the_documented_bounds_and_defaults() -> None:
    assert (DEFAULT_LIMIT, MAX_LIMIT) == (100, 10_000)
    assert (DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE) == (100, 1_000)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": MAX_LIMIT + 1},
        {"page_size": 0},
        {"page_size": MAX_PAGE_SIZE + 1},
    ],
)
def test_the_service_refuses_out_of_range_bounds_before_any_connection(
    kwargs: dict[str, int],
) -> None:
    sessions = build_sessionmaker(build_engine(_settings()))

    with pytest.raises(ValueError):
        RefreshBackfillService(sessions, _settings(), **kwargs)


def test_the_service_computes_the_current_lexical_identity_from_its_settings_only() -> None:
    settings = _settings()
    sessions = build_sessionmaker(build_engine(settings))

    service = RefreshBackfillService(sessions, settings)

    assert service._current == compute_lexical_fingerprint(settings)  # noqa: SLF001


def test_the_audit_action_and_the_operator_actor_are_the_documented_values() -> None:
    assert audit.REFRESH_LEXICAL_ENQUEUED == "REFRESH_LEXICAL_ENQUEUED"
    assert SYSTEM_RECONCILE_USER_ID == "system:reconcile"


# ---------------------------------------------------------------- guard text of the statements


def test_the_insert_takes_the_source_pipeline_fingerprint_and_has_no_conflict_target() -> None:
    assert "g.pipeline_fingerprint," in INSERT_REFRESH_JOB_SQL
    assert "ON CONFLICT DO NOTHING" in INSERT_REFRESH_JOB_SQL
    assert "ON CONFLICT (" not in INSERT_REFRESH_JOB_SQL
    assert "'REFRESH_LEXICAL'" in INSERT_REFRESH_JOB_SQL


def test_the_insert_repeats_the_active_job_and_lexical_predicates() -> None:
    assert "j.status IN ('PENDING', 'LEASED', 'RETRY_WAIT')" in INSERT_REFRESH_JOB_SQL
    assert "NOT EXISTS (" in INSERT_REFRESH_JOB_SQL
    assert "IS DISTINCT FROM CAST(:current_fingerprint AS char(64))" in INSERT_REFRESH_JOB_SQL


def test_the_candidate_page_is_keyset_ordered_and_tenant_scoped_by_bound_parameter() -> None:
    assert "ORDER BY g.created_at, g.id" in CANDIDATE_PAGE_SQL
    assert "LIMIT :page_size" in CANDIDATE_PAGE_SQL
    assert "CAST(:tenant_id AS text) IS NULL" in CANDIDATE_PAGE_SQL
    assert "g.status = 'READY'" in CANDIDATE_PAGE_SQL


def test_the_status_statement_counts_stale_as_null_or_different() -> None:
    assert "g.lexical_fingerprint = CAST(:current_fingerprint AS char(64))" in (
        COUNT_ACTIVE_GENERATIONS_SQL
    )
    assert "IS DISTINCT FROM CAST(:current_fingerprint AS char(64))" in (
        COUNT_ACTIVE_GENERATIONS_SQL
    )
