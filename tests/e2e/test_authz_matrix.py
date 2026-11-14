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
    upload_document,
    wait_until_ready,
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
    assert len(actual) == len(expected) == 25, sorted(actual)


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
        seeded_world.resolve(
            case.target_map,
            scratch=scratch,
            ready=route.needs_ready,
            label=label,
            relation=route.needs_relation,
        )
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

    # Positive control: the same search finds the persona's own document for its own marker. The
    # limit is the maximum (50): semantic and hybrid rank by fake, equal vectors, so with more
    # visible scratch documents than the default 10 the own document could fall outside the top
    # results (a tie-order effect of the fake embeddings, not an authorization result).
    own = client.search(world.docs[own_key].marker, mode=mode, limit=50)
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
        # limit 50 (the maximum): see the positive control in the no-filter leakage test.
        assert doc.id in _hit_ids(alice.search(doc.marker, mode=mode, limit=50))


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

    # Writes are the uniform 404: append and reindex (TENANT visibility grants read, not write).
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
    # Association needs manage of the collection AND read of the document (S11-011b): Bob reads
    # Alice's TENANT document, so he may attach it to a collection of his own. A scratch
    # collection keeps the shared B_COLL unchanged.
    own = _create_collection(bob, "Bob attaches a tenant document", "PRIVATE")
    attach = bob.request(
        "POST",
        f"/v1/collections/{own}/documents",
        json={"document_id": doc.id},
    )
    assert attach.status_code == 201, attach.text
    members = {item["id"] for item in list_all(bob, f"/v1/collections/{own}/documents")}
    assert doc.id in members
    assert doc.id not in {
        item["id"]
        for item in list_all(bob, f"/v1/collections/{world.colls['B_COLL'].id}/documents")
    }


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


# -- TENANT sharing (S11-011d) -------------------------------------------------------------------
#
# These tests create their own scratch documents and collections, so the shared world used by the
# matrix above is never changed. Markers are letters only: one keyword lexeme each.


def _letters(prefix: str) -> str:
    """A lowercase, letters-only token (hex digits mapped to a..p) for keyword search."""
    return prefix + "".join(chr(ord("a") + int(ch, 16)) for ch in uuid.uuid4().hex[:12])


def _scratch_document(world: World, owner: str, *, visibility: str, marker: str) -> tuple[str, str]:
    """A READY document of the owner's tenant, with the marker in its body. (id, title)."""
    title = f"Scratch {marker}"
    response = upload_document(
        world.client(owner),
        text=f"Scratch permit {marker} for a sharing case.\n".encode(),
        filename=f"{marker}.txt",
        metadata={"title": title, "language": "en", "visibility": visibility},
        key=idempotency_key(f"s11d-doc-{marker}"),
    )
    assert response.status_code == 202, response.text
    doc_id, version_id = str(response.json()["document_id"]), str(response.json()["version_id"])
    wait_until_ready(world.client(owner), doc_id, version_id, world)
    return doc_id, title


def _document_etag(client: Any, document_id: str) -> str:
    response = client.request("GET", f"/v1/documents/{document_id}")
    assert response.status_code == 200, response.text
    return f'"{response.json()["row_revision"]}"'


def _collection_etag(client: Any, collection_id: str) -> str:
    response = client.request("GET", f"/v1/collections/{collection_id}")
    assert response.status_code == 200, response.text
    return f'"{response.json()["row_revision"]}"'


def _create_collection(client: Any, name: str, visibility: str) -> str:
    response = client.request(
        "POST", "/v1/collections", json={"name": name, "visibility": visibility}
    )
    assert response.status_code == 201, response.text
    collection_id: str = response.json()["id"]
    return collection_id


def _attach(client: Any, collection_id: str, document_id: str) -> None:
    response = client.request(
        "POST", f"/v1/collections/{collection_id}/documents", json={"document_id": document_id}
    )
    assert response.status_code in (200, 201), response.text


def _collection_ids(client: Any, scope: str) -> set[str]:
    response = client.request("GET", "/v1/collections", params={"scope": scope, "limit": 100})
    assert response.status_code == 200, response.text
    assert response.json()["next_cursor"] is None
    return {str(item["id"]) for item in response.json()["items"]}


