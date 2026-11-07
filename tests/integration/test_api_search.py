"""MVP-027: POST /v1/knowledge/search and citations over HTTP on real PostgreSQL and S3.

Published state is built through the real queue, staging (IndexingService) and publication
(PublicationService). Requests go through Starlette's TestClient so identity, body validation and
problem handlers run for real. Search runs through the real SearchService and scope SQL.

Fakes, labelled:
- ``LabelledFakeQueryEmbedder``: deterministic constant vectors. It proves the semantic/hybrid
  contract, order ties and RRF arithmetic only. It says nothing about retrieval quality (MVP-031).
- ``PagedFixtureParsingStep``: a parser double that returns page-tagged blocks. It stands in for
  Docling on a PDF, because no real PDF fixture is run here. The page numbers are the fixture's own.
"""

from __future__ import annotations

import hashlib
import io
import math
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.adapters.storage.keys import original_object_key
from dkms.api.services import ServiceContainer
from dkms.application.collection_service import CollectionService
from dkms.application.indexing_service import IndexingService
from dkms.application.read_service import ReadService
from dkms.application.search_service import SearchService
from dkms.domain.collections import CreateCollectionCommand
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import ExtractedBlock, ParsedDocument
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore
from fixtures.tokenizers import WordTokenizer
from integration.helpers_indexing import (  # noqa: F401
    Doc,
    Env,
    FakeEmbedder,
    RealTextParsingStep,
    db_engine,
)

pytestmark = pytest.mark.integration

ALICE = "user-alice"
BOB = "user-bob"
ROLE_ADMIN = "DKMS_ADMIN"
PROBLEM_KEYS = {"type", "title", "status", "detail", "code", "request_id"}
TXT_MIME = "text/plain"
PDF_MIME = "application/pdf"
DIM = 1024
MARKER = "zebrapermit"
BODY = f"{MARKER} requirements for fence construction near wetlands."


class LabelledFakeQueryEmbedder(FakeEmbedder):
    """FAKE query provider: a constant unit vector (1024 dims). Contract tests only."""

    def embed_query(self, query: str) -> list[float]:
        return [1.0 / math.sqrt(DIM)] * DIM


FAKE_QUERY = LabelledFakeQueryEmbedder()


class PagedFixtureParsingStep:
    """Parser double: two PDF pages with the fixture's own page numbers. Not a PDF parser."""

    def run(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        should_stop: Any,
    ) -> ParsedDocument:
        del input_file, mime_type, language_hint, should_stop
        page_one = "Pagina uno sobre licencias generales."
        page_two = f"{MARKER} requisitos para cercas en zonas humedas."
        blocks = (
            ExtractedBlock(
                text=page_one,
                section_path=("Capitulo 1",),
                page_start=1,
                page_end=1,
                source_locator={"char_start": 0, "char_end": len(page_one), "page": 1},
            ),
            ExtractedBlock(
                text=page_two,
                section_path=("Capitulo 2",),
                page_start=2,
                page_end=2,
                source_locator={
                    "char_start": len(page_one) + 2,
                    "char_end": len(page_one) + 2 + len(page_two),
                    "page": 2,
                },
            ),
        )
        canonical = page_one + "\n\n" + page_two
        return ParsedDocument(
            blocks=blocks,
            canonical_text=canonical,
            page_count=2,
            language="es",
            parser_id="fixture-pdf-pages",
            parser_version="1",
            options_hash="0" * 64,
            warnings=(),
        )

    def cancel(self) -> None:
        return None


class SearchEnv(Env):
    """``Env`` whose staging uses the parser double given at construction."""

    def __init__(self, engine: Engine, store: ObjectStore, parsing: Any) -> None:
        super().__init__(engine, store)
        self.parsing = parsing

    def service(self) -> IndexingService:
        return IndexingService(
            self.uow,
            self.store,
            self.parsing,
            TokenAwareChunker(WordTokenizer(), max_chunks=self.settings.max_chunks),
            LabelledFakeQueryEmbedder(),  # type: ignore[arg-type]
            self.queue,
            self.settings,
            tokenizer_identity="fake-word-tokenizer-v1",
        )


