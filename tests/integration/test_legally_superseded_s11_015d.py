"""S11-015d: ``legally_superseded`` on search hits and on GET /v1/documents/{id} (real PostgreSQL).

What is real: documents, versions and publication come from the production paths (the 015b
``Harness``). Relations and visibility changes go through the HTTP routes with the runtime role, so
the relation write guard, the visibility PATCH, the scope SQL and the currency join run for real.
Search runs through the service and the HTTP route. Keyword mode only: no embedding runs.

Rules pinned here (ADR-014 addendum, contracts):
- true iff a SUPERSEDES or REPEALS relation targets the document AND its SOURCE document passes
  ``document_read_predicate`` for the caller. AMENDS and RELATED never set it.
- When false (no relation, or only unreadable sources) the key is OMITTED, never null or false.
- ``stale_result_count`` counts a result once when it is not latest OR superseded.
- The flag is a SELECT column. It never changes which rows a statement returns, and it adds no
  statement per result.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError

from dkms.adapters.db.currency import join_current_version, legally_superseded_column
from dkms.adapters.db.scope import get_readable_document_stmt
from dkms.api.services import ServiceContainer
from dkms.application.document_relation_service import DocumentRelationService
from dkms.application.document_visibility_service import DocumentVisibilityService
from dkms.application.read_service import ReadService
from dkms.application.search_service import SearchService
from dkms.application.upload_protocol import AcceptedUpload
from dkms.domain.identity import IdentityContext
from dkms.main import create_app
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Env, db_engine  # noqa: F401
from integration.test_currency_s11_015b import (
    ALICE,
    BOB,
    MARKER,
    Harness,
    _body,
    _hit,
    _seed_profile,
    _statements,
    _tenant,
)

pytestmark = pytest.mark.integration

ADMIN = "user-admin-015d"
ADMIN_ROLES = "DKMS_ADMIN"
PRIVATE = "PRIVATE"
TENANT = "TENANT"


@pytest.fixture
def h(db_engine: Engine, s3_store: ObjectStore, tmp_path: Path) -> Iterator[Harness]:  # noqa: F811
    yield Harness(Env(db_engine, s3_store), tmp_path)


def _client(h: Harness) -> TestClient:
    settings = h.settings
    services = ServiceContainer(
        settings,
        read_service=ReadService(h.factory, h.store, settings),
        search_service=SearchService(h.factory, embedder=None),
        document_visibility_service=DocumentVisibilityService(
            h.factory, sharing=settings.tenant_sharing_policy()
        ),
        document_relation_service=DocumentRelationService(h.factory),
    )
    app: FastAPI = create_app(settings, services=services)
    return TestClient(app, raise_server_exceptions=False)


def _headers(tenant: str, user: str, roles: str | None = None) -> dict[str, str]:
    headers = {"X-User-Id": user, "X-Tenant-Id": tenant}
    if roles is not None:
        headers["X-User-Roles"] = roles
    return headers


def _search(
    client: TestClient,
    tenant: str,
    user: str = ALICE,
    *,
    roles: str | None = None,
    **body: Any,
) -> Any:
    payload: dict[str, Any] = {"query": MARKER, "mode": "keyword", **body}
    response = client.post(
        "/v1/knowledge/search", json=payload, headers=_headers(tenant, user, roles)
    )
    assert response.status_code == 200, response.text
    return response


def _detail(client: TestClient, tenant: str, user: str, document_id: UUID) -> Any:
    response = client.get(f"/v1/documents/{document_id}", headers=_headers(tenant, user))
    assert response.status_code == 200, response.text
    return response.json()


def _patch_visibility(
    client: TestClient, tenant: str, user: str, document_id: UUID, visibility: str
) -> None:
    revision = _detail(client, tenant, user, document_id)["row_revision"]
    response = client.patch(
        f"/v1/documents/{document_id}",
        json={"visibility": visibility},
        headers={**_headers(tenant, user), "If-Match": f'"{revision}"'},
    )
    assert response.status_code == 200, response.text


def _relate(
    client: TestClient,
    tenant: str,
    user: str,
    source: UUID,
    target: UUID,
    relation_type: str,
) -> None:
    response = client.post(
        f"/v1/documents/{source}/relations",
        json={"target_document_id": str(target), "relation_type": relation_type},
        headers=_headers(tenant, user),
    )
    assert response.status_code == 201, response.text


def _publish(h: Harness, tenant: str, *, owner: str, visibility: str, n: int) -> AcceptedUpload:
    """One document with its first version indexed and published (queue, staging, publication)."""
    doc = h.create(tenant, owner=owner, visibility=visibility, title=f"Doc {n}", body=_body(n))
    h.index_and_publish(doc.version_id)
    return doc


# ---------------------------------------------------------------------------------------------
# Acceptance: a readable REPEALS source marks the target; the hit and stale_result_count say so
# ---------------------------------------------------------------------------------------------


def test_a_readable_repealing_source_sets_the_flag_and_counts_the_target(h: Harness) -> None:
    tenant = _tenant("sup-acc")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=PRIVATE, n=1)
    source = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=2)
    client = _client(h)
    _relate(client, tenant, ALICE, source.document_id, target.document_id, "REPEALS")

    body = _search(client, tenant, ALICE).json()

    hit_target = _hit(body["results"], target.version_id)
    assert hit_target["currency"]["legally_superseded"] is True
    assert hit_target["currency"]["is_latest_version"] is True
    assert "newer_version_status" not in hit_target["currency"]
    assert "legally_superseded" not in _hit(body["results"], source.version_id)["currency"]
    assert body["stale_result_count"] == 1
    detail = _detail(client, tenant, ALICE, target.document_id)
    assert detail["currency"]["legally_superseded"] is True


# ---------------------------------------------------------------------------------------------
# Hidden sources: the key is absent and the count excludes the target, with no leak
# ---------------------------------------------------------------------------------------------


def test_a_source_the_caller_cannot_read_leaves_no_trace(h: Harness) -> None:
    tenant = _tenant("sup-hide")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    hidden = _publish(h, tenant, owner=BOB, visibility=PRIVATE, n=2)
    client = _client(h)
    # Bob owns the source (write) and can read the TENANT target (read): the relation is legal.
    _relate(client, tenant, BOB, hidden.document_id, target.document_id, "REPEALS")

    alice = _search(client, tenant, ALICE)
    alice_body = alice.json()
    assert [r["version_id"] for r in alice_body["results"]] == [str(target.version_id)]
    assert "legally_superseded" not in alice_body["results"][0]["currency"]
    assert alice_body["stale_result_count"] == 0
    assert str(hidden.document_id) not in alice.text
    detail = _detail(client, tenant, ALICE, target.document_id)
    assert "legally_superseded" not in detail["currency"]

    # The same target, read by the owner of the source, carries the flag.
    bob_body = _search(client, tenant, BOB).json()
    assert _hit(bob_body["results"], target.version_id)["currency"]["legally_superseded"] is True
    assert bob_body["stale_result_count"] == 1


@pytest.mark.parametrize(
    ("caller", "roles", "expected"),
    [(ALICE, None, False), (BOB, None, True), (ADMIN, ADMIN_ROLES, True)],
    ids=["other_member_hidden", "source_owner", "same_tenant_admin"],
)
def test_the_source_is_judged_by_the_document_read_predicate(
    h: Harness, caller: str, roles: str | None, expected: bool
) -> None:
    """The flag follows document_read_predicate for each caller, with no separate rule."""
    tenant = _tenant("sup-matrix")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    source = _publish(h, tenant, owner=BOB, visibility=PRIVATE, n=2)
    client = _client(h)
    _relate(client, tenant, BOB, source.document_id, target.document_id, "SUPERSEDES")

    body = _search(client, tenant, caller, roles=roles).json()

    hit = _hit(body["results"], target.version_id)
    if expected:
        assert hit["currency"]["legally_superseded"] is True
    else:
        assert "legally_superseded" not in hit["currency"]


def test_a_tenant_flip_of_the_source_is_visible_on_the_next_request(h: Harness) -> None:
    tenant = _tenant("sup-flip")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    source = _publish(h, tenant, owner=BOB, visibility=PRIVATE, n=2)
    client = _client(h)
    _relate(client, tenant, BOB, source.document_id, target.document_id, "REPEALS")
    before = _search(client, tenant, ALICE).json()
    assert "legally_superseded" not in _hit(before["results"], target.version_id)["currency"]

    _patch_visibility(client, tenant, BOB, source.document_id, TENANT)
    shared = _search(client, tenant, ALICE).json()
    assert _hit(shared["results"], target.version_id)["currency"]["legally_superseded"] is True
    assert shared["stale_result_count"] == 1

    _patch_visibility(client, tenant, BOB, source.document_id, PRIVATE)
    hidden_again = _search(client, tenant, ALICE).json()
    assert "legally_superseded" not in _hit(hidden_again["results"], target.version_id)["currency"]
    assert hidden_again["stale_result_count"] == 0


def test_an_archived_source_follows_the_predicate_and_still_counts_when_readable(
    h: Harness,
) -> None:
    """document_read_predicate has no lifecycle term, so a readable archived source counts."""
    tenant = _tenant("sup-arch")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    source = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=2)
    client = _client(h)
    _relate(client, tenant, ALICE, source.document_id, target.document_id, "REPEALS")
    with h.engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET lifecycle_status = 'ARCHIVED' WHERE id = :d"),
            {"d": source.document_id},
        )

    body = _search(client, tenant, ALICE).json()

    assert _hit(body["results"], target.version_id)["currency"]["legally_superseded"] is True
    assert body["stale_result_count"] == 1


# ---------------------------------------------------------------------------------------------
# Relation types: only SUPERSEDES and REPEALS set the flag
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relation_type", "expected"),
    [("SUPERSEDES", True), ("REPEALS", True), ("AMENDS", False), ("RELATED", False)],
)
def test_only_superseding_relation_types_set_the_flag(
    h: Harness, relation_type: str, expected: bool
) -> None:
    tenant = _tenant("sup-type")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    source = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=2)
    client = _client(h)
    _relate(client, tenant, ALICE, source.document_id, target.document_id, relation_type)

    body = _search(client, tenant, ALICE).json()

    hit = _hit(body["results"], target.version_id)
    if expected:
        assert hit["currency"]["legally_superseded"] is True
        assert body["stale_result_count"] == 1
    else:
        assert "legally_superseded" not in hit["currency"]
        assert body["stale_result_count"] == 0


# ---------------------------------------------------------------------------------------------
# Versions: the flag is per document, so a historical hit carries it and is counted once
# ---------------------------------------------------------------------------------------------


def test_a_historical_hit_carries_the_flag_and_is_counted_once(h: Harness) -> None:
    tenant = _tenant("sup-hist")
    _seed_profile(h.engine, tenant)
    doc = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    v2 = h.append(doc, doc.version_id, _body(3), tenant=tenant)
    h.index_and_publish(v2.version_id)
    source = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=4)
    client = _client(h)
    _relate(client, tenant, ALICE, source.document_id, doc.document_id, "SUPERSEDES")

    historical = _search(
        client,
        tenant,
        ALICE,
        version_scope="explicit",
        filters={"version_ids": [str(doc.version_id)]},
    ).json()
    hit_v1 = _hit(historical["results"], doc.version_id)
    assert hit_v1["currency"]["is_latest_version"] is False
    assert hit_v1["currency"]["legally_superseded"] is True
    assert "newer_version_status" not in hit_v1["currency"]
    assert historical["stale_result_count"] == 1

    latest = _search(client, tenant, ALICE).json()
    hit_v2 = _hit(latest["results"], v2.version_id)
    assert hit_v2["currency"]["is_latest_version"] is True
    assert hit_v2["currency"]["legally_superseded"] is True
    assert latest["stale_result_count"] == 1


# ---------------------------------------------------------------------------------------------
# Tenant isolation: a relation can never point across tenants
# ---------------------------------------------------------------------------------------------


def test_a_relation_across_tenants_is_impossible(h: Harness) -> None:
    tenant, other = _tenant("sup-x1"), _tenant("sup-x2")
    _seed_profile(h.engine, tenant)
    _seed_profile(h.engine, other)
    foreign_target = _publish(h, other, owner=ALICE, visibility=TENANT, n=1)
    local_source = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=2)
    client = _client(h)

    response = client.post(
        f"/v1/documents/{local_source.document_id}/relations",
        json={
            "target_document_id": str(foreign_target.document_id),
            "relation_type": "REPEALS",
        },
        headers=_headers(tenant, ALICE),
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "DOCUMENT_NOT_FOUND"

    # Even a direct insert is refused by the composite foreign key on (tenant_id, target).
    with pytest.raises(IntegrityError), h.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO document_relations (tenant_id, source_document_id, "
                "target_document_id, relation_type, created_by) "
                "VALUES (:t, :s, :x, 'REPEALS', 'test')"
            ),
            {"t": tenant, "s": local_source.document_id, "x": foreign_target.document_id},
        )

    # The other tenant's target stays unflagged for its own readers.
    other_body = _search(client, other, ALICE).json()
    assert (
        "legally_superseded"
        not in _hit(other_body["results"], foreign_target.version_id)["currency"]
    )


# ---------------------------------------------------------------------------------------------
# Ordering, count and statements: the flag changes no row and adds no query per result
# ---------------------------------------------------------------------------------------------


def test_result_set_and_order_are_unchanged_by_relations(h: Harness) -> None:
    tenant = _tenant("sup-order")
    _seed_profile(h.engine, tenant)
    docs = [_publish(h, tenant, owner=ALICE, visibility=TENANT, n=n) for n in (1, 2, 3)]
    client = _client(h)

    def shape(body: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [(r["version_id"], r["chunk_id"], r["score"]) for r in body["results"]]

    before = _search(client, tenant, ALICE).json()
    _relate(client, tenant, ALICE, docs[2].document_id, docs[0].document_id, "SUPERSEDES")
    _relate(client, tenant, ALICE, docs[1].document_id, docs[0].document_id, "AMENDS")
    after = _search(client, tenant, ALICE).json()

    assert len(before["results"]) == len(after["results"]) == 3
    assert shape(before) == shape(after)
    assert before["stale_result_count"] == 0
    assert after["stale_result_count"] == 1


def test_the_flag_adds_no_statement_per_result(h: Harness) -> None:
    tenant = _tenant("sup-n1")
    _seed_profile(h.engine, tenant)
    target = _publish(h, tenant, owner=ALICE, visibility=TENANT, n=1)
    hidden = _publish(h, tenant, owner=BOB, visibility=PRIVATE, n=2)
    client = _client(h)
    _relate(client, tenant, BOB, hidden.document_id, target.document_id, "REPEALS")
    one, statements_one = _statements(h.engine, lambda: h.search(tenant))
    assert [hit.version_id for hit in one] == [target.version_id]
    assert one[0].currency.legally_superseded is False

    for n in (3, 4):
        _publish(h, tenant, owner=ALICE, visibility=TENANT, n=n)
    three, statements_three = _statements(h.engine, lambda: h.search(tenant))

    assert len(three) == 3
    assert len(statements_three) == len(statements_one)


def test_the_document_read_finds_the_superseding_relation_through_the_target_index(
    h: Harness, admin_dsn: str
) -> None:
    """The GET detail statement can read the relation through ix_document_relations_target.

    This is a usability check. The tables are populated and analyzed, then sequential scans are
    disabled for the EXPLAIN only. With the default planner a 200-row relations table is scanned
    sequentially, which is the correct choice at that size. The plan must name the target index and
    must not scan the relations table. Only the single-document shape is pinned here. A tenant-wide
    search may build one set from the tenant's relations per statement (same result, measured in
    S11-015f).
    """
    tenant = _tenant("sup-plan")
    with h.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                "created_by, visibility) SELECT gen_random_uuid(), :t, 'user-alice', 'd' || g, "
                "'en', 'user-alice', 'TENANT' FROM generate_series(1, 2000) g"
            ),
            {"t": tenant},
        )
        conn.execute(
            text(
                "WITH d AS (SELECT id, row_number() OVER (ORDER BY id) rn FROM documents "
                "WHERE tenant_id = :t) INSERT INTO document_relations (tenant_id, "
                "source_document_id, target_document_id, relation_type, created_by) "
                "SELECT :t, s.id, t.id, 'REPEALS', 'user-alice' FROM d s "
                "JOIN d t ON t.rn = s.rn + 1000 WHERE s.rn <= 200"
            ),
            {"t": tenant},
        )
        target = conn.execute(
            text("SELECT target_document_id FROM document_relations WHERE tenant_id = :t LIMIT 1"),
            {"t": tenant},
        ).scalar_one()
    # ANALYZE needs the table owner. The runtime role is not the owner, so the admin DSN runs it.
    with psycopg.connect(
        make_url(admin_dsn).set(database=h.engine.url.database).render_as_string(False),
        autocommit=True,
    ) as admin:
        admin.execute("ANALYZE documents")
        admin.execute("ANALYZE document_relations")

    identity = IdentityContext(
        tenant_id=tenant, user_id=ALICE, roles=frozenset(), request_id="req-015d"
    )
    stmt = join_current_version(get_readable_document_stmt(identity, target)).add_columns(
        legally_superseded_column(identity)
    )
    sql = str(
        stmt.compile(dialect=postgresql.psycopg.dialect(), compile_kwargs={"literal_binds": True})
    )
    with h.engine.begin() as conn:
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(row[0] for row in conn.exec_driver_sql("EXPLAIN " + sql))
    assert "ix_document_relations_target" in plan, plan
    assert "Seq Scan on document_relations" not in plan, plan
