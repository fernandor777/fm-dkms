"""MVP-026: exact dense retrieval and RRF on real PostgreSQL/pgvector.

Controlled vectors, not model output: each marker word in a chunk maps to an orthonormal basis
vector, and the query vector is normalize(e0 + 0.5*e1). Cosine similarities are therefore known:
  alpha (e0): 1/sqrt(1.25) = 0.894427   beta (e1): 0.5/sqrt(1.25) = 0.447214   gamma (e2): 0
These prove ordering, scoring, RRF arithmetic and authorization. They say nothing about semantic
retrieval quality (that is MVP-031 with the real BGE-M3 provider).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.postgres_search import keyword_candidates
from dkms.adapters.db.postgres_vector import (
    VECTOR_CANDIDATE_LIMIT,
    count_other_profile_generations,
    load_active_profile,
    vector_candidates,
)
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


# -- profile change (generations built under a non-active profile) -----------------------------

SEARCH_LOGGER = "dkms.application.search"
EXCLUDED_WARNING = (
    "vector search excluded %d READY generation(s) built under a non-active embedding profile"
)


def _switch_active_profile(env: Env, tenant: str) -> UUID:
    """Deactivate the tenant's active profile and activate a new row with the same identity.

    The identity is copied on purpose: the only difference the test exercises is the profile ID
    stored on the generations. Returns the previous (now inactive) profile ID.
    """
    new_profile = uuid4()
    with env.engine.begin() as conn:
        old = conn.execute(
            text("SELECT id FROM embedding_profiles WHERE tenant_id = :t AND active"),
            {"t": tenant},
        ).scalar_one()
        conn.execute(
            text("UPDATE embedding_profiles SET active = false WHERE tenant_id = :t AND id = :o"),
            {"t": tenant, "o": old},
        )
        conn.execute(
            text(
                "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                "VALUES (:p, :t, :m, :r, 1024, true, 'cosine', :fp, true)"
            ),
            {
                "p": new_profile,
                "t": tenant,
                "m": EMBEDDING_MODEL_ID,
                "r": EMBEDDING_MODEL_REVISION,
                "fp": preprocessing_hash(),
            },
        )
    return old


@dataclass
class ProfileChangeTenant:
    tenant: str
    identity: IdentityContext
    old_profile: UUID
    new_profile: UUID
    old_doc: Doc
    new_doc: Doc
    collection: UUID


def _profile_change_tenant(
    env: Env, sessions: sessionmaker[Session], tag: str, *, extra_old_docs: int = 0
) -> ProfileChangeTenant:
    """One tenant: old-profile READY generations first, then the active profile changes.

    The old document is published while profile P1 is active; P1 is then deactivated and P2 is
    activated, and the new document is published under P2. Both are private to alice and attached
    to one collection.
    """
    tenant = f"vec-pc-{tag}-{uuid4().hex[:8]}"
    identity = _identity(tenant, "alice")
    old_doc = _doc(env, tenant, "alice", title="Old profile procedure")
    _publish(env, old_doc, "# Old\n\nbetamarker procedure text.")
    for index in range(extra_old_docs):
        extra = _doc(env, tenant, "alice", title=f"Extra old {index}")
        _publish(env, extra, f"# Extra\n\nbetamarker extra {index} procedure text.")
    old_profile = _switch_active_profile(env, tenant)
    new_doc = _doc(env, tenant, "alice", title="New profile procedure")
    _publish(env, new_doc, "# New\n\nalphamarker procedure text.")
    new_profile = _active_profile_id(env, tenant)
    collection = (
        CollectionService(sessions)
        .create(
            identity,
            CreateCollectionCommand(
                name="PC", description=None, context_type=None, context_id=None, context_system=None
            ),
        )
        .id
    )
    for doc in (old_doc, new_doc):
        CollectionService(sessions).attach(identity, collection, doc.document_id)
    return ProfileChangeTenant(
        tenant=tenant,
        identity=identity,
        old_profile=old_profile,
        new_profile=new_profile,
        old_doc=old_doc,
        new_doc=new_doc,
        collection=collection,
    )


def _active_profile_id(env: Env, tenant: str) -> UUID:
    return env.rows(
        "SELECT id FROM embedding_profiles WHERE tenant_id = :t AND active", {"t": tenant}
    )[0][0]


@pytest.fixture
def profile_env(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,  # noqa: F811
) -> Iterator[tuple[ControlledEnv, sessionmaker[Session]]]:
    env = ControlledEnv(db_engine, s3_store, ControlledEmbedder())
    yield env, build_sessionmaker(db_engine)


def _chunk_ids_of(hits: list[SearchHit]) -> set[UUID]:
    return {hit.chunk_id for hit in hits}


def test_profile_change_semantic_omits_old_profile_generation(
    profile_env: tuple[ControlledEnv, sessionmaker[Session]],
) -> None:
    env, sessions = profile_env
    pc = _profile_change_tenant(env, sessions, "a")
    service = SearchService(sessions, embedder=env.embedder)  # type: ignore[arg-type]
    cols = (pc.collection,)

    semantic = service.search(
        pc.identity, _command("semantic", query="procedure", collections=cols)
    )
    assert _chunk_ids_of(semantic) == {_chunk_of(env, pc.new_doc.versions[0])}
    assert {h.score_type for h in semantic} == {ScoreType.COSINE_SIMILARITY}


def test_profile_change_keyword_returns_both_generations(
    profile_env: tuple[ControlledEnv, sessionmaker[Session]],
) -> None:
    env, sessions = profile_env
    pc = _profile_change_tenant(env, sessions, "b")
    service = SearchService(sessions, embedder=env.embedder)  # type: ignore[arg-type]
    cols = (pc.collection,)

    keyword = service.search(pc.identity, _command("keyword", query="procedure", collections=cols))
    assert _chunk_ids_of(keyword) == {
        _chunk_of(env, pc.old_doc.versions[0]),
        _chunk_of(env, pc.new_doc.versions[0]),
    }
    assert {h.score_type for h in keyword} == {ScoreType.KEYWORD_RANK}


def test_profile_change_hybrid_ranks_old_generation_by_keyword_branch_only(
    profile_env: tuple[ControlledEnv, sessionmaker[Session]],
) -> None:
    env, sessions = profile_env
    pc = _profile_change_tenant(env, sessions, "c")
    service = SearchService(sessions, embedder=env.embedder)  # type: ignore[arg-type]
    cols = (pc.collection,)
    old_chunk = _chunk_of(env, pc.old_doc.versions[0])
    new_chunk = _chunk_of(env, pc.new_doc.versions[0])

    keyword = service.search(pc.identity, _command("keyword", query="procedure", collections=cols))
    keyword_rank = {hit.chunk_id: hit.rank for hit in keyword}
    hybrid = service.search(pc.identity, _command("hybrid", query="procedure", collections=cols))

    assert _chunk_ids_of(hybrid) == {old_chunk, new_chunk}
    assert {h.score_type for h in hybrid} == {ScoreType.RRF}
    by_id = {h.chunk_id: h for h in hybrid}
    # Old generation: keyword branch only, so the score is exactly 1/(60 + keyword rank).
    assert by_id[old_chunk].score == 1.0 / (60 + keyword_rank[old_chunk])
    # New generation: in both branches (vector rank 1 and its keyword rank).
    assert by_id[new_chunk].score == 1.0 / (60 + keyword_rank[new_chunk]) + 1.0 / 61


def test_profile_change_warning_is_logged_once_with_count_only(
    profile_env: tuple[ControlledEnv, sessionmaker[Session]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    env, sessions = profile_env
    pc = _profile_change_tenant(env, sessions, "d")
    service = SearchService(sessions, embedder=env.embedder)  # type: ignore[arg-type]
    cols = (pc.collection,)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=SEARCH_LOGGER):
        service.search(pc.identity, _command("semantic", query="procedure", collections=cols))
    records = [r for r in caplog.records if r.name == SEARCH_LOGGER]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.args == (1,)
    assert record.getMessage() == EXCLUDED_WARNING % 1
    text_out = record.getMessage() + repr(record.args)
    for forbidden in (
        pc.tenant,
        str(pc.old_doc.document_id),
        str(pc.new_doc.document_id),
        "procedure",
    ):
        assert forbidden not in text_out

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=SEARCH_LOGGER):
        service.search(pc.identity, _command("keyword", query="procedure", collections=cols))
    assert [r for r in caplog.records if r.name == SEARCH_LOGGER] == []


def test_no_profile_change_warning_when_every_generation_matches(
    profile_env: tuple[ControlledEnv, sessionmaker[Session]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    env, sessions = profile_env
    tenant = f"vec-pc-clean-{uuid4().hex[:8]}"
    identity = _identity(tenant, "alice")
    doc = _doc(env, tenant, "alice", title="Only active profile")
    _publish(env, doc, "# Clean\n\nalphamarker procedure text.")
    service = SearchService(sessions, embedder=env.embedder)  # type: ignore[arg-type]

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=SEARCH_LOGGER):
        hits = service.search(identity, _command("semantic", query="procedure"))
        service.search(identity, _command("hybrid", query="procedure"))
    assert _chunk_ids_of(hits) == {_chunk_of(env, doc.versions[0])}
    assert [r for r in caplog.records if r.name == SEARCH_LOGGER] == []


def test_other_tenant_mismatch_never_changes_the_count(
    profile_env: tuple[ControlledEnv, sessionmaker[Session]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    env, sessions = profile_env
    mine = _profile_change_tenant(env, sessions, "e")
    _profile_change_tenant(env, sessions, "f-other", extra_old_docs=2)  # two mismatches elsewhere

    with search_read_transaction(sessions) as session:
        scope = resolve_scope(
            session,
            mine.identity,
            _command("semantic", query="procedure", collections=(mine.collection,)),
            "published",
        )
        count = count_other_profile_generations(
            session, scope, embedding_profile_id=mine.new_profile
        )
        active, _ = load_active_profile(session, mine.tenant)
    assert active == mine.new_profile
    assert count == 1

    service = SearchService(sessions, embedder=env.embedder)  # type: ignore[arg-type]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=SEARCH_LOGGER):
        service.search(
            mine.identity, _command("semantic", query="procedure", collections=(mine.collection,))
        )
    records = [r for r in caplog.records if r.name == SEARCH_LOGGER]
    assert [r.args for r in records] == [(1,)]


# -- review-fix group 4: controlled angles (fake vectors, ordering and scope only) --------------

_ANGLE_RE = re.compile(r"anglestep(\d+)")
ANGLE_STEP_RADIANS = 0.01


def _angle_vector(steps: int) -> list[float]:
    """Unit vector at angle ``steps * 0.01`` rad from e0 (the query direction)."""
    theta = steps * ANGLE_STEP_RADIANS
    vector = [0.0] * DIM
    vector[0] = math.cos(theta)
    vector[1] = math.sin(theta)
    return vector


class AngleEmbedder(ControlledEmbedder):
    """Fake provider (test only). A chunk token ``anglestepN`` places it at N*0.01 rad.

    The query is e0 (angle 0), so cosine distance ``1 - cos(N*0.01)`` strictly increases with N:
    the nearest chunk is the smallest N. Deterministic and labelled fake; no model output.
    """

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text_value in texts:
            match = _ANGLE_RE.search(text_value)
            if match is None:
                raise AssertionError("AngleEmbedder chunk needs an anglestep token")
            vectors.append(_angle_vector(int(match.group(1))))
        return vectors

    def embed_query(self, query: str) -> list[float]:
        self.query_calls += 1
        return _angle_vector(0)


def _angle_doc(
    env: Env,
    tenant: str,
    owner: str,
    *,
    title: str,
    steps: int,
    visibility: str = "PRIVATE",
) -> Doc:
    doc = _doc(env, tenant, owner, title=title, visibility=visibility)
    _publish(env, doc, f"# {title}\n\nanglestep{steps} filler text.")
    return doc


def _search_service(env: ControlledEnv, engine_sessions: sessionmaker[Session]) -> SearchService:
    return SearchService(engine_sessions, embedder=env.embedder)  # type: ignore[arg-type]


def _in_scope_vector_ids(
    sessions: sessionmaker[Session], identity: IdentityContext, tenant: str, limit: int
) -> list[UUID]:
    """Uncapped (test-only limit) vector candidates for ``identity``, same scope as production."""
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, identity, _command("semantic"), "published")
        profile_id, _ = load_active_profile(session, tenant)
        rows = vector_candidates(
            session, scope, _angle_vector(0), embedding_profile_id=profile_id, limit=limit
        )
    return [row.chunk_id for row in rows]


def test_vector_cap_is_applied_after_scope_and_unauthorized_rows_never_fill_it(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,  # noqa: F811
) -> None:
    env = ControlledEnv(db_engine, s3_store, AngleEmbedder())
    sessions = build_sessionmaker(db_engine)
    t1 = f"vec-cap-a-{uuid4().hex[:10]}"
    t2 = f"vec-cap-b-{uuid4().hex[:10]}"
    alice = _identity(t1, "alice")

    # Nearer than every in-scope chunk (steps 1..7), each one unauthorized for alice.
    _angle_doc(env, t2, "alice", title="Foreign near 1", steps=1, visibility="TENANT")
    _angle_doc(env, t2, "alice", title="Foreign near 5", steps=5, visibility="TENANT")
    _angle_doc(env, t1, "bob", title="Bob private near 2", steps=2)
    _angle_doc(env, t1, "bob", title="Bob private near 3", steps=3)
    # Staging generation: chunks and embeddings exist, the generation is not READY.
    staged = _doc(env, t1, "alice", title="Staged near 4")
    staged_version = env.add_version(staged, data=b"# Staged\n\nanglestep4 filler text.")
    env.stage_version(staged, staged_version)
    # Archived after publication (lifecycle excluded).
    archived = _angle_doc(env, t1, "alice", title="Archived near 6", steps=6)
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET lifecycle_status = 'ARCHIVED' "
                "WHERE tenant_id = :t AND id = :d"
            ),
            {"t": t1, "d": archived.document_id},
        )
    # Uploaded only: no chunks, no embeddings.
    env.add_version(_doc(env, t1, "alice", title="Unindexed"), data=b"anglestep7 unindexed.")

    # In scope (60 chunks): alice private for even steps, bob TENANT-visible for odd steps.
    in_scope: dict[int, UUID] = {}
    for steps in range(10, 70):
        owner = "alice" if steps % 2 == 0 else "bob"
        visibility = "PRIVATE" if steps % 2 == 0 else "TENANT"
        doc = _angle_doc(
            env, t1, owner, title=f"In scope {steps}", steps=steps, visibility=visibility
        )
        in_scope[steps] = _chunk_of(env, doc.versions[0])

    unlimited = _in_scope_vector_ids(sessions, alice, t1, limit=1000)
    assert unlimited == [in_scope[steps] for steps in range(10, 70)], "scope before any LIMIT"

    hits = _search_service(env, sessions).search(alice, _command("semantic", query="cap"))
    expected = [in_scope[steps] for steps in range(10, 60)]
    assert _ids(hits) == expected
    assert len(hits) == VECTOR_CANDIDATE_LIMIT
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
    assert {h.score_type for h in hits} == {ScoreType.COSINE_SIMILARITY}


def test_explicit_version_vector_limit_applies_after_requested_versions_including_superseded(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,  # noqa: F811
) -> None:
    env = ControlledEnv(db_engine, s3_store, AngleEmbedder())
    sessions = build_sessionmaker(db_engine)
    t1 = f"vec-exp-{uuid4().hex[:10]}"
    alice = _identity(t1, "alice")

    superseded = _angle_doc(env, t1, "alice", title="Superseded", steps=5)
    superseded_v1 = superseded.versions[0]
    superseded_v2 = _publish(env, superseded, "# Superseded v2\n\nanglestep1 newer text.")
    assert env.pointers(superseded)[0] == superseded_v2, "v1 must now be superseded"
    requested_next = _angle_doc(env, t1, "alice", title="Requested next", steps=6)
    requested_far = _angle_doc(env, t1, "alice", title="Requested far", steps=7)
    _angle_doc(env, t1, "alice", title="Unrequested near", steps=2)
    _angle_doc(env, t1, "alice", title="Unrequested mid", steps=3)

    requested = (superseded_v1, requested_next.versions[0], requested_far.versions[0])
    hits = _search_service(env, sessions).search(
        alice,
        _command("semantic", query="x", version_ids=requested, version_scope="explicit", limit=2),
    )
    assert _ids(hits) == [
        _chunk_of(env, superseded_v1),
        _chunk_of(env, requested_next.versions[0]),
    ]

    with search_read_transaction(sessions) as session:
        scope = resolve_scope(
            session,
            alice,
            _command("semantic", version_ids=requested, version_scope="explicit"),
            "explicit",
        )
        profile_id, _ = load_active_profile(session, t1)
        explicit_all = vector_candidates(
            session, scope, _angle_vector(0), embedding_profile_id=profile_id, limit=1000
        )
    assert [row.chunk_id for row in explicit_all] == [
        _chunk_of(env, superseded_v1),
        _chunk_of(env, requested_next.versions[0]),
        _chunk_of(env, requested_far.versions[0]),
    ]
    assert _chunk_of(env, superseded_v2) not in {row.chunk_id for row in explicit_all}


def test_hybrid_with_disagreeing_keyword_and_vector_orders_has_exact_rrf_and_uuid_tie_break(
    db_engine: Engine,  # noqa: F811
    s3_store: Any,  # noqa: F811
) -> None:
    """Keyword order [X, K2, Y]; vector order [Y, Z, X, K2]. Z is vector-only.

    RRF (k=60): X = 1/61 + 1/63 = Y (exact tie, broken by chunk ID ASC); K2 = 1/62 + 1/64;
    Z = 1/62. Expected final order: the X/Y pair in UUID order, then K2, then Z.
    """
    env = ControlledEnv(db_engine, s3_store, AngleEmbedder())
    sessions = build_sessionmaker(db_engine)
    t1 = f"vec-rrf-{uuid4().hex[:10]}"
    alice = _identity(t1, "alice")

    # X: exact title match (keyword rank 1) and vector rank 3.
    x_doc = _angle_doc(env, t1, "alice", title="Zorblax", steps=3)
    # K2: many term occurrences (keyword rank 2) and vector rank 4.
    k2_doc = _doc(env, t1, "alice", title="Filler notes")
    _publish(env, k2_doc, "# Filler notes\n\nzorblax zorblax zorblax zorblax zorblax anglestep4")
    # Y: the term once in a long text (keyword rank 3) and vector rank 1.
    y_doc = _doc(env, t1, "alice", title="Plain record")
    _publish(
        env,
        y_doc,
        "# Plain record\n\nzorblax appears once in this longer sentence with many other filler "
        "words to lower the density anglestep1.",
    )
    # Z: no keyword match (vector only) and vector rank 2.
    z_doc = _angle_doc(env, t1, "alice", title="Vector only", steps=2)
    x, y = _chunk_of(env, x_doc.versions[0]), _chunk_of(env, y_doc.versions[0])
    k2, z = _chunk_of(env, k2_doc.versions[0]), _chunk_of(env, z_doc.versions[0])

    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, alice, _command("hybrid", query="zorblax"), "published")
        keyword_order = [c.chunk_id for c in keyword_candidates(session, scope, "zorblax")]
        profile_id, _ = load_active_profile(session, t1)
        vector_order = [
            row.chunk_id
            for row in vector_candidates(
                session, scope, _angle_vector(0), embedding_profile_id=profile_id, limit=50
            )
        ]
    assert keyword_order == [x, k2, y], "precondition: keyword rank 1/2/3"
    assert vector_order[:4] == [y, z, x, k2], "precondition: vector rank 1/2/3/4"

    hits = _search_service(env, sessions).search(alice, _command("hybrid", query="zorblax"))
    xy_pair = sorted([x, y])  # equal RRF scores: chunk ID ASC decides
    assert _ids(hits) == [*xy_pair, k2, z]
    by_id = {hit.chunk_id: hit for hit in hits}
    assert by_id[x].score == pytest.approx(1 / 61 + 1 / 63, abs=1e-12)
    assert by_id[y].score == pytest.approx(1 / 63 + 1 / 61, abs=1e-12)
    assert by_id[k2].score == pytest.approx(1 / 62 + 1 / 64, abs=1e-12)
    assert by_id[z].score == pytest.approx(1 / 62, abs=1e-12)
    assert {hit.score_type for hit in hits} == {ScoreType.RRF}
