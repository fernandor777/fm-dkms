"""MVP-025: lexical and exact-identifier candidates on real PostgreSQL.

Seeds real published generations through IndexingService/PublicationService (via Env), a staged
but unpublished generation, an uploaded-only version and collection membership through
CollectionService. Original filenames are inserted directly because the immutable-original
trigger forbids changing them after upload. Fakes are the same as the other indexing tests
(deterministic embedder, word tokenizer): this proves lexical and authorization behaviour only,
not retrieval quality.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.postgres_search import (
    KEYWORD_CANDIDATE_LIMIT,
    KeywordCandidate,
    keyword_candidates,
)
from dkms.adapters.db.scope import (
    eligible_chunks_stmt,
    resolve_scope,
    search_read_transaction,
)
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import original_object_key
from dkms.application.collection_service import CollectionService
from dkms.domain.collections import CreateCollectionCommand
from dkms.domain.identity import IdentityContext, Role
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Doc, Env, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

ES_BODY = (
    "# Permisos de construcción\n\n"
    "El solicitante presenta los planos para el permiso de construcción.\n\n"
    "## Requisitos\n\nLas construcciones nuevas requieren inspección previa."
)
EN_BODY = (
    "# Variance procedures\n\n"
    "The applicant files the variance request. Permits are reviewed by the board.\n\n"
    "## Appeals\n\nAppeals follow the standard review."
)
CODE_BODY = (
    "# Zoning reference\n\nSetbacks apply to every lot.\n\n"
    "## Rule\n\nReference ZON-2024-001 governs setbacks in zone R1."
)
WEAK_BODY = (
    "# Setback notes\n\nSetbacks depend on the zone.\n\n"
    "## Margin\n\nThe margin note reads zon 2024 001 beside the setbacks."
)
TITLE_BODY = "# Overview\n\nThis page mentions permits only."
REF_ONLY_BODY = "# Register\n\nRegister entries are listed by date only."
FILENAME_BODY = "# Master plan\n\nThe master plan covers blocks A and B."
PRIVATE_BOB_BODY = "# Quark privado\n\nDocumento privado de bob sobre Quark."
SHARED_BOB_BODY = "# Quark compartido\n\nDocumento compartido por bob sobre Quark."
FOREIGN_BODY = "# Quark extranjero\n\nDocumento de otro tenant sobre Quark."
STAGED_BODY = "# Catastro Quark\n\nVersion preparada pero no publicada."
LONG_BODY = "# Long manual\n\n" + "\n\n".join(
    f"## Seccion {i}\n\nmanual parrafo {i} detalle." for i in range(120)
)
INJECTION_QUERIES = (
    "'; DROP TABLE chunks;--",
    "x' OR '1'='1",
    "%",
    "_",
    "%_\\",
    'a & b | !c :* <-> "unbalanced',
    "--",
    "!!! ??? ...",
    "the and of",
    "de la y",
)


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


def _identity(tenant: str, user: str, *, admin: bool = False) -> IdentityContext:
    roles = frozenset({Role.DKMS_ADMIN.value}) if admin else frozenset()
    return IdentityContext(tenant_id=tenant, user_id=user, roles=roles, request_id="req-lex")


def _prepare(
    env: Env,
    tenant: str,
    owner: str,
    *,
    title: str,
    language: str,
    visibility: str = "PRIVATE",
    doc_type: str | None = None,
    refs: tuple[tuple[str, str], ...] = (),
) -> Doc:
    doc = env.new_document(tenant=tenant, owner=owner)
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET title = :title, language = :lang, visibility = :vis, "
                "doc_type = :dt WHERE tenant_id = :t AND id = :d"
            ),
            {
                "title": title,
                "lang": language,
                "vis": visibility,
                "dt": doc_type,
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


def _named_version(env: Env, doc: Doc, data: bytes, filename: str) -> UUID:
    """Insert the next QUEUED version with a chosen original filename (test-only insert)."""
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


def _publish(env: Env, doc: Doc, body: str, filename: str = "guide.md") -> UUID:
    version = _named_version(env, doc, body.encode("utf-8"), filename)
    staged = env.stage_version(doc, version)
    env.publish(staged)
    return version


@dataclass
class Corpus:
    env: Env
    sessions: sessionmaker[Session]
    t1: str
    t2: str
    alice: IdentityContext
    bob: IdentityContext
    admin: IdentityContext
    other_alice: IdentityContext
    docs: dict[str, Doc]
    versions: dict[str, UUID]
    collections: dict[str, UUID]

    def chunks_of(self, version_key: str) -> list[UUID]:
        rows = self.env.rows(
            "SELECT c.id FROM chunks c JOIN document_versions v "
            "ON v.id = c.document_version_id "
            "AND v.active_index_generation_id = c.index_generation_id "
            "WHERE v.id = :v ORDER BY c.ordinal",
            {"v": self.versions[version_key]},
        )
        return [row[0] for row in rows]

    def first_chunk_of(self, version_key: str) -> UUID:
        return self.chunks_of(version_key)[0]


@pytest.fixture
def corpus(env: Env) -> Iterator[Corpus]:
    t1 = f"lex-a-{uuid4().hex[:10]}"
    t2 = f"lex-b-{uuid4().hex[:10]}"
    sessions = build_sessionmaker(env.engine)
    collections_svc = CollectionService(sessions)
    alice = _identity(t1, "alice")
    bob = _identity(t1, "bob")
    admin = _identity(t1, "admin-1", admin=True)
    other_alice = _identity(t2, "alice")

    docs: dict[str, Doc] = {}
    versions: dict[str, UUID] = {}

    docs["ES"] = _prepare(
        env,
        t1,
        "alice",
        title="Solicitud de permiso de construcción",
        language="es",
        doc_type="permit",
    )
    versions["ES"] = _publish(env, docs["ES"], ES_BODY, filename="solicitud-construccion.md")

    docs["EN"] = _prepare(env, t1, "alice", title="Zoning Variance Procedures", language="en")
    versions["EN"] = _publish(env, docs["EN"], EN_BODY, filename="variance-guide.md")

    docs["CODE"] = _prepare(
        env,
        t1,
        "alice",
        title="Zoning code reference",
        language="und",
        doc_type="code",
        refs=(("CODE", "ZON-2024-001"),),
    )
    versions["CODE"] = _publish(env, docs["CODE"], CODE_BODY, filename="zon_2024_001_ref.md")

    docs["WEAK"] = _prepare(env, t1, "alice", title="Setback notes", language="en")
    versions["WEAK"] = _publish(env, docs["WEAK"], WEAK_BODY, filename="notes.md")

    docs["TITLE"] = _prepare(env, t1, "alice", title="Setbacks", language="en")
    versions["TITLE"] = _publish(env, docs["TITLE"], TITLE_BODY, filename="title.md")

    docs["REF"] = _prepare(
        env,
        t1,
        "alice",
        title="Permit register",
        language="en",
        doc_type="register",
        refs=(("PERMIT", "PRM-778"),),
    )
    versions["REF"] = _publish(env, docs["REF"], REF_ONLY_BODY, filename="register.md")

    docs["FN"] = _prepare(env, t1, "alice", title="Plan maestro", language="en")
    versions["FN"] = _publish(env, docs["FN"], FILENAME_BODY, filename="Plan-Maestro_v2.PDF")

    docs["LONG"] = _prepare(env, t1, "alice", title="Long manual", language="en")
    versions["LONG"] = _publish(env, docs["LONG"], LONG_BODY, filename="long.md")

    docs["BOB"] = _prepare(env, t1, "bob", title="Quark privado", language="es")
    versions["BOB"] = _publish(env, docs["BOB"], PRIVATE_BOB_BODY)

    docs["SHARED"] = _prepare(
        env, t1, "bob", title="Quark compartido", language="es", visibility="TENANT"
    )
    versions["SHARED"] = _publish(env, docs["SHARED"], SHARED_BOB_BODY)

    docs["FOREIGN"] = _prepare(
        env, t2, "alice", title="Quark extranjero", language="es", visibility="TENANT"
    )
    versions["FOREIGN"] = _publish(env, docs["FOREIGN"], FOREIGN_BODY)

    # Title matches but nothing is published: uploaded only, and staged only.
    docs["UPLOADED"] = _prepare(env, t1, "alice", title="Catastro Quark sin indexar", language="es")
    versions["UPLOADED"] = _named_version(env, docs["UPLOADED"], STAGED_BODY.encode(), "u.md")
    docs["STAGED"] = _prepare(env, t1, "alice", title="Catastro Quark preparado", language="es")
    versions["STAGED"] = _named_version(env, docs["STAGED"], STAGED_BODY.encode(), "s.md")
    env.stage_version(docs["STAGED"], versions["STAGED"])

    collections: dict[str, UUID] = {}
    collections["ZON"] = collections_svc.create(
        alice,
        CreateCollectionCommand(
            name="ZON", description=None, context_type=None, context_id=None, context_system=None
        ),
    ).id
    collections_svc.attach(alice, collections["ZON"], docs["CODE"].document_id)

    yield Corpus(
        env=env,
        sessions=sessions,
        t1=t1,
        t2=t2,
        alice=alice,
        bob=bob,
        admin=admin,
        other_alice=other_alice,
        docs=docs,
        versions=versions,
        collections=collections,
    )


def lex(
    corpus: Corpus,
    identity: IdentityContext,
    query: str,
    *,
    collections: tuple[UUID, ...] | None = None,
    version_ids: tuple[UUID, ...] = (),
    version_scope: str = "published",
) -> list[KeywordCandidate]:
    command = SearchCommand(
        query=query,
        mode="keyword",
        filters=SearchFilters(
            collection_ids=collections,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=version_ids,
        ),
        version_scope=version_scope,  # type: ignore[arg-type]
        limit=KEYWORD_CANDIDATE_LIMIT,
    )
    with search_read_transaction(corpus.sessions) as session:
        scope = resolve_scope(session, identity, command, version_scope)  # type: ignore[arg-type]
        return keyword_candidates(session, scope, query)


def ids(candidates: list[KeywordCandidate]) -> list[UUID]:
    return [c.chunk_id for c in candidates]


def assert_contract(candidates: list[KeywordCandidate]) -> None:
    """Unique chunks, contiguous 1-based positions, ordering exact DESC, score DESC, id ASC."""
    assert len(set(ids(candidates))) == len(candidates), "a chunk appeared more than once"
    assert [c.rank_position for c in candidates] == list(range(1, len(candidates) + 1))
    for prev, cur in zip(candidates, candidates[1:], strict=False):
        assert prev.exact_match >= cur.exact_match
        if prev.exact_match == cur.exact_match:
            assert prev.keyword_score >= cur.keyword_score
            if prev.keyword_score == cur.keyword_score:
                assert str(prev.chunk_id) < str(cur.chunk_id)


# -- Spanish and English stemming ----------------------------------------------------------------


def test_spanish_plural_and_uppercase_stem_to_the_spanish_chunk(corpus: Corpus) -> None:
    found = ids(lex(corpus, corpus.alice, "PERMISOS"))
    assert set(found) & set(corpus.chunks_of("ES"))


def test_spanish_accented_term_matches_case_insensitively(corpus: Corpus) -> None:
    found = ids(lex(corpus, corpus.alice, "CONSTRUCCIÓN"))
    assert set(found) & set(corpus.chunks_of("ES"))


def test_english_inflection_stems_to_english_chunk(corpus: Corpus) -> None:
    found = ids(lex(corpus, corpus.alice, "permitting"))
    assert set(found) & set(corpus.chunks_of("EN"))


def test_english_stopword_only_query_is_empty_not_an_error(corpus: Corpus) -> None:
    assert lex(corpus, corpus.alice, "the and of") == []


# -- exact identifiers rank above weaker lexical matches -----------------------------------------


def test_code_identifier_exact_hit_is_flagged_and_ordered_first(corpus: Corpus) -> None:
    candidates = lex(corpus, corpus.alice, "ZON-2024-001")
    assert_contract(candidates)
    code_ids = set(corpus.chunks_of("CODE"))
    code = [c for c in candidates if c.chunk_id in code_ids]
    assert code, "reference ZON-2024-001 must be found"
    assert all(c.exact_match for c in code)
    # Exact candidates precede every non-exact candidate in the ordering.
    first_non_exact = next((i for i, c in enumerate(candidates) if not c.exact_match), None)
    if first_non_exact is not None:
        assert all(c.exact_match for c in candidates[:first_non_exact])


def test_exact_title_ranks_above_fts_only_hits(corpus: Corpus) -> None:
    # "Setbacks" is the title of TITLE (exact). CODE and WEAK contain "setbacks" in their text
    # only (FTS-only, not exact).
    candidates = lex(corpus, corpus.alice, "setbacks")
    assert_contract(candidates)
    title_ids = set(corpus.chunks_of("TITLE"))
    weak_ids = set(corpus.chunks_of("WEAK")) | set(corpus.chunks_of("CODE"))
    title = [c for c in candidates if c.chunk_id in title_ids]
    fts_only = [c for c in candidates if c.chunk_id in weak_ids]
    assert title and all(c.exact_match for c in title)
    assert fts_only and all(not c.exact_match for c in fts_only)
    assert max(c.rank_position for c in title) < min(c.rank_position for c in fts_only)


def test_reference_only_match_anchors_on_first_active_chunk(corpus: Corpus) -> None:
    candidates = lex(corpus, corpus.alice, "PRM-778")
    assert_contract(candidates)
    assert len(candidates) == 1
    anchor = candidates[0]
    assert anchor.chunk_id == corpus.first_chunk_of("REF")
    assert anchor.exact_match is True
    assert anchor.keyword_score == 0.0


def test_original_filename_exact_hit_is_case_insensitive_and_exact(corpus: Corpus) -> None:
    candidates = lex(corpus, corpus.alice, "plan-maestro_v2.pdf")
    assert_contract(candidates)
    fn_ids = set(corpus.chunks_of("FN"))
    hits = [c for c in candidates if c.chunk_id in fn_ids]
    assert hits and all(c.exact_match for c in hits)


def test_title_exact_hit_is_case_insensitive(corpus: Corpus) -> None:
    candidates = lex(corpus, corpus.alice, "ZONING   variance PROCEDURES")
    assert_contract(candidates)
    en_ids = set(corpus.chunks_of("EN"))
    assert any(c.chunk_id in en_ids and c.exact_match for c in candidates)


def test_wildcards_and_injection_strings_are_literal_values(corpus: Corpus) -> None:
    for payload in INJECTION_QUERIES:
        candidates = lex(corpus, corpus.alice, payload)
        assert_contract(candidates)
    # The corpus is intact after the hostile queries.
    assert corpus.env.scalar("SELECT count(*) FROM chunks") > 0
    assert lex(corpus, corpus.alice, "%") == []
    assert lex(corpus, corpus.alice, "_") == []


def test_punctuation_only_and_stopword_only_queries_return_empty(corpus: Corpus) -> None:
    for query in ("!!! ??? ...", "--", "de la y", "the and of"):
        assert lex(corpus, corpus.alice, query) == []


# -- authorization, unindexed documents and filters (same scope as MVP-024) ---------------------


def test_unindexed_and_staged_title_matches_produce_no_chunks(corpus: Corpus) -> None:
    assert lex(corpus, corpus.alice, "Catastro Quark") == []
    assert lex(corpus, corpus.alice, "Quark sin indexar") == []
    staged = set(
        row[0]
        for row in corpus.env.rows(
            "SELECT id FROM chunks WHERE document_version_id = :v",
            {"v": corpus.versions["STAGED"]},
        )
    )
    assert staged, "the staged generation must hold chunks to make this check meaningful"
    assert not set(ids(lex(corpus, corpus.alice, "Quark"))) & staged


def test_private_document_of_another_owner_is_invisible(corpus: Corpus) -> None:
    alice_ids = set(ids(lex(corpus, corpus.alice, "Quark")))
    assert not alice_ids & set(corpus.chunks_of("BOB"))
    assert set(corpus.chunks_of("SHARED")) <= alice_ids
    bob_ids = set(ids(lex(corpus, corpus.bob, "Quark")))
    assert set(corpus.chunks_of("BOB")) <= bob_ids


def test_other_tenant_never_leaks(corpus: Corpus) -> None:
    for identity in (corpus.alice, corpus.bob, corpus.admin):
        assert not set(ids(lex(corpus, identity, "Quark"))) & set(corpus.chunks_of("FOREIGN"))
    assert set(ids(lex(corpus, corpus.other_alice, "Quark"))) == set(corpus.chunks_of("FOREIGN"))


def test_admin_sees_private_document_of_owner_in_same_tenant(corpus: Corpus) -> None:
    assert set(corpus.chunks_of("BOB")) <= set(ids(lex(corpus, corpus.admin, "Quark")))


def test_collection_filter_is_identical_to_scope(corpus: Corpus) -> None:
    zon = corpus.collections["ZON"]
    found = lex(corpus, corpus.alice, "ZON-2024-001", collections=(zon,))
    assert_contract(found)
    assert found and set(ids(found)) <= set(corpus.chunks_of("CODE"))
    # "setbacks" matches CODE and WEAK by FTS; the collection filter keeps only CODE.
    setbacks = ids(lex(corpus, corpus.alice, "setbacks", collections=(zon,)))
    assert setbacks and set(setbacks) <= set(corpus.chunks_of("CODE"))
    assert set(ids(lex(corpus, corpus.alice, "setbacks"))) & set(corpus.chunks_of("WEAK"))


def test_explicit_version_filter_is_identical_to_scope(corpus: Corpus) -> None:
    code_version = corpus.versions["CODE"]
    found = lex(
        corpus, corpus.alice, "ZON-2024-001", version_ids=(code_version,), version_scope="explicit"
    )
    assert_contract(found)
    assert set(ids(found)) <= set(corpus.chunks_of("CODE"))
    assert found


def test_candidates_are_a_subset_of_the_eligible_scope(corpus: Corpus) -> None:
    for identity in (corpus.alice, corpus.bob, corpus.admin):
        command = SearchCommand(
            query="Quark",
            mode="keyword",
            filters=SearchFilters(None, (), None, None, ()),
            version_scope="published",
            limit=KEYWORD_CANDIDATE_LIMIT,
        )
        with search_read_transaction(corpus.sessions) as session:
            scope = resolve_scope(session, identity, command, "published")
            eligible = {row.id for row in session.scalars(eligible_chunks_stmt(scope))}
            found = set(ids(keyword_candidates(session, scope, "Quark")))
        assert found <= eligible


def test_result_is_capped_at_fifty_and_has_no_total(corpus: Corpus) -> None:
    command = SearchCommand(
        query="manual",
        mode="keyword",
        filters=SearchFilters(None, (), None, None, ()),
        version_scope="published",
        limit=KEYWORD_CANDIDATE_LIMIT,
    )
    eligible_long = len(corpus.chunks_of("LONG"))
    assert eligible_long > KEYWORD_CANDIDATE_LIMIT
    with search_read_transaction(corpus.sessions) as session:
        scope = resolve_scope(session, corpus.alice, command, "published")
        found = keyword_candidates(session, scope, "manual")
    assert len(found) == KEYWORD_CANDIDATE_LIMIT
    assert_contract(found)


# -- index usability -------------------------------------------------------------------------------


def test_gin_indexes_exist_and_are_usable_with_seqscan_disabled(corpus: Corpus) -> None:
    gin_rows = corpus.env.rows(
        "SELECT i.relname, am.amname FROM pg_index x "
        "JOIN pg_class i ON i.oid = x.indexrelid "
        "JOIN pg_am am ON am.oid = i.relam "
        "WHERE i.relname IN ('ix_chunks_search_vector', 'ix_chunks_identifier_vector')"
    )
    assert sorted(gin_rows) == [
        ("ix_chunks_identifier_vector", "gin"),
        ("ix_chunks_search_vector", "gin"),
    ]
    # Tiny fixture: no fixed plan is asserted. Only that the GIN index can serve the exact
    # predicate form used by the lexical query (same expressions, bound parameters) once
    # sequential scans are disabled.
    predicate = text(
        "SELECT count(*) FROM chunks "
        "WHERE language_config = 'spanish' "
        "AND search_vector @@ websearch_to_tsquery(CAST(:cfg AS regconfig), :q)"
    )
    with corpus.sessions() as session, session.begin():
        session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in session.execute(
                text("EXPLAIN " + predicate.text), {"cfg": "spanish", "q": "permiso"}
            )
        )
    assert "ix_chunks_search_vector" in plan, plan


# -- review-fix group 4: isolated scenarios (each test has its own cloned database) ------------
#
# Fakes: the deterministic 1024-dim embedder and word tokenizer from helpers_indexing. Lexical
# results depend only on text, language config and relational state, never on the embedder.


def _keyword(
    sessions: sessionmaker[Session],
    identity: IdentityContext,
    query: str,
    *,
    limit: int = KEYWORD_CANDIDATE_LIMIT,
    collections: tuple[UUID, ...] | None = None,
    document_types: tuple[str, ...] = (),
    reference: tuple[str, str] | None = None,
    version_ids: tuple[UUID, ...] = (),
    version_scope: str = "published",
) -> list[KeywordCandidate]:
    """Run the lexical statement through the real scope (the test-only ``limit`` is uncapped)."""
    command = SearchCommand(
        query=query,
        mode="keyword",
        filters=SearchFilters(
            collection_ids=collections,
            document_types=document_types,
            reference_type=reference[0] if reference else None,
            reference_id=reference[1] if reference else None,
            version_ids=version_ids,
        ),
        version_scope=version_scope,  # type: ignore[arg-type]
        limit=KEYWORD_CANDIDATE_LIMIT,
    )
    with search_read_transaction(sessions) as session:
        scope = resolve_scope(session, identity, command, version_scope)  # type: ignore[arg-type]
        return keyword_candidates(session, scope, query, limit=limit)


def _active_chunks(env: Env, version_id: UUID) -> list[UUID]:
    rows = env.rows(
        "SELECT c.id FROM chunks c JOIN document_versions v "
        "ON v.id = c.document_version_id "
        "AND v.active_index_generation_id = c.index_generation_id "
        "WHERE v.id = :v ORDER BY c.ordinal",
        {"v": version_id},
    )
    return [row[0] for row in rows]


def _matching_active_chunks(env: Env, version_id: UUID) -> set[UUID]:
    """Active chunks whose content contains the term (a test oracle, not the SQL under test)."""
    rows = env.rows(
        "SELECT c.id FROM chunks c JOIN document_versions v "
        "ON v.id = c.document_version_id "
        "AND v.active_index_generation_id = c.index_generation_id "
        "WHERE v.id = :v AND c.content ILIKE '%zorblax%'",
        {"v": version_id},
    )
    return {row[0] for row in rows}


def _anchor_of(env: Env, version_id: UUID) -> UUID:
    chunks = _active_chunks(env, version_id)
    assert chunks, "the version must have an active generation with chunks"
    return chunks[0]


def _publish_doc(
    env: Env,
    tenant: str,
    owner: str,
    *,
    title: str,
    body: str,
    filename: str = "guide.md",
    language: str = "en",
    visibility: str = "PRIVATE",
    doc_type: str | None = None,
    refs: tuple[tuple[str, str], ...] = (),
) -> tuple[Doc, UUID]:
    doc = _prepare(
        env,
        tenant,
        owner,
        title=title,
        language=language,
        visibility=visibility,
        doc_type=doc_type,
        refs=refs,
    )
    version = _publish(env, doc, body, filename=filename)
    return doc, version


def _ts_score(env: Env, chunk_id: UUID, query: str) -> float:
    """Same expression as ``_keyword_score`` for an English chunk: the greater of both ranks."""
    value = env.scalar(
        "SELECT greatest(ts_rank_cd(search_vector, websearch_to_tsquery('english', :q)), "
        "ts_rank_cd(identifier_vector, websearch_to_tsquery('simple', :q))) "
        "FROM chunks WHERE id = :c",
        {"q": query, "c": chunk_id},
    )
    return float(value)


# -- item 1: keyword cap after scope (nearer-but-unauthorized rows) -------------------------------


def test_keyword_cap_is_applied_after_scope_and_unauthorized_rows_never_fill_it(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t1 = f"lex-cap-a-{uuid4().hex[:10]}"
    t2 = f"lex-cap-b-{uuid4().hex[:10]}"
    alice = _identity(t1, "alice")
    loud = "# Loud {n}\n\nzorblax zorblax zorblax zorblax zorblax zorblax."

    # Unauthorized and scoring HIGHER than every in-scope chunk: repeated term, short text.
    unauthorized: list[UUID] = []
    for n in range(2):
        _, v = _publish_doc(
            env, t2, "alice", title=f"Foreign loud {n}", body=loud.format(n=n), visibility="TENANT"
        )
        unauthorized.append(_anchor_of(env, v))
        _, v = _publish_doc(env, t1, "bob", title=f"Bob loud {n}", body=loud.format(n=n))
        unauthorized.append(_anchor_of(env, v))
    staged = _prepare(env, t1, "alice", title="Staged loud", language="en")
    staged_version = _named_version(env, staged, loud.format(n=9).encode(), "staged.md")
    env.stage_version(staged, staged_version)
    unauthorized.extend(_active_or_staged_chunks(env, staged_version))

    in_scope: list[UUID] = []
    for n in range(60):
        _, v = _publish_doc(
            env,
            t1,
            "alice",
            title=f"Ledger {n}",
            body=f"# Ledger {n}\n\nThe zorblax entry {n} is recorded with ordinary words.",
        )
        in_scope.append(_anchor_of(env, v))

    # Precondition: every unauthorized row outranks every in-scope row for this query.
    best_in_scope = max(_ts_score(env, c, "zorblax") for c in in_scope)
    assert min(_ts_score(env, c, "zorblax") for c in unauthorized) > best_in_scope

    full = _keyword(sessions, alice, "zorblax", limit=1000)
    assert_contract(full)
    assert set(ids(full)) == set(in_scope), "scope before LIMIT: exactly the 60 in-scope rows"
    assert not set(ids(full)) & set(unauthorized)

    capped = _keyword(sessions, alice, "zorblax")
    assert_contract(capped)
    assert len(capped) == KEYWORD_CANDIDATE_LIMIT
    assert ids(capped) == ids(full)[:KEYWORD_CANDIDATE_LIMIT]
    assert not set(ids(capped)) & set(unauthorized)


def _active_or_staged_chunks(env: Env, version_id: UUID) -> list[UUID]:
    return [
        row[0]
        for row in env.rows(
            "SELECT id FROM chunks WHERE document_version_id = :v", {"v": version_id}
        )
    ]


# -- item 2: explicit versions, superseded, limit applied last -----------------------------------


def test_keyword_explicit_versions_with_superseded_version_and_limit_last(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    t1 = f"lex-exp-{uuid4().hex[:10]}"
    alice = _identity(t1, "alice")

    def parts(label: str) -> bytes:
        return (
            f"# {label}\n\n"
            + "\n\n".join(
                f"## Part {i}\n\nzorblax clause {i} governs the {label} text." for i in range(12)
            )
        ).encode()

    def publish_version(doc: Doc, label: str, filename: str) -> UUID:
        version = _named_version(env, doc, parts(label), filename)
        env.publish(env.stage_version(doc, version))
        return version

    d = _prepare(env, t1, "alice", title="Superseded doc", language="en")
    d_v1 = publish_version(d, "superseded-v1", "d-v1.md")
    d_v2 = publish_version(d, "superseded-v2", "d-v2.md")
    assert env.pointers(d)[0] == d_v2, "v1 must be superseded"

    e = _prepare(env, t1, "alice", title="Requested E", language="en")
    e_v1 = publish_version(e, "requested-e", "e-v1.md")
    f = _prepare(env, t1, "alice", title="Unrequested F", language="en")
    f_v1 = publish_version(f, "unrequested-f", "f-v1.md")

    requested = (d_v1, e_v1)
    requested_chunks = _matching_active_chunks(env, d_v1) | _matching_active_chunks(env, e_v1)
    assert len(requested_chunks) > 3, "limit must be smaller than the matching chunks"

    full = _keyword(
        sessions,
        alice,
        "zorblax",
        limit=1000,
        version_ids=requested,
        version_scope="explicit",
    )
    assert_contract(full)
    assert set(ids(full)) == requested_chunks
    assert not set(ids(full)) & (set(_active_chunks(env, d_v2)) | set(_active_chunks(env, f_v1)))

    capped = _keyword(
        sessions,
        alice,
        "zorblax",
        limit=3,
        version_ids=requested,
        version_scope="explicit",
    )
    assert_contract(capped)
    assert ids(capped) == ids(full)[:3]
    assert set(ids(capped)) <= requested_chunks


# -- item 3: filters combined with exact title, filename and reference hits ----------------------


@dataclass
class FilterGroup:
    permit_ok: Doc  # passes every filter
    letter: Doc  # fails document_types only
    other_ref: Doc  # fails reference only (same ref_id, other ref_type)
    outside: Doc  # fails collection only
    v_ok: UUID
    v_letter: UUID
    v_other_ref: UUID
    v_outside: UUID


def _filter_group(
    env: Env,
    tenant: str,
    collection: UUID,
    collections_svc: CollectionService,
    alice: IdentityContext,
    *,
    title: str,
    filename: str,
    ref_id: str,
    tag: str,
) -> FilterGroup:
    body = f"# Overview {tag}\n\nThis page holds the listing only."
    p_doc, v_ok = _publish_doc(
        env,
        tenant,
        "alice",
        title=title,
        body=body,
        filename=filename,
        doc_type="permit",
        refs=(("PERMIT", ref_id),),
    )
    l_doc, v_letter = _publish_doc(
        env,
        tenant,
        "alice",
        title=title,
        body=body,
        filename=filename,
        doc_type="letter",
        refs=(("PERMIT", ref_id),),
    )
    r_doc, v_other = _publish_doc(
        env,
        tenant,
        "alice",
        title=title,
        body=body,
        filename=filename,
        doc_type="permit",
        refs=(("OTHER", ref_id),),
    )
    o_doc, v_outside = _publish_doc(
        env,
        tenant,
        "alice",
        title=title,
        body=body,
        filename=filename,
        doc_type="permit",
        refs=(("PERMIT", ref_id),),
    )
    for doc in (p_doc, l_doc, r_doc):
        collections_svc.attach(alice, collection, doc.document_id)
    return FilterGroup(p_doc, l_doc, r_doc, o_doc, v_ok, v_letter, v_other, v_outside)


def _assert_filter_group(
    env: Env,
    sessions: sessionmaker[Session],
    alice: IdentityContext,
    group: FilterGroup,
    query: str,
    *,
    collection: UUID,
    ref_id: str,
) -> None:
    anchors = {
        "ok": _anchor_of(env, group.v_ok),
        "letter": _anchor_of(env, group.v_letter),
        "other_ref": _anchor_of(env, group.v_other_ref),
        "outside": _anchor_of(env, group.v_outside),
    }
    everything = _keyword(sessions, alice, query)
    assert_contract(everything)
    assert set(ids(everything)) == set(anchors.values()), "positive control: all four anchor"
    assert all(c.exact_match and c.keyword_score == 0.0 for c in everything)

    all_filters = _keyword(
        sessions,
        alice,
        query,
        collections=(collection,),
        document_types=("permit",),
        reference=("PERMIT", ref_id),
    )
    assert ids(all_filters) == [anchors["ok"]]
    assert all_filters[0].exact_match is True
    assert all_filters[0].keyword_score == 0.0

    # Each filter removed on its own admits exactly the documents that fail only that filter.
    doc_type_only = _keyword(sessions, alice, query, document_types=("permit",))
    assert set(ids(doc_type_only)) == {anchors["ok"], anchors["other_ref"], anchors["outside"]}
    reference_only = _keyword(sessions, alice, query, reference=("PERMIT", ref_id))
    assert set(ids(reference_only)) == {anchors["ok"], anchors["letter"], anchors["outside"]}
    collection_only = _keyword(sessions, alice, query, collections=(collection,))
    assert set(ids(collection_only)) == {anchors["ok"], anchors["letter"], anchors["other_ref"]}


def test_title_filename_and_reference_anchors_respect_all_filters(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    tenant = f"lex-flt-{uuid4().hex[:10]}"
    alice = _identity(tenant, "alice")
    collections_svc = CollectionService(sessions)
    collection = collections_svc.create(
        alice,
        CreateCollectionCommand(
            name="FLT", description=None, context_type=None, context_id=None, context_system=None
        ),
    ).id

    title_group = _filter_group(
        env,
        tenant,
        collection,
        collections_svc,
        alice,
        title="Zorblax Registry",
        filename="title-group.md",
        ref_id="K-TITLE",
        tag="t",
    )
    filename_group = _filter_group(
        env,
        tenant,
        collection,
        collections_svc,
        alice,
        title="Filename group",
        filename="zorblax-registry-v2.pdf",
        ref_id="K-FILE",
        tag="f",
    )
    ref_group = _filter_group(
        env,
        tenant,
        collection,
        collections_svc,
        alice,
        title="Reference group",
        filename="reference-group.md",
        ref_id="ZR-4471",
        tag="r",
    )

    _assert_filter_group(
        env,
        sessions,
        alice,
        title_group,
        "Zorblax Registry",
        collection=collection,
        ref_id="K-TITLE",
    )
    _assert_filter_group(
        env,
        sessions,
        alice,
        filename_group,
        "zorblax-registry-v2.pdf",
        collection=collection,
        ref_id="K-FILE",
    )
    _assert_filter_group(
        env, sessions, alice, ref_group, "ZR-4471", collection=collection, ref_id="ZR-4471"
    )


# -- item 4: identical title, filename and reference across tenants and owners ------------------


def test_identical_title_filename_and_reference_never_leak_across_tenants_or_owners(
    env: Env,
) -> None:
    sessions = build_sessionmaker(env.engine)
    t1 = f"lex-x-a-{uuid4().hex[:10]}"
    t2 = f"lex-x-b-{uuid4().hex[:10]}"
    alice = _identity(t1, "alice")
    bob = _identity(t1, "bob")
    admin = _identity(t1, "admin-1", admin=True)
    other = _identity(t2, "alice")
    title, filename, ref = "Zorblax Ledger", "ledger-2026.pdf", ("LEDGER", "LG-1")
    body = "# Cover\n\nRoutine register text only."

    _, mine_v = _publish_doc(
        env, t1, "alice", title=title, body=body, filename=filename, refs=(ref,)
    )
    _, theirs_v = _publish_doc(
        env,
        t2,
        "alice",
        title=title,
        body=body,
        filename=filename,
        refs=(ref,),
        visibility="TENANT",
    )
    _, bob_v = _publish_doc(env, t1, "bob", title=title, body=body, filename="bob-notes.md")
    mine, theirs, bobs = _anchor_of(env, mine_v), _anchor_of(env, theirs_v), _anchor_of(env, bob_v)

    # Title, filename and reference each: own chunk only, never the other tenant or owner.
    for query in (title, filename, ref[1]):
        assert ids(_keyword(sessions, alice, query)) == [mine], query
        assert ids(_keyword(sessions, other, query)) == [theirs], query
        assert ids(_keyword(sessions, bob, query)) == ([bobs] if query == title else []), query
        admin_found = ids(_keyword(sessions, admin, query))
        assert len(admin_found) == len(set(admin_found)), query
        assert set(admin_found) == ({mine, bobs} if query == title else {mine}), query
    assert ids(_keyword(sessions, other, "Zorblax Ledger")) == [theirs]
    assert theirs not in ids(_keyword(sessions, alice, title))
    assert mine not in ids(_keyword(sessions, other, title))


# -- item 5: language 'und', accents and punctuated natural-language queries ---------------------


def test_und_language_chunk_matches_a_plain_term_on_the_simple_config(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    tenant = f"lex-und-{uuid4().hex[:10]}"
    alice = _identity(tenant, "alice")
    _, version = _publish_doc(
        env,
        tenant,
        "alice",
        title="Unknown language notes",
        body="# Notes\n\nThe plainterm appears once in this untagged text.",
        language="und",
    )
    chunk = _anchor_of(env, version)
    config = env.scalar("SELECT language_config FROM chunks WHERE id = :c", {"c": chunk})
    assert config == "simple"
    found = _keyword(sessions, alice, "plainterm")
    assert ids(found) == [chunk]
    assert found[0].exact_match is False
    assert found[0].keyword_score > 0.0


def _accent_probe(
    env: Env, sessions: sessionmaker[Session], tenant: str, language: str
) -> dict[str, bool]:
    """Observed behaviour only: does each accented query match the accented chunk?"""
    identity = _identity(tenant, "alice")
    _, version = _publish_doc(
        env,
        tenant,
        "alice",
        title=f"Accent probe {language}",
        body="# Notas\n\nEl camión llega al depósito del puerto.",
        language=language,
    )
    chunk = _anchor_of(env, version)
    matched = {}
    for query in ("camión", "camion", "depósito", "deposito"):
        matched[query] = chunk in ids(_keyword(sessions, identity, query))
    return matched


def test_accent_behaviour_on_spanish_and_simple_configs_is_recorded(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    observed_es = _accent_probe(env, sessions, f"lex-acc-es-{uuid4().hex[:8]}", "es")
    observed_und = _accent_probe(env, sessions, f"lex-acc-und-{uuid4().hex[:8]}", "und")
    # Observed on real PostgreSQL (see docs/contracts.md, MVP-025 known limitations).
    assert observed_es == EXPECTED_ES_ACCENTS, observed_es
    assert observed_und == EXPECTED_UND_ACCENTS, observed_und


# Observed on real PostgreSQL (Compose integration run, review-fix group 4): the spanish config
# matches the unaccented query too.
EXPECTED_ES_ACCENTS: dict[str, bool] = {
    "camión": True,
    "camion": True,
    "depósito": True,
    "deposito": True,
}
# S11-014c: und chunks are indexed with dkms_simple, which folds accents (design 7.6). The Stage 1
# observation (plain simple config, no folding) no longer applies to newly indexed chunks.
EXPECTED_UND_ACCENTS: dict[str, bool] = {
    "camión": True,
    "camion": True,
    "depósito": True,
    "deposito": True,
}


PUNCTUATED_BODY_PHRASE = "# Guide\n\nWhat are the setbacks? Setbacks apply to every lot."
PUNCTUATED_BODY_TERMS = "# Notes\n\nSetbacks setbacks setbacks setbacks are discussed in full."


def _punctuated_setup(env: Env) -> tuple[str, UUID, UUID, IdentityContext]:
    tenant = f"lex-punct-{uuid4().hex[:10]}"
    alice = _identity(tenant, "alice")
    _, phrase_v = _publish_doc(
        env, tenant, "alice", title="Setback guide", body=PUNCTUATED_BODY_PHRASE
    )
    _, terms_v = _publish_doc(
        env, tenant, "alice", title="Setback notes", body=PUNCTUATED_BODY_TERMS
    )
    return tenant, _anchor_of(env, phrase_v), _anchor_of(env, terms_v), alice


def test_punctuated_question_returns_the_same_set_as_the_unpunctuated_query(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    _, phrase_chunk, terms_chunk, alice = _punctuated_setup(env)
    plain = _keyword(sessions, alice, "What are the setbacks")
    punct = _keyword(sessions, alice, "What are the setbacks?")
    assert set(ids(plain)) == {phrase_chunk, terms_chunk}
    assert set(ids(punct)) == set(ids(plain))


def test_punctuated_question_keeps_the_same_order_as_the_unpunctuated_query(env: Env) -> None:
    sessions = build_sessionmaker(env.engine)
    _, phrase_chunk, terms_chunk, alice = _punctuated_setup(env)
    plain = _keyword(sessions, alice, "What are the setbacks")
    # Precondition: without '?' the higher FTS score ranks first; neither chunk is exact.
    assert ids(plain) == [terms_chunk, phrase_chunk]
    assert [c.exact_match for c in plain] == [False, False]
    punct = _keyword(sessions, alice, "What are the setbacks?")
    assert ids(punct) == ids(plain)
    assert [c.exact_match for c in punct] == [c.exact_match for c in plain]
