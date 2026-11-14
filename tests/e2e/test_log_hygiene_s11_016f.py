"""S11-016f: no fixture content reaches the API or worker logs, the audit rows or the job rows.

One real run drives the API and the worker as OS processes (the same fixtures as the other E2E
tests). It uploads a document with a distinctive title, filename, description, metadata and
external reference, and a body with a distinctive chunk text; uploads a neighbour and relates the
two; PATCHes; reindexes; runs two keyword searches, one with a distinctive query text; and drives
these error paths:

- a MIME type the API rejects (UPLOAD_REJECTED),
- a body that is not UTF-8 (rejected by the API's own validation),
- a title with a NUL byte, which the database refuses (the path of S11-016c, F-01),
- a worker crash: the worker is paused after extraction and killed with SIGKILL, its lease is
  expired, and a second worker finishes the job (two worker starts, attempts = 2),
- a failing SQL statement that carries the PostgreSQL control value.

Streams scanned HERE (inside the test container): every log file of every API and worker start
(``tmp_path/logs``), every column of ``audit_events``, ``processing_jobs`` and
``upload_operations``, and the error columns of ``document_versions``.

Streams scanned on the HOST by ``scripts/ci-e2e.sh`` (``log_hygiene.py scan``): the PostgreSQL
server log and the other Compose logs (``compose.log``), and the pytest output of each run. Those
exist only outside this container.

Not scanned by ``make test-e2e``: the gateway (not in the E2E topology), the S3 emulator state,
Docker and host logs, and any production log sink. The title, the chunk text, the query and
the reference are legitimately stored in the database (``documents``, ``chunks``,
``chunk_identifiers``), so they are not scanned there.

Each scan has a positive control: the path control must be in the API log, and the scanner must
find a planted value in every searched form.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from dkms.telemetry.logging import JsonFormatter, RedactingFilter
from e2e.client import ApiClient, idempotency_key
from e2e.db import E2EDatabase
from e2e.log_hygiene import CONTROL_PATH, FORBIDDEN, PG_CONTROL, leaked_names, occurrences
from e2e.runner import ApiProcess, WorkerProcess, wait_for

INDEX_TIMEOUT_SECONDS = 90.0
FORBIDDEN_TITLE = FORBIDDEN["title"]
PLAIN_UTF8_TEXT = (
    f"{FORBIDDEN['chunk']}. Permit dossier for the fence setback and the parcel survey.\n"
).encode()
NON_UTF8_TEXT = b"zqkv-chunk-7731 \xff\xfe broken body\n"
ALICE_METADATA = {
    "title": FORBIDDEN_TITLE,
    "description": FORBIDDEN["description"],
    "doc_type": "PROCESS_GUIDE",
    "language": "es",
    "visibility": "PRIVATE",
    "metadata": {"department": FORBIDDEN["metadata"]},
    "references": [{"ref_type": "PROCESS_DEFINITION", "ref_id": FORBIDDEN["reference"]}],
}
LONG_TOKEN_TITLE = f"{FORBIDDEN['long_token']} {FORBIDDEN_TITLE}"


def _ready(client: ApiClient, document_id: str, version_id: str, diagnostic: Any) -> None:
    wait_for(
        lambda: client.version_index_status(document_id, version_id) == "READY",
        description=f"version {version_id} to reach READY",
        timeout=INDEX_TIMEOUT_SECONDS,
        diagnostic=diagnostic,
    )


def _jobs_of(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return db.read(
        "SELECT id, kind, status, attempts, last_error_code, last_error_detail "
        "FROM processing_jobs WHERE document_version_id = :v ORDER BY created_at, id",
        {"v": version_id},
    )


def _log_texts(log_dir: Path) -> dict[str, str]:
    return {
        path.name: path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(log_dir.glob("*.log"))
    }


def _rows_text(rows: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(row, default=str, sort_keys=True) for row in rows)


def _force_postgres_error(db: E2EDatabase) -> None:
    """A failing statement whose literal is the PostgreSQL control (the server log keeps it)."""
    statement = text(f"SELECT CAST('{PG_CONTROL}' AS integer)")
    engine = db.engine("admin")
    try:
        with pytest.raises(DBAPIError), engine.connect() as conn:
            conn.execute(statement)
    finally:
        engine.dispose()


def _crash_a_worker_mid_job(
    db: E2EDatabase,
    client: ApiClient,
    make_worker: Callable[..., WorkerProcess],
    tmp_path: Path,
) -> tuple[str, str]:
    """Upload, pause a worker after extraction, SIGKILL it, expire its lease, then recover."""
    gate = tmp_path / "s11016f-crash.gate"
    paused = make_worker(pause_step="after_extraction", pause_file=gate)
    upload = client.upload(
        file_bytes=PLAIN_UTF8_TEXT,
        filename="zqkv-crash-7731.txt",
        metadata=ALICE_METADATA,
        key=idempotency_key("s11016f-crash"),
    )
    assert upload.status_code == 202, upload.text
    document_id, version_id = str(upload.json()["document_id"]), str(upload.json()["version_id"])
    job_id = str(upload.json()["job_id"])
    reached = gate.with_name(gate.name + ".reached")
    wait_for(
        reached.exists,
        description="the worker to reach the after_extraction seam",
        timeout=INDEX_TIMEOUT_SECONDS,
        diagnostic=paused.diagnostic,
    )
    assert paused.kill() == -9
    assert db.expire_lease(UUID(job_id)) == 1
    recovered = make_worker()
    _ready(client, document_id, version_id, recovered.diagnostic)
    return document_id, version_id


def test_run_leaves_no_fixture_content_in_logs_audit_or_job_rows(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    worker: WorkerProcess,
    make_worker: Callable[..., WorkerProcess],
    client_for: Callable[[str], ApiClient],
    e2e_log_dir: Path,
    tmp_path: Path,
) -> None:
    alice = client_for("alice")

    # Upload with every marker kind, then wait for the shared worker to index it.
    upload = alice.upload(
        file_bytes=PLAIN_UTF8_TEXT,
        filename=FORBIDDEN["filename"],
        metadata=ALICE_METADATA,
        key=idempotency_key("s11016f-main"),
    )
    assert upload.status_code == 202, upload.text
    doc, version = str(upload.json()["document_id"]), str(upload.json()["version_id"])
    _ready(alice, doc, version, worker.diagnostic)

    # A neighbour document and a relation from the first one to it.
    neighbour = alice.upload(
        file_bytes=b"Vecino de la prueba.\n",
        filename="zqkv-neighbour-7731.txt",
        metadata={"title": LONG_TOKEN_TITLE, "language": "es", "visibility": "PRIVATE"},
        key=idempotency_key("s11016f-neighbour"),
    )
    assert neighbour.status_code == 202, neighbour.text
    relation = alice.request(
        "POST",
        f"/v1/documents/{doc}/relations",
        json={
            "target_document_id": str(neighbour.json()["document_id"]),
            "relation_type": "RELATED",
        },
    )
    assert relation.status_code == 201, relation.text

    # PATCH with If-Match, then a reindex of the first version (a job the worker runs).
    revision = alice.request("GET", f"/v1/documents/{doc}").json()["row_revision"]
    patched = alice.request(
        "PATCH",
        f"/v1/documents/{doc}",
        json={"valid_from": "2026-01-01"},
        headers={"If-Match": f'"{revision}"'},
    )
    assert patched.status_code == 200, patched.text
    reindex = alice.request("POST", f"/v1/documents/{doc}/versions/{version}/reindex", json={})
    assert reindex.status_code == 202, reindex.text
    reindex_job = str(reindex.json()["job_id"])
    wait_for(
        lambda: any(
            str(row["id"]) == reindex_job and row["status"] == "SUCCEEDED"
            for row in _jobs_of(e2e_db, version)
        ),
        description="the reindex job to succeed",
        timeout=INDEX_TIMEOUT_SECONDS,
        diagnostic=worker.diagnostic,
    )

    # Two keyword searches: one that hits, one whose query text is the forbidden query.
    hit = alice.search("permit", mode="keyword")
    assert hit.status_code == 200 and len(hit.json()["results"]) == 1, hit.text
    miss = alice.search(FORBIDDEN["query"], mode="keyword")
    assert miss.status_code == 200, miss.text

    # Forced API error paths: a rejected MIME type, a non-UTF-8 body, a NUL byte in the title.
    rejected = alice.upload(
        file_bytes=PLAIN_UTF8_TEXT,
        filename="zqkv-rejected-7731.pdf",
        metadata=ALICE_METADATA,
        key=idempotency_key("s11016f-rejected"),
        content_type="text/plain",
    )
    assert rejected.status_code in (415, 422), rejected.text
    broken = alice.upload(
        file_bytes=NON_UTF8_TEXT,
        filename="zqkv-broken-7731.txt",
        metadata=ALICE_METADATA,
        key=idempotency_key("s11016f-broken"),
    )
    assert broken.status_code == 422, broken.text
    nul_title = alice.request(
        "POST",
        "/v1/documents",
        data={"metadata": json.dumps({**ALICE_METADATA, "title": "zqkv\u0000title-7731"})},
        files={"file": ("zqkv-nul-7731.txt", PLAIN_UTF8_TEXT, "text/plain")},
        headers={"Idempotency-Key": idempotency_key("s11016f-nul")},
    )
    assert nul_title.status_code in (422, 500), nul_title.status_code

    # The shared worker stops cleanly, then the crash path runs on its own worker processes.
    assert worker.terminate() == 0, worker.diagnostic()
    _crash_a_worker_mid_job(e2e_db, alice, make_worker, tmp_path)
    _force_postgres_error(e2e_db)

    # A 404 whose path is the path control. The API access log must show it (positive control).
    control = alice.request("GET", f"/{CONTROL_PATH}")
    assert control.status_code == 404

    # The streams: every log file of every process start, and the rows the spec names.
    logs = _log_texts(e2e_log_dir)
    api_logs = [body for name, body in logs.items() if name.startswith("api")]
    worker_logs = [body for name, body in logs.items() if name.startswith("worker")]
    assert api_logs and len(worker_logs) >= 3, sorted(logs)
    assert any(CONTROL_PATH in body for body in api_logs), "the path control is missing"
    audit = e2e_db.read("SELECT * FROM audit_events ORDER BY occurred_at")
    jobs = e2e_db.read("SELECT * FROM processing_jobs ORDER BY created_at, id")
    uploads = e2e_db.read("SELECT * FROM upload_operations ORDER BY created_at, id")
    errors = e2e_db.read("SELECT id, error_code, error_summary FROM document_versions")
    assert audit and jobs and uploads, "a stream is empty, so the scan would prove nothing"
    assert any(row["attempts"] == 2 for row in jobs), "the crashed job was not reclaimed"

    scanned = {
        **{f"log:{name}": body for name, body in logs.items()},
        "audit_events (all columns)": _rows_text(audit),
        "processing_jobs (all columns)": _rows_text(jobs),
        "upload_operations (all columns)": _rows_text(uploads),
        "document_versions (error columns)": _rows_text(errors),
    }
    leaks = {name: leaked_names(body) for name, body in scanned.items() if leaked_names(body)}
    assert leaks == {}, f"fixture content reached an E2E stream: {leaks}"


# ---------------------------------------------------------------------------- positive controls


def test_the_scanner_finds_each_value_in_every_searched_form() -> None:
    for name, value in FORBIDDEN.items():
        forms = [value, value.upper(), quote(value, safe=""), value.replace(" ", "+")]
        for form in forms:
            assert name in leaked_names(f"a {form} b"), (name, form)
    assert leaked_names("only identifiers 0ae3 and the word permit") == []
    assert occurrences(f"x {PG_CONTROL} y", PG_CONTROL) == 1


def test_the_dkms_filter_keeps_lower_case_values_and_masks_the_mixed_case_token() -> None:
    """Why the forbidden values are lower case: a leak of those would survive the filter."""
    formatter = JsonFormatter()
    filt = RedactingFilter()
    for name in ("title", "chunk", "query"):
        record = logging.LogRecord(
            "dkms.test", logging.INFO, __file__, 1, "event %s", (FORBIDDEN[name],), None
        )
        filt.filter(record)
        assert leaked_names(formatter.format(record)) == [name], name
    token = logging.LogRecord(
        "dkms.test", logging.INFO, __file__, 1, "event %s", (FORBIDDEN["long_token"],), None
    )
    filt.filter(token)
    line = formatter.format(token)
    assert FORBIDDEN["long_token"] not in line
    assert "REDACTED_TOKEN" in line
    # A raw sink (PostgreSQL, nginx) has no filter: the same token is found there.
    assert leaked_names(f"raw {FORBIDDEN['long_token']}") == ["long_token"]
