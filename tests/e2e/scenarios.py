"""Shared helpers for the recovery and concurrency scenarios (MVP-030d).

Everything here is synchronisation-free glue: HTTP calls, SQL reads, deterministic waits on DB
state or seam marker files, and the end-of-scenario invariants. No helper sleeps for ordering.

``check_integrity`` is the common ending of every scenario:

- the original of every uploaded version downloads byte-identical (SHA-256 re-verified);
- no duplicate version, no duplicate membership, and the expected job count per version;
- no partial index is exposed: for every version with an active generation, that generation is
  READY, its chunk rows, the chunk listing and ``chunk_count`` agree, the extraction view and every
  chunk of the listing belong to it, and explicit search returns only chunks of that listing; for
  a version without an active generation nothing is exposed at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from e2e.client import ApiClient
from e2e.db import E2EDatabase
from e2e.runner import ManagedProcess, WorkerProcess, tail, wait_for
from e2e.world import list_all

PROCESSING_TIMEOUT_SECONDS = 120.0
FILENAME = "recovery.txt"


@dataclass(frozen=True)
class Upload:
    """One uploaded version: IDs from the 202 response, the exact bytes and its marker token."""

    document_id: str
    version_id: str
    job_id: str
    body: bytes
    marker: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()


def make_body(marker: str) -> bytes:
    """A small UTF-8 text with a unique marker token and a few paragraphs."""
    paragraphs = [
        f"Recovery scenario document, marker {marker}.",
        "Bring the signed application and two site plans to the counter.",
        "Setback rules apply to every residential extension in the zoning district.",
        f"The review of marker {marker} is complete when the inspector signs the form.",
    ]
    return ("\n\n".join(paragraphs) + "\n").encode()


def post_document(
    client: ApiClient, body: bytes, *, key: str, title: str = "Recovery doc"
) -> httpx.Response:
    return client.upload(
        file_bytes=body,
        filename=FILENAME,
        metadata={"title": title, "language": "en", "visibility": "PRIVATE"},
        key=key,
    )


def post_version(
    client: ApiClient, document_id: str, body: bytes, *, expected: str, key: str
) -> httpx.Response:
    return client.request(
        "POST",
        f"/v1/documents/{document_id}/versions",
        data={"metadata": json.dumps({"expected_current_version_id": expected})},
        files={"file": (FILENAME, body, "text/plain")},
        headers={"Idempotency-Key": key},
    )


def as_upload(response: httpx.Response, body: bytes, marker: str) -> Upload:
    assert response.status_code == 202, response.text
    data = response.json()
    return Upload(
        document_id=str(data["document_id"]),
        version_id=str(data["version_id"]),
        job_id=str(data["job_id"]),
        body=body,
        marker=marker,
    )


def upload_document(client: ApiClient, marker: str, *, key: str) -> Upload:
    body = make_body(marker)
    return as_upload(post_document(client, body, key=key), body, marker)


def upload_version(client: ApiClient, previous: Upload, marker: str, *, key: str) -> Upload:
    body = make_body(marker)
    response = post_version(
        client, previous.document_id, body, expected=previous.version_id, key=key
    )
    return as_upload(response, body, marker)


def search(
    client: ApiClient,
    query: str,
    *,
    mode: str = "keyword",
    version_ids: list[str] | None = None,
    limit: int = 10,
) -> httpx.Response:
    body: dict[str, Any] = {"query": query, "mode": mode, "limit": limit}
    if version_ids is not None:
        body["version_scope"] = "explicit"
        body["filters"] = {"version_ids": version_ids}
    return client.request("POST", "/v1/knowledge/search", json=body)


def hits(response: httpx.Response) -> list[dict[str, Any]]:
    assert response.status_code == 200, response.text
    results: list[dict[str, Any]] = response.json()["results"]
    return results


def chunk_items(client: ApiClient, document_id: str, version_id: str) -> list[dict[str, Any]]:
    return list_all(client, f"/v1/documents/{document_id}/versions/{version_id}/chunks")


# -- SQL reads ---------------------------------------------------------------------------------


def _norm(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """UUID values as strings, so rows compare equal to the IDs the API returns."""
    return [{k: (str(v) if isinstance(v, uuid.UUID) else v) for k, v in r.items()} for r in rows]


def job_rows(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return _norm(
        db.read(
            "SELECT id, kind, status, step, attempts, claim_generation, lease_owner, "
            "last_error_code FROM processing_jobs WHERE document_version_id = :v "
            "ORDER BY created_at, id",
            {"v": version_id},
        )
    )


def generation_rows(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return _norm(
        db.read(
            "SELECT id, status, claim_generation, chunk_count, job_id FROM index_generations "
            "WHERE document_version_id = :v ORDER BY created_at, id",
            {"v": version_id},
        )
    )


def version_row(db: E2EDatabase, version_id: str) -> dict[str, Any]:
    rows = _norm(
        db.read(
            "SELECT index_status, active_index_generation_id, version_number "
            "FROM document_versions WHERE id = :v",
            {"v": version_id},
        )
    )
    assert len(rows) == 1, "version row missing"
    return rows[0]


def document_row(db: E2EDatabase, document_id: str) -> dict[str, Any]:
    rows = _norm(
        db.read(
            "SELECT current_version_id, search_version_id, row_revision FROM documents "
            "WHERE id = :d",
            {"d": document_id},
        )
    )
    assert len(rows) == 1, "document row missing"
    return rows[0]


def count(db: E2EDatabase, statement: str, **params: Any) -> int:
    return int(next(iter(db.read(statement, params)[0].values())))


def ready_generations(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return [g for g in generation_rows(db, version_id) if g["status"] == "READY"]


# -- waits (deterministic: DB state, HTTP state or seam markers; never a fixed sleep) ----------


class Gate:
    """A pause-seam gate file with its ``.reached`` marker (ADR 013)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.reached_path = path.with_name(path.name + ".reached")

    def release(self) -> None:
        self.path.touch()

    def wait_reached(
        self,
        description: str,
        *,
        process: ManagedProcess,
        diagnostic: Callable[[], str] | None = None,
    ) -> None:
        wait_for(
            self.reached_path.exists,
            description=description,
            timeout=PROCESSING_TIMEOUT_SECONDS,
            diagnostic=diagnostic or process.diagnostic,
            abort=lambda: None if process.is_running else f"{process.name} exited",
        )


