"""S11-014e4: REFRESH_LEXICAL backfill enqueue and status on real PostgreSQL (ADR-014 addendum).

The CLI entry ``dkms.cli.main.main`` runs as the runtime role (``db_engine``). The migrator DSN is
set to an unreachable value, so any read of it would fail the test. Stale legacy generations are
built with the Stage 1 write shape (the e3 helpers), a current generation with the normal writer,
and a generation of another lexical identity with another identifier pattern set.

Checked: dry run writes nothing; apply enqueues once and a second apply enqueues nothing; stale and
current classification; skip reasons (pending REINDEX, an active refresh, a DEAD refresh, no
complete embedding, extraction not ready); tenant scoping; limit and waves; run keys and the
source's pipeline fingerprint; the audit row per tenant and wave; the output holds no title,
content or identifier; the status counts; and an end-to-end refresh by the real worker handler.

The fake embedder and word tokenizer prove relational contracts only, not retrieval quality.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url

import dkms.application.refresh_lexical_backfill as backfill
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.application.indexing_service import IndexingService
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.application.refresh_lexical_backfill import (
    REFRESH_RUN_KEY_NAMESPACE,
    refresh_run_key,
)
from dkms.cli.main import main
from dkms.config import Settings
from dkms.ports.object_store import ObjectStore
from fixtures.tokenizers import WordTokenizer
from integration.helpers_indexing import (
    Env,
    FakeEmbedder,
    RealTextParsingStep,
    Staged,
    db_engine,  # noqa: F401 (fixture re-export)
)
from integration.test_refresh_lexical_s11_014e3 import (
    BODY_A,
    BODY_B,
    _active,
    _add_document,
    _handler,
    _run_once,
    _stage_legacy,
    _version_of,
)

pytestmark = pytest.mark.integration

UNREACHABLE_MIGRATOR_DSN = "postgresql+psycopg://nobody:x@127.0.0.1:1/never"
SOURCE_PIPELINE_FINGERPRINT = "e" * 64
TITLE_SECRET = "Expediente-Confidencial-7741"
CONTENT_PHRASE = "edificación principal requiere licencia"


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


@pytest.fixture
def cli_env(
    db_engine: Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Engine]:
    """Runtime DSN only. The migrator DSN is an unreachable address and must never be read."""
    monkeypatch.setenv("DKMS_ENVIRONMENT", "test")
    monkeypatch.setenv("DKMS_DATABASE_URL", db_engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("DKMS_MIGRATION_DATABASE_URL", UNREACHABLE_MIGRATOR_DSN)
    yield db_engine


@pytest.fixture
def owner_dsn(db_engine: Engine, admin_dsn: str) -> str:  # noqa: F811
    """Owner DSN on this test's database. Used only for the state no runtime path can create."""
    return (
        make_url(admin_dsn)
        .set(database=db_engine.url.database)
        .render_as_string(hide_password=False)
    )


# -- helpers ----------------------------------------------------------------------------------


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any], str, str]:
    """Run ``refresh-lexical`` in-process. Returns (exit code, stdout JSON, stdout, stderr)."""
    code = main(["refresh-lexical", *argv])
    captured = capsys.readouterr()
    report = json.loads(captured.out) if captured.out.strip() else {}
    return code, report, captured.out, captured.err