def _add_version(env: Env, doc: Doc, data: bytes, *, mime: str, filename: str) -> UUID:
    """The real storage write plus the QUEUED version row, with the MIME and filename given."""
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
                "'alice')"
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
            },
        )
    doc.versions.append(version_id)
    return version_id


def _new_doc(env: Env, tenant: str, owner: str, *, title: str, visibility: str = "PRIVATE") -> Doc:
    doc = env.new_document(tenant=tenant, owner=owner)
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET title = :title, visibility = :vis, language = 'en' "
                "WHERE tenant_id = :t AND id = :d"
            ),
            {"title": title, "vis": visibility, "t": tenant, "d": doc.document_id},
        )
    return doc


def _publish_txt(env: Env, doc: Doc, data: bytes) -> UUID:
    version = _add_version(env, doc, data, mime=TXT_MIME, filename="guide.txt")
    result = env.publish(env.stage_version(doc, version))
    assert result.version_id == version
    return version


def _app(env: Env, db: Engine, store: ObjectStore, search: SearchService | None) -> FastAPI:
    session_factory: sessionmaker[Any] = build_sessionmaker(db)
    services = ServiceContainer(
        env.settings,
        read_service=ReadService(session_factory, store, env.settings),
        search_service=search,  # type: ignore[arg-type]
    )
    return create_app(env.settings, services=services)


def _headers(tenant: str, user: str, roles: str | None = None) -> dict[str, str]:
    headers = {"X-User-Id": user, "X-Tenant-Id": tenant}
    if roles is not None:
        headers["X-User-Roles"] = roles
    return headers


def _search(
    client: TestClient,
    body: dict[str, Any],
    *,
    tenant: str,
    user: str = ALICE,
    roles: str | None = None,
) -> Any:
    return client.post("/v1/knowledge/search", json=body, headers=_headers(tenant, user, roles))


def _without_request_id(response: Any) -> dict[str, Any]:
    body = dict(response.json())
    body.pop("request_id", None)
    return body


@dataclass
class World:
    env: Env
    db: Engine
    store: ObjectStore
    tenant: str
    other_tenant: str
    doc_a: Doc
    version_a: UUID
    doc_pdf: Doc
    version_pdf: UUID
    doc_b_private: Doc
    version_b_private: UUID
    doc_super: Doc
    version_super_v1: UUID
    version_super_v2: UUID
    doc_foreign: Doc
    collection_1: UUID
    collection_2: UUID
    bob_collection: UUID


@pytest.fixture
def world(db_engine: Engine, s3_store: ObjectStore) -> Iterator[World]:  # noqa: F811
    tenant = f"srch-a-{uuid4().hex[:10]}"
    other = f"srch-b-{uuid4().hex[:10]}"
    env = SearchEnv(db_engine, s3_store, RealTextParsingStep())

    doc_a = _new_doc(env, tenant, ALICE, title="Fence procedure")
    version_a = _publish_txt(env, doc_a, BODY.encode("utf-8"))

    env_pdf = SearchEnv(db_engine, s3_store, PagedFixtureParsingStep())
    doc_pdf = _new_doc(env_pdf, tenant, ALICE, title="Permit guide PDF")
    version_pdf = _add_version(
        env_pdf, doc_pdf, b"%PDF-fixture-bytes", mime=PDF_MIME, filename="permit.pdf"
    )
    env_pdf.publish(env_pdf.stage_version(doc_pdf, version_pdf))

    doc_b = _new_doc(env, tenant, BOB, title="Bob private note")
    version_b = _publish_txt(env, doc_b, f"{MARKER} bob private note text.".encode())

    doc_super = _new_doc(env, tenant, ALICE, title="Superseded guide")
    v1 = _publish_txt(env, doc_super, f"{MARKER} first revision text.".encode())
    v2 = _publish_txt(env, doc_super, b"second revision text only.")

    doc_foreign = _new_doc(env, other, ALICE, title="Foreign shared", visibility="TENANT")
    _publish_txt(env, doc_foreign, f"{MARKER} foreign tenant text.".encode())

    sessions = build_sessionmaker(db_engine)
    collections = CollectionService(sessions)
    alice_identity = _identity(tenant, ALICE)
    bob_identity = _identity(tenant, BOB)
    col1 = collections.create(alice_identity, _cmd("COL1")).id
    col2 = collections.create(alice_identity, _cmd("COL2")).id
    collections.attach(alice_identity, col1, doc_a.document_id)
    collections.attach(alice_identity, col2, doc_a.document_id)
    bob_col = collections.create(bob_identity, _cmd("BOB")).id

    yield World(
        env=env,
        db=db_engine,
        store=s3_store,
        tenant=tenant,
        other_tenant=other,
        doc_a=doc_a,
        version_a=version_a,
        doc_pdf=doc_pdf,
        version_pdf=version_pdf,
        doc_b_private=doc_b,
        version_b_private=version_b,
        doc_super=doc_super,
        version_super_v1=v1,
        version_super_v2=v2,
        doc_foreign=doc_foreign,
        collection_1=col1,
        collection_2=col2,
        bob_collection=bob_col,
    )


