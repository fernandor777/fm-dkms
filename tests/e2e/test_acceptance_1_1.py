"""Product acceptance 1.1 over real HTTP with separate API and worker processes (MVP-030c).

Scope note, read before relying on the results. The e2e worker runs with
``DKMS_PARSER_BACKEND=text_only`` and ``DKMS_EMBEDDING_BACKEND=fake`` (set in ``e2e/runner.py``).
Therefore:

- Item 2's scanned English or Spanish PDF is NOT exercised here. ``text_only`` parses only
  ``text/plain`` and ``text/markdown`` (no OCR, no PDF, no DOCX), and the Docling backend is not
  used.
  That check belongs to MVP-031 (real parser and model quality). It is not faked here.
- Semantic and hybrid results come from a deterministic fake embedding. This module asserts their
  contract shape (``score_type``, 200, unique chunks) and their authorization scope only. It never
  asserts relevance or ranking quality.
- The three documents are different supported text-like files: an English UTF-8 TXT, a Markdown
  file with headings, and a Spanish UTF-8 TXT with accents. Each version carries unique marker
  tokens. No DOCX or PDF is included, because ``text_only`` cannot parse them.
- The Spanish accent check asserts only that an accented query finds the accented text, which the
  documented ``es -> spanish`` FTS configuration establishes. Unaccented matching is NOT asserted:
  neither ``docs/api.md`` nor ``docs/contracts.md`` promises accent folding, and no ``unaccent``
  step exists.

Flow. The tests share one module-scoped scenario and run in file order, the default pytest order:

1. Three uploads into one PRIVATE collection, each a separate request. Each 202 is durable before
   any worker exists: the processing view shows the version and job rows, and the API is restarted
   to prove that they survive a restart. The worker is not started until the checks pass.
2. The worker indexes all three. Keyword, semantic and hybrid search return cited results with
   provenance (document, version, page or section, locator). The Spanish accent query is checked.
3. A second collection attaches an existing document. Object keys, chunks, vectors, extractions and
   generations are unchanged. Search filters use OR across collections and AND with other filters.
4. Version 2 of one document: the pointer moves at once and v1 stays downloadable and searchable.
   While the v2 job is held at ``before_publish`` (ADR 013 seam), default search still returns v1.
   After publication it returns v2, and v1 remains reachable through explicit historical reads.
5. Resilience: a duplicate request with the same Idempotency-Key and body (one row set), and a
   worker SIGTERM during processing followed by a restart that finishes the job.
6. Bob, in the same tenant, sees none of Alice's content (a short set; the exhaustive matrix is in
   ``test_authz_matrix.py``).
7. Detaching a document from a collection and archiving a collection change no document, version,
   object key, generation, chunk or unfiltered search result.

Every test ends by downloading every original uploaded so far and comparing its SHA-256 with the
uploaded bytes.

Out of scope here (MVP-030d): SIGKILL, lease expiry and reclaim, stale publication, response lost
after commit, and v1/v2 completion inversion.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

import factories
from e2e.client import ApiClient, idempotency_key
from e2e.db import (
    E2EDatabase,
    create_e2e_database,
    drop_database,
    migrate,
    object_keys,
    seed_profiles,
)
from e2e.runner import (
    ApiProcess,
    ManagedProcess,
    ServiceConfig,
    WorkerProcess,
    service_environment,
    tail,
    wait_for,
)
from e2e.world import list_all

PROCESSING_TIMEOUT_SECONDS = 120.0
SHARED_TOKEN = "parcelsurvey"  # present in every indexed version of the three documents

COUNTS_SQL = """
SELECT
  (SELECT count(*) FROM chunks WHERE document_id = :d) AS chunks,
  (SELECT count(*) FROM chunk_embeddings ce
     JOIN chunks c ON c.tenant_id = ce.tenant_id AND c.id = ce.chunk_id
     WHERE c.document_id = :d) AS vectors,
  (SELECT count(*) FROM index_generations WHERE document_id = :d) AS generations,
  (SELECT count(*) FROM extractions WHERE document_id = :d) AS extractions,
  (SELECT count(*) FROM document_versions WHERE document_id = :d) AS versions,
  (SELECT count(*) FROM processing_jobs WHERE document_id = :d) AS jobs,
  (SELECT count(*) FROM collection_documents WHERE document_id = :d) AS memberships
