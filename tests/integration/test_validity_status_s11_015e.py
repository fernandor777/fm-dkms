"""S11-015e: validity_status, the request as_of and filters.valid_on on real PostgreSQL and HTTP.

What is real: documents, versions, indexing and publication through the production services, the
scope SQL, the three candidate branches and the HTTP routes. The embedder is a controlled one with
orthonormal basis vectors (as MVP-026). The vector assertions prove the FILTER and the status, not
retrieval quality (that is MVP-031 with the real BGE-M3 provider).

Dates used throughout (the request day is DAY = 2026-06-15):

    in_force          2026-01-01 .. 2026-12-31   IN_FORCE
    starts_today      2026-06-15 ..              IN_FORCE  (valid_from is inclusive)
    ends_today        .. 2026-06-15              IN_FORCE  (valid_to is inclusive)
    ended_yesterday   .. 2026-06-14              EXPIRED
    not_yet           2027-01-01 ..              NOT_YET_IN_FORCE
    expired           .. 2025-12-31              EXPIRED
    unknown           (no dates)                 UNKNOWN
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from dkms.adapters.db.postgres_search import identifier_candidates, keyword_candidates
from dkms.adapters.db.postgres_vector import load_active_profile, vector_candidates
from dkms.adapters.db.scope import resolve_scope, search_read_transaction
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.api.services import ServiceContainer
from dkms.application.indexing_service import IndexingService
from dkms.application.read_service import ReadService
from dkms.application.search_service import CitedChunk, SearchService
from dkms.application.tenant_calendar import TenantCalendar
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.currency import ValidityStatus
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.identity import IdentityContext
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.main import create_app
from fixtures.tokenizers import WordTokenizer
from integration.helpers_indexing import Doc, Env, RealTextParsingStep, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

DIM = 1024
DAY = date(2026, 6, 15)
IN_FORCE = ValidityStatus.IN_FORCE
NOT_YET = ValidityStatus.NOT_YET_IN_FORCE
EXPIRED = ValidityStatus.EXPIRED
UNKNOWN = ValidityStatus.UNKNOWN
GP_ID = "GP-2026-0142"


def _basis(index: int) -> list[float]:
    vector = [0.0] * DIM
    vector[index] = 1.0
    return vector


_MARKERS = {"alphamarker": _basis(0), "betamarker": _basis(1), "gammamarker": _basis(2)}
_UNMARKED = _basis(1000)
QUERY_VECTOR = [0.0] * DIM
QUERY_VECTOR[0] = 1.0 / 1.25**0.5
QUERY_VECTOR[1] = 0.5 / 1.25**0.5

# name -> (valid_from, valid_to, controlled vector marker, status on DAY)
CASES: dict[str, tuple[date | None, date | None, str, ValidityStatus]] = {
    "in_force": (date(2026, 1, 1), date(2026, 12, 31), "alphamarker", IN_FORCE),
    "starts_today": (DAY, None, "alphamarker", IN_FORCE),
    "ends_today": (None, DAY, "alphamarker", IN_FORCE),
    "ended_yesterday": (None, date(2026, 6, 14), "gammamarker", EXPIRED),
    "not_yet": (date(2027, 1, 1), None, "betamarker", NOT_YET),
    "expired": (None, date(2025, 12, 31), "gammamarker", EXPIRED),
    "unknown": (None, None, "none", UNKNOWN),
}
CASE_NAMES = set(CASES)
ON_DAY_KEPT = {"in_force", "starts_today", "ends_today", "unknown"}


class ControlledEmbedder:
    """Deterministic provider with the seeded profile identity. Test only."""

    def __init__(self) -> None:
        self.model_id = EMBEDDING_MODEL_ID
        self.model_revision = EMBEDDING_MODEL_REVISION
        self.dimensions = DIM
        self.preprocessing_hash = preprocessing_hash()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [_vector_for(value) for value in texts]

    def embed_query(self, query: str) -> list[float]:
        return list(QUERY_VECTOR)


def _vector_for(value: str) -> list[float]:
    for marker, vector in _MARKERS.items():
        if marker in value:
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


def _identity(tenant: str, user: str) -> IdentityContext:
    return IdentityContext(tenant_id=tenant, user_id=user, roles=frozenset(), request_id="req-val")


def _publish_doc(
    env: ControlledEnv,
    *,
    tenant: str,
    owner: str,
    title: str,
    visibility: str,
    valid_from: date | None,
    valid_to: date | None,
    body: str,
) -> tuple[Doc, UUID]:
    """A published document with dates. Returns (doc, its one active chunk id)."""
    doc = env.new_document(tenant=tenant, owner=owner)
    with env.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE documents SET title = :title, visibility = :vis, language = 'en', "
                "valid_from = :f, valid_to = :t WHERE tenant_id = :tenant AND id = :doc"
            ),
            {
                "title": title,
                "vis": visibility,
                "f": valid_from,
                "t": valid_to,
                "tenant": tenant,
                "doc": doc.document_id,
            },
        )
    version = env.add_version(doc, data=body.encode("utf-8"))
    env.publish(env.stage_version(doc, version))
    rows = env.rows(
        "SELECT c.id FROM chunks c JOIN document_versions v ON v.id = c.document_version_id "
        "AND v.active_index_generation_id = c.index_generation_id WHERE v.id = :v",
        {"v": version},
    )
    assert len(rows) == 1, "each controlled body must produce exactly one active chunk"
    return doc, rows[0][0]


@dataclass
class World:
    engine: Engine
    store: Any
    settings: Settings
    sessions: sessionmaker[Session]
    embedder: ControlledEmbedder
    tenant: str  # tenant one: the case documents and bob_private
    foreign_tenant: str
    alice: IdentityContext
    bob: IdentityContext
    foreign_alice: IdentityContext
    chunks: dict[str, UUID]  # name -> chunk id ("bob_private" and "foreign" included)
    doc_ids: dict[str, UUID]

    @staticmethod
    def name_of(cited: CitedChunk) -> str:
        return cited.title.removeprefix("Validity ")

    def statuses(self, cited: Sequence[CitedChunk]) -> dict[str, ValidityStatus]:
        return {self.name_of(item): item.currency.validity_status for item in cited}

    def ids_of(self, names: set[str]) -> set[UUID]:
        return {self.chunks[name] for name in names}

    def search(
        self,
        identity: IdentityContext,
        mode: str,
        *,
        query: str = "validitymarker",
        as_of: date | None = None,
        valid_on: date | None = None,
        limit: int = 50,
    ) -> list[CitedChunk]:
        """Search through the service. ``as_of`` None means: ``valid_on`` if given, else today."""
        command = SearchCommand(
            query=query,
            mode=mode,  # type: ignore[arg-type]
            filters=SearchFilters(
                collection_ids=None,
                document_types=(),
                reference_type=None,
                reference_id=None,
                version_ids=(),
                valid_on=valid_on,
            ),
            version_scope="published",
            limit=limit,
            as_of=as_of,
        )
        return self.service().search_cited(identity, command)

    def service(self, calendar: TenantCalendar | None = None) -> SearchService:
        embedder: Any = self.embedder
        return SearchService(self.sessions, embedder=embedder, calendar=calendar)


@pytest.fixture
def world(db_engine: Engine, s3_store: Any) -> Iterator[World]:  # noqa: F811
    embedder = ControlledEmbedder()
    env = ControlledEnv(db_engine, s3_store, embedder)
    tenant = f"val-a-{uuid4().hex[:10]}"
    foreign_tenant = f"val-b-{uuid4().hex[:10]}"
    chunks: dict[str, UUID] = {}
    doc_ids: dict[str, UUID] = {}

    for name, (valid_from, valid_to, marker, _status) in CASES.items():
        doc, chunk = _publish_doc(
            env,
            tenant=tenant,
            owner="alice",
            title=f"Validity {name}",
            visibility="PRIVATE",
            valid_from=valid_from,
            valid_to=valid_to,
            body=f"validitymarker {name} {GP_ID} {marker} procedure text.",
        )
        chunks[name], doc_ids[name] = chunk, doc.document_id

    bob_doc, bob_chunk = _publish_doc(
        env,
        tenant=tenant,
        owner="bob",
        title="Validity bob_private",
        visibility="PRIVATE",
        valid_from=date(2026, 1, 1),
        valid_to=date(2026, 12, 31),
        body=f"validitymarker bob_private {GP_ID} alphamarker procedure text.",
    )
    chunks["bob_private"], doc_ids["bob_private"] = bob_chunk, bob_doc.document_id
    foreign_doc, foreign_chunk = _publish_doc(
        env,
        tenant=foreign_tenant,
        owner="alice",
        title="Validity foreign",
        visibility="TENANT",
        valid_from=None,
        valid_to=date(2025, 12, 31),
        body=f"validitymarker foreign {GP_ID} alphamarker procedure text.",
    )
    chunks["foreign"], doc_ids["foreign"] = foreign_chunk, foreign_doc.document_id

    yield World(
        engine=db_engine,
        store=s3_store,
        settings=Settings(_env_file=None, environment="test"),
        sessions=build_sessionmaker(db_engine),
        embedder=embedder,
        tenant=tenant,
        foreign_tenant=foreign_tenant,
        alice=_identity(tenant, "alice"),
        bob=_identity(tenant, "bob"),
        foreign_alice=_identity(foreign_tenant, "alice"),
        chunks=chunks,
        doc_ids=doc_ids,
    )


# -- every hit carries the status for the request date -------------------------------------------


def test_every_keyword_hit_carries_the_status_for_as_of(world: World) -> None:
    cited = world.search(world.alice, "keyword", as_of=DAY)
    assert world.statuses(cited) == {name: CASES[name][3] for name in CASE_NAMES}


def test_as_of_changes_the_status_of_the_same_hit(world: World) -> None:
    """The same chunk gets a different status for a different request date (the table is exact)."""
    table = {
        # in_force runs 2026-01-01 .. 2026-12-31
        date(2025, 12, 31): {"in_force": NOT_YET},
        date(2026, 1, 1): {"in_force": IN_FORCE},
        date(2026, 12, 31): {"in_force": IN_FORCE, "not_yet": NOT_YET},
        # not_yet starts 2027-01-01
        date(2027, 1, 1): {"in_force": EXPIRED, "not_yet": IN_FORCE},
    }
    for as_of, expected in table.items():
        statuses = world.statuses(world.search(world.alice, "keyword", as_of=as_of))
        for name, status in expected.items():
            assert statuses[name] is status, (as_of, name)


def test_bob_sees_his_private_document_and_alice_never_does(world: World) -> None:
    alice = world.statuses(world.search(world.alice, "keyword", as_of=DAY))
    bob = world.statuses(world.search(world.bob, "keyword", as_of=DAY))
    assert "bob_private" not in alice
    assert bob["bob_private"] is IN_FORCE
    assert "foreign" not in alice
    other = world.statuses(world.search(world.foreign_alice, "keyword", as_of=DAY))
    assert other == {"foreign": EXPIRED}


# -- valid_on keeps IN_FORCE and UNKNOWN, drops EXPIRED and NOT_YET, in all three branches --------


def test_valid_on_keeps_in_force_and_unknown_in_the_keyword_branch(world: World) -> None:
    without = world.statuses(world.search(world.alice, "keyword", as_of=DAY))
    with_filter = world.statuses(world.search(world.alice, "keyword", valid_on=DAY))
    assert set(without) == CASE_NAMES
    assert set(with_filter) == ON_DAY_KEPT
    assert with_filter["unknown"] is UNKNOWN
    assert all(status in (IN_FORCE, UNKNOWN) for status in with_filter.values())


def test_valid_on_applies_to_the_exact_identifier_branch(world: World) -> None:
    """Every case document carries GP-2026-0142: the identifier branch alone must filter by date."""
    filtered = SearchCommand(
        query=GP_ID,
        mode="keyword",
        filters=SearchFilters(None, (), None, None, (), valid_on=DAY),
        version_scope="published",
        limit=50,
        as_of=DAY,
    )
    unfiltered = SearchCommand(
        query=GP_ID,
        mode="keyword",
        filters=SearchFilters(None, (), None, None, ()),
        version_scope="published",
        limit=50,
        as_of=DAY,
    )
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, filtered, "published")
        kept = {c.chunk_id for c in identifier_candidates(session, scope, GP_ID)}
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, unfiltered, "published")
        everything = {c.chunk_id for c in identifier_candidates(session, scope, GP_ID)}
    assert kept == world.ids_of(ON_DAY_KEPT)
    # Without the filter the branch returns every case document, never the private or foreign one.
    assert everything == world.ids_of(CASE_NAMES)


def test_valid_on_applies_to_the_keyword_lexical_branch(world: World) -> None:
    command = SearchCommand(
        query="validitymarker",
        mode="keyword",
        filters=SearchFilters(None, (), None, None, (), valid_on=DAY),
        version_scope="published",
        limit=50,
        as_of=DAY,
    )
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, command, "published")
        kept = {c.chunk_id for c in keyword_candidates(session, scope, "validitymarker")}
    assert kept == world.ids_of(ON_DAY_KEPT)


def test_valid_on_applies_to_the_vector_branch(world: World) -> None:
    command = SearchCommand(
        query="validitymarker",
        mode="semantic",
        filters=SearchFilters(None, (), None, None, (), valid_on=DAY),
        version_scope="published",
        limit=50,
        as_of=DAY,
    )
    with search_read_transaction(world.sessions) as session:
        scope = resolve_scope(session, world.alice, command, "published")
        profile_id, _ = load_active_profile(session, world.tenant)
        kept = {
            c.chunk_id
            for c in vector_candidates(
                session, scope, QUERY_VECTOR, embedding_profile_id=profile_id
            )
        }
    assert kept == world.ids_of(ON_DAY_KEPT)


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
def test_valid_on_keeps_exactly_the_in_force_and_unknown_hits_in_every_mode(
    world: World, mode: str
) -> None:
    cited = world.search(world.alice, mode, valid_on=DAY)
    assert set(world.statuses(cited)) == ON_DAY_KEPT
    assert len(cited) == len(ON_DAY_KEPT)  # one chunk per document, no duplicates


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
def test_valid_on_is_applied_before_the_limit(world: World, mode: str) -> None:
    """With limit 4 and four kept documents, the filter must leave four hits, not fewer.

    A post-retrieval filter over the unfiltered top 4 would return only the kept ones among those.
    """
    cited = world.search(world.alice, mode, valid_on=DAY, limit=4)
    assert len(cited) == 4
    assert set(world.statuses(cited)) <= ON_DAY_KEPT


def test_semantic_order_of_the_kept_hits_is_the_unfiltered_order(world: World) -> None:
    """Cosine ranking is per chunk: removing rows must not reorder the survivors."""
    unfiltered = world.search(world.alice, "semantic", as_of=DAY)
    filtered = world.search(world.alice, "semantic", valid_on=DAY)
    survivors = [item.chunk_id for item in unfiltered if item.chunk_id in world.ids_of(ON_DAY_KEPT)]
    assert [item.chunk_id for item in filtered] == survivors


def test_the_boundaries_are_inclusive_for_valid_on(world: World) -> None:
    """valid_on == valid_to is kept (ended_yesterday, ends_today); valid_on == valid_from too."""
    on_0614 = world.statuses(world.search(world.alice, "keyword", valid_on=date(2026, 6, 14)))
    assert set(on_0614) == {"in_force", "unknown", "ends_today", "ended_yesterday"}
    on_0615 = world.statuses(world.search(world.alice, "keyword", valid_on=DAY))
    assert "ended_yesterday" not in on_0615
    assert "starts_today" in on_0615  # valid_from == DAY is kept


def test_valid_on_does_not_widen_the_authorized_scope(world: World) -> None:
    """The hidden and other-tenant documents stay hidden whatever the filter says."""
    for valid_on in (None, DAY, date(2027, 6, 1)):
        alice = world.statuses(world.search(world.alice, "keyword", valid_on=valid_on))
        assert "bob_private" not in alice and "foreign" not in alice
        other = world.search(world.foreign_alice, "keyword", valid_on=valid_on)
        assert all(world.name_of(item) == "foreign" for item in other)
    # The foreign tenant's only document is EXPIRED on DAY: the filter leaves nothing.
    assert world.search(world.foreign_alice, "keyword", valid_on=DAY) == []


def test_valid_on_removes_exactly_the_expired_and_not_yet_documents(world: World) -> None:
    """The filter removes rows and never re-ranks: the kept scores are the unfiltered scores."""
    unfiltered = world.search(world.alice, "keyword", as_of=DAY)
    filtered = world.search(world.alice, "keyword", as_of=DAY, valid_on=DAY)
    expected = {
        item.chunk_id for item in unfiltered if item.currency.validity_status in (IN_FORCE, UNKNOWN)
    }
    assert {item.chunk_id for item in filtered} == expected
    score_by_chunk = {item.chunk_id: item.score for item in unfiltered}
    assert all(score_by_chunk[item.chunk_id] == item.score for item in filtered)


# -- HTTP: search, GET by id and the list ---------------------------------------------------------


def _fixed(instant: datetime) -> TenantCalendar:
    return TenantCalendar.utc(clock=lambda: instant)


def _client(world: World, calendar: TenantCalendar, settings: Settings | None = None) -> TestClient:
    active = settings or world.settings
    services = ServiceContainer(
        active,
        read_service=ReadService(world.sessions, world.store, active, calendar=calendar),
        search_service=world.service(calendar),
        tenant_calendar=calendar,
    )
    return TestClient(create_app(active, services=services), raise_server_exceptions=False)


def _headers(tenant: str) -> dict[str, str]:
    return {"X-User-Id": "alice", "X-Tenant-Id": tenant}


def _post_search(client: TestClient, tenant: str, **body: Any) -> Any:
    payload: dict[str, Any] = {"query": "validitymarker", "mode": "keyword", "limit": 50, **body}
    return client.post("/v1/knowledge/search", json=payload, headers=_headers(tenant))


def _http_statuses(body: dict[str, Any]) -> dict[str, str]:
    return {
        result["title"].removeprefix("Validity "): result["currency"]["validity_status"]
        for result in body["results"]
    }


def test_http_search_echoes_as_of_and_reports_each_status(world: World) -> None:
    client = _client(world, _fixed(datetime(2026, 6, 15, 12, 0, tzinfo=UTC)))
    response = _post_search(client, world.tenant, as_of="2026-06-15")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["as_of"] == "2026-06-15"
    assert _http_statuses(body) == {name: CASES[name][3].value for name in CASE_NAMES}


def test_http_valid_on_filters_the_results_and_echoes_the_date(world: World) -> None:
    client = _client(world, _fixed(datetime(2026, 6, 15, 12, 0, tzinfo=UTC)))
    response = _post_search(client, world.tenant, filters={"valid_on": "2026-06-15"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["as_of"] == "2026-06-15"  # the valid_on date is also the statuses' date
    assert set(_http_statuses(body)) == ON_DAY_KEPT
    # The fixture publishes through Env and never sets documents.current_version_id, so no hit is
    # the latest version. The count is the number of non-latest hits (S11-015b), whatever it is.
    non_latest = sum(not r["currency"]["is_latest_version"] for r in body["results"])
    assert body["stale_result_count"] == non_latest


def test_http_rejects_differing_as_of_and_valid_on_and_bad_dates(world: World) -> None:
    client = _client(world, _fixed(datetime(2026, 6, 15, 12, 0, tzinfo=UTC)))
    differing = _post_search(
        client, world.tenant, as_of="2026-06-15", filters={"valid_on": "2026-06-16"}
    )
    assert differing.status_code == 422
    assert differing.json()["code"] == "VALIDATION_ERROR"
    impossible = _post_search(client, world.tenant, as_of="2026-02-30")
    assert impossible.status_code == 422


def test_the_default_as_of_is_today_in_the_tenant_zone(world: World) -> None:
    """The clock is fixed at 2026-06-15T02:00Z: Mexico City is still 14 Jun, UTC is already 15 Jun.

    Under Mexico City "ended_yesterday" (valid_to 14 Jun) is IN_FORCE; under UTC it is EXPIRED.
    The same date rule is applied to the search echo and to GET /v1/documents/{id}.
    """
    instant = datetime(2026, 6, 15, 2, 0, tzinfo=UTC)
    mexico_settings = Settings(
        _env_file=None, environment="test", tenant_timezone="America/Mexico_City"
    )
    mexico = TenantCalendar.from_settings(mexico_settings, clock=lambda: instant)
    client_mx = _client(world, mexico, settings=mexico_settings)
    body_mx = _post_search(client_mx, world.tenant).json()
    assert body_mx["as_of"] == "2026-06-14"
    assert _http_statuses(body_mx)["ended_yesterday"] == "IN_FORCE"

    client_utc = _client(world, _fixed(instant))
    body_utc = _post_search(client_utc, world.tenant).json()
    assert body_utc["as_of"] == "2026-06-15"
    assert _http_statuses(body_utc)["ended_yesterday"] == "EXPIRED"

    document_id = world.doc_ids["ended_yesterday"]
    got_mx = client_mx.get(f"/v1/documents/{document_id}", headers=_headers(world.tenant))
    got_utc = client_utc.get(f"/v1/documents/{document_id}", headers=_headers(world.tenant))
    assert got_mx.json()["currency"]["validity_status"] == "IN_FORCE"
    assert got_utc.json()["currency"]["validity_status"] == "EXPIRED"


def test_http_get_document_takes_as_of_and_hides_other_documents(world: World) -> None:
    client = _client(world, _fixed(datetime(2026, 6, 15, 12, 0, tzinfo=UTC)))
    not_yet = world.doc_ids["not_yet"]
    before = client.get(f"/v1/documents/{not_yet}?as_of=2026-12-31", headers=_headers(world.tenant))
    after = client.get(f"/v1/documents/{not_yet}?as_of=2027-01-01", headers=_headers(world.tenant))
    assert before.json()["currency"]["validity_status"] == "NOT_YET_IN_FORCE"
    assert after.json()["currency"]["validity_status"] == "IN_FORCE"
    # Another user's PRIVATE document and another tenant's document: the same uniform 404.
    private = client.get(
        f"/v1/documents/{world.doc_ids['bob_private']}?as_of=2026-06-15",
        headers=_headers(world.tenant),
    )
    foreign = client.get(
        f"/v1/documents/{world.doc_ids['foreign']}?as_of=2026-06-15",
        headers=_headers(world.tenant),
    )
    assert private.status_code == 404 and foreign.status_code == 404
    assert private.json()["code"] == foreign.json()["code"] == "DOCUMENT_NOT_FOUND"
    bad = client.get(f"/v1/documents/{not_yet}?as_of=2026-02-30", headers=_headers(world.tenant))
    assert bad.status_code == 422


def test_http_list_filters_by_valid_on(world: World) -> None:
    client = _client(world, _fixed(datetime(2026, 6, 15, 12, 0, tzinfo=UTC)))
    everything = client.get("/v1/documents?limit=100", headers=_headers(world.tenant)).json()
    filtered = client.get(
        "/v1/documents?limit=100&valid_on=2026-06-15", headers=_headers(world.tenant)
    ).json()
    titles = {item["title"].removeprefix("Validity ") for item in everything["items"]}
    assert titles == CASE_NAMES
    kept = {item["title"].removeprefix("Validity ") for item in filtered["items"]}
    assert kept == ON_DAY_KEPT
    bad = client.get("/v1/documents?valid_on=2026-02-30", headers=_headers(world.tenant))
    assert bad.status_code == 422
    assert bad.json()["code"] == "VALIDATION_ERROR"