def wait_version_ready(
    client: ApiClient, upload: Upload, diagnostic: Callable[[], str] | None = None
) -> None:
    wait_for(
        lambda: client.version_index_status(upload.document_id, upload.version_id) == "READY",
        description=f"version {upload.version_id} to reach READY",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=diagnostic,
    )


def wait_job_status(
    db: E2EDatabase,
    job_id: str,
    status: str,
    diagnostic: Callable[[], str] | None = None,
) -> dict[str, Any]:
    def reached() -> dict[str, Any] | None:
        rows = db.read(
            "SELECT id, status, attempts, claim_generation, step FROM processing_jobs "
            "WHERE id = :j",
            {"j": job_id},
        )
        return rows[0] if rows and rows[0]["status"] == status else None

    return wait_for(
        reached,
        description=f"job {job_id} to be {status}",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=diagnostic,
    )


def wait_log(process: WorkerProcess, needle: str) -> None:
    def seen() -> bool:
        return needle in process.log_path.read_text(encoding="utf-8", errors="replace").lower()

    wait_for(
        seen,
        description=f"{process.name} to log {needle!r}",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=lambda: tail(process.log_path),
        abort=lambda: None if process.is_running else f"{process.name} exited",
    )


def stop_process(process: ManagedProcess) -> None:
    """SIGSTOP: the process is frozen (no heartbeat, no seam poll) until :func:`resume_process`."""
    assert process.pid is not None
    os.kill(process.pid, signal.SIGSTOP)


def resume_process(process: ManagedProcess) -> None:
    assert process.pid is not None
    os.kill(process.pid, signal.SIGCONT)


# -- invariants --------------------------------------------------------------------------------


def verify_originals(client: ApiClient, uploads: Iterable[Upload]) -> None:
    """Every uploaded version downloads byte-identical; the SHA-256 is recomputed here."""
    for upload in uploads:
        response = client.download(upload.document_id, upload.version_id)
        assert response.status_code == 200, f"{upload.version_id}: {response.status_code}"
        assert hashlib.sha256(response.content).hexdigest() == upload.sha256, upload.version_id
        assert response.content == upload.body, upload.version_id


