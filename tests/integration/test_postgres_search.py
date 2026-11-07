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
