"""Recovery and concurrency scenarios with real API and worker processes (MVP-030d).

Each test has its own database, API and workers (function-scoped fixtures). Synchronisation is
deterministic only: pause-seam gate files and ``.reached`` markers (ADR 013), DB state polled with
``wait_for``, ``expire_lease`` for lease expiry, ``SIGSTOP``/``SIGCONT`` to freeze a worker, and
``threading.Barrier`` for concurrent HTTP calls. There are no sleeps for ordering.

Scenarios: 1 kill during extraction (two pause points), 2 kill after staging, 3 stale publication,
4 response lost after commit, 5 concurrent appends, 6 attach vs archive, 7 v1/v2 completion
inversion, 8 reindex while searching. Scenario 9 (SIGTERM then resume) is already covered by
``test_acceptance_1_1.py::test_5b_worker_sigterm_mid_processing_then_restart_finishes``.

Every test ends with ``check_integrity`` (originals re-hashed by download, no duplicate rows, no
partial index exposed).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from e2e.client import ApiClient, idempotency_key
from e2e.db import E2EDatabase, audit_rows
from e2e.runner import ApiProcess, WorkerProcess, tail, wait_for
from e2e.scenarios import (
    PROCESSING_TIMEOUT_SECONDS,
    Gate,
    Upload,
    assert_nothing_exposed,
    check_integrity,
    chunk_items,
    count,
    document_row,
    generation_rows,
    hits,
    job_rows,
    make_body,
    post_document,
    post_version,
    ready_generations,
    resume_process,
    search,
    stop_process,
    upload_document,
    upload_version,
    verify_originals,
    version_row,
    wait_job_status,
    wait_log,
    wait_version_ready,
)

MakeWorker = Callable[..., WorkerProcess]
ClientFor = Callable[[str], ApiClient]


def _diag(db: E2EDatabase, upload: Upload, *processes: Any) -> Callable[[], str]:
    def build() -> str:
        parts = [f"jobs: {job_rows(db, upload.version_id)}"]
        parts.extend(tail(p.log_path) for p in processes)
        return "\n".join(parts)

    return build


def _gate(tmp_path: Path, name: str) -> Gate:
    return Gate(tmp_path / f"{name}.gate")


# -- 1. kill the worker during extraction ------------------------------------------------------


@pytest.mark.parametrize("point", ["before_parse", "after_extraction"])
def test_kill_worker_during_extraction_is_reclaimed_without_partial_index(
    point: str,
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
    tmp_path: Path,
) -> None:
    """SIGKILL at ``before_parse`` / ``after_extraction``: nothing is staged or exposed; after
    lease expiry a fresh worker reclaims (attempts 2) and publishes exactly one generation."""
    alice = client_for("alice")
    gate = _gate(tmp_path, point)
    victim = make_worker(pause_step=point, pause_file=gate.path)
    up = upload_document(alice, "killextract", key=idempotency_key(f"kill-{point}"))
    gate.wait_reached(f"{point} seam", process=victim, diagnostic=_diag(e2e_db, up, victim))

    job = job_rows(e2e_db, up.version_id)[0]
    assert (job["status"], job["attempts"], job["claim_generation"]) == ("LEASED", 1, 1), job
    assert generation_rows(e2e_db, up.version_id) == []  # nothing staged at these two points
    assert_nothing_exposed(alice, up)

    assert victim.kill() == -9
    assert_nothing_exposed(alice, up)
    assert e2e_db.expire_lease(job["id"]) == 1

    survivor = make_worker()
    wait_version_ready(alice, up, _diag(e2e_db, up, survivor))

    jobs = job_rows(e2e_db, up.version_id)
    assert [(j["status"], j["attempts"], j["claim_generation"]) for j in jobs] == [
        ("SUCCEEDED", 2, 2)
    ], jobs
    generations = generation_rows(e2e_db, up.version_id)
    ready = [g for g in generations if g["status"] == "READY"]
    assert len(ready) == 1, generations
    assert version_row(e2e_db, up.version_id)["active_index_generation_id"] == ready[0]["id"]
    for other in generations:
        if other["id"] != ready[0]["id"]:  # anything left by the dead attempt is not active
            assert other["status"] != "READY"
    active = check_integrity(e2e_db, alice, [up])
    assert active[up.version_id] == str(ready[0]["id"])
    assert document_row(e2e_db, up.document_id)["search_version_id"] == up.version_id
    assert [h["version_id"] for h in hits(search(alice, up.marker))] == [up.version_id]
    assert survivor.terminate() == 0, survivor.diagnostic()


# -- 2. kill the worker after staging ----------------------------------------------------------


def test_kill_worker_after_staging_keeps_previous_version_searchable_then_publishes(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
    tmp_path: Path,
) -> None:
    """v1 READY, v2 staged (before_publish) and the worker SIGKILLed: v1 stays searchable with
    its full chunk set, the staged v2 generation is never visible; a new worker publishes v2."""
    alice = client_for("alice")
    first = make_worker()
    v1 = upload_document(alice, "stagedoldmark", key=idempotency_key("staged-v1"))
    wait_version_ready(alice, v1, _diag(e2e_db, v1, first))
    assert first.terminate() == 0, first.diagnostic()
    v1_chunks = {str(c["id"]) for c in chunk_items(alice, v1.document_id, v1.version_id)}
    assert v1_chunks

    gate = _gate(tmp_path, "staged")
    victim = make_worker(pause_step="before_publish", pause_file=gate.path)
    v2 = upload_version(alice, v1, "stagednewmark", key=idempotency_key("staged-v2"))
    gate.wait_reached("before_publish seam", process=victim, diagnostic=_diag(e2e_db, v2, victim))

    # v2 is fully staged (BUILDING generation with chunk rows) but invisible.
    staged = [g for g in generation_rows(e2e_db, v2.version_id) if g["status"] == "BUILDING"]
    assert len(staged) == 1, generation_rows(e2e_db, v2.version_id)
    staged_id = str(staged[0]["id"])
    assert count(e2e_db, "SELECT count(*) FROM chunks WHERE index_generation_id = :g", g=staged_id)

    def previous_still_served() -> None:
        found = hits(search(alice, v1.marker))
        assert {str(h["chunk_id"]) for h in found} <= v1_chunks and found
        assert {h["version_id"] for h in found} == {v1.version_id}
        assert hits(search(alice, v2.marker)) == []
        assert {
            str(c["id"]) for c in chunk_items(alice, v1.document_id, v1.version_id)
        } == v1_chunks
        assert document_row(e2e_db, v1.document_id)["search_version_id"] == v1.version_id
        assert_nothing_exposed(alice, v2)

    previous_still_served()
    assert victim.kill() == -9
    previous_still_served()
    job = job_rows(e2e_db, v2.version_id)[0]
    assert e2e_db.expire_lease(job["id"]) == 1

    survivor = make_worker()
    wait_version_ready(alice, v2, _diag(e2e_db, v2, survivor))

    assert [(j["status"], j["attempts"]) for j in job_rows(e2e_db, v2.version_id)] == [
        ("SUCCEEDED", 2)
    ]
    ready = ready_generations(e2e_db, v2.version_id)
    assert len(ready) == 1 and str(ready[0]["id"]) != staged_id, ready  # fresh generation
    assert document_row(e2e_db, v1.document_id)["search_version_id"] == v2.version_id
    assert [h["version_id"] for h in hits(search(alice, v2.marker))] == [v2.version_id]
    assert hits(search(alice, v1.marker)) == []  # default scope serves v2 only
    historical = hits(search(alice, v1.marker, version_ids=[v1.version_id]))
    assert {str(h["chunk_id"]) for h in historical} <= v1_chunks and historical
    check_integrity(e2e_db, alice, [v1, v2])
    assert survivor.terminate() == 0, survivor.diagnostic()


# -- 3. stale publication is rejected ----------------------------------------------------------


def test_stale_publication_is_rejected(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
    tmp_path: Path,
) -> None:
    """Worker A is frozen (SIGSTOP) at before_publish. The lease is expired, worker B reclaims
    (claim_generation 2) and publishes. A gets its gate released and is resumed: its late
    publication is fenced out.

    Ordering assumption: the seam checks the gate file before ``should_stop``, so a resumed A
    always proceeds to publish even if its heartbeat has already noticed the lost lease. The gate
    is created before SIGCONT. A's heartbeat cannot extend an expired lease (SQL guard), and A is
    frozen while it is expired, so B's claim cannot race a heartbeat.
    """
    alice = client_for("alice")
    gate = _gate(tmp_path, "stale")
    worker_a = make_worker(pause_step="before_publish", pause_file=gate.path)
    up = upload_document(alice, "stalepublish", key=idempotency_key("stale"))
    gate.wait_reached(
        "before_publish seam", process=worker_a, diagnostic=_diag(e2e_db, up, worker_a)
    )
    job = job_rows(e2e_db, up.version_id)[0]
    assert (job["status"], job["claim_generation"]) == ("LEASED", 1)
    stale_gen = [g for g in generation_rows(e2e_db, up.version_id) if g["claim_generation"] == 1]
    assert len(stale_gen) == 1 and stale_gen[0]["status"] == "BUILDING"
    assert_nothing_exposed(alice, up)

    stop_process(worker_a)
    assert e2e_db.expire_lease(job["id"]) == 1
    worker_b = make_worker()
    wait_version_ready(alice, up, _diag(e2e_db, up, worker_b, worker_a))

    jobs = job_rows(e2e_db, up.version_id)
    assert [(j["status"], j["attempts"], j["claim_generation"]) for j in jobs] == [
        ("SUCCEEDED", 2, 2)
    ], jobs
    ready = ready_generations(e2e_db, up.version_id)
    assert len(ready) == 1 and ready[0]["claim_generation"] == 2, ready

    def pointers() -> dict[str, Any]:
        return {
            "version": version_row(e2e_db, up.version_id),
            "document": document_row(e2e_db, up.document_id),
            "job": [(j["status"], j["attempts"], j["claim_generation"]) for j in jobs],
            "ready": [str(g["id"]) for g in ready_generations(e2e_db, up.version_id)],
        }

    before = pointers()
    published_audits = [
        r for r in audit_rows(e2e_db) if r["action"] == "INDEX_PUBLISHED" and r["document_id"]
    ]
    assert len(published_audits) == 1

    gate.release()
    resume_process(worker_a)
    wait_log(worker_a, "lease lost")  # A reached publication or its failure write and was fenced
    log_a = worker_a.log_path.read_text(encoding="utf-8", errors="replace")
    assert "succeeded (published)" not in log_a, log_a
    assert worker_a.is_running, worker_a.diagnostic()  # A keeps running cleanly (not abandoned)

    assert pointers() == before  # nothing moved
    now = generation_rows(e2e_db, up.version_id)
    stale_now = [g for g in now if g["claim_generation"] == 1]
    assert [g["status"] for g in stale_now] != ["READY"], now
    assert len(ready_generations(e2e_db, up.version_id)) == 1
    assert (
        count(
            e2e_db,
            "SELECT count(*) FROM audit_events "
            "WHERE action = 'INDEX_PUBLISHED' AND document_id = :d",
            d=up.document_id,
        )
        == 1
    )
    check_integrity(e2e_db, alice, [up])
    assert worker_a.terminate() == 0, worker_a.diagnostic()
    assert worker_b.terminate() == 0, worker_b.diagnostic()


# -- 4. response lost after commit -------------------------------------------------------------


def test_response_lost_after_commit_replays_same_ids(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
) -> None:
    """The write committed but the client never used the response (variant 1: discarded;
    variant 2: the API is SIGKILLed right after the response and restarted). Replaying the same
    key returns the same IDs with ``Idempotent-Replayed``; no second row set. Same key with other
    bytes is IDEMPOTENCY_KEY_REUSED (409)."""
    alice = client_for("alice")
    body = make_body("lostresponse")

    # Variant 1: the response is discarded; the IDs are read from the database instead.
    key_doc = idempotency_key("lost-doc")
    post_document(alice, body, key=key_doc)  # response intentionally ignored
    rows = e2e_db.read("SELECT id FROM documents")
    assert len(rows) == 1
    version = e2e_db.read(
        "SELECT id FROM document_versions WHERE document_id = :d", {"d": rows[0]["id"]}
    )
    job = e2e_db.read("SELECT id FROM processing_jobs")
    replay = post_document(alice, body, key=key_doc)
    assert replay.status_code == 202, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert (replay.json()["document_id"], replay.json()["version_id"], replay.json()["job_id"]) == (
        str(rows[0]["id"]),
        str(version[0]["id"]),
        str(job[0]["id"]),
    )
    v1 = Upload(
        document_id=str(rows[0]["id"]),
        version_id=str(version[0]["id"]),
        job_id=str(job[0]["id"]),
        body=body,
        marker="lostresponse",
    )

    # Same key, changed bytes.
    changed = post_document(alice, make_body("lostresponse-changed"), key=key_doc)
    assert changed.status_code == 409 and changed.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert count(e2e_db, "SELECT count(*) FROM documents") == 1
    assert count(e2e_db, "SELECT count(*) FROM processing_jobs") == 1

    # Variant 2 (version append): the API process dies right after the 202.
    key_ver = idempotency_key("lost-ver")
    body2 = make_body("lostresponsetwo")
    first = post_version(alice, v1.document_id, body2, expected=v1.version_id, key=key_ver)
    assert first.status_code == 202, first.text
    assert "Idempotent-Replayed" not in first.headers
    assert api.kill() == -9
    api.restart()
    alice2 = client_for("alice")  # new client: the API restarted on a new port
    replay2 = post_version(alice2, v1.document_id, body2, expected=v1.version_id, key=key_ver)
    assert replay2.status_code == 202, replay2.text
    assert replay2.headers.get("Idempotent-Replayed") == "true"
    for field in ("document_id", "version_id", "job_id", "version_number"):
        assert replay2.json()[field] == first.json()[field], field
    v2 = Upload(
        document_id=v1.document_id,
        version_id=str(first.json()["version_id"]),
        job_id=str(first.json()["job_id"]),
        body=body2,
        marker="lostresponsetwo",
    )
    assert count(e2e_db, "SELECT count(*) FROM document_versions") == 2
    assert count(e2e_db, "SELECT count(*) FROM processing_jobs") == 2

    other = post_version(
        alice2, v1.document_id, make_body("lostchanged"), expected=v1.version_id, key=key_ver
    )
    assert other.status_code == 409 and other.json()["code"] == "IDEMPOTENCY_KEY_REUSED", other.text
    assert count(e2e_db, "SELECT count(*) FROM document_versions") == 2

    # Variant 2 for document creation too: kill the API right after a fresh create, replay.
    key_doc2 = idempotency_key("lost-doc-kill")
    body3 = make_body("lostkilldoc")
    created = post_document(alice2, body3, key=key_doc2, title="Killed after commit")
    assert created.status_code == 202, created.text
    assert api.kill() == -9
    api.restart()
    alice3 = client_for("alice")
    replay3 = post_document(alice3, body3, key=key_doc2, title="Killed after commit")
    assert replay3.status_code == 202 and replay3.headers.get("Idempotent-Replayed") == "true"
    assert replay3.json()["document_id"] == created.json()["document_id"]
    assert replay3.json()["version_id"] == created.json()["version_id"]
    assert replay3.json()["job_id"] == created.json()["job_id"]
    d3 = Upload(
        document_id=str(created.json()["document_id"]),
        version_id=str(created.json()["version_id"]),
        job_id=str(created.json()["job_id"]),
        body=body3,
        marker="lostkilldoc",
    )
    assert count(e2e_db, "SELECT count(*) FROM documents") == 2

    worker = make_worker()
    for up in (v1, v2, d3):
        wait_version_ready(alice3, up, _diag(e2e_db, up, worker))
    check_integrity(e2e_db, alice3, [v1, v2, d3])
    assert document_row(e2e_db, v1.document_id)["search_version_id"] == v2.version_id
    assert worker.terminate() == 0, worker.diagnostic()


# -- 5. concurrent appends with the same expected pointer --------------------------------------


def test_concurrent_appends_same_expected_pointer_yield_one_winner(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
) -> None:
    """Two threads append with the same ``expected_current_version_id`` and different keys:
    exactly one 202 and one 409 VERSION_CONFLICT, one new version row. Repeated 5 times."""
    alice = client_for("alice")
    uploads: list[Upload] = []
    winners: dict[str, str] = {}
    for round_number in range(5):
        base = upload_document(
            alice, f"appendbase{round_number}", key=idempotency_key(f"append-base-{round_number}")
        )
        uploads.append(base)
        barrier = threading.Barrier(2)
        results: dict[int, Any] = {}
        errors: list[BaseException] = []

        def contender(
            index: int,
            base: Upload = base,
            barrier: threading.Barrier = barrier,
            results: dict[int, Any] = results,
            errors: list[BaseException] = errors,
            round_number: int = round_number,
        ) -> None:
            client = ApiClient(api.base_url, "alice")
            try:
                body = make_body(f"appendcontender{round_number}x{index}")
                barrier.wait(timeout=30)
                response = post_version(
                    client,
                    base.document_id,
                    body,
                    expected=base.version_id,
                    key=idempotency_key(f"append-{round_number}-{index}"),
                )
                results[index] = (response, body)
            except BaseException as exc:  # reported in the main thread
                errors.append(exc)
            finally:
                client.close()

        threads = [threading.Thread(target=contender, args=(i,)) for i in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not errors, errors
        statuses = sorted(r.status_code for r, _ in results.values())
        assert statuses == [202, 409], [(r.status_code, r.text) for r, _ in results.values()]
        winner_index = next(i for i, (r, _) in results.items() if r.status_code == 202)
        loser_response = results[1 - winner_index][0]
        assert loser_response.json()["code"] == "VERSION_CONFLICT", loser_response.text
        winner_response, winner_body = results[winner_index]
        assert (
            count(
                e2e_db,
                "SELECT count(*) FROM document_versions WHERE document_id = :d",
                d=base.document_id,
            )
            == 2
        )
        assert document_row(e2e_db, base.document_id)["current_version_id"] == str(
            winner_response.json()["version_id"]
        )
        winner = Upload(
            document_id=base.document_id,
            version_id=str(winner_response.json()["version_id"]),
            job_id=str(winner_response.json()["job_id"]),
            body=winner_body,
            marker=f"appendcontender{round_number}x{winner_index}",
        )
        uploads.append(winner)
        winners[base.document_id] = winner.version_id

    worker = make_worker()
    for up in uploads:
        wait_version_ready(alice, up, _diag(e2e_db, up, worker))
    check_integrity(e2e_db, alice, uploads)
    for document_id, winner_version in winners.items():
        assert document_row(e2e_db, document_id)["search_version_id"] == winner_version
    assert worker.terminate() == 0, worker.diagnostic()


# -- 6. attach vs archive ----------------------------------------------------------------------


def test_concurrent_attach_vs_archive_has_only_consistent_outcomes(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    worker: WorkerProcess,
    client_for: ClientFor,
) -> None:
    """Attach and archive race on a fresh collection (5 rounds). Allowed outcomes only:
    attach 201 then archive 204, or archive 204 then attach 409 COLLECTION_ARCHIVED. The
    membership row exists exactly when the attach returned 201; the document, its versions,
    chunks and extractions are untouched."""
    alice = client_for("alice")
    up = upload_document(alice, "attacharchive", key=idempotency_key("attach-archive"))
    wait_version_ready(alice, up, _diag(e2e_db, up, worker))
    snapshot_sql = (
        "SELECT (SELECT count(*) FROM documents) AS documents, "
        "(SELECT count(*) FROM document_versions) AS versions, "
        "(SELECT count(*) FROM chunks) AS chunks, "
        "(SELECT count(*) FROM extractions) AS extractions, "
        "(SELECT count(*) FROM index_generations) AS generations, "
        "(SELECT count(*) FROM processing_jobs) AS jobs, "
        "(SELECT active_index_generation_id FROM document_versions LIMIT 1) AS active"
    )
    before = e2e_db.read(snapshot_sql)
    outcomes: set[tuple[int, int]] = set()
    for round_number in range(5):
        created = alice.request("POST", "/v1/collections", json={"name": f"Race {round_number}"})
        assert created.status_code == 201, created.text
        collection_id = str(created.json()["id"])
        current = alice.request("GET", f"/v1/collections/{collection_id}")
        etag = current.headers["ETag"]
        barrier = threading.Barrier(2)
        results: dict[str, Any] = {}
        errors: list[BaseException] = []

        def attach(
            collection_id: str = collection_id,
            barrier: threading.Barrier = barrier,
            results: dict[str, Any] = results,
            errors: list[BaseException] = errors,
        ) -> None:
            client = ApiClient(api.base_url, "alice")
            try:
                barrier.wait(timeout=30)
                results["attach"] = client.request(
                    "POST",
                    f"/v1/collections/{collection_id}/documents",
                    json={"document_id": up.document_id},
                )
            except BaseException as exc:
                errors.append(exc)
            finally:
                client.close()

        def archive(
            collection_id: str = collection_id,
            etag: str = etag,
            barrier: threading.Barrier = barrier,
            results: dict[str, Any] = results,
            errors: list[BaseException] = errors,
        ) -> None:
            client = ApiClient(api.base_url, "alice")
            try:
                barrier.wait(timeout=30)
                results["archive"] = client.request(
                    "DELETE", f"/v1/collections/{collection_id}", headers={"If-Match": etag}
                )
            except BaseException as exc:
                errors.append(exc)
            finally:
                client.close()

        threads = [threading.Thread(target=attach), threading.Thread(target=archive)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not errors, errors
        attach_response, archive_response = results["attach"], results["archive"]
        detail = (
            attach_response.status_code,
            attach_response.text,
            archive_response.status_code,
            archive_response.text,
        )
        assert attach_response.status_code < 500 and archive_response.status_code < 500, detail
        assert archive_response.status_code == 204, detail
        members = count(
            e2e_db,
            "SELECT count(*) FROM collection_documents WHERE collection_id = :c",
            c=collection_id,
        )
        if attach_response.status_code == 201:
            assert members == 1, detail
        else:
            assert attach_response.status_code == 409, detail
            assert attach_response.json()["code"] == "COLLECTION_ARCHIVED", detail
            assert members == 0, detail
        outcomes.add((attach_response.status_code, archive_response.status_code))
        lifecycle = e2e_db.read(
            "SELECT lifecycle_status FROM collections WHERE id = :c", {"c": collection_id}
        )
        assert lifecycle == [{"lifecycle_status": "ARCHIVED"}]
        # An archived collection takes no new members, whatever the interleaving was.
        late = alice.request(
            "POST",
            f"/v1/collections/{collection_id}/documents",
            json={"document_id": up.document_id},
        )
        assert late.status_code in (409, 200), late.text  # 200: the member is already attached
        assert e2e_db.read(snapshot_sql) == before
    assert outcomes <= {(201, 204), (409, 204)}, outcomes
    check_integrity(e2e_db, alice, [up])


# -- 7. v1/v2 completion inversion -------------------------------------------------------------


def test_version_completion_inversion_never_regresses_search_pointer(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
    tmp_path: Path,
) -> None:
    """Worker A holds v1 at before_publish. v2 is uploaded and published by worker B. When A is
    released, v1 publishes after v2: the search pointer stays v2, default search returns v2
    only, v1 remains retrievable explicitly with its READY active generation."""
    alice = client_for("alice")
    gate = _gate(tmp_path, "inversion")
    worker_a = make_worker(pause_step="before_publish", pause_file=gate.path)
    v1 = upload_document(alice, "inversionone", key=idempotency_key("inv-v1"))
    gate.wait_reached(
        "v1 before_publish seam", process=worker_a, diagnostic=_diag(e2e_db, v1, worker_a)
    )
    assert [j["status"] for j in job_rows(e2e_db, v1.version_id)] == ["LEASED"]

    v2 = upload_version(alice, v1, "inversiontwo", key=idempotency_key("inv-v2"))
    worker_b = make_worker()
    wait_version_ready(alice, v2, _diag(e2e_db, v2, worker_b, worker_a))
    assert document_row(e2e_db, v1.document_id)["search_version_id"] == v2.version_id
    assert version_row(e2e_db, v1.version_id)["active_index_generation_id"] is None
    assert_nothing_exposed(alice, v1)

    gate.release()
    wait_job_status(e2e_db, v1.job_id, "SUCCEEDED", _diag(e2e_db, v1, worker_a))
    document = document_row(e2e_db, v1.document_id)
    assert document["search_version_id"] == v2.version_id  # never regressed
    assert document["current_version_id"] == v2.version_id
    assert [h["version_id"] for h in hits(search(alice, v2.marker))] == [v2.version_id]
    assert hits(search(alice, v1.marker)) == []  # default scope: v2 content only
    explicit = hits(search(alice, v1.marker, version_ids=[v1.version_id]))
    assert {h["version_id"] for h in explicit} == {v1.version_id}
    v1_row = version_row(e2e_db, v1.version_id)
    assert v1_row["active_index_generation_id"] is not None
    # Documented rule (publication_service): a late publication of an older version makes its
    # generation readable and the version SUPERSEDED; the generation itself is READY.
    assert v1_row["index_status"] == "SUPERSEDED"
    assert [g["status"] for g in generation_rows(e2e_db, v1.version_id)] == ["READY"]
    assert version_row(e2e_db, v2.version_id)["index_status"] == "READY"
    check_integrity(e2e_db, alice, [v1, v2])
    assert worker_a.terminate() == 0 and worker_b.terminate() == 0


# -- 8. reindex while searching ----------------------------------------------------------------


def test_reindex_while_searching_never_exposes_partial_results(
    e2e_db: E2EDatabase,
    api: ApiProcess,
    make_worker: MakeWorker,
    client_for: ClientFor,
    tmp_path: Path,
) -> None:
    """A reindex job is held at before_publish while a thread searches in a loop (keyword,
    semantic, hybrid). Every response is the full previous result set; after publication every
    response is the full new one. A second reindex meanwhile is 409 REINDEX_ALREADY_RUNNING and
    no binary version is created."""
    alice = client_for("alice")
    first = make_worker()
    up = upload_document(alice, "reindexmark", key=idempotency_key("reindex"))
    wait_version_ready(alice, up, _diag(e2e_db, up, first))
    assert first.terminate() == 0
    old_gen = str(version_row(e2e_db, up.version_id)["active_index_generation_id"])
    modes = ("keyword", "semantic", "hybrid")

    def chunk_ids(mode: str, client: ApiClient) -> frozenset[str]:
        found = hits(search(client, up.marker, mode=mode, limit=50))
        return frozenset(str(h["chunk_id"]) for h in found)

    baseline = {mode: chunk_ids(mode, alice) for mode in modes}
    old_listing = frozenset(str(c["id"]) for c in chunk_items(alice, up.document_id, up.version_id))
    assert all(baseline[m] for m in modes), baseline
    assert baseline["keyword"] == old_listing
    keys_before = e2e_db.read(
        "SELECT object_key, sha256 FROM document_versions WHERE document_id = :d",
        {"d": up.document_id},
    )

    gate = _gate(tmp_path, "reindex")
    paused = make_worker(pause_step="before_publish", pause_file=gate.path)
    requested = alice.request(
        "POST", f"/v1/documents/{up.document_id}/versions/{up.version_id}/reindex", json={}
    )
    assert requested.status_code == 202, requested.text
    reindex_job = str(requested.json()["job_id"])
    gate.wait_reached("reindex before_publish seam", process=paused)

    observations: list[tuple[str, frozenset[str], int]] = []
    errors: list[BaseException] = []
    stop = threading.Event()
    lock = threading.Lock()

    def searcher() -> None:
        client = ApiClient(api.base_url, "alice")
        try:
            while not stop.is_set():
                for mode in modes:
                    found = hits(search(client, up.marker, mode=mode, limit=50))
                    listing = chunk_items(client, up.document_id, up.version_id)
                    with lock:
                        observations.append(
                            (mode, frozenset(str(h["chunk_id"]) for h in found), len(listing))
                        )
        except BaseException as exc:
            errors.append(exc)
        finally:
            client.close()

    def observed() -> int:
        with lock:
            return len(observations)

    thread = threading.Thread(target=searcher)
    thread.start()
    try:
        wait_for(
            lambda: observed() >= 9 or errors,
            description="searches during the held reindex",
            timeout=PROCESSING_TIMEOUT_SECONDS,
        )
        assert not errors, errors
        with lock:
            during = list(observations)
        assert all(ids == baseline[mode] and n == len(old_listing) for mode, ids, n in during)

        # A second reindex while the first is active.
        second = alice.request(
            "POST", f"/v1/documents/{up.document_id}/versions/{up.version_id}/reindex", json={}
        )
        assert second.status_code == 409, second.text
        assert second.json()["code"] == "REINDEX_ALREADY_RUNNING"
        assert version_row(e2e_db, up.version_id)["active_index_generation_id"] == old_gen

        mark = observed()
        gate.release()
        wait_job_status(e2e_db, reindex_job, "SUCCEEDED", _diag(e2e_db, up, paused))
        wait_for(
            lambda: observed() >= mark + 9 or errors,
            description="searches after publication",
            timeout=PROCESSING_TIMEOUT_SECONDS,
        )
    finally:
        stop.set()
        thread.join(timeout=60)
    assert not errors, errors

    new_gen = str(version_row(e2e_db, up.version_id)["active_index_generation_id"])
    assert new_gen != old_gen
    new_listing = frozenset(str(c["id"]) for c in chunk_items(alice, up.document_id, up.version_id))
    assert len(new_listing) == len(old_listing) and new_listing.isdisjoint(old_listing)
    final = {mode: chunk_ids(mode, alice) for mode in modes}
    assert final["keyword"] == new_listing
    for mode, ids, n in observations:  # each response is wholly old or wholly new, never mixed
        assert ids in (baseline[mode], final[mode]), (mode, ids)
        assert n == len(old_listing)
    assert any(ids == final[mode] for mode, ids, _ in observations)  # the swap was observed
    assert version_row(e2e_db, up.version_id)["index_status"] == "READY"
    assert [j["kind"] for j in job_rows(e2e_db, up.version_id)].count("REINDEX_VERSION") == 1
    assert (
        e2e_db.read(
            "SELECT object_key, sha256 FROM document_versions WHERE document_id = :d",
            {"d": up.document_id},
        )
        == keys_before
    )  # no new binary version
    check_integrity(e2e_db, alice, [up], jobs_per_version={up.version_id: 2})
    assert paused.terminate() == 0, paused.diagnostic()
    verify_originals(alice, [up])