"""


@dataclass(frozen=True)
class Source:
    """One uploaded file: its bytes, MIME type and the marker tokens that only it carries."""

    filename: str
    mime: str
    title: str
    language: str
    body: bytes
    marker: str


EN_V1 = Source(
    filename="permit-intake-en.txt",
    mime="text/plain",
    title="Permit intake checklist (English)",
    language="en",
    body=(
        b"Permit intake checklist for residential extensions.\n"
        b"Bring the signed application and the parcel survey to the counter.\n"
        b"Index marker mvp030cenv1 parcelsurvey.\n"
    ),
    marker="mvp030cenv1",
)
EN_V2 = Source(
    filename="permit-intake-en.txt",
    mime="text/plain",
    title="Permit intake checklist (English)",
    language="en",
    body=(b"Permit intake checklist, revision two.\nIndex marker mvp030cenv2 parcelsurvey.\n"),
    marker="mvp030cenv2",
)
MD = Source(
    filename="zoning-guide.md",
    mime="text/markdown",
    title="Zoning permit guide (Markdown)",
    language="en",
    body=(
        b"# Zoning Permit Guide\n\n"
        b"Introduction to the zoning permit guide.\n\n"
        b"## Setback Rules\n\n"
        b"Setback rule marker mvp030cmdsetback parcelsurvey.\n"
    ),
    marker="mvp030cmdsetback",
)
ES = Source(
    filename="guia-permisos-es.txt",
    mime="text/plain",
    title="Guía de permisos (Español)",
    language="es",
    body=(
        "Certificación de uso de suelo para cercas cerca de humedales.\n"
        "Marcador mvp030cespanol parcelsurvey.\n"
    ).encode(),
    marker="mvp030cespanol",
)
DUP = Source(
    filename="duplicate-check.txt",
    mime="text/plain",
    title="Duplicate request check",
    language="en",
    body=b"Duplicate request marker mvp030cduplicate.\n",
    marker="mvp030cduplicate",
)
RESTART = Source(
    filename="restart-check.txt",
    mime="text/plain",
    title="Worker restart check",
    language="en",
    body=b"Worker restart marker mvp030crestart.\n",
    marker="mvp030crestart",
)
PROCESS_GUIDE = "PROCESS_GUIDE"


@dataclass(frozen=True)
class Stored:
    """One uploaded version: its IDs and the source it was uploaded from."""

    document_id: str
    version_id: str
    job_id: str
    source: Source

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.source.body).hexdigest()


@dataclass
class Scenario:
    config: ServiceConfig
    db: E2EDatabase
    root: Path
    api: ApiProcess
    processes: list[ManagedProcess] = field(default_factory=list)
    worker: WorkerProcess | None = None
    collections: dict[str, str] = field(default_factory=dict)
    stored: dict[str, Stored] = field(default_factory=dict)
    _clients: dict[tuple[str, str], ApiClient] = field(default_factory=dict)

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    def client(self, persona: str) -> ApiClient:
        """One client per persona and API base URL (a restarted API has a new port)."""
        key = (persona, self.api.base_url)
        if key not in self._clients:
            self._clients[key] = ApiClient(self.api.base_url, persona)
        return self._clients[key]

    def close_clients(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()


# -- fixtures ----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def scenario(
    _db_env: Any,
    e2e_config: ServiceConfig,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Scenario]:
    """One database and one API process for the module. The worker is started by test 2."""
    db = create_e2e_database(_db_env.admin_dsn, _db_env.runtime_dsn)
    root = tmp_path_factory.mktemp("acceptance-1-1")
    state: Scenario | None = None
    try:
        migrate(db)
        seed_profiles(db, (factories.TENANT_A, factories.TENANT_B))
        env = service_environment(e2e_config, database_url=db.runtime_url)
        api = ApiProcess(env=env, log_dir=root / "logs")
        state = Scenario(config=e2e_config, db=db, root=root, api=api)
        state.processes.append(api)
        api.start_and_wait_ready()
        yield state
    finally:
        if state is not None:
            state.close_clients()
            for process in reversed(state.processes):
                process.close()
        drop_database(_db_env.admin_dsn, db.name)


# -- helpers -----------------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _job_rows(db: E2EDatabase, version_id: str) -> list[dict[str, Any]]:
    return db.read(
        "SELECT id, status, step, attempts, last_error_code FROM processing_jobs "
        "WHERE document_version_id = :v ORDER BY created_at, id",
        {"v": version_id},
    )


def _diagnostic(s: Scenario, version_id: str) -> Callable[[], str]:
    def build() -> str:
        parts = [f"jobs: {_job_rows(s.db, version_id)}", tail(s.api.log_path)]
        if s.worker is not None:
            parts.append(tail(s.worker.log_path))
        return "\n".join(parts)

    return build


def _worker_alive(s: Scenario) -> Callable[[], str | None]:
    return lambda: None if s.worker is not None and s.worker.is_running else "worker not running"


def _start_worker(s: Scenario, name: str, *, pause_step: str | None = None) -> WorkerProcess:
    gate = s.root / f"{name}.gate" if pause_step is not None else None
    env = service_environment(
        s.config, database_url=s.db.runtime_url, pause_step=pause_step, pause_file=gate
    )
    worker = WorkerProcess(name=name, env=env, log_dir=s.logs)
    s.processes.append(worker)
    worker.start_and_wait_started()
    s.worker = worker
    return worker


def _wait_version_ready(s: Scenario, stored: Stored) -> None:
    alice = s.client("alice")
    wait_for(
        lambda: alice.version_index_status(stored.document_id, stored.version_id) == "READY",
        description=f"version {stored.version_id} to reach READY",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=_diagnostic(s, stored.version_id),
        abort=_worker_alive(s),
    )


def _upload(
    client: ApiClient,
    source: Source,
    *,
    key: str,
    collection_ids: list[str] | None = None,
) -> httpx.Response:
    metadata: dict[str, Any] = {
        "title": source.title,
        "language": source.language,
        "doc_type": PROCESS_GUIDE,
        "visibility": "PRIVATE",
    }
    if collection_ids is not None:
        metadata["collection_ids"] = collection_ids
    return client.upload(
        file_bytes=source.body,
        filename=source.filename,
        metadata=metadata,
        key=key,
        content_type=source.mime,
    )


def _record(s: Scenario, label: str, response: httpx.Response, source: Source) -> Stored:
    assert response.status_code == 202, response.text
    body = response.json()
    stored = Stored(
        document_id=str(body["document_id"]),
        version_id=str(body["version_id"]),
        job_id=str(body["job_id"]),
        source=source,
    )
    s.stored[label] = stored
    return stored


def _upload_version(
    client: ApiClient, document_id: str, source: Source, *, expected: str, key: str
) -> httpx.Response:
    return client.request(
        "POST",
        f"/v1/documents/{document_id}/versions",
        data={"metadata": json.dumps({"expected_current_version_id": expected})},
        files={"file": (source.filename, source.body, source.mime)},
        headers={"Idempotency-Key": key},
    )


def _search(
    client: ApiClient,
    query: str,
    *,
    mode: str = "keyword",
    collection_ids: list[str] | None = None,
    document_types: list[str] | None = None,
    version_scope: str = "published",
    version_ids: list[str] | None = None,
    limit: int = 10,
) -> httpx.Response:
    body: dict[str, Any] = {
        "query": query,
        "mode": mode,
        "limit": limit,
        "version_scope": version_scope,
    }
    filters: dict[str, Any] = {}
    if collection_ids is not None:
        filters["collection_ids"] = collection_ids
    if document_types is not None:
        filters["document_types"] = document_types
    if version_ids is not None:
        filters["version_ids"] = version_ids
    if filters:
        body["filters"] = filters
    return client.request("POST", "/v1/knowledge/search", json=body)


def _hits(response: httpx.Response) -> list[dict[str, Any]]:
    assert response.status_code == 200, response.text
    results: list[dict[str, Any]] = response.json()["results"]
    return results


def _chunk_by_id(
    client: ApiClient, document_id: str, version_id: str, chunk_id: str
) -> dict[str, Any]:
    """The chunk with ``chunk_id`` from the active generation's chunk listing (offsets included)."""
    items = list_all(client, f"/v1/documents/{document_id}/versions/{version_id}/chunks")
    matches = [item for item in items if item["id"] == chunk_id]
    assert len(matches) == 1, (chunk_id, [item["id"] for item in items])
    return matches[0]


