"""MVP-029d: `python -m dkms.cli reconcile` in-process, on PostgreSQL (dkms_runtime) and HTTP S3.

Each test gets its own migrated throwaway database (``db_engine``) and the S3 test bucket. The CLI
entry ``dkms.cli.main.main`` is called with the runtime DSN and S3 settings in the environment; the
JSON report is read from stdout (capsys). Dry run, apply and a repeated apply are checked for
state, objects and audit rows. Expired leases and generation ages are set with UPDATE (no sleeps).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import derived_generation_prefix
from dkms.application.document_service import DocumentService, ServiceHooks
from dkms.cli.main import main
from dkms.config import Settings
from dkms.domain.documents import ValidatedUpload
from dkms.ports.object_store import ObjectStore, StorageNotFound
from integration.helpers_indexing import Env, db_engine  # noqa: F401 (fixture re-export)

pytestmark = pytest.mark.integration

PAYLOAD = b"Solicitud de permiso para el sweep de la CLI.\n"
GRACE_HOURS = "1"


@pytest.fixture
def cli_env(
    db_engine: Engine,  # noqa: F811
    s3_test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Engine]:
    """Environment for `dkms.cli.main` only: runtime DSN and the S3 test bucket."""
    monkeypatch.setenv("DKMS_ENVIRONMENT", "test")
    monkeypatch.setenv("DKMS_DATABASE_URL", db_engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("DKMS_S3_ENDPOINT_URL", str(s3_test_settings.s3_endpoint_url))
    monkeypatch.setenv("DKMS_S3_BUCKET", str(s3_test_settings.s3_bucket))
    monkeypatch.setenv("DKMS_S3_REGION", s3_test_settings.s3_region)
    assert s3_test_settings.s3_access_key_id is not None
    assert s3_test_settings.s3_secret_access_key is not None
    monkeypatch.setenv(
        "DKMS_S3_ACCESS_KEY_ID", s3_test_settings.s3_access_key_id.get_secret_value()
    )
    monkeypatch.setenv(
        "DKMS_S3_SECRET_ACCESS_KEY", s3_test_settings.s3_secret_access_key.get_secret_value()
    )
    yield db_engine


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str]:
    """Run the CLI entry in-process. Returns (exit code, parsed stdout JSON, stderr)."""
    code = main(["reconcile", *argv, "--grace-hours", GRACE_HOURS])
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def _actions(report: dict[str, Any]) -> list[tuple[str, str]]:
    return [(action["kind"], action["result"]) for action in report["actions"]]


def _reconcile_actions(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return sorted(
            str(row[0])
            for row in conn.execute(
                text("SELECT action FROM audit_events WHERE actor_user_id = 'system:reconcile'")
            ).all()
        )


def _objects(store: ObjectStore, prefix: str) -> list[str]:
    older_than = datetime.now(UTC) + timedelta(days=1)
    return sorted(obj.key for obj in store.iter_objects(prefix, older_than=older_than))


def _exists(store: ObjectStore, key: str) -> bool:
    try:
        store.stat(key)
    except StorageNotFound:
        return False
    return True


# ---------------------------------------------------------------- uploads


def _stuck_upload(
    engine: Engine, store: ObjectStore, settings: Settings, tmp_path: Path, tenant: str
) -> tuple[str, str]:
    """An upload whose original was written and whose metadata step failed; lease now expired.

    Returns (object_key, status). The object stays behind; the operation is IN_PROGRESS.
    """
    path = tmp_path / f"{uuid4().hex}.bin"
    path.write_bytes(PAYLOAD)
    upload = ValidatedUpload(
        local_path=path,
        original_filename="guide.txt",
        mime_type="text/plain",
        size_bytes=len(PAYLOAD),
        sha256=hashlib.sha256(PAYLOAD).hexdigest(),
    )

    def metadata_failure() -> None:
        raise RuntimeError("metadata step failed")

    service = DocumentService(
        build_sessionmaker(engine),
        store,
        settings,
        hooks=ServiceHooks(after_put=metadata_failure),
    )
    key = f"cli-{uuid4().hex[:12]}"
    with pytest.raises(RuntimeError):
        service.accept_initial_upload(
            factories.make_identity(tenant, factories.USER_ALICE),
            factories.make_create_document_command(collection_ids=()),
            upload,
            key,
        )
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE upload_operations SET lease_until = clock_timestamp() - interval '2 hours'"
                " WHERE tenant_id = :t AND idempotency_key = :k"
            ),
            {"t": tenant, "k": key},
        )
        row = conn.execute(
            text(
                "SELECT object_key, status FROM upload_operations"
                " WHERE tenant_id = :t AND idempotency_key = :k"
            ),
            {"t": tenant, "k": key},
        ).one()
    return str(row[0]), str(row[1])


def test_uploads_dry_run_then_apply_then_second_apply_is_a_no_op(
    cli_env: Engine,
    s3_test_settings: Settings,
    s3_store: ObjectStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant = f"tenant-{uuid4().hex[:12]}"
    object_key, status = _stuck_upload(cli_env, s3_store, s3_test_settings, tmp_path, tenant)
    assert status == "IN_PROGRESS"
    assert _exists(s3_store, object_key)

    # 1. Dry run: reports the plan, changes nothing.
    code, report, err = _run(capsys, "uploads")
    assert code == 0
    assert report["mode"] == "dry-run"
    assert _actions(report) == [("abandon_upload", "planned")]
    assert "reconcile uploads" in err
    with cli_env.connect() as conn:
        assert conn.execute(text("SELECT status FROM upload_operations")).scalar_one() == (
            "IN_PROGRESS"
        )
    assert _exists(s3_store, object_key)
    assert _reconcile_actions(cli_env) == []

    # 2. Apply: abandons the reservation and deletes the orphan original, both audited.
    code, report, _ = _run(capsys, "uploads", "--apply")
    assert code == 0
    assert report["mode"] == "apply"
    assert _actions(report) == [
        ("abandon_upload", "abandoned"),
        ("delete_original", "original_deleted"),
    ]
    # applied counts actions performed: the abandon and the original delete.
    assert report["counts"]["applied"] == 2
    with cli_env.connect() as conn:
        assert conn.execute(text("SELECT status FROM upload_operations")).scalar_one() == (
            "ABANDONED"
        )
    assert not _exists(s3_store, object_key)
    assert _reconcile_actions(cli_env) == ["ORIGINAL_ORPHAN_DELETED", "UPLOAD_ABANDONED"]

    # 3. Second apply: nothing left to do.
    code, report, _ = _run(capsys, "uploads", "--apply")
    assert code == 0
    assert report["actions"] == []
    assert report["counts"]["applied"] == 0
    assert _reconcile_actions(cli_env) == ["ORIGINAL_ORPHAN_DELETED", "UPLOAD_ABANDONED"]


# ---------------------------------------------------------------- generations


def _age_generation(db_name: str, admin_dsn: str, generation_id: UUID) -> None:
    """Owner-only: move created_at back past grace (the guard trigger is off for this UPDATE)."""
    owner = make_url(admin_dsn).set(database=db_name).render_as_string(hide_password=False)
    with psycopg.connect(owner, autocommit=True) as conn:
        conn.execute(
            "ALTER TABLE index_generations DISABLE TRIGGER trg_index_generations_guard_update"
        )
        try:
            conn.execute(
                "UPDATE index_generations SET created_at = clock_timestamp() - interval '2 hours'"
                " WHERE id = %s",
                (generation_id,),
            )
        finally:
            conn.execute(
                "ALTER TABLE index_generations ENABLE TRIGGER trg_index_generations_guard_update"
            )


def test_generations_dry_run_then_apply_then_second_apply_is_a_no_op(
    cli_env: Engine,
    s3_store: ObjectStore,
    admin_dsn: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = Env(cli_env, s3_store)
    doc = env.new_document()
    version_id = env.add_version(doc)
    staged = env.stage_version(doc, version_id)
    generation_id = staged.receipt.generation_id
    env.service().abandon_generation(staged.lease, generation_id)
    assert env.generation(generation_id)[0] == "FAILED"
    _age_generation(cli_env.url.database or "", admin_dsn, generation_id)

    prefix = derived_generation_prefix(doc.tenant, doc.document_id, version_id, generation_id)
    before = _objects(s3_store, prefix)
    assert before

    # 1. Dry run: the failed output is planned for deletion, nothing is deleted.
    code, report, _ = _run(capsys, "generations")
    assert code == 0
    assert report["mode"] == "dry-run"
    assert _actions(report) == [("delete_generation_output", "planned")]
    assert report["actions"][0]["generation_id"] == str(generation_id)
    assert "operation_id" not in report["actions"][0]
    assert _objects(s3_store, prefix) == before
    assert env.generation(generation_id)[0] == "FAILED"

    # 2. Apply: output deleted, audited; the generation row stays (append-only).
    code, report, _ = _run(capsys, "generations", "--apply")
    assert code == 0
    assert _actions(report) == [("delete_generation_output", "output_deleted")]
    assert _objects(s3_store, prefix) == []
    assert env.generation(generation_id)[0] == "FAILED"
    assert _reconcile_actions(cli_env) == ["GENERATION_OUTPUT_DELETED"]

    # 3. Second apply: no output left, so no action.
    code, report, _ = _run(capsys, "generations", "--apply")
    assert code == 0
    assert report["actions"] == []
    assert _reconcile_actions(cli_env) == ["GENERATION_OUTPUT_DELETED"]