def assert_nothing_exposed(client: ApiClient, upload: Upload, *, mode: str = "keyword") -> None:
    """A version without an active generation shows no chunks, extraction or search hits."""
    chunks = client.request(
        "GET", f"/v1/documents/{upload.document_id}/versions/{upload.version_id}/chunks"
    )
    assert chunks.status_code == 409, chunks.text  # INDEX_NOT_READY (documented)
    assert chunks.json()["code"] == "INDEX_NOT_READY", chunks.text
    extraction = client.request(
        "GET", f"/v1/documents/{upload.document_id}/versions/{upload.version_id}/extraction"
    )
    assert extraction.status_code == 409, extraction.text
    assert extraction.json()["code"] == "INDEX_NOT_READY", extraction.text
    default = hits(search(client, upload.marker, mode=mode))
    assert [h for h in default if h["version_id"] == upload.version_id] == []
    explicit = hits(search(client, upload.marker, mode=mode, version_ids=[upload.version_id]))
    assert explicit == []


def assert_version_consistent(db: E2EDatabase, client: ApiClient, upload: Upload) -> str | None:
    """One version: nothing partial is exposed. Returns the active generation ID, or None."""
    version = version_row(db, upload.version_id)
    active = version["active_index_generation_id"]
    if active is None:
        assert_nothing_exposed(client, upload)
        return None
    active_id = str(active)
    generation = db.read(
        "SELECT status, chunk_count FROM index_generations WHERE id = :g", {"g": active_id}
    )[0]
    assert generation["status"] == "READY", generation
    rows = count(db, "SELECT count(*) FROM chunks WHERE index_generation_id = :g", g=active_id)
    items = chunk_items(client, upload.document_id, upload.version_id)
    assert rows == generation["chunk_count"] == len(items) > 0, (rows, generation, len(items))
    assert {str(item["generation_id"]) for item in items} == {active_id}
    extraction = client.request(
        "GET", f"/v1/documents/{upload.document_id}/versions/{upload.version_id}/extraction"
    )
    assert extraction.status_code == 200, extraction.text
    assert str(extraction.json()["generation_id"]) == active_id
    listed = {str(item["id"]) for item in items}
    found = hits(search(client, upload.marker, version_ids=[upload.version_id]))
    assert found, "explicit search must find the READY version"
    assert {str(h["chunk_id"]) for h in found} <= listed
    return active_id


def assert_no_duplicates(
    db: E2EDatabase,
    uploads: Iterable[Upload],
    *,
    jobs_per_version: dict[str, int] | None = None,
) -> None:
    """Version, job and membership rows are exactly the expected ones (counts, not existence)."""
    uploads = list(uploads)
    by_document: dict[str, list[Upload]] = {}
    for upload in uploads:
        by_document.setdefault(upload.document_id, []).append(upload)
    for document_id, items in by_document.items():
        assert count(db, "SELECT count(*) FROM documents WHERE id = :d", d=document_id) == 1
        versions = count(
            db, "SELECT count(*) FROM document_versions WHERE document_id = :d", d=document_id
        )
        assert versions == len(items), (document_id, versions, len(items))
        numbers = db.read(
            "SELECT version_number FROM document_versions WHERE document_id = :d",
            {"d": document_id},
        )
        assert len({row["version_number"] for row in numbers}) == len(numbers)
        rows = db.read(
            "SELECT count(*) AS total, count(DISTINCT collection_id) AS distinct_collections "
            "FROM collection_documents WHERE document_id = :d",
            {"d": document_id},
        )[0]
        assert rows["total"] == rows["distinct_collections"], rows
    for upload in uploads:
        expected = (jobs_per_version or {}).get(upload.version_id, 1)
        total = count(
            db,
            "SELECT count(*) FROM processing_jobs WHERE document_version_id = :v",
            v=upload.version_id,
        )
        assert total == expected, (upload.version_id, total, expected)
        active_jobs = count(
            db,
            "SELECT count(*) FROM processing_jobs WHERE document_version_id = :v "
            "AND status IN ('PENDING','LEASED','RETRY_WAIT')",
            v=upload.version_id,
        )
        assert active_jobs <= 1


def check_integrity(
    db: E2EDatabase,
    client: ApiClient,
    uploads: Iterable[Upload],
    *,
    jobs_per_version: dict[str, int] | None = None,
) -> dict[str, str | None]:
    """The end-of-scenario checks. Returns ``version_id -> active generation id``."""
    uploads = list(uploads)
    verify_originals(client, uploads)
    assert_no_duplicates(db, uploads, jobs_per_version=jobs_per_version)
    return {u.version_id: assert_version_consistent(db, client, u) for u in uploads}