def _assert_uniform_404(denied: httpx.Response, absent: httpx.Response, code: str) -> None:
    assert denied.status_code == 404, denied.text
    assert absent.status_code == 404, absent.text
    assert denied.json()["code"] == code, denied.text
    assert _problem(denied) == _problem(absent), (denied.text, absent.text)


def test_visibility_flip_takes_effect_on_the_next_request(seeded_world: World) -> None:
    world = seeded_world
    alice, bob = world.client(ALICE), world.client(BOB)
    marker = _letters("qflip")
    doc_id, _ = _scratch_document(world, ALICE, visibility="PRIVATE", marker=marker)
    path = f"/v1/documents/{doc_id}"

    assert bob.request("GET", path).status_code == 404
    assert _hit_ids(bob.search(marker)) == set()

    up = alice.request(
        "PATCH",
        path,
        json={"visibility": "TENANT"},
        headers={"If-Match": _document_etag(alice, doc_id)},
    )
    assert up.status_code == 200, up.text
    assert bob.request("GET", path).status_code == 200
    assert doc_id in _hit_ids(bob.search(marker))
    assert doc_id in {item["id"] for item in list_all(bob, "/v1/documents")}

    down = alice.request(
        "PATCH", path, json={"visibility": "PRIVATE"}, headers={"If-Match": up.headers["etag"]}
    )
    assert down.status_code == 200, down.text
    assert bob.request("GET", path).status_code == 404
    assert _hit_ids(bob.search(marker)) == set()
    assert doc_id not in {item["id"] for item in list_all(bob, "/v1/documents")}


def test_tenant_collection_hides_private_members_and_scope_shared_lists_only_tenant(
    seeded_world: World,
) -> None:
    world = seeded_world
    alice, bob, admin = world.client(ALICE), world.client(BOB), world.client(ADMIN_A)
    a_ten, a_priv = world.docs["A_TEN"], world.docs["A_PRIV"]
    with_hidden = _create_collection(alice, "Shared with hidden CS1", "TENANT")
    without_hidden = _create_collection(alice, "Shared without hidden CS2", "TENANT")
    _attach(alice, with_hidden, a_ten.id)
    _attach(alice, with_hidden, a_priv.id)
    _attach(alice, without_hidden, a_ten.id)

    got = bob.request("GET", f"/v1/collections/{with_hidden}")
    assert got.status_code == 200, got.text
    assert got.json()["visibility"] == "TENANT"

    bob_with = bob.request("GET", f"/v1/collections/{with_hidden}/documents")
    bob_without = bob.request("GET", f"/v1/collections/{without_hidden}/documents")
    assert bob_with.status_code == 200, bob_with.text
    assert {item["id"] for item in bob_with.json()["items"]} == {a_ten.id}
    assert set(bob_with.json()) == {"items", "next_cursor"}
    # The hidden member leaves no entry, count or reference: the body equals the one of the
    # collection that never had it.
    assert bob_with.json() == bob_without.json()
    assert a_priv.id not in bob_with.text
    assert a_priv.title not in bob_with.text
    assert list_all(bob, f"/v1/collections/{with_hidden}/documents") == list_all(
        bob, f"/v1/collections/{without_hidden}/documents"
    )
    assert _hit_ids(bob.search(a_priv.marker, collection_ids=[with_hidden])) == set()
    assert _hit_ids(bob.search(a_ten.marker, collection_ids=[with_hidden])) == {a_ten.id}

    bob_shared = _collection_ids(bob, "shared")
    assert {with_hidden, without_hidden} <= bob_shared
    assert world.colls["A_COLL"].id not in bob_shared
    assert world.colls["T_COLL"].id not in bob_shared
    admin_shared = _collection_ids(admin, "shared")
    assert with_hidden in admin_shared
    assert world.colls["A_COLL"].id not in admin_shared, "admin must not see Alice's PRIVATE"