def _identity(tenant: str, user: str) -> IdentityContext:
    return IdentityContext(tenant_id=tenant, user_id=user, roles=frozenset(), request_id="req-srch")


def _cmd(name: str) -> CreateCollectionCommand:
    return CreateCollectionCommand(
        name=name, description=None, context_type=None, context_id=None, context_system=None
    )


def _service(world: World, *, embedder: Any = FAKE_QUERY) -> SearchService:
    return SearchService(build_sessionmaker(world.db), embedder=embedder)


def _client(world: World, *, embedder: Any = FAKE_QUERY) -> TestClient:
    app = _app(world.env, world.db, world.store, _service(world, embedder=embedder))
    return TestClient(app, raise_server_exceptions=False)


def _assert_problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert set(body) >= PROBLEM_KEYS
    assert body["code"] == code
    assert body["request_id"] == response.headers["x-request-id"]
    return body


# ---------------------------------------------------------------- acceptance


def test_keyword_result_cites_exact_chunk_identity_and_plain_snippet(world: World) -> None:
    response = _search(_client(world), {"query": MARKER, "mode": "keyword"}, tenant=world.tenant)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["next_cursor"] is None
    assert body["mode"] == "keyword"
    assert "not exhaustive" in body["index_note"]
    results = [r for r in body["results"] if r["document_id"] == str(world.doc_a.document_id)]
    assert len(results) == 1
    result = results[0]
    assert result["version_id"] == str(world.version_a)
    assert result["version_number"] == 1
    assert result["score_type"] == "keyword_rank"
    assert result["snippet"] == BODY
    assert result["title"] == "Fence procedure"
    assert result["page_start"] is None and result["page_end"] is None
    assert result["section_path"] == []
    assert result["source"]["version_content_url"] == (
        f"/v1/documents/{world.doc_a.document_id}/versions/{world.version_a}/content"
    )
    # The citation offsets point into the original text (single block, ASCII, offset 0).
    chunk = world.env.rows(
        "SELECT char_start, char_end, extraction_id FROM chunks WHERE id = :c",
        {"c": result["chunk_id"]},
    )[0]
    char_start, char_end, extraction_id = chunk[0], chunk[1], chunk[2]
    assert char_start == 0 and char_end == len(BODY)
    assert BODY[char_start:char_end] == result["snippet"]
    assert str(extraction_id) == result["extraction_id"]


