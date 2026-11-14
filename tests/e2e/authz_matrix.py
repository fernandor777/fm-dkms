"""Declarative authorization matrix for the process E2E suite (MVP-030b).

Every route of the application appears once in :data:`ROUTES`, keyed by ``(method, path
template)``. Each route declares the capability it requires and its success status. :data:`CASES`
expands the routes into one case per (route, shared target, persona), with the expected outcome:

- ``ok``: the route's success status (``RouteSpec.success``).
- ``denied``: ``404`` with the same problem body as a never-existing ID (uniform not-found), never
  ``403``, and no foreign title, filename, marker, object key or tenant ID in the body.
- ``unauth``: ``401 UNAUTHENTICATED`` (no identity). Only ``anonymous`` gets this outcome, and only
  on ``/v1`` routes. Health routes are public.

Targets are shared world keys (see ``world.py``). Personas:

- ``alice``: owner in tenant A. ``bob``: same tenant, not owner. ``tenant_a_admin``: DKMS_ADMIN in
  tenant A. ``tenant_b_alice``: the same subject ID in tenant B. ``tenant_b_admin``: DKMS_ADMIN in
  tenant B. ``anonymous``: no identity headers.

Predicates (api.md and contracts.md section 2): read = same tenant AND (owner OR TENANT visibility
OR admin); write = same tenant AND (owner OR admin); manage a collection = same tenant AND (owner
OR admin). Attaching a document to a collection needs manage of the collection AND read of the
document (S11-011b). Collection membership grants no document permission.

Relations (S11-015c): list needs read of the path document; create and delete need write of the
source (the path document) AND read of the target (``target_document_id``). The matrix expands
every ordered pair of different shared documents; a self relation is a 422 covered by the
integration tests, not a matrix outcome.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from e2e.client import idempotency_key

Capability = Literal["read", "write", "owner-admin", "public", "authenticated"]
Outcome = Literal["ok", "denied", "unauth"]

ALICE: Final = "alice"
BOB: Final = "bob"
ADMIN_A: Final = "tenant_a_admin"
TB_ALICE: Final = "tenant_b_alice"
ADMIN_B: Final = "tenant_b_admin"
ANON: Final = "anonymous"
PERSONAS: Final = (ALICE, BOB, ADMIN_A, TB_ALICE, ADMIN_B, ANON)
IDENTIFIED: Final = (ALICE, BOB, ADMIN_A, TB_ALICE, ADMIN_B)

DOC_KEYS: Final = ("A_PRIV", "A_TEN", "B_DOC", "T_DOC")
COLL_KEYS: Final = ("A_COLL", "B_COLL", "T_COLL")

_O: Final = "ok"
_D: Final = "denied"
_U: Final = "unauth"

# Document read predicate, per document and persona.
READ_DOC: Final[dict[str, dict[str, Outcome]]] = {
    "A_PRIV": {ALICE: _O, BOB: _D, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "A_TEN": {ALICE: _O, BOB: _O, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "B_DOC": {ALICE: _D, BOB: _O, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "T_DOC": {ALICE: _D, BOB: _D, ADMIN_A: _D, TB_ALICE: _O, ADMIN_B: _O, ANON: _U},
}
# Document write predicate (owner or same-tenant admin; TENANT visibility grants read only).
WRITE_DOC: Final[dict[str, dict[str, Outcome]]] = {
    "A_PRIV": {ALICE: _O, BOB: _D, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "A_TEN": {ALICE: _O, BOB: _D, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "B_DOC": {ALICE: _D, BOB: _O, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "T_DOC": {ALICE: _D, BOB: _D, ADMIN_A: _D, TB_ALICE: _O, ADMIN_B: _O, ANON: _U},
}
# Collection manage predicate (owner or same-tenant admin).
MANAGE_COLL: Final[dict[str, dict[str, Outcome]]] = {
    "A_COLL": {ALICE: _O, BOB: _D, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "B_COLL": {ALICE: _D, BOB: _O, ADMIN_A: _O, TB_ALICE: _D, ADMIN_B: _D, ANON: _U},
    "T_COLL": {ALICE: _D, BOB: _D, ADMIN_A: _D, TB_ALICE: _O, ADMIN_B: _O, ANON: _U},
}
# Initial memberships created by the world (collection key, document key).
MEMBERSHIPS: Final = frozenset({("A_COLL", "A_PRIV"), ("B_COLL", "B_DOC"), ("T_COLL", "T_DOC")})


@dataclass(frozen=True)
class Case:
    """One expected outcome: a route, its shared targets (placeholder -> key) and a persona."""

    method: str
    template: str
    targets: tuple[tuple[str, str], ...]
    persona: str
    outcome: Outcome

    @property
    def target_map(self) -> dict[str, str]:
        return dict(self.targets)

    @property
    def test_id(self) -> str:
        targets = "+".join(f"{name}={key}" for name, key in self.targets) or "none"
        return f"{self.method}-{self.template}|{targets}|{self.persona}"


@dataclass(frozen=True)
class RouteSpec:
    capability: Capability
    success: int
    mutating: bool
    needs_ready: bool = False
    # True when a successful case needs an existing relation (DELETE): the world creates it on the
    # scratch resources of that case (see ``World.resolve``).
    needs_relation: bool = False
    builder: Callable[[Mapping[str, str], str], tuple[str, str, dict[str, Any]]] | None = None


def _text_file(label: str) -> dict[str, Any]:
    return {
        "files": {
            "file": (
                f"matrix-{label[:40]}.txt",
                b"Matrix upload for an authz case.\n",
                "text/plain",
            )
        },
    }


def _build_create_collection(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    return "POST", "/v1/collections", {"json": {"name": f"Matrix {label}"[:200]}}


def _build_patch_collection(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/collections/{ids['collection_id']}"
    kwargs = {"json": {"name": f"Renamed {label}"[:200]}, "headers": {"If-Match": '"1"'}}
    return "PATCH", path, kwargs


def _build_delete_collection(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/collections/{ids['collection_id']}"
    return "DELETE", path, {"headers": {"If-Match": '"1"'}}


def _build_attach(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/collections/{ids['collection_id']}/documents"
    return "POST", path, {"json": {"document_id": ids["document_id"]}}


def _build_detach(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/collections/{ids['collection_id']}/documents/{ids['document_id']}"
    return "DELETE", path, {}


def _build_list_collection_documents(
    ids: Mapping[str, str], label: str
) -> tuple[str, str, dict[str, Any]]:
    return "GET", f"/v1/collections/{ids['collection_id']}/documents", {}


def _build_patch_document(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    # Visibility is set to TENANT: a real change for a PRIVATE scratch document, a no-op for a
    # TENANT one. Both answer 200. If-Match is the document's current revision (see world.resolve).
    path = f"/v1/documents/{ids['document_id']}"
    kwargs = {"json": {"visibility": "TENANT"}, "headers": {"If-Match": ids["document_etag"]}}
    return "PATCH", path, kwargs


def _build_create_document(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    metadata = {"title": f"Matrix {label}"[:200], "language": "en", "visibility": "PRIVATE"}
    kwargs: dict[str, Any] = _text_file(label)
    kwargs["data"] = {"metadata": json.dumps(metadata)}
    kwargs["headers"] = {"Idempotency-Key": idempotency_key(f"m-create-{label}")}
    return "POST", "/v1/documents", kwargs


def _build_append(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/documents/{ids['document_id']}/versions"
    metadata = {"expected_current_version_id": ids["version_id"]}
    kwargs: dict[str, Any] = _text_file(label)
    kwargs["data"] = {"metadata": json.dumps(metadata)}
    kwargs["headers"] = {"Idempotency-Key": idempotency_key(f"m-append-{label}")}
    return "POST", path, kwargs


def _build_reindex(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/documents/{ids['document_id']}/versions/{ids['version_id']}/reindex"
    return "POST", path, {"json": {}}


RELATION_TYPE: Final = "RELATED"


def _build_list_relations(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    return "GET", f"/v1/documents/{ids['document_id']}/relations", {}


def _build_add_relation(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/documents/{ids['document_id']}/relations"
    body = {"target_document_id": ids["target_document_id"], "relation_type": RELATION_TYPE}
    return "POST", path, {"json": body}


def _build_remove_relation(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    path = f"/v1/documents/{ids['document_id']}/relations"
    query = {"target_document_id": ids["target_document_id"], "relation_type": RELATION_TYPE}
    return "DELETE", path, {"params": query}


def _build_search(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
    body: dict[str, Any] = {"query": "permit", "mode": "keyword", "limit": 10}
    if "collection_id" in ids:
        body["filters"] = {"collection_ids": [ids["collection_id"]]}
    return "POST", "/v1/knowledge/search", {"json": body}


def _build_get(path: str) -> Callable[[Mapping[str, str], str], tuple[str, str, dict[str, Any]]]:
    def build(ids: Mapping[str, str], label: str) -> tuple[str, str, dict[str, Any]]:
        return "GET", path.format(**ids), {}

    return build


ROUTES: Final[dict[tuple[str, str], RouteSpec]] = {
    ("GET", "/health/live"): RouteSpec("public", 200, False, builder=_build_get("/health/live")),
    ("GET", "/health/ready"): RouteSpec("public", 200, False, builder=_build_get("/health/ready")),
    ("POST", "/v1/collections"): RouteSpec(
        "authenticated", 201, False, builder=_build_create_collection
    ),
    ("GET", "/v1/collections"): RouteSpec(
        "owner-admin", 200, False, builder=_build_get("/v1/collections")
    ),
    ("GET", "/v1/collections/{collection_id}"): RouteSpec(
        "owner-admin", 200, False, builder=_build_get("/v1/collections/{collection_id}")
    ),
    ("PATCH", "/v1/collections/{collection_id}"): RouteSpec(
        "owner-admin", 200, True, builder=_build_patch_collection
    ),
    ("DELETE", "/v1/collections/{collection_id}"): RouteSpec(
        "owner-admin", 204, True, builder=_build_delete_collection
    ),
    ("POST", "/v1/collections/{collection_id}/documents"): RouteSpec(
        "owner-admin", 201, True, builder=_build_attach
    ),
    ("DELETE", "/v1/collections/{collection_id}/documents/{document_id}"): RouteSpec(
        "owner-admin", 204, True, builder=_build_detach
    ),
    ("GET", "/v1/collections/{collection_id}/documents"): RouteSpec(
        "owner-admin", 200, False, builder=_build_list_collection_documents
    ),
    ("POST", "/v1/documents"): RouteSpec(
        "authenticated", 202, False, builder=_build_create_document
    ),
    ("POST", "/v1/documents/{document_id}/versions"): RouteSpec(
        "write", 202, True, builder=_build_append
    ),
    ("GET", "/v1/documents"): RouteSpec("read", 200, False, builder=_build_get("/v1/documents")),
    ("GET", "/v1/documents/{document_id}"): RouteSpec(
        "read", 200, False, builder=_build_get("/v1/documents/{document_id}")
    ),
    ("PATCH", "/v1/documents/{document_id}"): RouteSpec(
        "write", 200, True, needs_ready=True, builder=_build_patch_document
    ),
    ("GET", "/v1/documents/{document_id}/versions"): RouteSpec(
        "read", 200, False, builder=_build_get("/v1/documents/{document_id}/versions")
    ),
    ("GET", "/v1/documents/{document_id}/versions/{version_id}/content"): RouteSpec(
        "read",
        200,
        False,
        builder=_build_get("/v1/documents/{document_id}/versions/{version_id}/content"),
    ),
    ("GET", "/v1/documents/{document_id}/versions/{version_id}/extraction"): RouteSpec(
        "read",
        200,
        False,
        builder=_build_get("/v1/documents/{document_id}/versions/{version_id}/extraction"),
    ),
    ("GET", "/v1/documents/{document_id}/versions/{version_id}/chunks"): RouteSpec(
        "read",
        200,
        False,
        builder=_build_get("/v1/documents/{document_id}/versions/{version_id}/chunks"),
    ),
    ("GET", "/v1/documents/{document_id}/processing"): RouteSpec(
        "read", 200, False, builder=_build_get("/v1/documents/{document_id}/processing")
    ),
    ("POST", "/v1/documents/{document_id}/versions/{version_id}/reindex"): RouteSpec(
        "write", 202, True, needs_ready=True, builder=_build_reindex
    ),
    ("GET", "/v1/documents/{document_id}/relations"): RouteSpec(
        "read", 200, False, builder=_build_list_relations
    ),
    ("POST", "/v1/documents/{document_id}/relations"): RouteSpec(
        "write", 201, True, builder=_build_add_relation
    ),
    ("DELETE", "/v1/documents/{document_id}/relations"): RouteSpec(
        "write", 204, True, needs_relation=True, builder=_build_remove_relation
    ),
    ("POST", "/v1/knowledge/search"): RouteSpec("read", 200, False, builder=_build_search),
}

# Non-API routes registered by FastAPI for interactive docs. Excluded from the enumeration guard.
NON_API_ROUTE_ALLOWLIST: Final = frozenset({"/docs", "/docs/oauth2-redirect", "/openapi.json"})


def _relation_outcome(source: str, target: str, persona: str) -> Outcome:
    """Create or delete: write on the source AND read on the target (any failure is a 404)."""
    if persona == ANON:
        return _U
    if WRITE_DOC[source][persona] != _O or READ_DOC[target][persona] != _O:
        return _D
    return _O


def _cases() -> list[Case]:
    out: list[Case] = []

    def add(method: str, template: str, persona: str, outcome: Outcome, **targets: str) -> None:
        out.append(Case(method, template, tuple(sorted(targets.items())), persona, outcome))

    for persona in PERSONAS:
        add("GET", "/health/live", persona, _O)
        add("GET", "/health/ready", persona, _O)
    for persona in PERSONAS:
        outcome = _U if persona == ANON else _O
        add("POST", "/v1/collections", persona, outcome)
        add("GET", "/v1/collections", persona, outcome)
        add("POST", "/v1/documents", persona, outcome)
        add("GET", "/v1/documents", persona, outcome)
    for coll in COLL_KEYS:
        for persona in PERSONAS:
            outcome = MANAGE_COLL[coll][persona]
            add("GET", "/v1/collections/{collection_id}", persona, outcome, collection_id=coll)
            add("PATCH", "/v1/collections/{collection_id}", persona, outcome, collection_id=coll)
            add("DELETE", "/v1/collections/{collection_id}", persona, outcome, collection_id=coll)
            add(
                "GET",
                "/v1/collections/{collection_id}/documents",
                persona,
                outcome,
                collection_id=coll,
            )
    for coll in COLL_KEYS:
        for doc in DOC_KEYS:
            for persona in PERSONAS:
                # Association: manage the collection AND read the document (S11-011b). A TENANT
                # document is therefore attachable by another user; a PRIVATE one is not.
                if persona == ANON:
                    outcome: Outcome = _U
                elif MANAGE_COLL[coll][persona] != _O:
                    outcome = _D
                elif READ_DOC[doc][persona] != _O:
                    outcome = _D
                else:
                    outcome = _O
                add(
                    "POST",
                    "/v1/collections/{collection_id}/documents",
                    persona,
                    outcome,
                    collection_id=coll,
                    document_id=doc,
                )
                if persona == ANON:
                    outcome = _U
                elif MANAGE_COLL[coll][persona] != _O:
                    outcome = _D
                elif (coll, doc) not in MEMBERSHIPS and READ_DOC[doc][persona] != _O:
                    outcome = _D
                else:
                    outcome = _O
                add(
                    "DELETE",
                    "/v1/collections/{collection_id}/documents/{document_id}",
                    persona,
                    outcome,
                    collection_id=coll,
                    document_id=doc,
                )
    for doc in DOC_KEYS:
        for persona in PERSONAS:
            add(
                "POST",
                "/v1/documents/{document_id}/versions",
                persona,
                WRITE_DOC[doc][persona],
                document_id=doc,
            )
            add(
                "POST",
                "/v1/documents/{document_id}/versions/{version_id}/reindex",
                persona,
                WRITE_DOC[doc][persona],
                document_id=doc,
            )
            # Visibility change: owner or same-tenant admin only (TENANT grants read, not write).
            add(
                "PATCH",
                "/v1/documents/{document_id}",
                persona,
                WRITE_DOC[doc][persona],
                document_id=doc,
            )
            for template in (
                "/v1/documents/{document_id}",
                "/v1/documents/{document_id}/versions",
                "/v1/documents/{document_id}/versions/{version_id}/content",
                "/v1/documents/{document_id}/versions/{version_id}/extraction",
                "/v1/documents/{document_id}/versions/{version_id}/chunks",
                "/v1/documents/{document_id}/processing",
            ):
                add("GET", template, persona, READ_DOC[doc][persona], document_id=doc)
    # Relations (S11-015c). Every ordered pair of different shared documents; see the docstring.
    for persona in PERSONAS:
        for doc in DOC_KEYS:
            add(
                "GET",
                "/v1/documents/{document_id}/relations",
                persona,
                READ_DOC[doc][persona],
                document_id=doc,
            )
        for source in DOC_KEYS:
            for target in DOC_KEYS:
                if source == target:
                    continue
                outcome = _relation_outcome(source, target, persona)
                for method in ("POST", "DELETE"):
                    add(
                        method,
                        "/v1/documents/{document_id}/relations",
                        persona,
                        outcome,
                        document_id=source,
                        target_document_id=target,
                    )
    # Search: no filter, then one filter per collection (every named collection must be managed).
    for persona in PERSONAS:
        add("POST", "/v1/knowledge/search", persona, _U if persona == ANON else _O)
    for coll in COLL_KEYS:
        for persona in PERSONAS:
            if persona == ANON:
                outcome = _U
            else:
                outcome = MANAGE_COLL[coll][persona]
            add("POST", "/v1/knowledge/search", persona, outcome, collection_id=coll)
    return out


CASES: Final[list[Case]] = _cases()


def matrix_size() -> tuple[int, int]:
    """(number of routes, number of cases) for reports."""
    return len(ROUTES), len(CASES)


def new_label(case: Case) -> str:
    """A stable, unique label per case, used for scratch names and idempotency keys."""
    return f"{case.persona}-{uuid.uuid5(uuid.NAMESPACE_URL, case.test_id).hex[:12]}"
