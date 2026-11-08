"""MVP-029b: sweep report schema and stable serialisation (no database)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from dkms.application.reconcile_service import (
    MODE_APPLY,
    MODE_DRY_RUN,
    SCHEMA_VERSION,
    SweepAction,
    SweepCounts,
    UploadReconciler,
    UploadSweepReport,
)

OP = "11111111-2222-4333-8444-555555555555"


def _report(*, skipped: dict[str, int], actions: list[SweepAction]) -> UploadSweepReport:
    return UploadSweepReport(
        mode=MODE_APPLY,
        grace_seconds=3600,
        counts=SweepCounts(scanned=3, eligible=1, applied=2, errors=0, skipped_by_reason=skipped),
        actions=actions,
    )


def _action(kind: str = "abandon_upload", result: str = "abandoned") -> SweepAction:
    return SweepAction(kind=kind, operation_id=OP, tenant_id="tenant-a", result=result, reason=None)


def test_schema_version_is_one_and_keys_are_exact() -> None:
    data = json.loads(_report(skipped={}, actions=[_action()]).to_json())

    assert data["schema_version"] == SCHEMA_VERSION == 1
    assert set(data) == {"schema_version", "mode", "grace_seconds", "counts", "actions"}
    assert set(data["counts"]) == {
        "scanned",
        "eligible",
        "applied",
        "errors",
        "skipped_by_reason",
    }
    assert set(data["actions"][0]) == {"kind", "operation_id", "tenant_id", "result", "reason"}


def test_serialisation_is_stable_regardless_of_insertion_order() -> None:
    first = _report(
        skipped={"renewed_or_changed": 1, "key_referenced": 2},
        actions=[_action()],
    )
    second = _report(
        skipped={"key_referenced": 2, "renewed_or_changed": 1},
        actions=[_action()],
    )

    assert first.to_json() == second.to_json()
    assert first.to_json() == json.dumps(first.to_dict(), sort_keys=True, indent=2)


def test_report_carries_no_object_keys_or_filenames() -> None:
    report = _report(skipped={"malformed_key": 1}, actions=[_action(result="planned")])
    rendered = report.to_json()

    assert "originals/" not in rendered
    assert "derived/" not in rendered
    assert "filename" not in rendered


def test_dry_run_mode_value_and_reasons_are_closed_strings() -> None:
    dry = UploadSweepReport(
        mode=MODE_DRY_RUN,
        grace_seconds=86400,
        counts=SweepCounts(scanned=0, eligible=0, applied=0, errors=0, skipped_by_reason={}),
        actions=[],
    )
    data = json.loads(dry.to_json())

    assert data["mode"] == "dry-run"
    assert data["grace_seconds"] == 86400
    assert data["actions"] == []


def test_reason_is_null_when_absent() -> None:
    data = _report(skipped={}, actions=[_action()]).to_dict()

    assert data["actions"][0]["reason"] is None


def test_constructor_rejects_invalid_bounds() -> None:
    # The session factory and store are never touched by validation.
    with pytest.raises(ValueError):
        UploadReconciler(None, None, grace=timedelta(0))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        UploadReconciler(None, None, page_size=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        UploadReconciler(None, None, limit=0)  # type: ignore[arg-type]
