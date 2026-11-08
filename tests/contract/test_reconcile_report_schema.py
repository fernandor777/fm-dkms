"""MVP-029d: strict snapshot of the reconcile report schema (schema_version 1).

The snapshot ``tests/contract/snapshots/reconcile_report.json`` lists every key of the report and
every action vocabulary (kinds, results, skip reasons, modes, subjects), plus one serialised
example per subject. Any drift in a key or an enum fails this test. Regenerate only with
``UPDATE_SNAPSHOTS=1`` and review the diff, as for the other snapshots (docs/contracts.md,
"Reconcile report schema (MVP-029)").
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dkms.application import reconcile_service as rs

SNAPSHOT = Path(__file__).parent / "snapshots" / "reconcile_report.json"
UPDATE_ENV = "UPDATE_SNAPSHOTS"
OP = "11111111-2222-4333-8444-555555555555"


def _example(subject: str) -> dict[str, Any]:
    action = rs.SweepAction(
        kind=rs.KIND_ABANDON_UPLOAD if subject == rs.SUBJECT_UPLOAD else rs.KIND_FAIL_GENERATION,
        operation_id=OP,
        tenant_id="tenant-a",
        result=rs.RESULT_PLANNED,
        reason=None,
    )
    report = rs.UploadSweepReport(
        mode=rs.MODE_DRY_RUN,
        grace_seconds=86400,
        counts=rs.SweepCounts(
            scanned=1,
            eligible=1,
            applied=0,
            errors=0,
            skipped_by_reason={rs.REASON_KEY_REFERENCED: 1},
        ),
        actions=[action],
        subject=subject,
    )
    return report.to_dict()


def _descriptor() -> dict[str, Any]:
    upload = _example(rs.SUBJECT_UPLOAD)
    generation = _example(rs.SUBJECT_GENERATION)
    return {
        "schema_version": rs.SCHEMA_VERSION,
        "modes": [rs.MODE_DRY_RUN, rs.MODE_APPLY],
        "subjects": {
            rs.SUBJECT_UPLOAD: "actions[].operation_id",
            rs.SUBJECT_GENERATION: "actions[].generation_id",
        },
        "top_level_keys": sorted(upload),
        "counts_keys": sorted(upload["counts"]),
        "action_keys": {
            rs.SUBJECT_UPLOAD: sorted(upload["actions"][0]),
            rs.SUBJECT_GENERATION: sorted(generation["actions"][0]),
        },
        "kinds": sorted(
            [
                rs.KIND_ABANDON_UPLOAD,
                rs.KIND_DELETE_ORIGINAL,
                rs.KIND_FAIL_GENERATION,
                rs.KIND_DELETE_GENERATION_OUTPUT,
            ]
        ),
        "results": sorted(
            [
                rs.RESULT_PLANNED,
                rs.RESULT_ABANDONED,
                rs.RESULT_ABANDONED_NO_OBJECT,
                rs.RESULT_ORIGINAL_DELETED,
                rs.RESULT_FAILED,
                rs.RESULT_OUTPUT_DELETED,
                rs.RESULT_AUDIT_FAILED,
                rs.RESULT_ERROR,
            ]
        ),
        "skip_reasons": sorted(
            [
                rs.REASON_RENEWED_OR_CHANGED,
                rs.REASON_KEY_REFERENCED,
                rs.REASON_MALFORMED_KEY,
                rs.REASON_NO_OBJECT,
                rs.REASON_LIVE_JOB,
                rs.REASON_ACTIVE_POINTER,
                rs.REASON_KEY_OUTSIDE_PREFIX,
            ]
        ),
        "examples": {
            rs.SUBJECT_UPLOAD: upload,
            rs.SUBJECT_GENERATION: generation,
        },
    }


def _render(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_reconcile_report_schema_matches_snapshot() -> None:
    current = _render(_descriptor())
    if os.environ.get(UPDATE_ENV) == "1":
        SNAPSHOT.write_text(current, encoding="utf-8")
    assert SNAPSHOT.exists(), "snapshot missing: run with UPDATE_SNAPSHOTS=1 and review it"
    expected = SNAPSHOT.read_text(encoding="utf-8")
    assert current == expected, "reconcile report schema drifted from tests/contract/snapshots"


def test_generation_subject_renames_only_the_action_id_key() -> None:
    upload = _example(rs.SUBJECT_UPLOAD)
    generation = _example(rs.SUBJECT_GENERATION)

    assert upload["schema_version"] == generation["schema_version"] == 1
    assert upload["actions"][0].pop("operation_id") == OP
    assert generation["actions"][0].pop("generation_id") == OP
    # The kinds differ by design (abandon_upload vs fail_generation); everything else is equal.
    assert upload["actions"][0].pop("kind") == rs.KIND_ABANDON_UPLOAD
    assert generation["actions"][0].pop("kind") == rs.KIND_FAIL_GENERATION
    assert upload == generation
