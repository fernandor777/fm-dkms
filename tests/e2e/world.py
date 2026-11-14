"""Seeded world for the authorization matrix and leakage suite (MVP-030b).

One world per test module: a migrated database, one API process and one worker process. Every
resource is created through the HTTP API and indexed by the worker (``wait_for`` on the processing
view). The shared resources are never changed by matrix cases:

- ``A_PRIV``: Alice's PRIVATE document (marker ``qalphaprivate``), a member of ``A_COLL``.
- ``A_TEN``: Alice's TENANT-visibility document (marker ``qtenantvisible``), in no collection.
- ``B_DOC``: Bob's PRIVATE document (marker ``qbobprivate``), a member of ``B_COLL``.
- ``T_DOC``: tenant B's PRIVATE document owned by the same subject id as Alice (marker
  ``qtenantbprivate``), a member of ``T_COLL``.
- ``A_COLL``, ``B_COLL``, ``T_COLL``: the collections of Alice, Bob and tenant B's Alice.

A mutating matrix case that expects success runs on a scratch resource that the owner of the
shared resource creates for that case (see :meth:`World.resolve`). Denied and read-only cases use
the shared resources, and a denied case must not change them.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

import factories
from e2e.client import ApiClient, idempotency_key
from e2e.db import E2EDatabase, object_keys
from e2e.runner import ApiProcess, WorkerProcess, wait_for

INDEX_TIMEOUT_SECONDS = 120.0
TENANT_A = factories.TENANT_A
TENANT_B = factories.TENANT_B

# key -> (owner persona, visibility, title, filename, marker text, collection key or None)
DOCUMENT_SPECS: Mapping[str, tuple[str, str, str, str, str, str | None]] = {
    "A_PRIV": (
        "alice",
        "PRIVATE",
        "Alice Dossier AP7731",
        "alice-dossier-ap7731.txt",
        "qalphaprivate",
        "A_COLL",
    ),
    "A_TEN": (
        "alice",
        "TENANT",
        "Alice Tenant Bulletin TB0042",
        "alice-bulletin-tb0042.txt",
        "qtenantvisible",
        None,
    ),
    "B_DOC": (
        "bob",
        "PRIVATE",
        "Bob Private Notebook BN9001",
        "bob-notebook-bn9001.txt",
        "qbobprivate",
        "B_COLL",
    ),
    "T_DOC": (
        "tenant_b_alice",
        "PRIVATE",
        "Tenant B Ledger TL5150",
        "tenant-b-ledger-tl5150.txt",
        "qtenantbprivate",
        "T_COLL",
    ),
}
# key -> (owner persona, collection name)
COLLECTION_SPECS: Mapping[str, tuple[str, str]] = {
    "A_COLL": ("alice", "Alice Private Collection CA1"),
    "B_COLL": ("bob", "Bob Collection CB2"),
    "T_COLL": ("tenant_b_alice", "Tenant B Collection CT3"),
}
OWNER_BY_PREFIX: Mapping[str, str] = {"A": "alice", "B": "bob", "T": "tenant_b_alice"}
TENANT_BY_PERSONA: Mapping[str, str] = {
    "alice": TENANT_A,
    "bob": TENANT_A,
    "tenant_a_admin": TENANT_A,
    "tenant_b_alice": TENANT_B,
    "tenant_b_admin": TENANT_B,
}
SEARCH_WORD = "permit"
UPLOAD_TEXT_TEMPLATE = "Permit dossier {marker}. Fence setback and parcel survey requirements.\n"


@dataclass(frozen=True)
class Doc:
    key: str
    id: str
    version_id: str
    title: str
    filename: str
    marker: str
    visibility: str
    owner: str
    tenant: str


@dataclass(frozen=True)
class Coll:
    key: str
    id: str
    name: str
    owner: str
    tenant: str


@dataclass
class World:
    """Shared resources plus the process handles of one module."""

    api: ApiProcess
    db: E2EDatabase
    worker: WorkerProcess
    docs: dict[str, Doc] = field(default_factory=dict)
    colls: dict[str, Coll] = field(default_factory=dict)
    object_keys: dict[str, list[str]] = field(default_factory=dict)
    _clients: dict[str, ApiClient] = field(default_factory=dict)

    # -- clients -----------------------------------------------------------------------

    def client(self, persona: str) -> ApiClient:
        """One cached client per persona (``anonymous`` included), closed by :meth:`close`."""
        if persona not in self._clients:
            self._clients[persona] = ApiClient(self.api.base_url, persona)
        return self._clients[persona]

    def close(self) -> None:
        for client in self._clients.values():
            client.close()
        self._clients.clear()

    # -- resource resolution ------------------------------------------------------------

    def resolve(
        self,
        targets: Mapping[str, str],
        *,
        scratch: bool,
        ready: bool,
        label: str,
        relation: bool = False,
    ) -> dict[str, str]:
        """Map placeholder names to IDs. ``targets`` maps ``collection_id``/``document_id``/
        ``target_document_id`` to keys.

        With ``scratch`` every target is a new resource created for ``label`` by the owner of the
        key's tenant. ``ready`` waits until the scratch document is READY (needed for reindex).
        ``version_id`` is always the document's (current) version. ``relation`` (S11-015c, DELETE
        of a relation) creates the relation from the scratch ``document_id`` to the scratch
        ``target_document_id`` as the owner of the source, and only on scratch resources.
        """
        ids: dict[str, str] = {}
        for name, key in targets.items():
            if name == "collection_id":
                ids[name] = self._scratch_collection(key, label) if scratch else self.colls[key].id
            elif name in ("document_id", "target_document_id"):
                if scratch:
                    doc_id, version_id = self._scratch_document(key, label, ready=ready)
                else:
                    doc_id = self.docs[key].id
                    version_id = self.docs[key].version_id
                ids[name] = doc_id
                if name == "document_id":
                    ids["version_id"] = version_id
                    # The current revision as a strong ETag (If-Match of a visibility PATCH). A
                    # publication bumps row_revision, so it is read here, after any wait for READY.
                    ids["document_etag"] = self._document_etag(doc_id, key)
            else:
                raise ValueError(f"unknown placeholder {name}")
        if relation and scratch:
            self._scratch_relation(ids, targets)
        return ids

    def _scratch_relation(self, ids: Mapping[str, str], targets: Mapping[str, str]) -> None:
        """Create ``document_id -> target_document_id`` (RELATED) as the tenant's admin.

        The source's owner may not read a PRIVATE scratch target of another owner, so the setup
        uses the admin of the same tenant, who writes the source and reads the target.
        """
        tenant = TENANT_BY_PERSONA[OWNER_BY_PREFIX[targets["document_id"][0]]]
        creator = "tenant_a_admin" if tenant == TENANT_A else "tenant_b_admin"
        response = self.client(creator).request(
            "POST",
            f"/v1/documents/{ids['document_id']}/relations",
            json={"target_document_id": ids["target_document_id"], "relation_type": "RELATED"},
        )
        _expect(response, 201, "scratch relation for the DELETE case")

    def _document_etag(self, document_id: str, key: str) -> str:
        """The document's ETag, read as its owner (GET sends no ETag; the body has row_revision)."""
        owner = OWNER_BY_PREFIX[key[0]]
        response = self.client(owner).request("GET", f"/v1/documents/{document_id}")
        _expect(response, 200, f"revision of {document_id}")
        return f'"{response.json()["row_revision"]}"'

    def _scratch_collection(self, key: str, label: str) -> str:
        owner = OWNER_BY_PREFIX[key[0]]
        response = self.client(owner).request(
            "POST", "/v1/collections", json={"name": f"Scratch {label}"[:200]}
        )
        _expect(response, 201, f"scratch collection for {label}")
        collection_id: str = response.json()["id"]
        return collection_id

    def _scratch_document(self, key: str, label: str, *, ready: bool) -> tuple[str, str]:
        owner = OWNER_BY_PREFIX[key[0]]
        visibility = self.docs[key].visibility if key in self.docs else "PRIVATE"
        response = upload_document(
            self.client(owner),
            text=b"Scratch document for an authorization matrix case.\n",
            filename="scratch.txt",
            metadata={
                "title": f"Scratch {label}"[:200],
                "language": "en",
                "visibility": visibility,
            },
            key=f"scratch-{label}-{uuid.uuid4().hex[:8]}",
        )
        _expect(response, 202, f"scratch document for {label}")
        body = response.json()
        document_id, version_id = str(body["document_id"]), str(body["version_id"])
        if ready:
            wait_until_ready(self.client(owner), document_id, version_id, self)
        return document_id, version_id

    # -- tenant helpers ------------------------------------------------------------------

    def foreign_strings(
        self,
        *,
        own_tenant: str | None,
        unreadable_docs: tuple[str, ...],
        unmanaged_colls: tuple[str, ...],
    ) -> list[str]:
        """Strings a denied response must never contain.

        Titles, filenames, markers and object keys of the documents the caller cannot read, names
        of the collections it cannot manage, and every tenant ID other than the caller's own.
        """
        strings: list[str] = []
        for key in unreadable_docs:
            doc = self.docs[key]
            strings.extend([doc.title, doc.filename, doc.marker])
            strings.extend(self.object_keys.get(key, []))
        for key in unmanaged_colls:
            strings.append(self.colls[key].name)
        for tenant in (TENANT_A, TENANT_B):
            if tenant != own_tenant:
                strings.append(tenant)
        return [s for s in strings if s]


