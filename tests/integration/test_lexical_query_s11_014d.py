"""S11-014d: query side of lexical and identifier search on real PostgreSQL.

Content is built through the real S11-014c write path (IndexingService and PublicationService via
``Env``). The only exception is the legacy-chunk test, which replays the Stage 1 INSERT text to
create a chunk indexed before S11-014c. Fakes: the deterministic 1024-dim embedder and the word
tokenizer, as in the other indexing tests. They prove relational, scope and ranking-structure
behaviour only, never retrieval quality (no golden corpus here).
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db import postgres_search
from dkms.adapters.db.postgres_search import (
    IDENTIFIER_CANDIDATE_LIMIT,
    IdentifierCandidate,
    KeywordCandidate,
    exact_identifier_chunks_stmt,
    identifier_candidates,
    keyword_candidates,
)
from dkms.adapters.db.repositories import indexing as indexing_repository
from dkms.adapters.db.repositories.indexing import language_config_for
from dkms.adapters.db.scope import (
    eligible_chunks_stmt,
    resolve_scope,
    search_read_transaction,
)
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import original_object_key
from dkms.application.search_service import SearchService
from dkms.domain.identity import IdentityContext, Role
from dkms.domain.search import ScoreType, SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, FakeEmbedder, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

GP_BODY = "# Expediente\n\nEl expediente GP-2026-0142 queda en tramite municipal."
GP_NEAR_BODY = "# Expediente vecino\n\nEl expediente GP-2026-0143 tambien esta en tramite."
EDIF_BODY = "# Obra\n\nLa edificación principal requiere licencia previa."
CAMION_BODY = "# Logistica\n\nEl camión llega al depósito del puerto cada día."
BOE_BODY = "# Publicacion\n\nLa norma consta publicada en BOE-A-2015-10565 de esta semana."
CAD_BODY = "# Catastro\n\nLa parcela figura con referencia 1234567VK3413E0001JH en el registro."
CAD_NEAR_BODY = "# Catastro vecino\n\nLa parcela figura con referencia 1234567VK3413E0001JX."
PARTIAL_BODY = "# Expediente parcial\n\nEl expediente GP-2026-0142 figura sin cambios."
EXACT_SHORT_BODY = "# Expediente corto\n\nEl expediente GP-2026-014 consta en el acta."
ZON_BODY = "# Ordenanza\n\nLa ordenanza ZON-2024-001 regula los retiros laterales."
ENGLISH_BODIES = (
    "# Variance procedures\n\nThe applicant files the variance request for review.",
    "# Permit review\n\nPermits are reviewed by the board after each inspection.",
    "# Appeals\n\nAppeals follow the standard review and inspections are scheduled.",
)
ADVERSARIAL_QUERIES = (
    "'; DROP TABLE chunks;--",
    "x' OR '1'='1",
    "%_\\",
    "GP-2026-0142'); DELETE FROM chunk_identifiers; --",
    "ñandú 😀 日本語 GP-2026-0142",
    "a:* & b | !c <-> d",
    "(" * 500,
    "A" * 1024,
    "GP-2026-0142 " * 90,
)
PUNCTUATION_QUERIES = ("!!! ???", "...", "--", "- - -", "(())", "??", "/#:")


# Stage 1 INSERT text (before S11-014c): no search_vector_simple column, FTS in the chunk's own
# language config (search_config = language_config_for, patched in the legacy test).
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


class QueryEmbedder(FakeEmbedder):
    """Constant unit vector for the query side (hybrid mode). Same profile as the indexing fake."""

    def embed_query(self, query: str) -> list[float]:
        value = 1.0 / (1024**0.5)
        return [value] * 1024


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


def _identity(tenant: str, user: str, *, admin: bool = False) -> IdentityContext:
    roles = frozenset({Role.DKMS_ADMIN.value}) if admin else frozenset()
    return IdentityContext(tenant_id=tenant, user_id=user, roles=roles, request_id="req-014d")


def _prepare(
    env: Env,
    tenant: str,
    owner: str,
    *,
    title: str,
    language: str,
    visibility: str = "PRIVATE",
    refs: tuple[tuple[str, str], ...] = (),
) -> Doc:
    doc = env.new_document(tenant=tenant, owner=owner)
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET title = :title, language = :lang, visibility = :vis "
                "WHERE tenant_id = :t AND id = :d"
            ),
            {
                "title": title,
                "lang": language,
                "vis": visibility,
                "t": tenant,
                "d": doc.document_id,
            },
        )
        for ref_type, ref_id in refs:
            conn.execute(
                text(
                    "INSERT INTO document_references (tenant_id, document_id, ref_type, ref_id) "
                    "VALUES (:t, :d, :rt, :ri)"
                ),
                {"t": tenant, "d": doc.document_id, "rt": ref_type, "ri": ref_id},
            )
    return doc


def _named_version(env: Env, doc: Doc, body: str, filename: str) -> UUID:
    data = body.encode("utf-8")
    number = len(doc.versions) + 1
    version_id = uuid4()
    key = original_object_key(doc.tenant, doc.document_id, version_id)
    env.store.put_stream(
        key,
        io.BytesIO(data),
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        content_type="text/markdown",
    )
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                "created_by) VALUES (:id, :t, :d, :n, :key, :sha, :size, 'text/markdown', :fn, "
                "'QUEUED', 'alice')"
            ),
            {
                "id": version_id,
                "t": doc.tenant,
                "d": doc.document_id,
                "n": number,
                "key": key,
                "sha": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "fn": filename,
            },
        )
    doc.versions.append(version_id)
    return version_id


def _publish_doc(
    env: Env,
    tenant: str,
    owner: str,
    *,
    title: str,
    body: str,
    language: str = "es",
    visibility: str = "PRIVATE",
    refs: tuple[tuple[str, str], ...] = (),
    filename: str = "guide.md",
) -> tuple[Doc, UUID]:
    doc = _prepare(
        env, tenant, owner, title=title, language=language, visibility=visibility, refs=refs
    )
    version = _named_version(env, doc, body, filename)
    env.publish(env.stage_version(doc, version))
    return doc, version


def _chunks_of(env: Env, version_id: UUID) -> list[UUID]:
    rows = env.rows(
        "SELECT c.id FROM chunks c JOIN document_versions v "
        "ON v.id = c.document_version_id "
        "AND v.active_index_generation_id = c.index_generation_id "
        "WHERE v.id = :v ORDER BY c.ordinal",
        {"v": version_id},
    )
    return [row[0] for row in rows]


def _first_chunk(env: Env, version_id: UUID) -> UUID:
    chunks = _chunks_of(env, version_id)
    assert chunks, "the version must have an active generation with chunks"
    return chunks[0]


def _command(query: str, *, mode: str = "keyword", limit: int = 50) -> SearchCommand:
    return SearchCommand(
        query=query,
        mode=mode,  # type: ignore[arg-type]
        filters=SearchFilters(
            collection_ids=None,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=limit,
    )


def _service(sessions: sessionmaker[Session], *, embedder: object | None = None) -> SearchService:
    return SearchService(sessions, embedder=embedder)  # type: ignore[arg-type]


def _hits(
    service: SearchService, identity: IdentityContext, query: str, *, mode: str = "keyword"
) -> list[UUID]:
    return [hit.chunk_id for hit in service.search(identity, _command(query, mode=mode))]


def _keyword(
    sessions: sessionmaker[Session], identity: IdentityContext, query: str
) -> list[KeywordCandidate]:
    """The lexical statement alone (the SQL under test), uncapped by the user limit."""
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, identity, _command(query), "published")
        return keyword_candidates(session, scope, query, limit=1000)


def _identifiers(
    sessions: sessionmaker[Session], identity: IdentityContext, query: str
) -> list[IdentifierCandidate]:
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, identity, _command(query), "published")
        return identifier_candidates(session, scope, query, limit=IDENTIFIER_CANDIDATE_LIMIT)


def _in_snapshot_threshold(
    sessions: sessionmaker[Session], identity: IdentityContext, query: str
) -> tuple[list[IdentifierCandidate], str]:
    """Identifier candidates and the threshold GUC as seen by the same snapshot transaction."""
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, identity, _command(query), "published")
        found = identifier_candidates(session, scope, query)
        shown = session.execute(text("SHOW pg_trgm.similarity_threshold")).scalar_one()
    return found, shown


@dataclass
class Tenant:
    name: str
    alice: IdentityContext
    bob: IdentityContext
    admin: IdentityContext


def _tenant(prefix: str) -> Tenant:
    name = f"{prefix}-{uuid4().hex[:10]}"
    return Tenant(
        name=name,
        alice=_identity(name, "alice"),
        bob=_identity(name, "bob"),
        admin=_identity(name, "admin-1", admin=True),
    )


# -- accent folding ------------------------------------------------------------------------------


def test_unaccented_spanish_query_finds_accented_text_through_dkms_es(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("acc-es")
    _, version = _publish_doc(env, t.name, "alice", title="Obra", body=EDIF_BODY)
    chunk = _first_chunk(env, version)
    assert env.scalar(
        "SELECT search_vector_simple IS NOT NULL FROM chunks WHERE id = :c", {"c": chunk}
    )
    for query in ("edificacion", "EDIFICACION", "edificación"):
        assert chunk in [c.chunk_id for c in _keyword(sessions, t.alice, query)], query


def test_simple_config_folds_accents_for_und_chunks(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("acc-und")
    _, version = _publish_doc(
        env, t.name, "alice", title="Logistica", body=CAMION_BODY, language="und"
    )
    chunk = _first_chunk(env, version)
    assert env.scalar("SELECT language_config FROM chunks WHERE id = :c", {"c": chunk}) == "simple"
    for query in ("camion", "depósito"):
        assert chunk in [c.chunk_id for c in _keyword(sessions, t.alice, query)], query


def test_legacy_chunk_keeps_matching_an_accented_word_through_its_own_config(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chunk indexed by the Stage 1 path (NULL search_vector_simple) still matches via spanish."""
    sessions = build_sessionmaker(env.engine)
    t = _tenant("legacy")
    monkeypatch.setattr(indexing_repository, "_INSERT_CHUNK_SQL", LEGACY_INSERT_CHUNK_SQL)
    monkeypatch.setattr(indexing_repository, "identifier_rows_for_batch", lambda **_: [])
    monkeypatch.setattr(indexing_repository, "lexical_config_for", language_config_for)
    _, version = _publish_doc(env, t.name, "alice", title="Obra antigua", body=EDIF_BODY)
    chunk = _first_chunk(env, version)
    assert env.scalar("SELECT search_vector_simple IS NULL FROM chunks WHERE id = :c", {"c": chunk})
    assert (
        env.scalar("SELECT count(*) FROM chunk_identifiers WHERE chunk_id = :c", {"c": chunk}) == 0
    )
    assert chunk in [c.chunk_id for c in _keyword(sessions, t.alice, "edificación")]