def _enqueue(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    code, report, _, err = _run(capsys, "enqueue", *argv)
    assert code == 0, err
    assert report["command"] == "enqueue"
    return dict(report["counts"])


def _status(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    code, report, _, err = _run(capsys, "status")
    assert code == 0, err
    return report


def _legacy(env: Env, doc: Any, version: UUID) -> None:
    """Stage and publish a Stage 1 shape generation (e3 helper). Its own MonkeyPatch: the helper
    calls undo() on the patches it made, and the shared monkeypatch carries DKMS_DATABASE_URL."""
    _stage_legacy(env, pytest.MonkeyPatch(), doc, version)


def _stage_current(env: Env, doc: Any, version: UUID) -> None:
    """A generation written by the normal writer: lexical fingerprint equal to the current one."""
    env.publish(env.stage_version(doc, version))


def _stage_other_identifiers(env: Env, doc: Any, version: UUID) -> None:
    """A generation of another lexical identity (another identifier pattern set): stale."""
    settings = env.settings.model_copy(update={"identifier_patterns": "PERMIT_CASE"})
    service = IndexingService(
        env.uow,
        env.store,
        RealTextParsingStep(),
        TokenAwareChunker(WordTokenizer(), max_chunks=settings.max_chunks),
        FakeEmbedder(),  # type: ignore[arg-type]
        env.queue,
        settings,
        tokenizer_identity="fake-word-tokenizer-v1",
    )
    job = env.add_job(doc, version)
    lease = env.queue.claim("w-other", lease_seconds=300)
    assert lease is not None and lease.job_id == job
    env.publish(Staged(job, lease, service.stage(lease, lambda: False)))


def _current_fp(env: Env) -> str:
    return compute_lexical_fingerprint(env.settings)


def _generation_of(env: Env, version: UUID) -> UUID:
    return _active(env, version)


def _refresh_jobs(env: Env, tenant: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in env.rows(
            "SELECT id, document_version_id, status, pipeline_fingerprint, run_key "
            "FROM processing_jobs WHERE tenant_id = :t AND kind = 'REFRESH_LEXICAL' "
            "ORDER BY created_at, id",
            {"t": tenant},
        )
    ]


def _job_count(env: Env, tenant: str) -> int:
    return int(
        env.scalar("SELECT count(*) FROM processing_jobs WHERE tenant_id = :t", {"t": tenant})
    )


def _audit_rows(env: Env, tenant: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in env.rows(
            "SELECT actor_user_id, action, outcome, document_id, document_version_id, "
            "metadata::text FROM audit_events WHERE tenant_id = :t "
            "AND action = 'REFRESH_LEXICAL_ENQUEUED' ORDER BY occurred_at, id",
            {"t": tenant},
        )
    ]


def _version_states(env: Env, tenant: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in env.rows(
            "SELECT id, index_status, active_index_generation_id, error_code "
            "FROM document_versions WHERE tenant_id = :t ORDER BY id",
            {"t": tenant},
        )
    ]


def _snapshot(env: Env, tenant: str) -> tuple[Any, ...]:
    """Everything the backfill could change: jobs, audit rows, versions, documents, generations."""
    return (
        _job_count(env, tenant),
        len(_audit_rows(env, tenant)),
        _version_states(env, tenant),
        tuple(
            tuple(row)
            for row in env.rows(
                "SELECT id, row_revision, search_version_id FROM documents WHERE tenant_id = :t "
                "ORDER BY id",
                {"t": tenant},
            )
        ),
        tuple(
            tuple(row)
            for row in env.rows(
                "SELECT id, status, lexical_fingerprint FROM index_generations "
                "WHERE tenant_id = :t ORDER BY id",
                {"t": tenant},
            )
        ),
    )


def _mark_dead(env: Env, job_id: UUID) -> None:
    """Runtime-role update (status and error fields are granted): the job is terminal DEAD."""
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE processing_jobs SET status = 'DEAD', last_error_code = "
                "'REFRESH_SOURCE_INVALID' WHERE id = :j"
            ),
            {"j": job_id},
        )


def _owner_exec(owner_dsn: str, statements: list[tuple[str, tuple[Any, ...]]]) -> None:
    """Owner-only: run statements with the user triggers of the touched tables disabled."""
    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        for table in ("generation_embedding_status", "extractions"):
            conn.execute(f"ALTER TABLE {table} DISABLE TRIGGER USER")
        try:
            for sql_text, params in statements:
                conn.execute(sql_text, params)
        finally:
            for table in ("generation_embedding_status", "extractions"):
                conn.execute(f"ALTER TABLE {table} ENABLE TRIGGER USER")


# -- dry run, apply, idempotency -----------------------------------------------------------