# -- HTTP helpers ------------------------------------------------------------------------------


def _expect(response: httpx.Response, status: int, what: str) -> None:
    assert response.status_code == status, f"{what}: {response.status_code} {response.text}"


def upload_document(
    client: ApiClient,
    *,
    text: bytes,
    filename: str,
    metadata: Mapping[str, Any],
    key: str,
) -> httpx.Response:
    return client.upload(file_bytes=text, filename=filename, metadata=metadata, key=key)


def wait_until_ready(
    client: ApiClient, document_id: str, version_id: str, world: World | None = None
) -> None:
    def ready() -> bool:
        return client.version_index_status(document_id, version_id) == "READY"

    diagnostic = None if world is None else world.worker.diagnostic
    wait_for(
        ready,
        description=f"version {version_id} to reach READY",
        timeout=INDEX_TIMEOUT_SECONDS,
        diagnostic=diagnostic,
    )


def build_world(db: E2EDatabase, api: ApiProcess, worker: WorkerProcess) -> World:
    """Create and index the shared resources through the API (see module docstring)."""
    world = World(api=api, db=db, worker=worker)
    for key, (owner, name) in COLLECTION_SPECS.items():
        response = world.client(owner).request("POST", "/v1/collections", json={"name": name})
        _expect(response, 201, f"create {key}")
        body = response.json()
        tenant = TENANT_BY_PERSONA[owner]
        world.colls[key] = Coll(key=key, id=str(body["id"]), name=name, owner=owner, tenant=tenant)

    for key, (owner, visibility, title, filename, marker, coll_key) in DOCUMENT_SPECS.items():
        metadata: dict[str, Any] = {"title": title, "language": "en", "visibility": visibility}
        if coll_key is not None:
            metadata["collection_ids"] = [world.colls[coll_key].id]
        response = upload_document(
            world.client(owner),
            text=UPLOAD_TEXT_TEMPLATE.format(marker=marker).encode(),
            filename=filename,
            metadata=metadata,
            key=idempotency_key(f"world-{key.lower()}"),
        )
        _expect(response, 202, f"upload {key}")
        body = response.json()
        world.docs[key] = Doc(
            key=key,
            id=str(body["document_id"]),
            version_id=str(body["version_id"]),
            title=title,
            filename=filename,
            marker=marker,
            visibility=visibility,
            owner=owner,
            tenant=TENANT_BY_PERSONA[owner],
        )

    for doc in world.docs.values():
        wait_until_ready(world.client(doc.owner), doc.id, doc.version_id, world)
        world.object_keys[doc.key] = object_keys(db, doc.id)
    return world


def list_all(client: ApiClient, path: str, *, limit: int = 100) -> list[dict[str, Any]]:
    """Every item of a cursor list, following ``next_cursor`` to the end."""
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(1000):
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.request("GET", path, params=params)
        _expect(response, 200, f"list {path}")
        body = response.json()
        items.extend(body["items"])
        cursor = body.get("next_cursor")
        if cursor is None:
            return items
    raise AssertionError(f"cursor list {path} did not end")


def digest(text: str) -> str:
    """A short, stable key for a label (idempotency keys must stay within 128 characters)."""
    return hashlib.sha256(text.encode()).hexdigest()[:24]