def test_english_queries_match_no_worse_than_the_stage1_predicate(env: Env) -> None:
    """Every chunk the Stage 1 english predicate matched is still matched (superset)."""
    sessions = build_sessionmaker(env.engine)
    t = _tenant("en-cmp")
    for n, body in enumerate(ENGLISH_BODIES):
        _publish_doc(env, t.name, "alice", title=f"English {n}", body=body, language="en")
    queries = ("permitting", "permit", "variance", "appeals", "inspection", "applicant")
    matched_something = False
    for query in queries:
        with search_read_transaction(sessions) as session:
            scope = resolve_scope(session, t.alice, _command(query), "published")
            eligible = {row.id for row in session.scalars(eligible_chunks_stmt(scope))}
            legacy = {
                row[0]
                for row in session.execute(
                    text(
                        "SELECT id FROM chunks WHERE tenant_id = :t "
                        "AND language_config = 'english' "
                        "AND search_vector @@ websearch_to_tsquery('english', :q)"
                    ),
                    {"t": t.name, "q": query},
                )
            } & eligible
        new = {c.chunk_id for c in _keyword(sessions, t.alice, query)}
        assert legacy <= new, query
        matched_something = matched_something or bool(legacy)
    assert matched_something, "the English comparison must exercise real matches"


# -- identifier variants and kinds ---------------------------------------------------------------