def test_another_user_cannot_manage_a_tenant_collection(seeded_world: World) -> None:
    world = seeded_world
    alice, bob = world.client(ALICE), world.client(BOB)
    a_ten = world.docs["A_TEN"]
    cid = _create_collection(alice, "Managed by owner CM1", "TENANT")
    _attach(alice, cid, a_ten.id)
    etag = _collection_etag(alice, cid)
    path = f"/v1/collections/{cid}"
    missing = f"/v1/collections/{uuid.uuid4()}"

    _assert_uniform_404(
        bob.request("PATCH", path, json={"name": "Bob renamed"}, headers={"If-Match": etag}),
        bob.request("PATCH", missing, json={"name": "Bob renamed"}, headers={"If-Match": etag}),
        "COLLECTION_NOT_FOUND",
    )
    _assert_uniform_404(
        bob.request("PATCH", path, json={"visibility": "PRIVATE"}, headers={"If-Match": etag}),
        bob.request("PATCH", missing, json={"visibility": "PRIVATE"}, headers={"If-Match": etag}),
        "COLLECTION_NOT_FOUND",
    )
    _assert_uniform_404(
        bob.request("DELETE", path, headers={"If-Match": etag}),
        bob.request("DELETE", missing, headers={"If-Match": etag}),
        "COLLECTION_NOT_FOUND",
    )
    attach_denied = bob.request("POST", f"{path}/documents", json={"document_id": a_ten.id})
    attach_absent = bob.request("POST", f"{missing}/documents", json={"document_id": a_ten.id})
    assert attach_denied.status_code == 404, attach_denied.text
    assert _problem(attach_denied) == _problem(attach_absent)
    assert bob.request("DELETE", f"{path}/documents/{a_ten.id}").status_code == 404

    after = alice.request("GET", path).json()
    assert after["name"] == "Managed by owner CM1"
    assert after["visibility"] == "TENANT"
    assert after["status"] == "ACTIVE"
    assert after["row_revision"] == int(etag.strip('"'))
    assert {item["id"] for item in list_all(alice, f"{path}/documents")} == {a_ten.id}


def test_visibility_change_audit_rows_carry_only_old_and_new(seeded_world: World) -> None:
    world = seeded_world
    alice = world.client(ALICE)
    marker = _letters("qaudit")
    doc_id, title = _scratch_document(world, ALICE, visibility="PRIVATE", marker=marker)
    up = alice.request(
        "PATCH",
        f"/v1/documents/{doc_id}",
        json={"visibility": "TENANT"},
        headers={"If-Match": _document_etag(alice, doc_id)},
    )
    assert up.status_code == 200, up.text
    down = alice.request(
        "PATCH",
        f"/v1/documents/{doc_id}",
        json={"visibility": "PRIVATE"},
        headers={"If-Match": up.headers["etag"]},
    )
    assert down.status_code == 200, down.text

    coll_name = f"Audit {marker}"
    cid = _create_collection(alice, coll_name, "PRIVATE")
    flip = alice.request(
        "PATCH",
        f"/v1/collections/{cid}",
        json={"visibility": "TENANT"},
        headers={"If-Match": _collection_etag(alice, cid)},
    )
    assert flip.status_code == 200, flip.text

    rows = audit_rows(world.db)
    doc_rows = [
        row
        for row in rows
        if row["action"] == "DOCUMENT_VISIBILITY_CHANGED" and str(row["document_id"]) == doc_id
    ]
    coll_rows = [
        row
        for row in rows
        if row["action"] == "COLLECTION_VISIBILITY_CHANGED" and str(row["collection_id"]) == cid
    ]
    assert [row["metadata"] for row in doc_rows] == [
        {"old": "PRIVATE", "new": "TENANT"},
        {"old": "TENANT", "new": "PRIVATE"},
    ]
    assert [row["metadata"] for row in coll_rows] == [{"old": "PRIVATE", "new": "TENANT"}]
    needles = [title, marker, f"{marker}.txt", coll_name]
    for row in doc_rows + coll_rows:
        assert set(row["metadata"]) == {"old", "new"}, row
        serialized = json.dumps(row, default=str)
        for needle in needles:
            assert needle not in serialized, f"{row['action']} leaks {needle!r}"
