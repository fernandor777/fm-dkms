"""MVP-031 retrieval and resource evaluation runner (``python -m eval.runner --out DIR``).

Runs inside the ``test-ml`` image (Compose service ``eval-ml``, profile ``ml-eval``). Parsing and
embedding are NOT done here: a separate ``dkms/worker:dev`` container (service ``worker-real``)
consumes the jobs this process queues through the real API. The API application is built in
process with real ``Settings`` (``embedding_backend=bge_m3``) and driven through Starlette's
``TestClient``; query embedding runs in this process with the real BGE-M3 provider.

Nothing here is faked: the corpus bytes are regenerated and checked against the manifest, every
document is uploaded through the public HTTP API (v2 as an appended version), the worker must bring
each version to READY, and every labelled query is sent through ``POST /v1/knowledge/search``.

Exit codes: 0 acceptance and the Stage 1.1 gates passed; 1 an acceptance threshold (MVP-031) or a
Stage 1.1 gate (``stage_1_1`` in the report, see ``eval/stage_1_1.py``) failed or could not be
evaluated; 2 infrastructure failure, or indexing/corpus failure (the report is still written with
status ``FAILED``).

Logs carry ids, counts and timings only. Query text and document text are never printed, and the
report stores no query text. Missing expected phrases are listed by text in ``report.json``
(synthetic corpus text, never logged).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import resource
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval import loader, metrics, stage_1_1

SCHEMA_VERSION = 1
EXIT_PASSED = 0
EXIT_THRESHOLDS = 1
EXIT_INFRASTRUCTURE = 2

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
USER_A = "user-eval-a"
USER_B = "user-eval-b"
# Chunks requested per query (API maximum 50). Recall@10 counts distinct documents, so the limit
# must allow ten documents. Ranking is unchanged: the first five documents are the same as before.
SEARCH_LIMIT = 50
# Folders of the MVP-031 (Stage 1) documents. The S11-014f lexical folders are not listed here.
STAGE_1_FOLDERS = frozenset({"permits-en", "licencias-es", "shared"})
BASELINE_PATH = loader.EVAL_DIR / "baseline_stage1.json"
DEFAULT_DOC_DEADLINE_SECONDS = 900.0
DEFAULT_POLL_SECONDS = 1.0
MEMORY_FILE_ENV = "DKMS_EVAL_WORKER_MEMORY_FILE"
DEADLINE_ENV = "DKMS_EVAL_DOC_DEADLINE_SECONDS"
TIMING_PROBE = "calibration probe for timing only"
EMBEDDING_DIMENSIONS = 1024
# A superseded version keeps its active READY generation (api.md), so it counts as indexed.
SETTLED_STATES = frozenset({"READY", "SUPERSEDED"})
MIME_BY_SUFFIX = {".txt": "text/plain", ".md": "text/markdown"}


class EvalFailure(Exception):
    """Corpus, indexing or result failure with a fixed, id-only message (exit 2)."""


class InfrastructureFailure(Exception):
    """A required service or component was unavailable (exit 2)."""


@dataclass
class RunDoc:
    """One uploaded version of a manifest document, plus what the run observed about it."""

    entry: loader.DocumentEntry
    document_id: str
    version_id: str
    version_number: int
    folder_collection_id: str
    uploaded_at: str
    upload_monotonic: float
    index_status: str | None = None
    generation_id: str | None = None
    job_status: str | None = None
    job_attempts: int | None = None
    indexing_seconds: float | None = None
    job_created: Any = None
    job_finished: Any = None
    chunk_count: int = 0
    vector_count: int = 0
    dims_min: int | None = None
    dims_max: int | None = None
    is_search_version: bool | None = None
    phrases: list[dict[str, Any]] = field(default_factory=list)

    @property
    def vectors_ok(self) -> bool:
        return (
            self.chunk_count > 0
            and self.vector_count == self.chunk_count
            and self.dims_min == EMBEDDING_DIMENSIONS
            and self.dims_max == EMBEDDING_DIMENSIONS
        )


def _headers(tenant: str, user: str) -> dict[str, str]:
    return {"X-User-Id": user, "X-Tenant-Id": tenant}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _percentiles(latencies: Sequence[float]) -> dict[str, Any]:
    return {
        "n": len(latencies),
        "p50_ms": _round(metrics.percentile(latencies, 50)),
        "p95_ms": _round(metrics.percentile(latencies, 95)),
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


class Evaluation:
    """One evaluation run. ``run`` fills the attributes; ``report`` assembles whatever exists."""

    def __init__(self, out_dir: Path, *, doc_deadline_seconds: float, poll_seconds: float) -> None:
        self.out_dir = out_dir
        self.doc_deadline_seconds = doc_deadline_seconds
        self.poll_seconds = poll_seconds
        self.started_at = _now_iso()
        self.finished_at: str | None = None
        self.status = "NOT_RUN"
        self.error: str | None = None
        self.settings: Any = None
        self.corpus: loader.Corpus | None = None
        self.queries: tuple[loader.Query, ...] = ()
        self.corpus_sha256_regenerated: str | None = None
        self.model: dict[str, Any] = {}
        self.cold_load_seconds: float | None = None
        self.warm_reload_seconds: float | None = None
        self.warm_embed_ms: float | None = None
        self.runs: dict[tuple[str, int], RunDoc] = {}
        self.version_tenant: dict[str, str] = {}
        self.latencies_ms: list[float] = []
        self.query_rows: list[dict[str, Any]] = []
        self.scores: list[metrics.QueryScore] = []
        self.beyond_rows: list[tuple[str, str, bool, bool]] = []
        self.acceptance: dict[str, Any] | None = None
        self.metric_block: dict[str, Any] | None = None
        self.vectors_ok_all = False
        self.ocr_ok = False
        self.ocr_by_language: dict[str, tuple[int, int]] = {}
        self.engine: Any = None
        self.provider: Any = None
        self.rss_bytes: int | None = None
        self.case_hits: list[stage_1_1.Entry] = []
        self.stage_1_1: dict[str, Any] | None = None

    # ------------------------------------------------------------------ orchestration

    def run(self) -> int:
        from fastapi.testclient import TestClient

        self.corpus = loader.load_corpus()
        self.queries = loader.load_queries()
        try:
            loader.validate(self.corpus, self.queries, regenerate=False)
        except ValueError as exc:
            raise EvalFailure(f"corpus or query validation failed: {exc}") from None
        data_by_id = self._regenerate_and_verify_corpus()
        app = self._build_app()
        with TestClient(app, raise_server_exceptions=False) as client:
            self._require_profiles()
            collections = self._create_collections(client)
            self._upload_all(client, data_by_id, collections)
            self._wait_for_all(client)
            self._check_index_facts()
            self._verify_extraction()
            self._run_queries(client)
        self._resource_probe()
        self._score()
        return self._finish()

    def _regenerate_and_verify_corpus(self) -> dict[str, bytes]:
        from eval.corpus import build

        assert self.corpus is not None
        manifest_sha = {doc.id: doc.sha256 for doc in self.corpus.documents}
        data_by_id: dict[str, bytes] = {}
        mismatched: list[str] = []
        for spec, data in build.render_corpus():
            data_by_id[spec.doc_id] = data
            if manifest_sha.get(spec.doc_id) != hashlib.sha256(data).hexdigest():
                mismatched.append(spec.doc_id)
        if mismatched or set(data_by_id) != set(manifest_sha):
            raise EvalFailure(f"regenerated corpus does not match manifest: {sorted(mismatched)}")
        self.corpus_sha256_regenerated = build.corpus_sha256(
            [hashlib.sha256(data).hexdigest() for data in data_by_id.values()]
        )
        if self.corpus_sha256_regenerated != self.corpus.corpus_sha256:
            raise EvalFailure("regenerated corpus_sha256 does not match manifest")
        return data_by_id

    def _build_app(self) -> Any:
        from dkms.adapters.db.session import build_engine, build_sessionmaker
        from dkms.adapters.embeddings.bge_m3 import provider_from_settings
        from dkms.api.services import ServiceContainer
        from dkms.application.search_service import SearchService, service_embedding_timeout
        from dkms.config import Settings
        from dkms.main import create_app

        settings = Settings(_env_file=None, environment="test", embedding_backend="bge_m3")
        if settings.embedding_backend != "bge_m3":
            raise InfrastructureFailure("evaluation requires DKMS_EMBEDDING_BACKEND=bge_m3")
        self.settings = settings
        self.model = _model_fingerprint(settings)
        try:
            self.provider = provider_from_settings(settings)
            started = time.perf_counter()
            self.provider.load()
            self.cold_load_seconds = round(time.perf_counter() - started, 3)
            self.engine = build_engine(settings)
        except Exception as exc:
            raise InfrastructureFailure(
                f"embedding model or database unavailable: {type(exc).__name__}"
            ) from None
        search = SearchService(
            build_sessionmaker(self.engine),
            embedder=self.provider,
            embedding_timeout_seconds=service_embedding_timeout(
                settings.embedding_query_timeout_seconds
            ),
            embedding_max_inflight=settings.embedding_query_max_inflight,
            audit_hash_key=None,
        )
        container = ServiceContainer(settings, search_service=search)
        return create_app(settings, services=container)

    def _require_profiles(self) -> None:
        from sqlalchemy import text

        assert self.engine is not None
        with self.engine.connect() as conn:
            for tenant in (TENANT_A, TENANT_B):
                count = conn.execute(
                    text("SELECT count(*) FROM embedding_profiles WHERE tenant_id = :t AND active"),
                    {"t": tenant},
                ).scalar_one()
                if int(count) != 1:
                    raise InfrastructureFailure(
                        "no single active embedding profile for an evaluation tenant; "
                        "seed it with dkms.cli seed-profile before running"
                    )

    def _create_collections(self, client: Any) -> dict[str, str]:
        assert self.corpus is not None
        folders = sorted({doc.folder for doc in self.corpus.documents})
        ids: dict[str, str] = {}
        for folder in folders:
            response = client.post(
                "/v1/collections",
                json={"name": f"MVP-031 eval {folder}"},
                headers=_headers(TENANT_A, USER_A),
            )
            _expect(response, 201, f"create collection {folder}")
            ids[folder] = str(response.json()["id"])
        return ids

    def _upload_all(
        self, client: Any, data_by_id: Mapping[str, bytes], collections: Mapping[str, str]
    ) -> None:
        assert self.corpus is not None
        run_tag = uuid.uuid4().hex[:10]
        headers = _headers(TENANT_A, USER_A)
        for entry in self.corpus.documents:
            payload = data_by_id[entry.id]
            files = {"file": (entry.filename, payload, entry.mime_type)}
            key = f"mvp031b-{run_tag}-{entry.id}"
            if entry.supersedes is None:
                metadata = {"title": f"Eval {entry.id}", "language": entry.language}
                started = time.monotonic()
                response = client.post(
                    "/v1/documents",
                    data={"metadata": json.dumps(metadata)},
                    files=files,
                    headers={**headers, "Idempotency-Key": key},
                )
                _expect(response, 202, f"upload {entry.id}")
                body = response.json()
                document_id = str(body["document_id"])
                version_id = str(body["version_id"])
                version_number = int(body["version_number"])
                attach = client.post(
                    f"/v1/collections/{collections[entry.folder]}/documents",
                    json={"document_id": document_id},
                    headers=headers,
                )
                _expect(attach, 201, f"attach {entry.id} to {entry.folder}")
                folder_id = collections[entry.folder]
            else:
                parent = self.runs[(entry.supersedes, entry.version - 1)]
                started = time.monotonic()
                response = client.post(
                    f"/v1/documents/{parent.document_id}/versions",
                    data={
                        "metadata": json.dumps({"expected_current_version_id": parent.version_id})
                    },
                    files=files,
                    headers={**headers, "Idempotency-Key": key},
                )
                _expect(response, 202, f"append version {entry.id}")
                body = response.json()
                document_id = parent.document_id
                version_id = str(body["version_id"])
                version_number = int(body["version_number"])
                folder_id = parent.folder_collection_id
            run = RunDoc(
                entry=entry,
                document_id=document_id,
                version_id=version_id,
                version_number=version_number,
                folder_collection_id=folder_id,
                uploaded_at=_now_iso(),
                upload_monotonic=started,
            )
            self.runs[(entry.id, entry.version)] = run
            self.version_tenant[version_id] = TENANT_A

    def _wait_for_all(self, client: Any) -> None:
        pending = list(self.runs.values())
        headers = _headers(TENANT_A, USER_A)
        while pending:
            now = time.monotonic()
            for document_id in sorted({run.document_id for run in pending}):
                response = client.get(f"/v1/documents/{document_id}/processing", headers=headers)
                if response.status_code != 200:
                    raise InfrastructureFailure(f"processing read returned {response.status_code}")
                body = response.json()
                statuses = {
                    str(item["version_id"]): str(item["index_status"])
                    for item in body["versions"]["items"]
                }
                dead = {
                    str(job["document_version_id"])
                    for job in body["jobs"]
                    if job["kind"] == "INDEX_VERSION" and job["status"] == "DEAD"
                }
                for run in (r for r in pending if r.document_id == document_id):
                    status = statuses.get(run.version_id)
                    run.index_status = status
                    label = f"{run.entry.id} v{run.version_number}"
                    if status == "FAILED" or run.version_id in dead:
                        raise EvalFailure(f"{label} indexing ended {status or 'DEAD'}")
                    if status is None:
                        raise EvalFailure(f"{label} is not listed in processing")
                    if status in SETTLED_STATES:
                        continue
                    if now - run.upload_monotonic > self.doc_deadline_seconds:
                        raise EvalFailure(
                            f"{label} not READY within {self.doc_deadline_seconds:.0f}s "
                            f"(status {status})"
                        )
            pending = [r for r in pending if r.index_status not in SETTLED_STATES]
            if pending:
                time.sleep(self.poll_seconds)

    def _check_index_facts(self) -> None:
        from sqlalchemy import text

        assert self.engine is not None
        with self.engine.connect() as conn:
            for run in self.runs.values():
                row = conn.execute(
                    text(
                        "SELECT index_status, active_index_generation_id FROM document_versions "
                        "WHERE tenant_id = :t AND id = :v"
                    ),
                    {"t": TENANT_A, "v": run.version_id},
                ).one()
                run.index_status = str(row[0])
                run.generation_id = None if row[1] is None else str(row[1])
                job = conn.execute(
                    text(
                        "SELECT status, attempts, created_at, updated_at FROM processing_jobs "
                        "WHERE tenant_id = :t AND document_version_id = :v "
                        "AND kind = 'INDEX_VERSION' ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"t": TENANT_A, "v": run.version_id},
                ).first()
                if job is not None:
                    run.job_status = str(job[0])
                    run.job_attempts = int(job[1])
                    if job[0] == "SUCCEEDED":
                        run.indexing_seconds = round((job[3] - job[2]).total_seconds(), 3)
                        run.job_created = job[2]
                        run.job_finished = job[3]
                search = conn.execute(
                    text(
                        "SELECT search_version_id FROM documents WHERE tenant_id = :t AND id = :d"
                    ),
                    {"t": TENANT_A, "d": run.document_id},
                ).scalar_one()
                run.is_search_version = str(search) == run.version_id if search else False
                if run.index_status not in SETTLED_STATES or run.generation_id is None:
                    raise EvalFailure(f"{run.entry.id} v{run.version_number} is not READY")
                stats = conn.execute(
                    text(
                        "SELECT count(*), count(e.chunk_id), min(vector_dims(e.embedding)), "
                        "max(vector_dims(e.embedding)) FROM chunks c "
                        "LEFT JOIN chunk_embeddings e ON e.tenant_id = c.tenant_id "
                        "AND e.chunk_id = c.id AND e.embedding_profile_id = "
                        "(SELECT id FROM embedding_profiles WHERE tenant_id = :t AND active) "
                        "WHERE c.tenant_id = :t AND c.index_generation_id = :g"
                    ),
                    {"t": TENANT_A, "g": run.generation_id},
                ).one()
                run.chunk_count = int(stats[0])
                run.vector_count = int(stats[1])
                run.dims_min = None if stats[2] is None else int(stats[2])
                run.dims_max = None if stats[3] is None else int(stats[3])
                if run.chunk_count == 0:
                    raise EvalFailure(f"{run.entry.id} v{run.version_number} produced no chunks")
        self.vectors_ok_all = all(run.vectors_ok for run in self.runs.values())

    def _verify_extraction(self) -> None:
        from sqlalchemy import text

        assert self.engine is not None
        ocr: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        with self.engine.connect() as conn:
            for run in self.runs.values():
                assert run.generation_id is not None
                chunks = conn.execute(
                    text(
                        "SELECT content, page_start, page_end FROM chunks "
                        "WHERE tenant_id = :t AND index_generation_id = :g ORDER BY ordinal"
                    ),
                    {"t": TENANT_A, "g": run.generation_id},
                ).all()
                for phrase in run.entry.expected_phrases:
                    if phrase.page is None:
                        scope = [str(c[0]) for c in chunks]
                    else:
                        scope = [
                            str(c[0])
                            for c in chunks
                            if metrics.page_covered(phrase.page, c[1], c[2])
                        ]
                    found = metrics.phrase_present(phrase.text, "\n".join(scope))
                    run.phrases.append({"text": phrase.text, "page": phrase.page, "found": found})
                if run.entry.kind == "scan_pdf":
                    counter = ocr[run.entry.language]
                    counter[0] += sum(1 for p in run.phrases if p["found"])
                    counter[1] += len(run.phrases)
        self.ocr_by_language = {lang: (vals[0], vals[1]) for lang, vals in ocr.items()}
        self.ocr_ok = metrics.ocr_phrases_ok(self.ocr_by_language)

    # ------------------------------------------------------------------ queries

    def _case_for(self, query: loader.Query) -> metrics.QueryCase:
        assert self.corpus is not None
        relevant = tuple(
            metrics.RelevantTarget(
                version_id=self.runs[(rel.doc_id, rel.version)].version_id,
                page=rel.page,
                evidence_phrase=rel.evidence_phrase,
            )
            for rel in query.relevant
        )
        forbidden = frozenset(
            run.version_id
            for (manifest_id, _), run in self.runs.items()
            if manifest_id in query.must_not_return
        )
        equivalent = frozenset(
            run.version_id
            for (manifest_id, _), run in self.runs.items()
            if manifest_id in query.equivalent_doc_ids
        )
        return metrics.QueryCase(
            query_id=query.id,
            category=query.category,
            mode=query.mode,
            tenant=query.tenant,
            relevant=relevant,
            forbidden_version_ids=forbidden,
            expect_empty=query.expect_empty,
            equivalent_version_ids=equivalent,
        )

    def _search_body(
        self, query: loader.Query, mode: str, collections: Mapping[str, str]
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"query": query.text, "mode": mode, "limit": SEARCH_LIMIT}
        filters: dict[str, Any] = {}
        if query.collection_filter is not None:
            filters["collection_ids"] = [collections[folder] for folder in query.collection_filter]
        if query.include_history:
            # The API caps an explicit version filter at 20 ids (MAX_SEARCH_VERSION_IDS). The
            # MVP-031 history queries were run over all of the Stage 1 versions (10 ids, the
            # Stage 1 folders). The same set is kept, so the Stage 1 history cases do not change;
            # S11-014f documents are not history targets and are left out of the explicit list.
            version_ids = [
                run.version_id for run in self.runs.values() if run.entry.folder in STAGE_1_FOLDERS
            ]
            if len(version_ids) > 20:
                raise InfrastructureFailure("too many versions for an explicit version filter")
            body["version_scope"] = "explicit"
            filters["version_ids"] = version_ids
        if filters:
            body["filters"] = filters
        return body

    def _chunk_texts(self, pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
        from sqlalchemy import text

        assert self.engine is not None
        texts: dict[str, str] = {}
        by_tenant: dict[str, list[str]] = defaultdict(list)
        for tenant, chunk_id in pairs:
            by_tenant[tenant].append(chunk_id)
        with self.engine.connect() as conn:
            for tenant, ids in by_tenant.items():
                rows = conn.execute(
                    text(
                        "SELECT id, content FROM chunks WHERE tenant_id = :t "
                        "AND id = ANY(CAST(:ids AS uuid[]))"
                    ),
                    {"t": tenant, "ids": ids},
                ).all()
                texts.update({str(row[0]): str(row[1]) for row in rows})
        return texts

    def _hits_from(self, response: Any) -> tuple[list[metrics.ReturnedHit], list[dict[str, Any]]]:
        items = response.json()["results"]
        pairs: list[tuple[str, str]] = []
        for item in items:
            owner = self.version_tenant.get(str(item["version_id"]))
            if owner is not None:
                pairs.append((owner, str(item["chunk_id"])))
        texts = self._chunk_texts(pairs)
        hits: list[metrics.ReturnedHit] = []
        for item in items:
            version_id = str(item["version_id"])
            owner = self.version_tenant.get(version_id)
            hits.append(
                metrics.ReturnedHit(
                    chunk_id=str(item["chunk_id"]),
                    document_id=str(item["document_id"]),
                    version_id=version_id,
                    page_start=item["page_start"],
                    page_end=item["page_end"],
                    content=texts.get(str(item["chunk_id"]), ""),
                    owner_tenant=owner,
                )
            )
        return hits, items

    def _run_queries(self, client: Any) -> None:
        assert self.corpus is not None
        collections = self._folder_collections()
        for query in self.queries:
            headers = _headers(query.tenant, USER_A if query.tenant == TENANT_A else USER_B)
            body = self._search_body(query, query.mode, collections)
            started = time.perf_counter()
            response = client.post("/v1/knowledge/search", json=body, headers=headers)
            latency_ms = (time.perf_counter() - started) * 1000.0
            self.latencies_ms.append(latency_ms)
            if response.status_code == 200:
                hits, items = self._hits_from(response)
            else:
                hits, items = [], []
            case = self._case_for(query)
            score = metrics.score_query(case, hits)
            self.scores.append(score)
            self.case_hits.append((case, hits))

            keyword_hit: bool | None = None
            if query.category in metrics.BEYOND_TOKEN_CATEGORIES and query.mode in (
                metrics.SEMANTIC_MODES
            ):
                kw_body = self._search_body(query, "keyword", collections)
                kw_response = client.post("/v1/knowledge/search", json=kw_body, headers=headers)
                kw_hits = self._hits_from(kw_response)[0] if kw_response.status_code == 200 else []
                keyword_hit = metrics.score_query(_as_mode(case, "keyword"), kw_hits).hit
                self.beyond_rows.append((query.category, query.mode, score.hit, keyword_hit))

            row = self._row(
                query, response.status_code, latency_ms, items, hits, score, keyword_hit
            )
            row["hit_at_10"] = (
                metrics.hit_within(case, hits, metrics.LONG_K) if case.relevant else None
            )
            row["first_result_labelled"] = metrics.first_result_labelled(case, hits)
            self.query_rows.append(row)

    def _folder_collections(self) -> dict[str, str]:
        return {run.entry.folder: run.folder_collection_id for run in self.runs.values()}

    def _row(
        self,
        query: loader.Query,
        status: int,
        latency_ms: float,
        items: Sequence[Mapping[str, Any]],
        hits: Sequence[metrics.ReturnedHit],
        score: metrics.QueryScore,
        keyword_hit: bool | None,
    ) -> dict[str, Any]:
        manifest_of = {run.version_id: run.entry.id for run in self.runs.values()}
        number_of = {run.version_id: run.version_number for run in self.runs.values()}
        top = metrics.document_results(hits, metrics.DEFAULT_K)
        returned = []
        for document_id, version_id in top:
            hit = next(h for h in hits if h.version_id == version_id)
            returned.append(
                {
                    "document_id": document_id,
                    "version_id": version_id,
                    "manifest_id": manifest_of.get(version_id),
                    "version_number": number_of.get(version_id),
                    "page_start": hit.page_start,
                    "page_end": hit.page_end,
                }
            )
        return {
            "id": query.id,
            "category": query.category,
            "mode": query.mode,
            "tenant": query.tenant,
            "include_history": query.include_history,
            "http_status": status,
            "latency_ms": _round(latency_ms),
            "result_count": len(items),
            "hit": score.hit,
            "rank": score.rank,
            "recall": None if score.recall is None else round(score.recall, 6),
            "evidence_checked": score.evidence_checked,
            "evidence_ok": score.evidence_ok,
            "exact_pass": score.exact_pass,
            "unauthorized": score.unauthorized,
            "isolation_ok": score.isolation_ok,
            "keyword_hit": keyword_hit,
            "relevant": [
                {
                    "manifest_id": rel.doc_id,
                    "version": rel.version,
                    "page": rel.page,
                }
                for rel in query.relevant
            ],
            "returned": returned,
        }

    # ------------------------------------------------------------------ resources and score

    def _resource_probe(self) -> None:
        assert self.provider is not None
        started = time.perf_counter()
        self.provider.load()
        self.warm_reload_seconds = round(time.perf_counter() - started, 6)
        started = time.perf_counter()
        self.provider.embed_query(TIMING_PROBE)
        self.warm_embed_ms = _round((time.perf_counter() - started) * 1000.0)
        self.rss_bytes = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024

    def _score(self) -> None:
        overall = metrics.breakdown(self.scores)
        block = overall["overall"]
        self.metric_block = overall
        self.acceptance = metrics.evaluate_acceptance(
            recall_at_5=block["recall_at_5"],
            exact_id_count=block["exact_id_count"],
            exact_id_pass_count=block["exact_id_pass_count"],
            unauthorized_hits=block["unauthorized_hits"],
            isolation_query_count=block["isolation_query_count"],
            isolation_zero_result_count=block["isolation_zero_result_count"],
            vectors_1024=self.vectors_ok_all,
            ocr_phrases_both_languages=self.ocr_ok,
        )
        self.stage_1_1 = stage_1_1.evaluate(
            self.case_hits,
            corpus_sha256=self.corpus.corpus_sha256 if self.corpus else "",
            baseline=_real_model_baseline(),
        )
        passed = bool(self.acceptance["passed"]) and bool(self.stage_1_1["passed"])
        self.status = "PASSED" if passed else "FAILED_THRESHOLDS"

    def _finish(self) -> int:
        self.finished_at = _now_iso()
        passed = bool(self.acceptance and self.acceptance["passed"]) and bool(
            self.stage_1_1 and self.stage_1_1["passed"]
        )
        return EXIT_PASSED if passed else EXIT_THRESHOLDS

    # ------------------------------------------------------------------ report

    def _service_seconds(self) -> dict[str, float]:
        """Per-file worker time with the queue wait removed.

        Valid for the single worker this evaluation runs: jobs are processed one at a time, so a
        job started at ``max(its creation, the previous job's finish)``.
        """
        done = sorted(
            (r for r in self.runs.values() if r.job_finished is not None),
            key=lambda r: r.job_finished,
        )
        result: dict[str, float] = {}
        previous_finish = None
        for run in done:
            start = run.job_created
            if previous_finish is not None and previous_finish > start:
                start = previous_finish
            result[run.version_id] = round((run.job_finished - start).total_seconds(), 3)
            previous_finish = run.job_finished
        return result

    def report(self, worker_memory: Mapping[str, Any] | None, reason: str | None) -> dict[str, Any]:
        corpus = self.corpus
        service_seconds = self._service_seconds()
        docs = []
        for run in sorted(self.runs.values(), key=lambda r: (r.entry.id, r.version_number)):
            entry = run.entry
            docs.append(
                {
                    "manifest_id": entry.id,
                    "filename": entry.filename,
                    "kind": entry.kind,
                    "language": entry.language,
                    "folder": entry.folder,
                    "version": run.version_number,
                    "document_id": run.document_id,
                    "version_id": run.version_id,
                    "uploaded_at": run.uploaded_at,
                    "index_status": run.index_status,
                    "generation_id": run.generation_id,
                    "job_status": run.job_status,
                    "job_attempts": run.job_attempts,
                    "indexing_seconds": run.indexing_seconds,
                    "service_seconds": service_seconds.get(run.version_id),
                    "chunks": run.chunk_count,
                    "vectors": run.vector_count,
                    "vector_dims_min": run.dims_min,
                    "vector_dims_max": run.dims_max,
                    "vectors_1024": run.vectors_ok,
                    "is_search_version": run.is_search_version,
                    "phrases_total": len(run.phrases),
                    "phrases_found": sum(1 for p in run.phrases if p["found"]),
                    "missing_phrases": [p for p in run.phrases if not p["found"]],
                }
            )
        index_seconds = [d["indexing_seconds"] for d in docs if d["indexing_seconds"] is not None]
        service_list: list[float] = [
            d["service_seconds"] for d in docs if d["service_seconds"] is not None
        ]
        memory = dict(worker_memory) if worker_memory is not None else None
        return {
            "schema_version": SCHEMA_VERSION,
            "status": self.status,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "commands": {
                "runner": "python -m eval.runner --out " + str(self.out_dir),
                "service": "eval-ml (compose.test.yaml, profile ml-eval)",
                "worker": "worker-real (dkms/worker:dev, profile ml-integration)",
            },
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "cpu_count": os.cpu_count(),
                "dkms_environment": getattr(self.settings, "environment", None),
                "embedding_backend": getattr(self.settings, "embedding_backend", None),
                "search_limit": SEARCH_LIMIT,
                "top_k": metrics.DEFAULT_K,
                "doc_deadline_seconds": self.doc_deadline_seconds,
                "poll_seconds": self.poll_seconds,
            },
            "corpus_sha256": corpus.corpus_sha256 if corpus else None,
            "corpus_sha256_regenerated": self.corpus_sha256_regenerated,
            "corpus": {
                "generator_version": corpus.generator_version if corpus else None,
                "document_count": len(corpus.documents) if corpus else 0,
                "query_count": len(self.queries),
                "queries_file": "eval/queries.json",
            },
            "model": self.model,
            "documents": docs,
            "queries": self.query_rows,
            "metrics": self.metric_block,
            "latency": _percentiles(self.latencies_ms)
            | {"cold_first_query_ms": _round(self.latencies_ms[0]) if self.latencies_ms else None},
            "beyond_token_overlap": metrics.beyond_token_overlap(self.beyond_rows),
            "resources": {
                "bge_m3_cold_load_seconds": self.cold_load_seconds,
                "bge_m3_warm_reload_seconds": self.warm_reload_seconds,
                "bge_m3_warm_embed_query_ms": self.warm_embed_ms,
                "runner_peak_rss_bytes": self.rss_bytes,
                "indexing_seconds_total": round(sum(index_seconds), 3) if index_seconds else None,
                "indexing_seconds_max": max(index_seconds) if index_seconds else None,
                "service_seconds_max": max(service_list) if service_list else None,
                "service_seconds_mean": (
                    round(sum(service_list) / len(service_list), 3) if service_list else None
                ),
                "worker_memory": memory,
                "worker_memory_reason": reason,
            },
            "ocr_phrases_by_language": {
                lang: {"found": found, "expected": expected}
                for lang, (found, expected) in sorted(self.ocr_by_language.items())
            },
            "acceptance": self.acceptance,
            "stage_1_1": self.stage_1_1,
        }


def _real_model_baseline() -> stage_1_1.Stage1Baseline | None:
    """The real-model Stage 1 measurement recorded in eval/baseline_stage1.json, or None."""
    if not BASELINE_PATH.is_file():
        return None
    raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    return stage_1_1.baseline_for_scope(raw, stage_1_1.SCOPE_REAL_MODEL_FULL)


def _as_mode(case: metrics.QueryCase, mode: str) -> metrics.QueryCase:
    return metrics.QueryCase(
        query_id=case.query_id,
        category=case.category,
        mode=mode,
        tenant=case.tenant,
        relevant=case.relevant,
        forbidden_version_ids=case.forbidden_version_ids,
        expect_empty=case.expect_empty,
        equivalent_version_ids=case.equivalent_version_ids,
    )


def _model_fingerprint(settings: Any) -> dict[str, Any]:
    manifest_path = Path(settings.embedding_manifest_path)
    fingerprint: dict[str, Any] = {
        "manifest_path": str(manifest_path),
        "manifest_sha256": None,
        "embedding_model_id": settings.embedding_model_id,
        "embedding_model_revision": settings.embedding_model_revision,
        "manifest_model": None,
        "manifest_file_count": None,
    }
    if manifest_path.is_file():
        fingerprint["manifest_sha256"] = _sha256_file(manifest_path)
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        fingerprint["manifest_model"] = raw.get("model")
        fingerprint["manifest_file_count"] = len(raw.get("files", []))
    return fingerprint


def _expect(response: Any, status: int, what: str) -> None:
    if response.status_code != status:
        code = None
        try:
            code = response.json().get("code")
        except ValueError:
            code = None
        raise InfrastructureFailure(f"{what}: HTTP {response.status_code} {code or ''}".strip())


# ---------------------------------------------------------------------- markdown and I/O


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# MVP-031 retrieval evaluation",
        "",
        f"Status: **{report.get('status')}**. Schema version {report.get('schema_version')}.",
        "",
        f"Started {report.get('started_at')}, finished {report.get('finished_at')}.",
        "",
        f"Corpus sha256: `{report.get('corpus_sha256')}`.",
    ]
    if report.get("error"):
        lines += ["", f"Error: {report['error']}"]
    acceptance = report.get("acceptance") or {}
    if acceptance:
        lines += ["", "## Acceptance", "", "| Check | Result |", "|---|---|"]
        lines += [f"| {key} | {value} |" for key, value in acceptance.items()]
    stage = report.get("stage_1_1") or {}
    if stage:
        lines += ["", "## Stage 1.1 gates (S11-014f)", ""]
        lines += [
            f"- passed: {stage.get('passed')} (scored queries {stage.get('scored_query_count')})"
        ]
        for name, gate in (stage.get("gates") or {}).items():
            summary = {k: v for k, v in gate.items() if k not in ("misses", "violations")}
            lines.append(f"- {name}: {summary}")
            for key in ("misses", "violations"):
                if gate.get(key):
                    lines.append(f"  - {key} (query ids): {gate[key]}")
    metric_block = report.get("metrics") or {}
    overall = metric_block.get("overall") or {}
    if overall:
        lines += ["", "## Metrics (overall)", ""]
        lines += [f"- {key}: {value}" for key, value in overall.items()]
    for section in ("by_category", "by_mode"):
        rows = metric_block.get(section) or {}
        if rows:
            lines += ["", f"## {section.replace('_', ' ').title()}", ""]
            lines += ["| Name | Queries | Recall@5 | Exact pass | Evidence acc. | Unauthorized |"]
            lines += ["|---|---|---|---|---|---|"]
            for name, values in rows.items():
                lines.append(
                    f"| {name} | {values['query_count']} | {values['recall_at_5']} | "
                    f"{values['exact_id_pass_rate']} | {values['evidence_accuracy']} | "
                    f"{values['unauthorized_hits']} |"
                )
    latency = report.get("latency") or {}
    lines += ["", "## Latency", "", f"- N: {latency.get('n')}"]
    lines += [f"- p50_ms: {latency.get('p50_ms')}", f"- p95_ms: {latency.get('p95_ms')}"]
    lines += [f"- cold_first_query_ms: {latency.get('cold_first_query_ms')}"]
    lines += ["", "## Resources", ""]
    lines += [f"- {key}: {value}" for key, value in (report.get("resources") or {}).items()]
    lines += [
        "",
        f"Beyond token overlap (semantic/hybrid found, keyword not): "
        f"{report.get('beyond_token_overlap')}",
        "",
        "## Documents",
        "",
        "| Manifest id | Version | Status | Chunks | Vectors 1024 | Indexing s | Phrases |",
        "|---|---|---|---|---|---|---|",
    ]
    for doc in report.get("documents") or []:
        lines.append(
            f"| {doc['manifest_id']} | {doc['version']} | {doc['index_status']} "
            f"| {doc['chunks']} | {doc['vectors_1024']} "
            f"| {doc['indexing_seconds']} (service {doc['service_seconds']}) | "
            f"{doc['phrases_found']}/{doc['phrases_total']} |"
        )
    failing = [q["id"] for q in report.get("queries") or [] if q.get("hit") is False]
    lines += [
        "",
        f"Queries without a relevant document in top 5 (ids only): {failing or 'none'}",
        "",
    ]
    return "\n".join(lines)


def write_report(out_dir: Path, report: Mapping[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(
        json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_markdown(report) + "\n", encoding="utf-8")


def _read_worker_memory(path: str | None) -> tuple[dict[str, Any] | None, str | None]:
    if not path:
        return None, f"{MEMORY_FILE_ENV} not set"
    file = Path(path)
    if not file.is_file():
        return None, "file absent at report time; ci-ml-eval.sh records it after the run"
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "memory file unreadable"
    if not isinstance(data, dict):
        return None, "memory file has an unexpected shape"
    return data, None


def finalize(out_dir: Path, memory_path: str | None) -> int:
    """Attach the worker container memory (written after the run) to an existing report."""
    report_path = out_dir / "report.json"
    if not report_path.is_file():
        print("eval: finalize requires an existing report.json", file=sys.stderr)
        return EXIT_INFRASTRUCTURE
    report = json.loads(report_path.read_text(encoding="utf-8"))
    memory, reason = _read_worker_memory(memory_path)
    report.setdefault("resources", {})
    report["resources"]["worker_memory"] = memory
    report["resources"]["worker_memory_reason"] = reason
    write_report(out_dir, report)
    status = "recorded" if memory is not None else f"not recorded: {reason}"
    print(f"eval: worker memory {status}")
    return EXIT_PASSED


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m eval.runner")
    parser.add_argument("--out", required=True, help="report directory (report.json, report.md)")
    parser.add_argument(
        "--doc-deadline-seconds",
        type=float,
        default=float(os.environ.get(DEADLINE_ENV, DEFAULT_DOC_DEADLINE_SECONDS)),
        help="per-version READY deadline measured from its upload (default 900)",
    )
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS)
    parser.add_argument(
        "--finalize-worker-memory",
        action="store_true",
        help="only attach DKMS_EVAL_WORKER_MEMORY_FILE to an existing report.json",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    out_dir = Path(args.out)
    memory_path = os.environ.get(MEMORY_FILE_ENV)
    if args.finalize_worker_memory:
        return finalize(out_dir, memory_path)

    evaluation = Evaluation(
        out_dir,
        doc_deadline_seconds=args.doc_deadline_seconds,
        poll_seconds=args.poll_seconds,
    )
    exit_code = EXIT_INFRASTRUCTURE
    try:
        exit_code = evaluation.run()
    except EvalFailure as exc:
        evaluation.status = "FAILED"
        evaluation.error = str(exc)
        exit_code = EXIT_INFRASTRUCTURE
    except InfrastructureFailure as exc:
        evaluation.status = "INFRASTRUCTURE_FAILURE"
        evaluation.error = str(exc)
        exit_code = EXIT_INFRASTRUCTURE
    except Exception as exc:
        evaluation.status = "INFRASTRUCTURE_FAILURE"
        evaluation.error = f"unexpected {type(exc).__name__} (message withheld)"
        exit_code = EXIT_INFRASTRUCTURE
    finally:
        if evaluation.finished_at is None:
            evaluation.finished_at = _now_iso()
        memory, reason = _read_worker_memory(memory_path)
        report = evaluation.report(memory, reason)
        write_report(out_dir, report)
    print(
        f"eval: status={report['status']} exit={exit_code} out={out_dir} "
        f"queries={len(evaluation.query_rows)} documents={len(evaluation.runs)}"
    )
    if evaluation.error:
        print(f"eval: {evaluation.error}", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
