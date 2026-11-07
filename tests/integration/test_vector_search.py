"""MVP-026: exact dense retrieval and RRF on real PostgreSQL/pgvector.

Controlled vectors, not model output: each marker word in a chunk maps to an orthonormal basis
vector, and the query vector is normalize(e0 + 0.5*e1). Cosine similarities are therefore known:
  alpha (e0): 1/sqrt(1.25) = 0.894427   beta (e1): 0.5/sqrt(1.25) = 0.447214   gamma (e2): 0
These prove ordering, scoring, RRF arithmetic and authorization. They say nothing about semantic
retrieval quality (that is MVP-031 with the real BGE-M3 provider).
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.postgres_search import keyword_candidates
from dkms.adapters.db.scope import ScopeNotFound, resolve_scope, search_read_transaction
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.application.collection_service import CollectionService
from dkms.application.indexing_service import IndexingService
from dkms.application.search_service import SearchHit, SearchService
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION
from dkms.domain.collections import CreateCollectionCommand
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.identity import IdentityContext, Role
from dkms.domain.search import ScoreType, SearchCommand, SearchFilters
from dkms.ports.embeddings import EmbeddingUnavailable, ProfileMismatchError
from fixtures.tokenizers import WordTokenizer
from integration.helpers_indexing import Doc, Env, RealTextParsingStep, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

DIM = 1024
ALPHA_COS = 1.0 / math.sqrt(1.25)
BETA_COS = 0.5 / math.sqrt(1.25)


def _basis(index: int) -> list[float]:
    vector = [0.0] * DIM
    vector[index] = 1.0
    return vector


_MARKERS = {"alphamarker": _basis(0), "betamarker": _basis(1), "gammamarker": _basis(2)}
_UNMARKED = _basis(1000)
QUERY = [0.0] * DIM
QUERY[0] = 1.0 / math.sqrt(1.25)
QUERY[1] = 0.5 / math.sqrt(1.25)


class ControlledEmbedder:
    """Deterministic provider with the seeded profile identity. Test only."""

    def __init__(self) -> None:
        self.model_id = EMBEDDING_MODEL_ID
        self.model_revision = EMBEDDING_MODEL_REVISION
        self.dimensions = DIM
        self.preprocessing_hash = preprocessing_hash()
        self.query_calls = 0
        self.failure: Exception | None = None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [_vector_for(text) for text in texts]

    def embed_query(self, query: str) -> list[float]:
        self.query_calls += 1
        if self.failure is not None:
            raise self.failure
        return list(QUERY)


def _vector_for(text: str) -> list[float]:
    for marker, vector in _MARKERS.items():
        if marker in text:
            return list(vector)
    return list(_UNMARKED)


class ControlledEnv(Env):
    def __init__(self, engine: Engine, store: Any, embedder: ControlledEmbedder) -> None:
        super().__init__(engine, store)
        self.embedder = embedder

    def service(self) -> IndexingService:
        return IndexingService(
            self.uow,
            self.store,
            RealTextParsingStep(),
            TokenAwareChunker(WordTokenizer(), max_chunks=self.settings.max_chunks),
            self.embedder,  # type: ignore[arg-type]
            self.queue,
            self.settings,
            tokenizer_identity="fake-word-tokenizer-v1",
        )


def _identity(tenant: str, user: str, *, admin: bool = False) -> IdentityContext:
    roles = frozenset({Role.DKMS_ADMIN.value}) if admin else frozenset()
    return IdentityContext(tenant_id=tenant, user_id=user, roles=roles, request_id="req-vec")


def _doc(env: Env, tenant: str, owner: str, *, title: str, visibility: str = "PRIVATE") -> Doc:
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


@dataclass
class World:
    env: Env
    embedder: ControlledEmbedder
    sessions: sessionmaker[Session]
    t1: str
    t2: str
    t3: str
    alice: IdentityContext
    bob: IdentityContext
    admin: IdentityContext
    other_alice: IdentityContext
    no_profile: IdentityContext
    chunks: dict[str, UUID]
    versions: dict[str, UUID]
    docs: dict[str, Doc]
    collections: dict[str, UUID]

    def service(self) -> SearchService:
        return SearchService(self.sessions, embedder=self.embedder)  # type: ignore[arg-type]


def _publish(env: Env, doc: Doc, body: str) -> UUID:
    version = env.add_version(doc, data=body.encode("utf-8"))
    env.publish(env.stage_version(doc, version))
    return version


def _chunk_of(env: Env, version_id: UUID) -> UUID:
    rows = env.rows(
        "SELECT c.id FROM chunks c JOIN document_versions v ON v.id = c.document_version_id "
        "AND v.active_index_generation_id = c.index_generation_id WHERE v.id = :v",
        {"v": version_id},
    )
    assert len(rows) == 1, "controlled bodies must produce exactly one active chunk"
    return rows[0][0]


@pytest.fixture
def world(db_engine: Engine, s3_store: Any) -> Iterator[World]:  # noqa: F811
    embedder = ControlledEmbedder()
    env = ControlledEnv(db_engine, s3_store, embedder)
    t1 = f"vec-a-{uuid4().hex[:10]}"
    t2 = f"vec-b-{uuid4().hex[:10]}"
    t3 = f"vec-c-{uuid4().hex[:10]}"
    sessions = build_sessionmaker(db_engine)
    alice = _identity(t1, "alice")
    bob = _identity(t1, "bob")
    admin = _identity(t1, "admin-1", admin=True)
    other_alice = _identity(t2, "alice")
    no_profile = _identity(t3, "carol")

    docs: dict[str, Doc] = {}
    versions: dict[str, UUID] = {}
    chunks: dict[str, UUID] = {}

    docs["A"] = _doc(env, t1, "alice", title="Alpha procedure")
    versions["A"] = _publish(env, docs["A"], "# Alpha\n\nalphamarker alpha procedure text.")
    docs["B"] = _doc(env, t1, "bob", title="Beta private")
    versions["B"] = _publish(env, docs["B"], "# Beta\n\nbetamarker beta procedure text.")
    docs["C"] = _doc(env, t1, "bob", title="Gamma shared", visibility="TENANT")
    versions["C"] = _publish(env, docs["C"], "# Gamma\n\ngammamarker gamma procedure text.")
    docs["F"] = _doc(env, t2, "alice", title="Foreign shared", visibility="TENANT")
    versions["F"] = _publish(env, docs["F"], "# Foreign\n\nalphamarker foreign text.")

    # Staged but never published: its chunks and embeddings exist, its pointer does not.
    docs["S"] = _doc(env, t1, "alice", title="Staged only")
    versions["S"] = env.add_version(docs["S"], data=b"# Staged\n\nalphamarker staged text.")
    env.stage_version(docs["S"], versions["S"])
    # Uploaded only: no job, no generation.
    docs["U"] = _doc(env, t1, "alice", title="Uploaded only")
    versions["U"] = env.add_version(docs["U"], data=b"# Uploaded\n\nalphamarker uploaded text.")

    for key in ("A", "B", "C", "F"):
        chunks[key] = _chunk_of(env, versions[key])
    chunks["S"] = _staged_chunk(env, versions)

    collections_svc = CollectionService(sessions)
    collections: dict[str, UUID] = {}
    for name in ("COL1", "COL2"):
        collections[name] = collections_svc.create(
            alice,
            CreateCollectionCommand(
                name=name, description=None, context_type=None, context_id=None, context_system=None
            ),
        ).id
        collections_svc.attach(alice, collections[name], docs["A"].document_id)

    yield World(
        env=env,
        embedder=embedder,
        sessions=sessions,
        t1=t1,
        t2=t2,
        t3=t3,
        alice=alice,
        bob=bob,
        admin=admin,
        other_alice=other_alice,
        no_profile=no_profile,
        chunks=chunks,
        versions=versions,
        docs=docs,
        collections=collections,
    )


def _staged_chunk(env: Env, versions: dict[str, UUID]) -> UUID:
    rows = env.rows(
        "SELECT id FROM chunks WHERE document_version_id = :v",
        {"v": versions["S"]},
    )
    assert len(rows) == 1
    return rows[0][0]


def _command(
    mode: str,
    *,
    query: str = "alphamarker",
    collections: tuple[UUID, ...] | None = None,
    version_ids: tuple[UUID, ...] = (),
    version_scope: str = "published",
    limit: int = 50,
) -> SearchCommand:
    return SearchCommand(
        query=query,
        mode=mode,  # type: ignore[arg-type]
        filters=SearchFilters(
            collection_ids=collections,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=version_ids,
        ),
        version_scope=version_scope,  # type: ignore[arg-type]
        limit=limit,
    )


def _run(
    world: World,
    identity: IdentityContext,
    mode: str,
    **kwargs: Any,
) -> list[SearchHit]:
    return world.service().search(identity, _command(mode, **kwargs))


def _ids(hits: list[SearchHit]) -> list[UUID]:
    found = [hit.chunk_id for hit in hits]
    assert len(set(found)) == len(found), "a chunk appeared more than once"
    assert [hit.rank for hit in hits] == list(range(1, len(hits) + 1))
    return found


# -- exact cosine ------------------------------------------------------------------------------


def test_semantic_alice_gets_exact_cosine_order_for_visible_chunks(world: World) -> None:
    hits = _run(world, world.alice, "semantic", query="procedure")
    assert _ids(hits) == [world.chunks["A"], world.chunks["C"]]
    assert {h.score_type for h in hits} == {ScoreType.COSINE_SIMILARITY}
    assert hits[0].score == pytest.approx(ALPHA_COS, abs=1e-6)
    assert hits[1].score == pytest.approx(0.0, abs=1e-6)


def test_semantic_admin_gets_alpha_beta_gamma_in_exact_order(world: World) -> None:
    hits = _run(world, world.admin, "semantic", query="procedure")
    assert _ids(hits) == [world.chunks["A"], world.chunks["B"], world.chunks["C"]]
    assert [h.score for h in hits] == pytest.approx([ALPHA_COS, BETA_COS, 0.0], abs=1e-6)


# -- hybrid and keyword ------------------------------------------------------------------------


def test_hybrid_combines_keyword_and_vector_with_hand_calculated_rrf(world: World) -> None:
    # Keyword branch: [A] (only A matches the term). Vector branch: [A, C].
    # A: 1/61 + 1/61 = 2/61   C: 1/62 (absent from keyword contributes 0)
    hits = _run(world, world.alice, "hybrid")
    assert _ids(hits) == [world.chunks["A"], world.chunks["C"]]
    assert {h.score_type for h in hits} == {ScoreType.RRF}
    assert hits[0].score == pytest.approx(2 / 61, abs=1e-12)
    assert hits[1].score == pytest.approx(1 / 62, abs=1e-12)


def test_keyword_mode_returns_lexical_candidates_with_keyword_rank_type(world: World) -> None:
    hits = _run(world, world.alice, "keyword")
    assert _ids(hits) == [world.chunks["A"]]
    assert hits[0].score_type is ScoreType.KEYWORD_RANK
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, _command("keyword"), "published")
        expected = keyword_candidates(session, scope, "alphamarker")
    assert [c.chunk_id for c in expected] == [hit.chunk_id for hit in hits]


def test_keyword_never_calls_provider_and_survives_provider_outage(world: World) -> None:
    world.embedder.failure = EmbeddingUnavailable("model unavailable")
    hits = _run(world, world.alice, "keyword")
    assert _ids(hits) == [world.chunks["A"]]
    assert world.embedder.query_calls == 0
    with pytest.raises(EmbeddingUnavailable):
        _run(world, world.alice, "semantic")
    with pytest.raises(EmbeddingUnavailable):
        _run(world, world.alice, "hybrid")
    # No hidden fallback: the failed modes did not return keyword results.
    assert world.embedder.query_calls == 2


# -- profile and tenant profile -----------------------------------------------------------------


def test_profile_mismatch_is_typed_for_semantic_and_hybrid(world: World) -> None:
    world.embedder.model_revision = "not-the-active-revision"
    with pytest.raises(ProfileMismatchError):
        _run(world, world.alice, "semantic")
    with pytest.raises(ProfileMismatchError):
        _run(world, world.alice, "hybrid")
    hits = _run(world, world.alice, "keyword")
    assert _ids(hits) == [world.chunks["A"]]


def test_tenant_without_active_profile_cannot_run_semantic(world: World) -> None:
    with pytest.raises(ProfileMismatchError):
        _run(world, world.no_profile, "semantic")


# -- authorization regression ------------------------------------------------------------------


def test_semantic_results_never_include_unauthorized_private_staged_or_foreign(
    world: World,
) -> None:
    alice = {h.chunk_id for h in _run(world, world.alice, "semantic", query="procedure")}
    assert alice == {world.chunks["A"], world.chunks["C"]}
    assert world.chunks["B"] not in alice  # bob's private document
    assert world.chunks["F"] not in alice  # another tenant
    assert world.chunks["S"] not in alice  # staged, never published

    bob = {h.chunk_id for h in _run(world, world.bob, "semantic", query="procedure")}
    assert bob == {world.chunks["B"], world.chunks["C"]}  # A is alice's private document

    admin = {h.chunk_id for h in _run(world, world.admin, "semantic", query="procedure")}
    assert admin == {world.chunks["A"], world.chunks["B"], world.chunks["C"]}
    assert world.chunks["F"] not in admin
    assert world.chunks["S"] not in admin

    foreign = {h.chunk_id for h in _run(world, world.other_alice, "semantic", query="procedure")}
    assert foreign == {world.chunks["F"]}


def test_hybrid_keyword_branch_is_authorized_too(world: World) -> None:
    hits = _run(world, world.alice, "hybrid", query="betamarker")
    found = set(_ids(hits))
    assert world.chunks["B"] not in found
    assert found == {world.chunks["A"], world.chunks["C"]}


def test_mixed_collection_filter_with_unknown_id_is_scope_not_found(world: World) -> None:
    unknown = uuid4()
    valid = world.collections["COL1"]
    for mode in ("keyword", "semantic", "hybrid"):
        with pytest.raises(ScopeNotFound):
            _run(world, world.alice, mode, collections=(valid, unknown))


def test_collection_filter_returns_document_once_across_memberships(world: World) -> None:
    both = (world.collections["COL1"], world.collections["COL2"])
    hits = _run(world, world.alice, "hybrid", collections=both)
    assert _ids(hits) == [world.chunks["A"]]
    assert hits[0].score == pytest.approx(2 / 61, abs=1e-12)
    semantic = _run(world, world.alice, "semantic", collections=both)
    assert _ids(semantic) == [world.chunks["A"]]


def test_explicit_version_scope_restricts_vector_candidates(world: World) -> None:
    hits = _run(
        world,
        world.alice,
        "semantic",
        query="procedure",
        version_ids=(world.versions["A"],),
        version_scope="explicit",
    )
    assert _ids(hits) == [world.chunks["A"]]
    with pytest.raises(ScopeNotFound):
        _run(
            world,
            world.alice,
            "semantic",
            query="procedure",
            version_ids=(world.versions["B"],),
            version_scope="explicit",
        )


def test_hits_are_never_a_bare_score_and_always_name_their_type(world: World) -> None:
    for mode, expected in (
        ("keyword", ScoreType.KEYWORD_RANK),
        ("semantic", ScoreType.COSINE_SIMILARITY),
        ("hybrid", ScoreType.RRF),
    ):
        hits = _run(world, world.admin, mode, query="procedure")
        assert hits, mode
        assert {h.score_type for h in hits} == {expected}