@pytest.mark.parametrize("mode", ["keyword", "hybrid"])
def test_three_forms_of_one_permit_number_rank_its_chunk_first(env: Env, mode: str) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("gp")
    _, target = _publish_doc(env, t.name, "alice", title="Expediente", body=GP_BODY)
    _publish_doc(env, t.name, "alice", title="Vecino", body=GP_NEAR_BODY)
    _publish_doc(
        env,
        t.name,
        "alice",
        title="Ruido",
        body="# Ruido\n\n" + "2026 0142 gp expediente tramite " * 12,
    )
    target_chunk = _first_chunk(env, target)
    service = _service(sessions, embedder=QueryEmbedder() if mode == "hybrid" else None)
    for query in ("GP 2026/0142", "gp-2026-0142", "GP20260142"):
        hits = service.search(t.alice, _command(query, mode=mode))
        assert hits and hits[0].chunk_id == target_chunk, query
        assert hits[0].score_type == (ScoreType.RRF if mode == "hybrid" else ScoreType.KEYWORD_RANK)


def test_boe_identifier_in_several_forms_finds_its_chunk_first(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("boe")
    _, target = _publish_doc(env, t.name, "alice", title="Norma", body=BOE_BODY)
    _publish_doc(env, t.name, "alice", title="Otra", body="# Otra\n\nBOE de otra fecha 2015.")
    target_chunk = _first_chunk(env, target)
    service = _service(sessions)
    for query in ("BOE-A-2015-10565", "BOE–A–2015–10565", "BOEA201510565"):
        assert _hits(service, t.alice, query)[0] == target_chunk, query


def test_cadastral_reference_returns_its_document_first(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("cad")
    _, target = _publish_doc(env, t.name, "alice", title="Parcela", body=CAD_BODY)
    _publish_doc(env, t.name, "alice", title="Parcela vecina", body=CAD_NEAR_BODY)
    service = _service(sessions)
    target_document = env.scalar(
        "SELECT document_id FROM document_versions WHERE id = :v", {"v": target}
    )
    for query in ("1234567VK3413E0001JH", "1234567vk3413e0001jh"):
        hits = _hits(service, t.alice, query)
        assert hits, query
        owner_document = env.scalar("SELECT document_id FROM chunks WHERE id = :c", {"c": hits[0]})
        assert owner_document == target_document, query


def test_document_reference_finds_the_first_chunk_of_its_document(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("docref")
    _, target = _publish_doc(
        env,
        t.name,
        "alice",
        title="Registro",
        body="# Registro\n\nLos asientos del registro se listan por fecha.",
        refs=(("PERMIT", "PRM-778"),),
    )
    _publish_doc(env, t.name, "alice", title="Otro", body="# Otro\n\nTexto sin relacion.")
    candidates = _identifiers(sessions, t.alice, "PRM-778")
    assert [c.chunk_id for c in candidates] == [_first_chunk(env, target)]
    assert candidates[0].exact_match is True


# -- trigram fallback ------------------------------------------------------------------------------


def test_partial_identifier_finds_the_chunk_only_when_no_exact_row_exists(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("tri")
    _, partial = _publish_doc(env, t.name, "alice", title="Parcial", body=PARTIAL_BODY)
    partial_chunk = _first_chunk(env, partial)
    service = _service(sessions)

    # GP-2026-014 (norm GP2026014) has no exact row: the trigram fallback finds GP20260142.
    found = _identifiers(sessions, t.alice, "GP-2026-014")
    assert [c.chunk_id for c in found] == [partial_chunk]
    assert found[0].exact_match is False
    assert found[0].similarity >= 0.6
    assert _hits(service, t.alice, "GP-2026-014") == [partial_chunk]

    # After an exact GP-2026-014 exists in scope, the fallback for that norm is not used.
    _, exact = _publish_doc(env, t.name, "alice", title="Corto", body=EXACT_SHORT_BODY)
    exact_chunk = _first_chunk(env, exact)
    found = _identifiers(sessions, t.alice, "GP-2026-014")
    assert [c.chunk_id for c in found] == [exact_chunk]
    assert found[0].exact_match is True
    assert partial_chunk not in [c.chunk_id for c in found]


def test_exact_identifier_ranks_above_trigram_identifier(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("tri-order")
    _publish_doc(env, t.name, "alice", title="Parcial", body=PARTIAL_BODY)
    _, exact = _publish_doc(env, t.name, "alice", title="Corto", body=EXACT_SHORT_BODY)
    exact_chunk = _first_chunk(env, exact)
    # GP-2026-014 is exact (in EXACT_SHORT_BODY). GP-2026-01 has no exact row and is a prefix of the
    # longer stored GP20260142 (partial body), so it falls back to trigram. The exact chunk must
    # come first. A full-length norm such as GP20260141 would not fall back (see the sibling tests).
    found = _identifiers(sessions, t.alice, "GP-2026-014 GP-2026-01")
    assert found[0].chunk_id == exact_chunk and found[0].exact_match is True
    assert [c.exact_match for c in found] == [True] * (len(found) - 1) + [False]
    assert len(found) == 2, "the trigram chunk is the partial document, the exact one is first"
    assert len({c.chunk_id for c in found}) == len(found)


def test_full_length_sibling_identifier_never_matches_by_trigram(env: Env) -> None:
    """MVP030CENV2 is similar to MVP030CENV1 (above 0.6) but equal in length: no fallback."""
    sessions = build_sessionmaker(env.engine)
    t = _tenant("sibling")
    _publish_doc(
        env,
        t.name,
        "alice",
        title="Marcador",
        body="# Marcador\n\nIndex marker mvp030cenv1 parcelsurvey.",
    )
    similarity = float(env.scalar("SELECT similarity('MVP030CENV1', 'MVP030CENV2')"))
    assert similarity >= 0.6, similarity
    service = _service(sessions)
    assert _identifiers(sessions, t.alice, "mvp030cenv2") == []
    assert _hits(service, t.alice, "mvp030cenv2") == []


def test_equal_length_near_miss_identifier_returns_nothing(env: Env) -> None:
    """GP-2026-0143 is similar to the stored GP-2026-0142 (above 0.6) but not a prefix: nothing."""
    sessions = build_sessionmaker(env.engine)
    t = _tenant("near")
    _, version = _publish_doc(env, t.name, "alice", title="Expediente", body=GP_BODY)
    similarity = float(env.scalar("SELECT similarity('GP20260142', 'GP20260143')"))
    assert similarity >= 0.6, similarity
    service = _service(sessions)
    assert _identifiers(sessions, t.alice, "GP-2026-0143") == []
    assert _hits(service, t.alice, "GP-2026-0143") == []
    # The exact identifier of the same document is still found.
    assert _hits(service, t.alice, "GP-2026-0142") == [_first_chunk(env, version)]


def test_similarity_threshold_is_point_six_inside_the_snapshot(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("thr")
    _publish_doc(env, t.name, "alice", title="Parcial", body=PARTIAL_BODY)
    # Measured on PostgreSQL: GP2026 against GP20260142 is about 0.5. Between the default 0.3 and
    # the 0.6 threshold, so only the threshold decides the result.
    similarity = float(env.scalar("SELECT similarity('GP20260142', 'GP2026')"))
    assert 0.3 < similarity < 0.6
    found, shown = _in_snapshot_threshold(sessions, t.alice, "GP-2026-014")
    assert found, "a fallback statement ran in this transaction"
    assert shown == "0.6"
    assert _identifiers(sessions, t.alice, "GP-2026") == []


# -- scope: tenant, owner, hidden documents --------------------------------------------------------


def test_cross_tenant_identifier_never_leaks_in_either_direction(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    mine = _tenant("leak-a")
    theirs = _tenant("leak-b")
    _, mine_v = _publish_doc(env, mine.name, "alice", title="Mio", body=GP_BODY)
    _, theirs_v = _publish_doc(
        env, theirs.name, "alice", title="Suyo", body=GP_BODY, visibility="TENANT"
    )
    mine_chunk, theirs_chunk = _first_chunk(env, mine_v), _first_chunk(env, theirs_v)
    service = _service(sessions)
    assert [c.chunk_id for c in _identifiers(sessions, mine.alice, "GP-2026-0142")] == [mine_chunk]
    assert [c.chunk_id for c in _identifiers(sessions, theirs.alice, "GP-2026-0142")] == [
        theirs_chunk
    ]
    assert _hits(service, mine.alice, "GP-2026-0142") == [mine_chunk]
    assert _hits(service, theirs.alice, "GP-2026-0142") == [theirs_chunk]


def test_private_document_of_another_user_never_appears_via_identifier(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("priv")
    _, alice_v = _publish_doc(env, t.name, "alice", title="Alice", body=GP_BODY)
    _, bob_v = _publish_doc(
        env, t.name, "bob", title="Bob", body=GP_NEAR_BODY.replace("0143", "0142")
    )
    alice_chunk, bob_chunk = _first_chunk(env, alice_v), _first_chunk(env, bob_v)
    service = _service(sessions)
    alice_ids = _hits(service, t.alice, "GP-2026-0142")
    assert bob_chunk not in alice_ids
    assert alice_chunk in alice_ids
    assert bob_chunk in _hits(service, t.bob, "GP-2026-0142")
    assert bob_chunk in _hits(service, t.admin, "GP-2026-0142")


def test_hidden_documents_do_not_change_the_result_list(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("count")
    _publish_doc(env, t.name, "alice", title="Alice", body=GP_BODY)
    _publish_doc(env, t.name, "alice", title="Permiso", body="# Permiso\n\nPermiso general.")
    service = _service(sessions)
    before = {q: _hits(service, t.alice, q) for q in ("GP-2026-0142", "permiso")}
    _publish_doc(env, t.name, "bob", title="Bob", body=GP_BODY)
    after = {q: _hits(service, t.alice, q) for q in ("GP-2026-0142", "permiso")}
    assert after == before
    assert len(after["GP-2026-0142"]) == 1


# -- query shape ---------------------------------------------------------------------------------


def test_punctuation_only_queries_return_no_candidates(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("punct")
    _publish_doc(env, t.name, "alice", title="Expediente", body=GP_BODY)
    service = _service(sessions)
    for query in PUNCTUATION_QUERIES:
        assert _hits(service, t.alice, query) == [], query
        assert _identifiers(sessions, t.alice, query) == [], query


def test_adversarial_queries_do_not_raise_and_leave_the_data_intact(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("adv")
    _publish_doc(env, t.name, "alice", title="Expediente", body=GP_BODY)
    service = _service(sessions, embedder=QueryEmbedder())
    before = env.scalar("SELECT count(*) FROM chunk_identifiers")
    for query in ADVERSARIAL_QUERIES:
        assert isinstance(_hits(service, t.alice, query), list), query[:40]
        assert isinstance(_hits(service, t.alice, query, mode="hybrid"), list), query[:40]
    assert env.scalar("SELECT count(*) FROM chunk_identifiers") == before
    assert _hits(service, t.alice, "GP-2026-0142")


def test_identifier_lookup_can_use_the_tenant_norm_btree(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t = _tenant("plan")
    _publish_doc(env, t.name, "alice", title="Expediente", body=GP_BODY)
    command = _command("GP-2026-0142")
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, t.alice, command, "published")
        compiled = exact_identifier_chunks_stmt(scope, ("GP20260142",)).compile(
            dialect=postgresql.psycopg.dialect()
        )
        session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in session.connection().exec_driver_sql(
                "EXPLAIN " + str(compiled), compiled.params
            )
        )
    assert "ix_chunk_identifiers_tenant_norm" in plan, plan


def test_lexical_and_identifier_statements_hold_the_shared_scope_once(env: Env) -> None:
    """Each statement applies the eligibility joins and predicates exactly once (no bypass)."""
    t = _tenant("shape")
    command = _command("GP-2026-0142")
    with search_read_transaction(build_sessionmaker(env.engine)) as session:
        scope = resolve_scope(session, t.alice, command, "published")
        identifier_sql = str(
            exact_identifier_chunks_stmt(scope, ("GP20260142",)).compile(
                dialect=postgresql.psycopg.dialect()
            )
        )
        lexical_sql = str(
            postgres_search.keyword_candidates_stmt(scope, "GP-2026-0142").compile(
                dialect=postgresql.psycopg.dialect()
            )
        )
    assert identifier_sql.count("index_generations.status = ") == 1
    assert identifier_sql.count("documents.search_version_id = document_versions.id") == 1
    assert lexical_sql.count("index_generations.status = ") == 2
    assert "chunk_identifiers.identifier_norm = ANY" in identifier_sql


# -- sanity for the fixtures -----------------------------------------------------------------------


def test_identifier_test_corpus_has_the_expected_identifier_rows(env: Env) -> None:
    t = _tenant("rows")
    _, v = _publish_doc(env, t.name, "alice", title="Expediente", body=GP_BODY)
    chunk = _first_chunk(env, v)
    norms = {
        row[0]
        for row in env.rows(
            "SELECT identifier_norm FROM chunk_identifiers WHERE chunk_id = :c", {"c": chunk}
        )
    }
    assert "GP20260142" in norms
