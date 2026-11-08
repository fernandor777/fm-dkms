"""Process-level smoke tests (MVP-030a): API and worker as real OS processes.

1. Happy path: Alice uploads one UTF-8 text document over HTTP, the worker indexes it, keyword
   search returns one cited hit for the right version, the original downloads byte-identical, and
   both processes stop cleanly.
2. Recovery: the worker is paused at ``after_extraction`` through the test seam, then SIGKILLed.
   The lease is expired in the database, a new worker without the seam claims the job, and the
   document reaches READY with one version, one READY generation and the original intact.

Every wait polls state with a deadline (HTTP processing view, job row, or a seam marker file).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from e2e.client import ApiClient, idempotency_key
from e2e.db import E2EDatabase
from e2e.runner import ApiProcess, WorkerProcess, tail, wait_for

PROCESSING_TIMEOUT_SECONDS = 90.0
DOC_TITLE = "Permit checklist"
DOC_FILENAME = "permit-checklist.txt"
DOC_TEXT = (
    b"Building permit checklist for residential extensions.\n\n"
    b"Bring the signed application and two site plans to the counter.\n"
)
QUERY = "permit"


def _metadata() -> dict[str, Any]:
    return {"title": DOC_TITLE, "language": "en", "visibility": "PRIVATE"}


def _upload(alice: ApiClient, label: str) -> tuple[str, str, str]:
    response = alice.upload(
        file_bytes=DOC_TEXT,
        filename=DOC_FILENAME,
        metadata=_metadata(),
        key=idempotency_key(label),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["index_status"] == "QUEUED"
    return str(body["document_id"]), str(body["version_id"]), str(body["job_id"])


def _job_rows(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return db.read(
        "SELECT id, status, step, attempts, claim_generation, lease_owner, last_error_code "
        "FROM processing_jobs WHERE document_version_id = :v ORDER BY created_at, id",
        {"v": version_id},
    )


def _generation_rows(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return db.read(
        "SELECT id, status FROM index_generations WHERE document_version_id = :v ORDER BY id",
        {"v": version_id},
    )


def _version_row(db: E2EDatabase, version_id: str) -> dict[str, Any]:
    rows = db.read(
        "SELECT index_status, active_index_generation_id FROM document_versions WHERE id = :v",
        {"v": version_id},
    )
    assert len(rows) == 1, "version row missing"
    return rows[0]


def _diagnostics(
    db: E2EDatabase, version_id: str, *processes: ApiProcess | WorkerProcess
) -> Callable[[], str]:
    def build() -> str:
        parts = [f"jobs: {_job_rows(db, version_id)}"]
        parts.extend(tail(process.log_path) for process in processes)
        return "\n".join(parts)

    return build


def _wait_version_ready(
    alice: ApiClient,
    document_id: str,
    version_id: str,
    diagnostic: Callable[[], str],
) -> None:
    def ready() -> bool:
        return alice.version_index_status(document_id, version_id) == "READY"

    wait_for(
        ready,
        description=f"version {version_id} to reach READY",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=diagnostic,
    )


def test_upload_index_search_and_download_round_trip(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    worker: WorkerProcess,
    client_for: Callable[[str], ApiClient],
) -> None:
    alice = client_for("alice")
    document_id, version_id, _job_id = _upload(alice, "smoke-happy")
    diagnostic = _diagnostics(e2e_db, version_id, api, worker)

    _wait_version_ready(alice, document_id, version_id, diagnostic)

    # Exactly one job for the version, succeeded on its first claim, and one READY generation.
    jobs = _job_rows(e2e_db, version_id)
    assert [(j["status"], j["attempts"]) for j in jobs] == [("SUCCEEDED", 1)], diagnostic()
    generations = _generation_rows(e2e_db, version_id)
    assert [g["status"] for g in generations] == ["READY"], diagnostic()
    version = _version_row(e2e_db, version_id)
    assert version["active_index_generation_id"] == generations[0]["id"]

    search = alice.search(QUERY, mode="keyword")
    assert search.status_code == 200, search.text
    results = search.json()["results"]
    assert len(results) == 1, results
    hit = results[0]
    assert hit["document_id"] == document_id
    assert hit["version_id"] == version_id
    assert hit["version_number"] == 1
    assert hit["title"] == DOC_TITLE
    assert hit["chunk_id"]
    assert hit["source"]["version_content_url"].endswith(f"/versions/{version_id}/content")

    download = alice.download(document_id, version_id)
    assert download.status_code == 200
    assert download.content == DOC_TEXT
    assert hashlib.sha256(download.content).hexdigest() == hashlib.sha256(DOC_TEXT).hexdigest()

    assert worker.terminate() == 0, worker.diagnostic()
    api.terminate_gracefully()


def test_worker_sigkill_while_paused_after_extraction_is_recovered(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: Callable[..., WorkerProcess],
    client_for: Callable[[str], ApiClient],
    tmp_path: Path,
) -> None:
    gate = tmp_path / "after-extraction.gate"
    paused = make_worker(pause_step="after_extraction", pause_file=gate)
    alice = client_for("alice")
    document_id, version_id, _job_id = _upload(alice, "smoke-recovery")
    diagnostic = _diagnostics(e2e_db, version_id, api, paused)

    reached = gate.with_name(gate.name + ".reached")
    wait_for(
        reached.exists,
        description="the worker to reach the after_extraction seam",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=diagnostic,
    )
    jobs = _job_rows(e2e_db, version_id)
    assert len(jobs) == 1, diagnostic()
    job = jobs[0]
    assert (job["status"], job["step"], job["attempts"]) == ("LEASED", "PARSE", 1), diagnostic()
    # Paused before generation rows exist, so the killed attempt left nothing behind.
    assert _generation_rows(e2e_db, version_id) == [], diagnostic()

    assert paused.kill() == -9
    assert e2e_db.expire_lease(job["id"]) == 1

    recovered = make_worker()
    _wait_version_ready(alice, document_id, version_id, _diagnostics(e2e_db, version_id, recovered))

    jobs = _job_rows(e2e_db, version_id)
    assert [(j["status"], j["attempts"]) for j in jobs] == [("SUCCEEDED", 2)], jobs
    generations = _generation_rows(e2e_db, version_id)
    ready = [g for g in generations if g["status"] == "READY"]
    assert len(ready) == 1, generations
    assert _version_row(e2e_db, version_id)["active_index_generation_id"] == ready[0]["id"]
    versions = e2e_db.read(
        "SELECT id FROM document_versions WHERE document_id = :d", {"d": document_id}
    )
    assert [str(v["id"]) for v in versions] == [version_id]

    search = alice.search(QUERY, mode="keyword")
    assert [r["version_id"] for r in search.json()["results"]] == [version_id]

    download = alice.download(document_id, version_id)
    assert download.content == DOC_TEXT

    assert recovered.terminate() == 0, recovered.diagnostic()
    api.terminate_gracefully()
