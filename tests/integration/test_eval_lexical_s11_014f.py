"""S11-014f: keyword-mode golden evaluation on real PostgreSQL, no models.

The text and Markdown documents of the golden corpus are indexed twice in one migrated database:

* ``tenant-a`` through the current write path (S11-014c staging and publication, real code);
* ``tenant-legacy`` through the Stage 1 write shape, reproduced for the baseline: the Stage 1 INSERT
  text, no ``chunk_identifiers`` rows and a NULL ``search_vector_simple``. The S11-014d query side
  matches those chunks with the unchanged Stage 1 predicate, so their keyword results are the
  Stage 1 keyword results on the same corpus.

The queries are the keyword-mode queries of ``eval/queries.json`` whose relevant documents are text
or Markdown. The PDF and DOCX cases need Pillow or Docling and run in the real-model runner instead.
The gates are those of ``eval/stage_1_1.py``. Fakes: the deterministic 1024-dimension embedder
(keyword mode never calls it) and the word tokenizer, as in the other indexing tests. This measures
lexical behaviour on a small synthetic corpus. It is not a measure of retrieval quality.

Environment (optional): ``DKMS_EVAL_KEYWORD_REPORT`` names a JSON file for the report;
``DKMS_WRITE_STAGE1_BASELINE`` names a file the measured Stage 1 baseline is written to. The pinned
``eval/baseline_stage1.json`` is updated by hand from that file, with its provenance.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from eval import loader, metrics, stage_1_1
from eval.corpus import build
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from dkms.adapters.db.postgres_search import identifier_candidates
from dkms.adapters.db.repositories import indexing as indexing_repository
from dkms.adapters.db.repositories.indexing import language_config_for
from dkms.adapters.db.scope import resolve_scope, search_read_transaction
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import original_object_key
from dkms.application.search_service import SearchService
from dkms.domain.identity import IdentityContext
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = REPO_ROOT / "eval" / "baseline_stage1.json"
QUERIES_PATH = REPO_ROOT / "eval" / "queries.json"
TENANT_NEW = "tenant-a"
TENANT_LEGACY = "tenant-legacy"
TENANT_OTHER = "tenant-b"
OWNER = "alice"
TEXT_KINDS = frozenset({"txt", "md"})
# Keyword cases whose relevant document is a PDF (not indexed here). Any other keyword case runs.
NOT_INDEXED_KEYWORD_CASES = frozenset({"exact-01", "exact-03", "exact-04"})
# Stage 1 keyword cases that stay in this run and must keep rank 1 (no weakening).
STAGE_1_KEYWORD_CASES = ("exact-06", "exact-07")
DATE_VERSION_NEGATIVES = ("id-neg-04", "id-neg-05")
# Identifier norms the date and version document must never produce (see the S11-014b rules).
DATE_VERSION_NORMS = ("20260512", "V123")

# Stage 1 INSERT text (before S11-014c): no search_vector_simple column, FTS in the chunk's own
# language config. The same text as the S11-014d legacy test.
LEGACY_INSERT_CHUNK_SQL = """
INSERT INTO chunks (
    id, tenant_id, document_id, document_version_id, index_generation_id, extraction_id,
    ordinal, content, content_hash, page_start, page_end, section_path,
    char_start, char_end, token_count, source_locator, language_config,
    search_vector, identifier_vector
) VALUES (
    :id, :tenant_id, :document_id, :version_id, :generation_id, :extraction_id,
    :ordinal, :content, :content_hash, :page_start, :page_end,
    CAST(:section_path AS jsonb),
    :char_start, :char_end, :token_count, CAST(:source_locator AS jsonb), :language_config,
    to_tsvector(CAST(:search_config AS regconfig), :content),
    to_tsvector('simple', :content)
)
"""


@pytest.fixture
def env(db_engine: Any, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


def _identity(tenant: str, user: str = OWNER) -> IdentityContext:
    return IdentityContext(tenant_id=tenant, user_id=user, roles=frozenset(), request_id="req-014f")


def _command(query: str) -> SearchCommand:
    return SearchCommand(
        query=query,
        mode="keyword",
        filters=SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=50,
    )


def _set_document(env: Env, doc: Doc, title: str, language: str) -> None:
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET title = :title, language = :lang, visibility = 'PRIVATE' "
                "WHERE tenant_id = :t AND id = :d"
            ),
            {"title": title, "lang": language, "t": doc.tenant, "d": doc.document_id},
        )


def _add_version(env: Env, doc: Doc, data: bytes, filename: str, mime: str) -> UUID:
    number = len(doc.versions) + 1
    version_id = uuid4()
    key = original_object_key(doc.tenant, doc.document_id, version_id)
    env.store.put_stream(
        key,
        io.BytesIO(data),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type=mime,
    )
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                "created_by) VALUES (:id, :t, :d, :n, :key, :sha, :size, :mime, :fn, 'QUEUED', "
                ":owner)"
            ),
            {
                "id": version_id,
                "t": doc.tenant,
                "d": doc.document_id,
                "n": number,
                "key": key,
                "sha": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "mime": mime,
                "fn": filename,
                "owner": OWNER,
            },
        )
    doc.versions.append(version_id)
    return version_id


def _index_corpus(
    env: Env,
    tenant: str,
    entries: list[loader.DocumentEntry],
    data_by_id: dict[str, bytes],
    *,
    legacy: bool,
) -> dict[str, str]:
    """Index each entry through staging and publication. Returns manifest id -> version id."""
    versions: dict[str, str] = {}
    with ExitStack() as patches:
        if legacy:
            patches.enter_context(
                patch.object(indexing_repository, "_INSERT_CHUNK_SQL", LEGACY_INSERT_CHUNK_SQL)
            )
            patches.enter_context(
                patch.object(indexing_repository, "identifier_rows_for_batch", lambda **_: [])
            )
            patches.enter_context(
                patch.object(indexing_repository, "lexical_config_for", language_config_for)
            )
        for entry in entries:
            doc = env.new_document(tenant=tenant, owner=OWNER, title=entry.id)
            _set_document(env, doc, entry.id, entry.language)
            version = _add_version(env, doc, data_by_id[entry.id], entry.filename, entry.mime_type)
            env.publish(env.stage_version(doc, version))
            versions[entry.id] = str(version)
    return versions


def _run_query(
    sessions: sessionmaker[Any], env: Env, tenant: str, query: str
) -> list[metrics.ReturnedHit]:
    service = SearchService(sessions, embedder=None)  # type: ignore[arg-type]
    hits = service.search(_identity(tenant), _command(query))
    if not hits:
        return []
    chunk_ids = [str(hit.chunk_id) for hit in hits]
    rows = env.rows(
        "SELECT id, document_id, document_version_id, page_start, page_end, content "
        "FROM chunks WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[]))",
        {"t": tenant, "ids": chunk_ids},
    )
    by_id = {str(row[0]): row for row in rows}
    ordered: list[metrics.ReturnedHit] = []
    for chunk_id in chunk_ids:
        row = by_id[chunk_id]
        ordered.append(
            metrics.ReturnedHit(
                chunk_id=chunk_id,
                document_id=str(row[1]),
                version_id=str(row[2]),
                page_start=row[3],
                page_end=row[4],
                content=str(row[5]),
                owner_tenant=tenant,
            )
        )
    return ordered


def _case(query: loader.Query, versions: dict[str, str]) -> metrics.QueryCase:
    return metrics.QueryCase(
        query_id=query.id,
        category=query.category,
        mode=query.mode,
        tenant=query.tenant,
        relevant=tuple(
            metrics.RelevantTarget(
                version_id=versions[rel.doc_id],
                page=rel.page,
                evidence_phrase=rel.evidence_phrase,
            )
            for rel in query.relevant
        ),
        forbidden_version_ids=frozenset(
            versions[doc_id] for doc_id in query.must_not_return if doc_id in versions
        ),
        expect_empty=query.expect_empty,
        equivalent_version_ids=frozenset(versions[doc_id] for doc_id in query.equivalent_doc_ids),
    )


def _runnable(
    queries: tuple[loader.Query, ...], indexed: set[str]
) -> tuple[list[loader.Query], list[str]]:
    """Keyword queries this run can answer, and the keyword query ids it cannot."""
    keep: list[loader.Query] = []
    excluded: list[str] = []
    for query in queries:
        if query.mode != "keyword":
            continue
        isolation = query.category == "isolation"
        indexed_only = query.tenant == "tenant-a" and not query.include_history
        if isolation or (indexed_only and all(rel.doc_id in indexed for rel in query.relevant)):
            keep.append(query)
        else:
            excluded.append(query.id)
    return keep, excluded


def _identifier_layer_empty(sessions: sessionmaker[Any], query: str) -> bool:
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, _identity(TENANT_NEW), _command(query), "published")
        return identifier_candidates(session, scope, query) == []


def test_keyword_golden_gates_on_postgres(env: Env) -> None:
    corpus = loader.load_corpus()
    queries = loader.load_queries()
    loader.validate(corpus, queries, regenerate=False)

    # Bytes of the text and Markdown documents only: scanned PDFs need Pillow (not in this image).
    data_by_id = {spec.doc_id: data for spec, data in build.render_corpus(TEXT_KINDS)}
    manifest_sha = {doc.id: doc.sha256 for doc in corpus.documents}
    for doc_id, data in data_by_id.items():
        assert hashlib.sha256(data).hexdigest() == manifest_sha[doc_id], doc_id
    entries = [doc for doc in corpus.documents if doc.kind in TEXT_KINDS and doc.version == 1]
    indexed = {doc.id for doc in entries}

    new_versions = _index_corpus(env, TENANT_NEW, entries, data_by_id, legacy=False)
    legacy_versions = _index_corpus(env, TENANT_LEGACY, entries, data_by_id, legacy=True)

    # The baseline must have the Stage 1 write shape: no identifier rows, NULL search_vector_simple.
    legacy_total = env.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t", {"t": TENANT_LEGACY}
    )
    legacy_null = env.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND search_vector_simple IS NULL",
        {"t": TENANT_LEGACY},
    )
    legacy_identifiers = env.scalar(
        "SELECT count(*) FROM chunk_identifiers WHERE tenant_id = :t", {"t": TENANT_LEGACY}
    )
    assert legacy_total > 0
    assert legacy_null == legacy_total
    assert legacy_identifiers == 0
    new_null = env.scalar(
        "SELECT count(*) FROM chunks WHERE tenant_id = :t AND search_vector_simple IS NULL",
        {"t": TENANT_NEW},
    )
    assert new_null == 0

    runnable, excluded = _runnable(queries, indexed)
    assert set(excluded) <= NOT_INDEXED_KEYWORD_CASES, excluded
    runnable_ids = {q.id for q in runnable}
    lexical_keyword = [
        q.id for q in queries if q.category in loader.LEXICAL_CATEGORIES and q.mode == "keyword"
    ]
    assert [qid for qid in lexical_keyword if qid not in runnable_ids] == []

    sessions = build_sessionmaker(env.engine)
    new_entries: list[stage_1_1.Entry] = []
    legacy_entries: list[stage_1_1.Entry] = []
    hits_by_query: dict[str, list[metrics.ReturnedHit]] = {}
    for query in runnable:
        if query.tenant == TENANT_OTHER:
            hits = _run_query(sessions, env, TENANT_OTHER, query.text)
            new_entries.append((_case(query, new_versions), hits))
            continue
        hits = _run_query(sessions, env, TENANT_NEW, query.text)
        hits_by_query[query.id] = hits
        new_entries.append((_case(query, new_versions), hits))
        legacy_hits = _run_query(sessions, env, TENANT_LEGACY, query.text)
        legacy_entries.append((_case(query, legacy_versions), legacy_hits))

    # Stage 1 baseline, measured on this corpus over this scored query set.
    scored_ids = frozenset(case.query_id for case, _ in new_entries if case.relevant)
    legacy_scored = [(case, hits) for case, hits in legacy_entries if case.relevant]
    assert frozenset(case.query_id for case, _ in legacy_scored) == scored_ids
    recalls = [metrics.recall_within(case, hits, metrics.LONG_K) for case, hits in legacy_scored]
    baseline = stage_1_1.Stage1Baseline(
        corpus_sha256=corpus.corpus_sha256,
        query_ids=scored_ids,
        recall_at_10=round(sum(r for r in recalls if r is not None) / len(recalls), 6),
        hit_at_10=stage_1_1.per_query_hit_at_10(legacy_entries),
    )
    write_path = os.environ.get("DKMS_WRITE_STAGE1_BASELINE")
    if write_path:
        measured = {
            "scope": stage_1_1.SCOPE_KEYWORD_TEXT_SUBSET,
            "corpus_sha256": baseline.corpus_sha256,
            "queries_version": json.loads(QUERIES_PATH.read_text(encoding="utf-8"))[
                "queries_version"
            ],
            "query_ids": sorted(baseline.query_ids),
            "recall_at_10": baseline.recall_at_10,
            "hit_at_10": dict(sorted(baseline.hit_at_10.items())),
        }
        Path(write_path).write_text(json.dumps(measured, indent=2, ensure_ascii=False) + "\n")
    else:
        pinned = stage_1_1.baseline_for_scope(
            json.loads(BASELINE_PATH.read_text(encoding="utf-8")),
            stage_1_1.SCOPE_KEYWORD_TEXT_SUBSET,
        )
        assert pinned is not None, "eval/baseline_stage1.json has no keyword_text_subset entry"
        assert pinned.corpus_sha256 == baseline.corpus_sha256, "pinned Stage 1 baseline is stale"
        assert pinned.query_ids == baseline.query_ids, "pinned Stage 1 query set differs"
        assert pinned.recall_at_10 == baseline.recall_at_10, "pinned Stage 1 Recall@10 differs"
        assert dict(pinned.hit_at_10) == dict(baseline.hit_at_10), "pinned Stage 1 hits differ"

    report = stage_1_1.evaluate(new_entries, corpus_sha256=corpus.corpus_sha256, baseline=baseline)
    version_to_doc = {version: doc_id for doc_id, version in new_versions.items()}
    _print_and_write(report, new_entries, legacy_entries, excluded, version_to_doc)

    # Each gate, asserted separately, so a failure names the gate.
    gates = report["gates"]
    assert gates["exact_id_accuracy"]["passed"] is True, gates["exact_id_accuracy"]
    assert gates["accent_recall_at_10"]["passed"] is True, gates["accent_recall_at_10"]
    assert gates["english_regression"]["passed"] is True, gates["english_regression"]
    assert gates["identifier_negative_clean"]["passed"] is True, gates["identifier_negative_clean"]
    assert gates["recall_at_10_not_below_stage_1"]["passed"] is True, gates[
        "recall_at_10_not_below_stage_1"
    ]
    assert report["passed"] is True

    # The Stage 1 keyword cases stay at rank 1 on the current write path.
    for case_id in STAGE_1_KEYWORD_CASES:
        query = next(q for q in queries if q.id == case_id)
        case = _case(query, new_versions)
        documents = metrics.document_results(hits_by_query[case_id], 1)
        assert documents and documents[0][1] == case.relevant[0].version_id, case_id

    # A date or a version string yields no identifier candidate, and no identifier row exists for
    # the norms those strings would produce.
    for case_id in DATE_VERSION_NEGATIVES:
        query = next(q for q in queries if q.id == case_id)
        assert _identifier_layer_empty(sessions, query.text), case_id
    norm_rows = env.scalar(
        "SELECT count(*) FROM chunk_identifiers WHERE tenant_id = :t "
        "AND identifier_norm = ANY(CAST(:norms AS text[]))",
        {"t": TENANT_NEW, "norms": list(DATE_VERSION_NORMS)},
    )
    assert norm_rows == 0

    # Isolation: the other tenant sees none of the indexed documents.
    for query in runnable:
        if query.category == "isolation":
            assert _run_query(sessions, env, TENANT_OTHER, query.text) == [], query.id


def _print_and_write(
    report: dict[str, Any],
    new_entries: list[stage_1_1.Entry],
    legacy_entries: list[stage_1_1.Entry],
    excluded: list[str],
    version_to_doc: dict[str, str],
) -> None:
    gates = report["gates"]
    recall = gates["recall_at_10_not_below_stage_1"]
    exact = gates["exact_id_accuracy"]
    accent = gates["accent_recall_at_10"]
    english = gates["english_regression"]
    print()
    print("S11-014f keyword evaluation (PostgreSQL, no models, synthetic corpus)")
    print(f"  corpus_sha256 {report['corpus_sha256']}")
    print(f"  scored queries {report['scored_query_count']}; keyword queries not run: {excluded}")
    print(f"  Recall@10 Stage 1.1 {recall['value']}; Stage 1 (same queries) {recall['baseline']}")
    print(f"  exact_id_accuracy {exact['value']} over {exact['query_count']}")
    print(f"    misses {exact['misses']}")
    print(f"  accent_recall_at_10 {accent['value']} over {accent['query_count']}")
    print(f"    misses {accent['misses']}")
    print(f"  english_regression checked {english['checked']}; violations {english['violations']}")
    negatives = gates["identifier_negative_clean"]
    print(f"  identifier_negative_clean queries {negatives['query_count']}")
    print(f"    violations {negatives['violations']}")
    print(f"  information {report['information']}")
    legacy_by_id = {case.query_id: (case, hits) for case, hits in legacy_entries}
    print("  per query: hit@10 now / Stage 1 hit@10 / first result")
    for case, hits in new_entries:
        if not case.relevant:
            continue
        now = metrics.hit_within(case, hits, metrics.LONG_K)
        before = (
            metrics.hit_within(*legacy_by_id[case.query_id], metrics.LONG_K)
            if (case.query_id in legacy_by_id)
            else None
        )
        first = metrics.document_results(hits, 1)
        first_doc = version_to_doc.get(first[0][1], "none") if first else "none"
        print(f"    {case.query_id:16} {case.category:20} {now!s:5} {before!s:5} {first_doc}")
    out = os.environ.get("DKMS_EVAL_KEYWORD_REPORT")
    if out:
        payload = {
            "schema_version": 1,
            "mode": "keyword",
            "scope": stage_1_1.SCOPE_KEYWORD_TEXT_SUBSET,
            "corpus_sha256": report["corpus_sha256"],
            "excluded_keyword_queries": excluded,
            "stage_1_1": report,
            "queries": [
                {
                    "id": case.query_id,
                    "category": case.category,
                    "hit_at_10": metrics.hit_within(case, hits, metrics.LONG_K),
                    "first_result_labelled": metrics.first_result_labelled(case, hits),
                    "first_document_ids": [
                        version_to_doc.get(version, "unknown")
                        for _, version in metrics.document_results(hits, 3)
                    ],
                }
                for case, hits in new_entries
            ],
        }
        Path(out).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