def test_version_content_link_downloads_the_exact_original(world: World) -> None:
    client = _client(world)
    body = _search(client, {"query": MARKER, "mode": "keyword"}, tenant=world.tenant).json()
    url = next(
        r["source"]["version_content_url"]
        for r in body["results"]
        if r["document_id"] == str(world.doc_a.document_id)
    )
    download = client.get(url, headers=_headers(world.tenant, ALICE))
    assert download.status_code == 200, download.text
    assert download.content == BODY.encode("utf-8")
    assert (
        hashlib.sha256(download.content).hexdigest()
        == world.env.scalar(
            "SELECT sha256 FROM document_versions WHERE id = :v", {"v": world.version_a}
        ).strip()
    )
    assert download.headers["content-disposition"].startswith("attachment")


def test_pdf_page_is_cited_and_txt_page_is_null(world: World) -> None:
    client = _client(world)
    body = _search(
        client, {"query": "cercas humedas", "mode": "keyword"}, tenant=world.tenant
    ).json()
    pdf = [r for r in body["results"] if r["version_id"] == str(world.version_pdf)]
    assert len(pdf) == 1
    assert pdf[0]["page_start"] == 2 and pdf[0]["page_end"] == 2
    assert pdf[0]["snippet"].startswith(MARKER)
    assert pdf[0]["section_path"] == ["Capitulo 2"]
    txt = _search(client, {"query": MARKER, "mode": "keyword"}, tenant=world.tenant).json()
    for result in txt["results"]:
        if result["version_id"] == str(world.version_a):
            assert result["page_start"] is None and result["page_end"] is None


def test_one_document_in_two_collections_appears_once(world: World) -> None:
    response = _search(
        _client(world),
        {
            "query": MARKER,
            "mode": "keyword",
            "filters": {"collection_ids": [str(world.collection_1), str(world.collection_2)]},
        },
        tenant=world.tenant,
    )
    assert response.status_code == 200, response.text
    ids = [r["chunk_id"] for r in response.json()["results"]]
    assert len(ids) == len(set(ids)) == 1
    assert response.json()["results"][0]["document_id"] == str(world.doc_a.document_id)


def test_empty_collection_array_is_422(world: World) -> None:
    response = _search(
        _client(world),
        {"query": MARKER, "filters": {"collection_ids": []}},
        tenant=world.tenant,
    )
    _assert_problem(response, 422, "VALIDATION_ERROR")


def test_mixed_authorized_and_unauthorized_collection_is_identical_to_absent(world: World) -> None:
    client = _client(world)
    mixed = _search(
        client,
        {
            "query": MARKER,
            "filters": {"collection_ids": [str(world.collection_1), str(world.bob_collection)]},
        },
        tenant=world.tenant,
    )
    absent = _search(
        client,
        {"query": MARKER, "filters": {"collection_ids": [str(uuid4())]}},
        tenant=world.tenant,
    )
    assert mixed.status_code == absent.status_code == 404
    assert _without_request_id(mixed) == _without_request_id(absent)
    assert str(world.bob_collection) not in mixed.text
    assert str(world.collection_1) not in mixed.text


def test_bob_cannot_see_alices_private_content(world: World) -> None:
    response = _search(
        _client(world), {"query": MARKER, "mode": "keyword"}, tenant=world.tenant, user=BOB
    )
    assert response.status_code == 200
    document_ids = {r["document_id"] for r in response.json()["results"]}
    assert str(world.doc_a.document_id) not in document_ids
    assert str(world.doc_pdf.document_id) not in document_ids
    # Bob sees his own private note, and nothing from Alice's private documents.
    assert document_ids == {str(world.doc_b_private.document_id)}


def test_other_tenant_never_leaks(world: World) -> None:
    response = _search(
        _client(world),
        {"query": MARKER, "mode": "keyword"},
        tenant=world.other_tenant,
        user=ALICE,
    )
    assert response.status_code == 200
    ids = {r["document_id"] for r in response.json()["results"]}
    assert ids == {str(world.doc_foreign.document_id)}
    assert str(world.doc_a.document_id) not in response.text