def _processing(client: ApiClient, document_id: str) -> dict[str, Any]:
    response = client.processing(document_id)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _document(client: ApiClient, document_id: str) -> dict[str, Any]:
    response = client.request("GET", f"/v1/documents/{document_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _problem_code(response: httpx.Response, status: int) -> str:
    assert response.status_code == status, (
        f"{status} expected: {response.status_code} {response.text}"
    )
    code: str = response.json()["code"]
    return code


def verify_originals(s: Scenario) -> None:
    """Every uploaded version downloads byte-identical to its uploaded bytes (SHA-256 too)."""
    alice = s.client("alice")
    for label, stored in s.stored.items():
        response = alice.download(stored.document_id, stored.version_id)
        assert response.status_code == 200, f"{label}: {response.status_code} {response.text}"
        assert _sha(response.content) == stored.sha256, label
        assert response.content == stored.source.body, label


def _counts(db: E2EDatabase, document_id: str) -> dict[str, int]:
    rows = db.read(COUNTS_SQL, {"d": document_id})
    return {key: int(value) for key, value in rows[0].items()}


# -- 1. durable 202 before any worker runs -----------------------------------------------------


def test_1_uploads_are_durable_before_any_worker_runs(scenario: Scenario) -> None:
    s = scenario
    assert s.worker is None, "no worker may run during test 1"
    alice = s.client("alice")

    created = alice.request("POST", "/v1/collections", json={"name": "Acceptance private A"})
    assert created.status_code == 201, created.text
    c1 = str(created.json()["id"])
    s.collections["c1"] = c1

    for label, source in (("en-v1", EN_V1), ("md", MD), ("es", ES)):
        response = _upload(alice, source, key=idempotency_key(f"acc-{label}"), collection_ids=[c1])
        stored = _record(s, label, response, source)
        assert response.json()["index_status"] == "QUEUED"
        assert response.json()["version_number"] == 1
        assert response.headers["location"] == f"/v1/documents/{stored.document_id}"

    for stored in (s.stored["en-v1"], s.stored["md"], s.stored["es"]):
        processing = _processing(alice, stored.document_id)
        assert processing["current_version_id"] == stored.version_id
        assert processing["search_version_id"] is None
        versions = processing["versions"]["items"]
        assert [(v["version_id"], v["index_status"]) for v in versions] == [
            (stored.version_id, "QUEUED")
        ], processing
        assert [(j["id"], j["status"]) for j in processing["jobs"]] == [
            (stored.job_id, "PENDING")
        ], processing
        document = _document(alice, stored.document_id)
        assert document["current_version_id"] == stored.version_id
        assert document["search_version_id"] is None
        assert _job_rows(s.db, stored.version_id)[0]["status"] == "PENDING"

    members = list_all(alice, f"/v1/collections/{c1}/documents")
    assert {m["id"] for m in members} == {
        s.stored[label].document_id for label in ("en-v1", "md", "es")
    }

    # Durability across a restart of the API process (still no worker).
    s.api.restart()
    s.close_clients()
    alice = s.client("alice")
    for stored in (s.stored["en-v1"], s.stored["md"], s.stored["es"]):
        processing = _processing(alice, stored.document_id)
        assert [j["status"] for j in processing["jobs"]] == ["PENDING"], processing
        assert processing["current_version_id"] == stored.version_id

    assert s.worker is None
    verify_originals(s)


# -- 2. indexing, citations, search modes ------------------------------------------------------


def test_2_worker_indexes_all_three_and_search_cites_provenance(scenario: Scenario) -> None:
    s = scenario
    alice = s.client("alice")
    _start_worker(s, "worker-1")
    for label in ("en-v1", "md", "es"):
        _wait_version_ready(s, s.stored[label])

    for label in ("en-v1", "md", "es"):
        stored = s.stored[label]
        jobs = _job_rows(s.db, stored.version_id)
        assert [(j["status"], j["attempts"]) for j in jobs] == [("SUCCEEDED", 1)], jobs
        generations = s.db.read(
            "SELECT status FROM index_generations WHERE document_version_id = :v",
            {"v": stored.version_id},
        )
        assert [g["status"] for g in generations] == ["READY"], generations

    # Keyword: one cited hit per marker, with real provenance.
    en = s.stored["en-v1"]
    hits = _hits(_search(alice, EN_V1.marker))
    assert len(hits) == 1, hits
    hit = hits[0]
    assert hit["document_id"] == en.document_id
    assert hit["version_id"] == en.version_id
    assert hit["version_number"] == 1
    assert hit["title"] == EN_V1.title
    assert hit["score_type"] == "keyword_rank"
    assert EN_V1.marker in hit["snippet"]
    assert hit["page_start"] is None and hit["page_end"] is None
    assert hit["section_path"] == []
    # contracts.md: the search locator carries block ordinals; character offsets are on the chunk.
    assert isinstance(hit["source_locator"]["block_ordinals"], list), hit["source_locator"]
    chunk = _chunk_by_id(alice, en.document_id, en.version_id, hit["chunk_id"])
    assert EN_V1.marker in chunk["content"]
    assert chunk["content"] == EN_V1.body.decode()[chunk["char_start"] : chunk["char_end"]]
    assert hit["source"]["version_content_url"] == (
        f"/v1/documents/{en.document_id}/versions/{en.version_id}/content"
    )
    assert hit["source"]["document_url"] == f"/v1/documents/{en.document_id}"

    md = s.stored["md"]
    md_hits = _hits(_search(alice, MD.marker))
    assert len(md_hits) == 1, md_hits
    assert md_hits[0]["document_id"] == md.document_id
    assert md_hits[0]["version_id"] == md.version_id
    assert md_hits[0]["section_path"] == ["Zoning Permit Guide", "Setback Rules"]
    assert md_hits[0]["page_start"] is None
    assert MD.marker in md_hits[0]["snippet"]

    # Spanish accent: the accented query finds the accented text (es -> spanish config).
    es = s.stored["es"]
    es_hits = _hits(_search(alice, "certificación"))
    assert [h["document_id"] for h in es_hits] == [es.document_id], es_hits
    assert ES.marker in es_hits[0]["snippet"]
    assert es_hits[0]["title"] == ES.title

    # All three documents share one token, so one query spans them with no duplicates.
    shared = _hits(_search(alice, SHARED_TOKEN, limit=10))
    assert {h["document_id"] for h in shared} == {
        s.stored[label].document_id for label in ("en-v1", "md", "es")
    }
    assert len({h["chunk_id"] for h in shared}) == len(shared)

    # Semantic and hybrid: contract shape and Alice's scope only (fake embeddings, no relevance).
    visible = {s.stored[label].document_id for label in ("en-v1", "md", "es")}
    for mode, score_type in (("semantic", "cosine_similarity"), ("hybrid", "rrf")):
        results = _hits(_search(alice, "permit checklist survey", mode=mode))
        assert results, mode
        assert {r["score_type"] for r in results} == {score_type}, mode
        assert {r["document_id"] for r in results} <= visible, mode
        assert len({r["chunk_id"] for r in results}) == len(results), mode
        for result in results:
            assert result["source"]["version_content_url"].endswith(
                f"/versions/{result['version_id']}/content"
            )

    assert s.worker is not None and s.worker.is_running
    verify_originals(s)


# -- 3. second collection, no copy, OR/AND filters ----------------------------------------------


def _chunk_ids_for(s: Scenario, document_id: str) -> list[str]:
    rows = s.db.read("SELECT id FROM chunks WHERE document_id = :d ORDER BY id", {"d": document_id})
    return [str(row["id"]) for row in rows]


def test_3_second_collection_attaches_without_copy_or_reindex(scenario: Scenario) -> None:
    s = scenario
    alice = s.client("alice")
    en = s.stored["en-v1"]
    c1 = s.collections["c1"]

    created = alice.request("POST", "/v1/collections", json={"name": "Acceptance second B"})
    assert created.status_code == 201, created.text
    c2 = str(created.json()["id"])
    s.collections["c2"] = c2

    keys_before = object_keys(s.db, en.document_id)
    counts_before = _counts(s.db, en.document_id)

    attach = alice.request(
        "POST", f"/v1/collections/{c2}/documents", json={"document_id": en.document_id}
    )
    assert attach.status_code == 201, attach.text
    assert attach.json()["created"] is True
    replay = alice.request(
        "POST", f"/v1/collections/{c2}/documents", json={"document_id": en.document_id}
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["created"] is False

    keys_after = object_keys(s.db, en.document_id)
    counts_after = _counts(s.db, en.document_id)
    assert keys_after == keys_before, "attach must not copy the original object"
    assert counts_after["memberships"] == counts_before["memberships"] + 1
    for name in ("chunks", "vectors", "generations", "extractions", "versions", "jobs"):
        assert counts_after[name] == counts_before[name], (name, counts_before, counts_after)

    # OR across the two collection IDs: the document appears once.
    both = _hits(_search(alice, EN_V1.marker, collection_ids=[c1, c2]))
    assert [h["document_id"] for h in both] == [en.document_id], both
    only_c2 = _hits(_search(alice, EN_V1.marker, collection_ids=[c2]))
    assert [h["document_id"] for h in only_c2] == [en.document_id]
    only_c1 = _hits(_search(alice, EN_V1.marker, collection_ids=[c1]))
    assert [h["document_id"] for h in only_c1] == [en.document_id]

    # Shared token across both collections: three documents, each once, no duplicate chunks.
    union = _hits(_search(alice, SHARED_TOKEN, collection_ids=[c1, c2]))
    assert len(union) == len({h["chunk_id"] for h in union}) == 3, union

    # AND with another filter: the document type must match as well.
    matching = _hits(
        _search(alice, EN_V1.marker, collection_ids=[c1, c2], document_types=[PROCESS_GUIDE])
    )
    assert [h["document_id"] for h in matching] == [en.document_id]
    other_type = _hits(
        _search(alice, EN_V1.marker, collection_ids=[c1, c2], document_types=["OTHER_TYPE"])
    )
    assert other_type == []

    verify_originals(s)


# -- 4. version 2 -------------------------------------------------------------------------------


def test_4_version_two_moves_pointer_and_v1_stays_searchable_until_publish(
    scenario: Scenario,
) -> None:
    s = scenario
    alice = s.client("alice")
    en_v1 = s.stored["en-v1"]
    doc = en_v1.document_id
    v1_bytes_before = alice.download(doc, en_v1.version_id).content
    assert v1_bytes_before == EN_V1.body

    # Worker stopped: the v2 request is durable and the pointer moves at once.
    assert s.worker is not None
    assert s.worker.terminate() == 0, s.worker.diagnostic()

    response = _upload_version(
        alice,
        doc,
        EN_V2,
        expected=en_v1.version_id,
        key=idempotency_key("acc-en-v2"),
    )
    assert response.status_code == 202, response.text
    assert response.json()["version_number"] == 2
    en_v2 = Stored(
        document_id=doc,
        version_id=str(response.json()["version_id"]),
        job_id=str(response.json()["job_id"]),
        source=EN_V2,
    )
    s.stored["en-v2"] = en_v2

    processing = _processing(alice, doc)
    assert processing["current_version_id"] == en_v2.version_id
    assert processing["search_version_id"] == en_v1.version_id
    assert _document(alice, doc)["current_version_id"] == en_v2.version_id

    # Stopped worker: default search keeps serving v1 and never v2.
    v1_hits = _hits(_search(alice, EN_V1.marker))
    assert [h["version_id"] for h in v1_hits] == [en_v1.version_id], v1_hits
    assert _hits(_search(alice, EN_V2.marker)) == []

    # Paused worker: the v2 job is held at before_publish (ADR 013), not yet published.
    gate = s.root / "worker-v2-paused.gate"
    reached = gate.with_name(gate.name + ".reached")
    _start_worker(s, "worker-v2-paused", pause_step="before_publish")
    wait_for(
        reached.exists,
        description="the worker to reach the before_publish seam for v2",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=_diagnostic(s, en_v2.version_id),
        abort=_worker_alive(s),
    )
    assert _processing(alice, doc)["search_version_id"] == en_v1.version_id
    assert [h["version_id"] for h in _hits(_search(alice, EN_V1.marker))] == [en_v1.version_id]
    assert _hits(_search(alice, EN_V2.marker)) == []

    # Release the gate: the worker publishes v2 atomically, then the pointer moves.
    gate.touch()
    _wait_version_ready(s, en_v2)
    processing = _processing(alice, doc)
    assert processing["search_version_id"] == en_v2.version_id
    v2_hits = _hits(_search(alice, EN_V2.marker))
    assert [(h["version_id"], h["version_number"]) for h in v2_hits] == [(en_v2.version_id, 2)]
    assert _hits(_search(alice, EN_V1.marker)) == []

    # v1 stays reachable through explicit, version-scoped reads.
    explicit = _hits(
        _search(
            alice,
            EN_V1.marker,
            version_scope="explicit",
            version_ids=[en_v1.version_id],
        )
    )
    assert [(h["version_id"], h["version_number"]) for h in explicit] == [(en_v1.version_id, 1)]
    extraction = alice.request("GET", f"/v1/documents/{doc}/versions/{en_v1.version_id}/extraction")
    assert extraction.status_code == 200, extraction.text
    chunks = alice.request("GET", f"/v1/documents/{doc}/versions/{en_v1.version_id}/chunks")
    assert chunks.status_code == 200, chunks.text
    assert any(EN_V1.marker in item["content"] for item in chunks.json()["items"])

    versions = list_all(alice, f"/v1/documents/{doc}/versions")
    flags = {v["id"]: (v["is_current"], v["is_search"]) for v in versions}
    assert flags[en_v2.version_id] == (True, True)
    assert flags[en_v1.version_id] == (False, False)

    assert alice.download(doc, en_v1.version_id).content == v1_bytes_before
    assert alice.download(doc, en_v2.version_id).content == EN_V2.body
    verify_originals(s)


# -- 5. resilience mini-cases ------------------------------------------------------------------


def test_5a_duplicate_request_yields_identical_ids_and_one_row_set(scenario: Scenario) -> None:
    s = scenario
    alice = s.client("alice")
    key = idempotency_key("acc-dup")

    first = _upload(alice, DUP, key=key)
    second = _upload(alice, DUP, key=key)
    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert second.headers.get("Idempotent-Replayed") == "true"
    for field_name in ("document_id", "version_id", "job_id", "version_number"):
        assert first.json()[field_name] == second.json()[field_name], field_name

    stored = _record(s, "dup", first, DUP)
    rows = s.db.read(
        "SELECT "
        "(SELECT count(*) FROM documents WHERE id = :d) AS documents, "
        "(SELECT count(*) FROM document_versions WHERE document_id = :d) AS versions, "
        "(SELECT count(*) FROM processing_jobs WHERE document_id = :d) AS jobs",
        {"d": stored.document_id},
    )
    assert rows == [{"documents": 1, "versions": 1, "jobs": 1}], rows

    _wait_version_ready(s, stored)
    assert _job_rows(s.db, stored.version_id)[0]["status"] == "SUCCEEDED"
    verify_originals(s)


def test_5b_worker_sigterm_mid_processing_then_restart_finishes(scenario: Scenario) -> None:
    s = scenario
    alice = s.client("alice")
    assert s.worker is not None
    assert s.worker.terminate() == 0, s.worker.diagnostic()

    gate = s.root / "worker-restart-paused.gate"
    reached = gate.with_name(gate.name + ".reached")
    _start_worker(s, "worker-restart-paused", pause_step="before_parse")
    paused = s.worker
    stored = _record(
        s, "restart", _upload(alice, RESTART, key=idempotency_key("acc-restart")), RESTART
    )

    wait_for(
        reached.exists,
        description="the worker to reach the before_parse seam",
        timeout=PROCESSING_TIMEOUT_SECONDS,
        diagnostic=_diagnostic(s, stored.version_id),
        abort=_worker_alive(s),
    )
    # SIGTERM while the job is in flight: the seam raises JOB_INTERRUPTED, the worker releases the
    # job without counting the attempt (ADR-017) and exits cleanly.
    assert paused.terminate() == 0, paused.diagnostic()
    job = _job_rows(s.db, stored.version_id)[0]
    assert job["status"] == "RETRY_WAIT", job
    assert job["attempts"] == 0, job
    assert job["last_error_code"] == "JOB_INTERRUPTED", job

    _start_worker(s, "worker-restart")
    _wait_version_ready(s, stored)
    jobs = _job_rows(s.db, stored.version_id)
    assert [(j["status"], j["attempts"]) for j in jobs] == [("SUCCEEDED", 1)], jobs
    generations = s.db.read(
        "SELECT status FROM index_generations WHERE document_version_id = :v",
        {"v": stored.version_id},
    )
    assert [g["status"] for g in generations] == ["READY"], generations
    hits = _hits(_search(alice, RESTART.marker))
    assert [h["version_id"] for h in hits] == [stored.version_id]
    verify_originals(s)


# -- 6. Bob, same tenant -----------------------------------------------------------------------


def test_6_bob_in_same_tenant_sees_none_of_alices_content(scenario: Scenario) -> None:
    s = scenario
    bob = s.client("bob")
    en = s.stored["en-v1"]
    en2 = s.stored["en-v2"]
    c1 = s.collections["c1"]
    alice_ids = {s.stored[label].document_id for label in ("en-v1", "md", "es", "dup", "restart")}
    forbidden = [
        EN_V1.title,
        EN_V1.filename,
        EN_V1.marker,
        EN_V2.marker,
        MD.marker,
        ES.marker,
        s.collections["c1"],
    ]

    # Enumerate: lists contain none of Alice's documents.
    listed = {str(d["id"]) for d in list_all(bob, "/v1/documents")}
    assert not listed & alice_ids

    # Collection and documents: uniform not-found, no content in the body.
    denied = [
        bob.request("GET", f"/v1/collections/{c1}"),
        bob.request("GET", f"/v1/collections/{c1}/documents"),
        bob.request("GET", f"/v1/documents/{en.document_id}"),
        bob.request("GET", f"/v1/documents/{en.document_id}/processing"),
        bob.request("GET", f"/v1/documents/{en.document_id}/versions"),
        bob.request("GET", f"/v1/documents/{en.document_id}/versions/{en2.version_id}/content"),
        bob.request("GET", f"/v1/documents/{en.document_id}/versions/{en.version_id}/extraction"),
        bob.request("GET", f"/v1/documents/{en.document_id}/versions/{en.version_id}/chunks"),
    ]
    for response in denied:
        assert response.status_code == 404, (response.request.url, response.text)
        for value in forbidden:
            assert value not in response.text, (response.request.url, value)

    bob_collection = bob.request("POST", "/v1/collections", json={"name": "Bob acceptance B"})
    assert bob_collection.status_code == 201, bob_collection.text
    bob_c = str(bob_collection.json()["id"])

    attach = bob.request(
        "POST", f"/v1/collections/{bob_c}/documents", json={"document_id": en.document_id}
    )
    assert _problem_code(attach, 404) == "DOCUMENT_NOT_FOUND"

    upload = _upload(bob, EN_V1, key=idempotency_key("acc-bob-upload"), collection_ids=[c1])
    assert _problem_code(upload, 404) == "COLLECTION_NOT_FOUND"

    # Search: no hits for Alice's markers, and a scoped request on her collection is not found.
    for marker in (EN_V1.marker, MD.marker, ES.marker, SHARED_TOKEN):
        assert _hits(_search(bob, marker)) == [], marker
    scoped = _search(bob, SHARED_TOKEN, collection_ids=[c1])
    assert scoped.status_code == 404, scoped.text
    assert SHARED_TOKEN not in scoped.text
    verify_originals(s)


# -- 7. detach and archive ---------------------------------------------------------------------


def _snapshot(s: Scenario) -> dict[str, Any]:
    alice = s.client("alice")
    snap: dict[str, Any] = {}
    for label in ("en-v1", "md", "es"):
        doc = s.stored[label].document_id
        snap[label] = {
            "document": _document(alice, doc),
            "versions": list_all(alice, f"/v1/documents/{doc}/versions"),
            "object_keys": sorted(object_keys(s.db, doc)),
            "generations": s.db.read(
                "SELECT id, status FROM index_generations WHERE document_id = :d ORDER BY id",
                {"d": doc},
            ),
            "chunks": s.db.read(
                "SELECT id, content_hash FROM chunks WHERE document_id = :d ORDER BY id",
                {"d": doc},
            ),
        }
    snap["search"] = {
        marker: [
            (h["chunk_id"], h["document_id"], h["version_id"])
            for h in _hits(_search(alice, marker, limit=50))
        ]
        for marker in (EN_V1.marker, EN_V2.marker, MD.marker, ES.marker, SHARED_TOKEN)
    }
    return snap


def test_7_detach_and_archive_keep_documents_originals_and_indexes(scenario: Scenario) -> None:
    s = scenario
    alice = s.client("alice")
    en = s.stored["en-v1"]
    c1 = s.collections["c1"]
    c2 = s.collections["c2"]

    before = _snapshot(s)

    detach = alice.request("DELETE", f"/v1/collections/{c2}/documents/{en.document_id}")
    assert detach.status_code == 204, detach.text
    again = alice.request("DELETE", f"/v1/collections/{c2}/documents/{en.document_id}")
    assert again.status_code == 204, again.text
    assert list_all(alice, f"/v1/collections/{c2}/documents") == []

    current = alice.request("GET", f"/v1/collections/{c1}")
    assert current.status_code == 200, current.text
    archive = alice.request(
        "DELETE", f"/v1/collections/{c1}", headers={"If-Match": current.headers["ETag"]}
    )
    assert archive.status_code == 204, archive.text
    archived = alice.request("GET", f"/v1/collections/{c1}")
    assert archived.json()["status"] == "ARCHIVED"

    after = _snapshot(s)
    assert after == before, "detach and archive must not change documents, originals or indexes"

    # Archived collection: retained members still listed, but no new filter or attach target.
    members = {str(m["id"]) for m in list_all(alice, f"/v1/collections/{c1}/documents")}
    assert members == {s.stored[label].document_id for label in ("en-v1", "md", "es")}
    scoped = _search(alice, EN_V1.marker, collection_ids=[c1])
    assert _problem_code(scoped, 404) == "NOT_FOUND"
    attach = alice.request(
        "POST", f"/v1/collections/{c1}/documents", json={"document_id": en.document_id}
    )
    assert _problem_code(attach, 409) == "COLLECTION_ARCHIVED"
    upload = _upload(alice, EN_V1, key=idempotency_key("acc-archived-upload"), collection_ids=[c1])
    assert _problem_code(upload, 409) == "COLLECTION_ARCHIVED"

    # Unfiltered search still serves the retained content (v2 is the searchable version).
    assert _hits(_search(alice, EN_V1.marker)) == []
    v2_hits = _hits(_search(alice, EN_V2.marker))
    assert [h["version_id"] for h in v2_hits] == [s.stored["en-v2"].version_id]
    verify_originals(s)
