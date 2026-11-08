"""Authorization matrix and isolation/leak suite over real HTTP (MVP-030b).

Everything runs against one seeded world per module (``conftest.seeded_world``): the API and the
worker are separate OS processes, and the documents are indexed by the worker.

- ``test_route_enumeration_guard``: every APIRoute of the app is in the matrix, and no matrix row is
  stale.
- ``test_authorization_matrix``: one case per (route, shared target, persona), see ``authz_matrix``.
  A denied case must return a 404 whose problem body equals that of a never-existing resource
  (uniform not-found), and must not contain foreign titles, filenames, markers, object keys or
  tenant IDs.
- Leak tests: keyword and hybrid search with foreign, mixed and own collection filters; document
  and collection lists; admin containment; the same subject ID in another tenant; TENANT-visibility
  documents (readable, never writable); collection membership grants nothing; audit denials.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute

from dkms.config import Settings
from dkms.main import create_app
from e2e.authz_matrix import (
    ADMIN_A,
    ADMIN_B,
    ALICE,
    ANON,
    BOB,
    CASES,
    MANAGE_COLL,
    NON_API_ROUTE_ALLOWLIST,
    READ_DOC,
    ROUTES,
    TB_ALICE,
    Case,
    new_label,
)
from e2e.client import idempotency_key
from e2e.db import E2EDatabase, audit_rows
from e2e.world import (
    TENANT_A,
    TENANT_B,
    TENANT_BY_PERSONA,
    UPLOAD_TEXT_TEMPLATE,
    World,
    list_all,
)

NONEXISTENT_MARKER = "qnonexistentmarkerzz"


def _problem(response: httpx.Response) -> dict[str, Any]:
    """The problem body without the per-request fields (request_id, instance)."""
    body: dict[str, Any] = response.json()
    body.pop("request_id", None)
    body.pop("instance", None)
    return body


def _random_ids(ids: dict[str, str], names: list[str]) -> dict[str, str]:
    """A copy of ``ids`` with the named placeholders replaced by never-existing UUIDs."""
    replaced = dict(ids)
    for name in names:
        replaced[name] = str(uuid.uuid4())
        if name == "document_id":
            replaced["version_id"] = str(uuid.uuid4())
    return replaced


def _assert_no_foreign(response: httpx.Response, strings: list[str], what: str) -> None:
    for text in strings:
        assert text not in response.text, f"{what}: foreign value {text!r} in response body"


# -- route enumeration -------------------------------------------------------------------------


def _enumerate_routes(router: Any, prefix: str = "") -> tuple[set[tuple[str, str]], set[str]]:
    """(method, path) of every APIRoute, and the paths of other routes, through nested routers."""
    api: set[tuple[str, str]] = set()
    other: set[str] = set()
    for route in router.routes:
        if type(route).__name__ == "_IncludedRouter":
            child_api, child_other = _enumerate_routes(
                route.original_router, prefix + route.include_context.prefix
            )
            api |= child_api
            other |= child_other
        elif isinstance(route, APIRoute):
            for method in route.methods:
                api.add((method, prefix + route.path))
        else:
            other.add(prefix + str(getattr(route, "path", type(route).__name__)))
    return api, other


def test_route_enumeration_guard() -> None:
    app = create_app(Settings(_env_file=None, environment="test"))
    actual, non_api = _enumerate_routes(app.router)
    expected = set(ROUTES)

    missing = sorted(actual - expected)
    stale = sorted(expected - actual)
    assert not missing, f"routes without an authorization matrix row: {missing}"
    assert not stale, f"matrix rows that no route serves: {stale}"
    assert non_api <= NON_API_ROUTE_ALLOWLIST, f"unlisted non-API routes: {sorted(non_api)}"
    assert len(actual) == len(expected) == 21, sorted(actual)


# -- the matrix --------------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.test_id)
def test_authorization_matrix(case: Case, seeded_world: World) -> None:
    route = ROUTES[(case.method, case.template)]
    assert route.builder is not None
    label = new_label(case)
    client = seeded_world.client(case.persona)
    # Allowed mutations run on scratch resources so the shared world never changes.
    scratch = case.outcome == "ok" and route.mutating and bool(case.targets)
    ids = (
        seeded_world.resolve(case.target_map, scratch=scratch, ready=route.needs_ready, label=label)
        if case.targets
        else {}
    )
    method, path, kwargs = route.builder(ids, label)
    response = client.request(method, path, **kwargs)
    detail = f"{case.test_id} -> {response.status_code} {response.text[:400]}"

    if case.outcome == "ok":
        assert response.status_code == route.success, detail
        return
    if case.outcome == "unauth":
        assert response.status_code == 401, detail
        assert response.json()["code"] == "UNAUTHENTICATED", detail
        return

    assert response.status_code == 404, detail
    assert response.status_code != 403, detail
    expected_body = _problem(response)
    assert expected_body["status"] == 404, detail

    # Uniform not-found: some variant with one denied resource replaced by a never-existing ID
    # must produce the same problem body (same status, code, title, type and detail).
    matched = False
    for name in case.target_map:
        variant_ids = _random_ids(ids, [name])
        v_method, v_path, v_kwargs = route.builder(variant_ids, f"{label}-missing-{name}")
        variant = client.request(v_method, v_path, **v_kwargs)
        if variant.status_code == 404 and _problem(variant) == expected_body:
            matched = True
            break
    assert matched, f"denied body differs from a missing resource: {detail}"

    own_tenant = TENANT_BY_PERSONA.get(case.persona)
    unreadable = tuple(k for k in READ_DOC if READ_DOC[k][case.persona] != "ok")
    unmanaged = tuple(k for k in MANAGE_COLL if MANAGE_COLL[k][case.persona] != "ok")
    _assert_no_foreign(
        response,
        seeded_world.foreign_strings(
            own_tenant=own_tenant, unreadable_docs=unreadable, unmanaged_colls=unmanaged
        ),
        case.test_id,
    )


# -- search leakage ----------------------------------------------------------------------------


def _hit_ids(response: httpx.Response) -> set[str]:
    assert response.status_code == 200, response.text
    return {str(r["document_id"]) for r in response.json()["results"]}


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
@pytest.mark.parametrize("persona", [BOB, TB_ALICE])
def test_no_leakage_search_without_filters(persona: str, mode: str, seeded_world: World) -> None:
    world = seeded_world
    client = world.client(persona)
    alice_doc = world.docs["A_PRIV"]
    own_key = "B_DOC" if persona == BOB else "T_DOC"

    leaked = client.search(alice_doc.marker, mode=mode)
    baseline = client.search(NONEXISTENT_MARKER, mode=mode)
    assert leaked.status_code == 200, leaked.text
    assert baseline.status_code == 200, baseline.text
    # Counts equal those of a world where Alice's content did not exist: the same query text with
    # no Alice marker. Keyword search returns nothing for the nonexistent token. Hybrid search
    # ranks the caller's visible chunks by vector similarity, so its baseline is not empty but
    # must have the same count.
    assert len(leaked.json()["results"]) == len(baseline.json()["results"]), (
        f"leaked={leaked.json()['results']!r} baseline={baseline.json()['results']!r}"
    )
    if mode == "keyword":
        assert len(baseline.json()["results"]) == 0, baseline.text
    assert alice_doc.id not in _hit_ids(leaked)
    # The response echoes the caller's own query, so only the results are inspected.
    results_text = json.dumps(leaked.json()["results"])
    for foreign_text in (alice_doc.title, alice_doc.marker):
        assert foreign_text not in results_text, f"{persona} {mode}: {foreign_text!r} in results"

    # Positive control: the same search finds the persona's own document for its own marker.
    own = client.search(world.docs[own_key].marker, mode=mode)
    assert world.docs[own_key].id in _hit_ids(own), own.text


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
def test_no_leakage_search_with_collection_filters(mode: str, seeded_world: World) -> None:
    world = seeded_world
    bob = world.client(BOB)
    alice_coll, bob_coll = world.colls["A_COLL"], world.colls["B_COLL"]
    alice_doc = world.docs["A_PRIV"]
    random_coll = str(uuid.uuid4())

    foreign = bob.search(alice_doc.marker, mode=mode, collection_ids=[alice_coll.id])
    only_random = bob.search(alice_doc.marker, mode=mode, collection_ids=[random_coll])
    # A foreign ID is indistinguishable from a missing one (contracts section on scope).
    assert foreign.status_code == 404, foreign.text
    assert _problem(foreign) == _problem(only_random)
    assert foreign.json()["detail"] == "Search scope not found."
    _assert_no_foreign(foreign, [alice_coll.id, alice_coll.name], "foreign filter")

    # Mixed: own + Alice's + random is the same documented 404 as the invalid IDs alone.
    mixed = bob.search(
        alice_doc.marker, mode=mode, collection_ids=[bob_coll.id, alice_coll.id, random_coll]
    )
    mixed_without_own = bob.search(
        alice_doc.marker, mode=mode, collection_ids=[alice_coll.id, random_coll]
    )
    assert mixed.status_code == 404, mixed.text
    assert _problem(mixed) == _problem(mixed_without_own) == _problem(only_random)
    _assert_no_foreign(mixed, [alice_coll.id, alice_coll.name], "mixed filter")

    # Own collection only: allowed, and never contains Alice's document.
    own = bob.search(alice_doc.marker, mode=mode, collection_ids=[bob_coll.id])
    assert alice_doc.id not in _hit_ids(own)
    assert own.status_code == 200, own.text


def test_no_leakage_search_is_anonymous_401(seeded_world: World) -> None:
    anonymous = seeded_world.client(ANON)
    for mode in ("keyword", "semantic", "hybrid"):
        response = anonymous.search(seeded_world.docs["A_PRIV"].marker, mode=mode)
        assert response.status_code == 401, response.text
        _assert_no_foreign(response, [seeded_world.docs["A_PRIV"].title], "anonymous search")


def test_alice_sees_her_private_content_in_search(seeded_world: World) -> None:
    """Positive control for the leak tests: the owner really can find the marker."""
    alice = seeded_world.client(ALICE)
    doc = seeded_world.docs["A_PRIV"]
    for mode in ("keyword", "semantic", "hybrid"):
        assert doc.id in _hit_ids(alice.search(doc.marker, mode=mode))


# -- lists -------------------------------------------------------------------------------------


def test_lists_contain_no_foreign_documents_or_collections(seeded_world: World) -> None:
    world = seeded_world
    bob_docs = {item["id"]: item for item in list_all(world.client(BOB), "/v1/documents")}
    assert world.docs["B_DOC"].id in bob_docs
    assert world.docs["A_TEN"].id in bob_docs  # TENANT visibility is readable
    assert world.docs["A_PRIV"].id not in bob_docs
    assert world.docs["T_DOC"].id not in bob_docs
    bob_text = json.dumps(list(bob_docs.values()))
    _assert_no_foreign(
        httpx.Response(200, text=bob_text),
        [world.docs["A_PRIV"].title, world.docs["A_PRIV"].filename, world.docs["T_DOC"].title],
        "bob document list",
    )

    bob_colls = {item["id"] for item in list_all(world.client(BOB), "/v1/collections")}
    assert world.colls["B_COLL"].id in bob_colls
    assert world.colls["A_COLL"].id not in bob_colls
    assert world.colls["T_COLL"].id not in bob_colls

    bob_members = {
        item["id"]
        for item in list_all(
            world.client(BOB), f"/v1/collections/{world.colls['B_COLL'].id}/documents"
        )
    }
    assert world.docs["B_DOC"].id in bob_members
    assert world.docs["A_PRIV"].id not in bob_members

    tb_docs = {item["id"] for item in list_all(world.client(TB_ALICE), "/v1/documents")}
    assert world.docs["T_DOC"].id in tb_docs
    assert world.docs["A_PRIV"].id not in tb_docs
    assert world.docs["A_TEN"].id not in tb_docs
    assert world.docs["B_DOC"].id not in tb_docs
    tb_colls = {item["id"] for item in list_all(world.client(TB_ALICE), "/v1/collections")}
    assert world.colls["T_COLL"].id in tb_colls
    assert world.colls["A_COLL"].id not in tb_colls
    assert world.colls["B_COLL"].id not in tb_colls


def test_admin_of_tenant_a_sees_only_tenant_a(seeded_world: World) -> None:
    world = seeded_world
    admin = world.client(ADMIN_A)
    docs = {item["id"] for item in list_all(admin, "/v1/documents")}
    assert world.docs["A_PRIV"].id in docs
    assert world.docs["T_DOC"].id not in docs
    assert _hit_ids(admin.search(world.docs["A_PRIV"].marker)) == {world.docs["A_PRIV"].id}
    assert _hit_ids(admin.search(world.docs["T_DOC"].marker)) == set()


def test_admin_of_tenant_b_is_contained_to_tenant_b(seeded_world: World) -> None:
    world = seeded_world
    admin = world.client(ADMIN_B)
    docs = {item["id"] for item in list_all(admin, "/v1/documents")}
    assert world.docs["T_DOC"].id in docs
    assert world.docs["A_PRIV"].id not in docs
    assert world.docs["A_TEN"].id not in docs
    assert _hit_ids(admin.search(world.docs["A_PRIV"].marker)) == set()


def test_same_subject_in_tenant_b_sees_nothing_of_tenant_a(seeded_world: World) -> None:
    world = seeded_world
    tb = world.client(TB_ALICE)
    assert _hit_ids(tb.search(world.docs["A_PRIV"].marker)) == set()
    assert _hit_ids(tb.search(world.docs["A_TEN"].marker)) == set()
    assert _hit_ids(tb.search(world.docs["T_DOC"].marker)) == {world.docs["T_DOC"].id}


# -- TENANT visibility and collection membership ------------------------------------------------


def test_tenant_visibility_document_is_readable_but_not_writable(seeded_world: World) -> None:
    world = seeded_world
    bob = world.client(BOB)
    doc = world.docs["A_TEN"]
    base = f"/v1/documents/{doc.id}"

    assert bob.request("GET", base).status_code == 200
    versions = bob.request("GET", f"{base}/versions")
    assert versions.status_code == 200
    assert versions.json()["items"][0]["id"] == doc.version_id
    content = bob.request("GET", f"{base}/versions/{doc.version_id}/content")
    assert content.status_code == 200
    assert content.content == (UPLOAD_TEXT_TEMPLATE.format(marker=doc.marker)).encode()
    assert bob.request("GET", f"{base}/processing").status_code == 200
    assert bob.request("GET", f"{base}/versions/{doc.version_id}/extraction").status_code == 200
    chunks = bob.request("GET", f"{base}/versions/{doc.version_id}/chunks")
    assert chunks.status_code == 200
    assert chunks.json()["items"], chunks.text
    assert doc.id in _hit_ids(bob.search(doc.marker))

    # Writes are the uniform 404: append, reindex, attach to Bob's own collection.
    append = bob.request(
        "POST",
        f"{base}/versions",
        data={"metadata": json.dumps({"expected_current_version_id": doc.version_id})},
        files={"file": ("bob.txt", b"Bob tries to append.\n", "text/plain")},
        headers={"Idempotency-Key": idempotency_key("tenant-vis-append")},
    )
    assert append.status_code == 404, append.text
    assert append.json()["code"] == "DOCUMENT_NOT_FOUND"
    reindex = bob.request("POST", f"{base}/versions/{doc.version_id}/reindex", json={})
    assert reindex.status_code == 404, reindex.text
    attach = bob.request(
        "POST",
        f"/v1/collections/{world.colls['B_COLL'].id}/documents",
        json={"document_id": doc.id},
    )
    assert attach.status_code == 404, attach.text
    assert attach.json()["code"] == "DOCUMENT_NOT_FOUND"
    members = {
        item["id"]
        for item in list_all(bob, f"/v1/collections/{world.colls['B_COLL'].id}/documents")
    }
    assert doc.id not in members


def test_collection_membership_grants_no_document_permission(seeded_world: World) -> None:
    world = seeded_world
    bob = world.client(BOB)
    alice_doc = world.docs["A_PRIV"]
    bob_coll = world.colls["B_COLL"]

    attach = bob.request(
        "POST", f"/v1/collections/{bob_coll.id}/documents", json={"document_id": alice_doc.id}
    )
    assert attach.status_code == 404, attach.text
    assert attach.json()["code"] == "DOCUMENT_NOT_FOUND"

    assert bob.request("GET", f"/v1/documents/{alice_doc.id}").status_code == 404
    members = {item["id"] for item in list_all(bob, f"/v1/collections/{bob_coll.id}/documents")}
    assert alice_doc.id not in members
    filtered = bob.search(alice_doc.marker, collection_ids=[bob_coll.id])
    assert filtered.status_code == 200, filtered.text
    assert alice_doc.id not in _hit_ids(filtered)


# -- audit ---------------------------------------------------------------------------------------


def _denied_rows(db: E2EDatabase, request_id: str) -> list[dict[str, Any]]:
    return [row for row in audit_rows(db, request_id) if row["action"] == "ACCESS_DENIED"]


def test_denied_reads_are_audited_only_for_the_denied_actor(
    seeded_world: World,
) -> None:
    world = seeded_world
    alice_doc = world.docs["A_PRIV"]
    rid = f"e2e-audit-bob-{uuid.uuid4().hex[:12]}"
    bob = world.client(BOB)
    denied = bob.request(
        "GET", f"/v1/documents/{alice_doc.id}/processing", headers={"X-Request-ID": rid}
    )
    assert denied.status_code == 404, denied.text
    rows = _denied_rows(world.db, rid)
    assert rows, "a denied read must write an ACCESS_DENIED row"
    for row in rows:
        assert row["tenant_id"] == TENANT_A
        assert row["actor_user_id"] == "user-bob"
        assert row["outcome"] == "DENIED"

    tb_rid = f"e2e-audit-tb-{uuid.uuid4().hex[:12]}"
    tb = world.client(TB_ALICE)
    tb_denied = tb.request(
        "GET",
        f"/v1/documents/{alice_doc.id}/versions/{alice_doc.version_id}/content",
        headers={"X-Request-ID": tb_rid},
    )
    assert tb_denied.status_code == 404, tb_denied.text
    tb_rows = _denied_rows(world.db, tb_rid)
    assert tb_rows, "a denied content read must write an ACCESS_DENIED row"
    for row in tb_rows:
        assert row["tenant_id"] == TENANT_B
        assert row["actor_user_id"] == "user-alice"

    # The owner's successful read writes no denial.
    ok_rid = f"e2e-audit-alice-{uuid.uuid4().hex[:12]}"
    ok = world.client(ALICE).request(
        "GET", f"/v1/documents/{alice_doc.id}/processing", headers={"X-Request-ID": ok_rid}
    )
    assert ok.status_code == 200, ok.text
    assert _denied_rows(world.db, ok_rid) == []


def test_no_audit_row_contains_owner_title_or_marker(seeded_world: World) -> None:
    world = seeded_world
    needles = [
        world.docs["A_PRIV"].title,
        world.docs["A_PRIV"].marker,
        world.docs["A_PRIV"].filename,
    ]
    for row in audit_rows(world.db):
        text = json.dumps(row, default=str)
        for needle in needles:
            assert needle not in text, f"audit row leaks {needle!r}: {row['action']}"