def test_explicit_superseded_version_is_searchable_and_unreadable_version_is_whole_404(
    world: World,
) -> None:
    client = _client(world)
    explicit = _search(
        client,
        {
            "query": MARKER,
            "version_scope": "explicit",
            "filters": {"version_ids": [str(world.version_super_v1)]},
        },
        tenant=world.tenant,
    )
    assert explicit.status_code == 200, explicit.text
    assert [r["version_id"] for r in explicit.json()["results"]] == [str(world.version_super_v1)]
    assert (
        world.env.scalar(
            "SELECT index_status FROM document_versions WHERE id = :v",
            {"v": world.version_super_v1},
        )
        == "SUPERSEDED"
    )

    mixed = _search(
        client,
        {
            "query": MARKER,
            "version_scope": "explicit",
            "filters": {"version_ids": [str(world.version_super_v1), str(world.version_b_private)]},
        },
        tenant=world.tenant,
    )
    _assert_problem(mixed, 404, "NOT_FOUND")
    assert str(world.version_b_private) not in mixed.text


def test_published_scope_rejects_version_ids(world: World) -> None:
    response = _search(
        _client(world),
        {"query": MARKER, "filters": {"version_ids": [str(world.version_a)]}},
        tenant=world.tenant,
    )
    _assert_problem(response, 422, "VALIDATION_ERROR")


def test_semantic_and_hybrid_return_rrf_or_cosine_scores_with_labelled_fake(world: World) -> None:
    client = _client(world)
    semantic = _search(client, {"query": MARKER, "mode": "semantic"}, tenant=world.tenant).json()
    assert semantic["results"] and all(
        r["score_type"] == "cosine_similarity" for r in semantic["results"]
    )
    hybrid = _search(client, {"query": MARKER, "mode": "hybrid"}, tenant=world.tenant).json()
    assert hybrid["results"] and all(r["score_type"] == "rrf" for r in hybrid["results"])
    chunk_ids = [r["chunk_id"] for r in hybrid["results"]]
    assert len(chunk_ids) == len(set(chunk_ids))
    ranks = [r["score"] for r in hybrid["results"]]
    assert ranks == sorted(ranks, reverse=True)


def test_embedding_unavailable_is_503_for_semantic_and_hybrid_while_keyword_works(
    world: World,
) -> None:
    client = _client(world, embedder=None)
    for mode in ("semantic", "hybrid"):
        response = _search(client, {"query": MARKER, "mode": mode}, tenant=world.tenant)
        body = _assert_problem(response, 503, "EMBEDDING_UNAVAILABLE")
        assert "Traceback" not in response.text
        assert body["detail"] == (
            "Query embedding is unavailable. Use mode=keyword, which does not need it."
        )
    keyword = _search(client, {"query": MARKER, "mode": "keyword"}, tenant=world.tenant)
    assert keyword.status_code == 200
    assert keyword.json()["results"]


class _RaisingQueryEmbedder(LabelledFakeQueryEmbedder):
    """Provider whose query call fails with a non-EmbeddingError (torch/loader style)."""

    def embed_query(self, query: str) -> list[float]:
        raise RuntimeError("boom /secret/path")


def test_provider_failure_is_503_for_semantic_and_keyword_still_200(world: World) -> None:
    client = _client(world, embedder=_RaisingQueryEmbedder())
    semantic = _search(client, {"query": MARKER, "mode": "semantic"}, tenant=world.tenant)
    body = _assert_problem(semantic, 503, "EMBEDDING_UNAVAILABLE")
    assert "boom" not in semantic.text and "/secret/path" not in semantic.text
    assert body["detail"] == (
        "Query embedding is unavailable. Use mode=keyword, which does not need it."
    )
    keyword = _search(client, {"query": MARKER, "mode": "keyword"}, tenant=world.tenant)
    assert keyword.status_code == 200, keyword.text
    assert keyword.json()["results"]


def test_no_match_is_200_with_empty_results(world: World) -> None:
    response = _search(
        _client(world),
        {"query": "nothingmatchesthisqueryxyz", "mode": "keyword"},
        tenant=world.tenant,
    )
    assert response.status_code == 200
    assert response.json()["results"] == []
    assert response.json()["next_cursor"] is None