def test_dry_run_reports_the_plan_and_writes_nothing(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    for body in (BODY_A, BODY_B):
        doc = _add_document(env, tenant, body)
        _legacy(env, doc, _version_of(doc))
    before = _snapshot(env, tenant)

    code, report, _, err = _run(capsys, "enqueue")

    assert code == 0, err
    assert report["mode"] == "dry-run"
    assert report["counts"]["eligible"] == 2
    assert report["counts"]["would_enqueue"] == 2
    assert report["counts"]["enqueued"] == 0
    assert report["counts"]["skipped"] == {}
    assert "refresh-lexical enqueue" in err
    assert _snapshot(env, tenant) == before
    assert _audit_rows(env, tenant) == []


def test_apply_enqueues_once_with_source_fingerprint_and_run_key_and_a_second_apply_finds_nothing(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    sources: dict[UUID, UUID] = {}
    for body in (BODY_A, BODY_B):
        doc = _add_document(env, tenant, body)
        version = _version_of(doc)
        _legacy(env, doc, version)
        sources[version] = _generation_of(env, version)
    states_before = _version_states(env, tenant)

    counts = _enqueue(capsys, "--apply")

    assert counts["eligible"] == 2
    assert counts["enqueued"] == 2
    assert counts["would_enqueue"] == 0
    jobs = _refresh_jobs(env, tenant)
    assert len(jobs) == 2
    current = _current_fp(env)
    for _job_id, version, status, fingerprint, run_key in jobs:
        source = sources[version]
        assert status == "PENDING"
        # The source generation's pipeline fingerprint, not the current one (e3 preflight).
        assert fingerprint == SOURCE_PIPELINE_FINGERPRINT
        assert run_key == refresh_run_key(source, current)
        assert run_key == uuid.uuid5(REFRESH_RUN_KEY_NAMESPACE, f"{source}:{current}")
    # The version state, pointers and generations are unchanged by the enqueue.
    assert _version_states(env, tenant) == states_before

    again = _enqueue(capsys, "--apply")

    assert again["enqueued"] == 0
    assert again["eligible"] == 0
    assert again["skipped"] == {"active_job_exists": 2}
    assert len(_refresh_jobs(env, tenant)) == 2


def test_current_generations_are_not_enqueued_and_stale_ones_are(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    current_doc = _add_document(env, tenant, BODY_A, title="Vigente")
    _stage_current(env, current_doc, _version_of(current_doc))
    other_doc = _add_document(env, tenant, BODY_B, title="Otra")
    _stage_other_identifiers(env, other_doc, _version_of(other_doc))
    legacy_doc = _add_document(env, tenant, BODY_A, title="Antigua")
    _legacy(env, legacy_doc, _version_of(legacy_doc))

    status_before = _status(capsys)
    counts = _enqueue(capsys, "--apply")
    status_after = _status(capsys)

    assert status_before["active_generations"] == {"current": 1, "stale": 2, "total": 3}
    assert counts["enqueued"] == 2
    enqueued_versions = {row[1] for row in _refresh_jobs(env, tenant)}
    assert _version_of(current_doc) not in enqueued_versions
    assert enqueued_versions == {_version_of(other_doc), _version_of(legacy_doc)}
    assert status_after["active_generations"] == {"current": 1, "stale": 2, "total": 3}


# -- skip reasons -------------------------------------------------------------------------


def test_a_pending_reindex_blocks_the_refresh_and_is_counted(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _legacy(env, doc, version)
    env.add_job(doc, version, kind="REINDEX_VERSION")

    counts = _enqueue(capsys, "--apply")

    assert counts["eligible"] == 0
    assert counts["enqueued"] == 0
    assert counts["skipped"] == {"active_job_exists": 1}
    assert _refresh_jobs(env, tenant) == []


def test_an_existing_active_refresh_job_is_skipped(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _legacy(env, doc, version)
    job = env.add_job(doc, version, kind="REFRESH_LEXICAL")

    counts = _enqueue(capsys, "--apply")

    assert counts["skipped"] == {"active_job_exists": 1}
    assert [row[0] for row in _refresh_jobs(env, tenant)] == [job]


def test_a_dead_refresh_is_skipped_without_retry_and_reenqueued_with_retry_dead(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _legacy(env, doc, version)
    _enqueue(capsys, "--apply")
    first = _refresh_jobs(env, tenant)[0]
    _mark_dead(env, first[0])

    dry = _enqueue(capsys)
    skipped = _enqueue(capsys, "--apply")
    retried = _enqueue(capsys, "--apply", "--retry-dead")

    assert dry["skipped"] == {"dead_refresh_exists": 1}
    assert dry["eligible"] == 0
    assert skipped["enqueued"] == 0
    assert skipped["skipped"] == {"dead_refresh_exists": 1}
    assert retried["enqueued"] == 1
    jobs = _refresh_jobs(env, tenant)
    assert len(jobs) == 2
    assert jobs[0][2] == "DEAD"
    new_job = jobs[1]
    assert new_job[2] == "PENDING"
    # A retry gets a fresh uuid4 key: the DEAD job already holds the derived uuid5 key.
    assert new_job[4] != first[4]
    assert uuid.UUID(str(new_job[4])).version == 4
    assert new_job[3] == SOURCE_PIPELINE_FINGERPRINT


def test_an_extraction_that_is_not_ready_and_an_incomplete_embedding_are_skipped(
    cli_env: Engine,
    env: Env,
    owner_dsn: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    no_embedding = _add_document(env, tenant, BODY_A, title="Sin vectores")
    _legacy(env, no_embedding, _version_of(no_embedding))
    no_extraction = _add_document(env, tenant, BODY_B, title="Sin extraccion")
    _legacy(env, no_extraction, _version_of(no_extraction))
    source_embedding = _generation_of(env, _version_of(no_embedding))
    source_extraction = _generation_of(env, _version_of(no_extraction))
    _owner_exec(
        owner_dsn,
        [
            (
                "UPDATE generation_embedding_status SET state = 'FAILED', completed_at = NULL "
                "WHERE index_generation_id = %s",
                (source_embedding,),
            ),
            (
                "UPDATE extractions SET status = 'FAILED' WHERE index_generation_id = %s",
                (source_extraction,),
            ),
        ],
    )

    counts = _enqueue(capsys, "--apply")

    assert counts["enqueued"] == 0
    assert counts["skipped"] == {"extraction_not_ready": 1, "no_complete_embedding": 1}


# -- tenant, limit and waves -------------------------------------------------------------


def test_tenant_id_restricts_the_run_and_the_other_tenant_is_untouched(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant_a = f"tenant-a-{uuid4().hex[:8]}"
    tenant_b = f"tenant-b-{uuid4().hex[:8]}"
    for body in (BODY_A, BODY_B):
        doc = _add_document(env, tenant_a, body)
        _legacy(env, doc, _version_of(doc))
    doc_b = _add_document(env, tenant_b, BODY_A)
    _legacy(env, doc_b, _version_of(doc_b))
    b_before = _snapshot(env, tenant_b)

    counts = _enqueue(capsys, "--apply", "--tenant-id", tenant_a)

    assert counts["enqueued"] == 2
    assert len(_refresh_jobs(env, tenant_a)) == 2
    assert _snapshot(env, tenant_b) == b_before
    assert _refresh_jobs(env, tenant_b) == []
    # One audit row for the tenant of the wave, with counts only.
    audit = _audit_rows(env, tenant_a)
    assert len(audit) == 1
    assert audit[0][0] == "system:reconcile"
    assert audit[0][1:4] == ("REFRESH_LEXICAL_ENQUEUED", "SUCCESS", None)
    assert audit[0][4] is None
    assert json.loads(audit[0][5]) == {"enqueued": 2, "retry_dead": False}

    later = _enqueue(capsys, "--apply")

    assert later["enqueued"] == 1
    assert len(_refresh_jobs(env, tenant_b)) == 1
    assert json.loads(_audit_rows(env, tenant_b)[0][5]) == {"enqueued": 1, "retry_dead": False}


def test_limit_and_page_size_bound_each_run_and_a_later_run_takes_the_rest(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    for index in range(5):
        doc = _add_document(env, tenant, BODY_A, title=f"Expediente {index}")
        _legacy(env, doc, _version_of(doc))

    code, first, _, _ = _run(capsys, "enqueue", "--apply", "--limit", "3", "--page-size", "2")

    assert code == 0
    assert first["limit"] == 3
    assert first["limit_reached"] is True
    assert first["counts"]["eligible"] == 3
    assert first["counts"]["enqueued"] == 3
    assert first["counts"]["waves"] == 2
    assert first["counts"]["scanned"] == 3
    assert len(_refresh_jobs(env, tenant)) == 3

    code, second, _, _ = _run(capsys, "enqueue", "--apply", "--limit", "10", "--page-size", "2")

    assert code == 0
    assert second["limit_reached"] is False
    assert second["counts"]["enqueued"] == 2
    assert second["counts"]["skipped"] == {"active_job_exists": 3}
    assert second["counts"]["waves"] == 3
    assert len(_refresh_jobs(env, tenant)) == 5


# -- status, privacy, end to end ----------------------------------------------------------


def test_status_counts_current_stale_and_refresh_job_states(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    current_doc = _add_document(env, tenant, BODY_A)
    _stage_current(env, current_doc, _version_of(current_doc))
    for body in (BODY_A, BODY_B):
        doc = _add_document(env, tenant, body)
        _legacy(env, doc, _version_of(doc))
    assert _status(capsys)["active_generations"] == {"current": 1, "stale": 2, "total": 3}
    _enqueue(capsys, "--apply")
    jobs = _refresh_jobs(env, tenant)
    _mark_dead(env, jobs[0][0])

    report = _status(capsys)

    assert report["command"] == "status"
    assert report["active_generations"] == {"current": 1, "stale": 2, "total": 3}
    assert report["refresh_jobs"]["pending"] >= 1
    assert report["refresh_jobs"]["dead"] >= 1
    assert set(report["refresh_jobs"]) == {"pending", "leased", "retry_wait", "dead"}


def test_output_and_logs_carry_no_title_content_or_identifier(
    cli_env: Engine, env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A, title=TITLE_SECRET)
    version = _version_of(doc)
    _legacy(env, doc, version)
    generation = str(_generation_of(env, version))

    captured: list[str] = []
    for argv in (["enqueue"], ["enqueue", "--apply"], ["status"]):
        code, _, out, err = _run(capsys, *argv)
        assert code == 0
        captured.extend((out, err))

    blob = "\n".join(captured)
    for forbidden in (
        TITLE_SECRET,
        CONTENT_PHRASE,
        tenant,
        str(doc.document_id),
        str(version),
        generation,
        "GP-2026-0142",
    ):
        assert forbidden not in blob, "the report or the progress log leaked an identifier"


def test_end_to_end_stale_version_is_refreshed_by_the_worker_then_current_and_quiet(
    cli_env: Engine,
    env: Env,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _legacy(env, doc, version)
    source = _generation_of(env, version)
    assert _status(capsys)["active_generations"] == {"current": 0, "stale": 1, "total": 1}

    counts = _enqueue(capsys, "--apply")
    assert counts["enqueued"] == 1
    assert _status(capsys)["refresh_jobs"]["pending"] == 1

    # The real worker handler: claim the refresh, copy, publish with the source as the guard.
    assert _run_once(env.queue, _handler(env)) is True

    new = _generation_of(env, version)
    assert new != source
    assert env.generation(new)[0] == "READY"
    assert env.scalar(
        "SELECT lexical_fingerprint FROM index_generations WHERE id = :g", {"g": new}
    ) == _current_fp(env)
    report = _status(capsys)
    assert report["active_generations"] == {"current": 1, "stale": 0, "total": 1}
    assert report["refresh_jobs"]["pending"] == 0
    assert report["refresh_jobs"]["dead"] == 0

    quiet = _enqueue(capsys, "--apply")
    assert quiet["scanned"] == 0
    assert quiet["enqueued"] == 0
    assert quiet["skipped"] == {}
    assert len(_refresh_jobs(env, tenant)) == 1
    assert env.version(version)[0] == "READY"


def test_the_identifier_pattern_setting_of_the_cli_decides_what_is_stale(
    cli_env: Engine,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Generations built with the default patterns are current for a process with the same setting.

    A process with another ``DKMS_IDENTIFIER_PATTERNS`` sees them as stale (ADR-014 risk R4: the
    API and the worker must share the setting, and so must the operator's CLI).
    """
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    _stage_current(env, doc, _version_of(doc))
    assert _status(capsys)["active_generations"] == {"current": 1, "stale": 0, "total": 1}

    monkeypatch.setenv("DKMS_IDENTIFIER_PATTERNS", "PERMIT_CASE")
    report = _status(capsys)
    assert report["active_generations"] == {"current": 0, "stale": 1, "total": 1}
    monkeypatch.delenv("DKMS_IDENTIFIER_PATTERNS")

    assert compute_lexical_fingerprint(env.settings) != compute_lexical_fingerprint(
        Settings(_env_file=None, identifier_patterns="PERMIT_CASE")
    )


# -- the guarded insert (the classification is bypassed on purpose) -----------------------------


def test_the_guarded_insert_refuses_a_version_that_became_active_after_the_classification(
    cli_env: Engine,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A race: the classification reads a version as eligible, then another job arrives. The
    INSERT repeats the predicates and the one-active index, so no second job is written."""
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _legacy(env, doc, version)
    env.add_job(doc, version, kind="REINDEX_VERSION")
    monkeypatch.setattr(backfill, "skip_reason", lambda **_: None)

    counts = _enqueue(capsys, "--apply")

    assert counts["eligible"] == 1
    assert counts["enqueued"] == 0
    assert counts["skipped"] == {"insert_conflict": 1}
    assert _refresh_jobs(env, tenant) == []
    assert _audit_rows(env, tenant) == []


def test_on_conflict_absorbs_a_run_key_that_already_exists_and_writes_no_duplicate(
    cli_env: Engine,
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A DEAD job already holds the deterministic run key. Without --retry-dead the version is
    skipped by the classification; with the classification bypassed, the unique run-key index
    absorbs the insert (ON CONFLICT DO NOTHING) and no second job is written."""
    tenant = f"tenant-{uuid4().hex[:10]}"
    doc = _add_document(env, tenant, BODY_A)
    version = _version_of(doc)
    _legacy(env, doc, version)
    _enqueue(capsys, "--apply")
    first = _refresh_jobs(env, tenant)[0]
    _mark_dead(env, first[0])
    monkeypatch.setattr(backfill, "skip_reason", lambda **_: None)

    counts = _enqueue(capsys, "--apply")

    assert counts["enqueued"] == 0
    assert counts["skipped"] == {"insert_conflict": 1}
    assert [row[0] for row in _refresh_jobs(env, tenant)] == [first[0]]
