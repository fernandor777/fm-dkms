"""httpx client with persona headers for the process E2E suite (MVP-030a).

Personas reuse the deterministic identities of ``tests/factories.py`` and send the trusted headers
the API reads (``X-User-Id``, ``X-Tenant-Id``, optional ``X-User-Roles``). The ``anonymous`` persona
sends none. Identity headers are a trust boundary only behind a gateway; the test sends them
directly, as the integration suite does.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, Final

import httpx

import factories
from dkms.domain.identity import IdentityContext

__all__ = [
    "ANONYMOUS",
    "PERSONAS",
    "ApiClient",
    "idempotency_key",
    "persona_headers",
]

ANONYMOUS: Final = "anonymous"
REQUEST_TIMEOUT_SECONDS: Final = 30.0

PERSONAS: Final[dict[str, Callable[[], IdentityContext]]] = {
    "alice": factories.tenant_a_alice,  # owner, tenant A
    "bob": factories.tenant_a_bob,  # same tenant, not owner
    "tenant_b_alice": factories.tenant_b_alice,  # same subject id as alice, tenant B
    "tenant_a_admin": factories.tenant_a_admin,  # DKMS_ADMIN inside tenant A
    "tenant_b_admin": factories.tenant_b_admin,  # DKMS_ADMIN inside tenant B
}


def persona_headers(persona: str) -> dict[str, str]:
    """Trusted identity headers for ``persona``; empty for ``anonymous``."""
    if persona == ANONYMOUS:
        return {}
    try:
        identity = PERSONAS[persona]()
    except KeyError:
        raise ValueError(f"unknown persona: {persona}") from None
    headers = {"X-User-Id": identity.user_id, "X-Tenant-Id": identity.tenant_id}
    if identity.roles:
        headers["X-User-Roles"] = ",".join(sorted(identity.roles))
    return headers


def idempotency_key(label: str) -> str:
    """A deterministic ``Idempotency-Key`` (printable ASCII, no spaces, at most 128 characters)."""
    key = f"e2e-{label}"
    if len(key) > 128 or any(ch.isspace() for ch in key):
        raise ValueError("invalid idempotency key label")
    return key


class ApiClient:
    """Thin JSON/bytes client over one base URL and one persona. Close it when done."""

    def __init__(self, base_url: str, persona: str) -> None:
        self.persona = persona
        self._http = httpx.Client(
            base_url=base_url,
            headers=persona_headers(persona),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    def close(self) -> None:
        self._http.close()

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self._http.request(method, path, **kwargs)

    # -- documents ---------------------------------------------------------------------

    def upload(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        metadata: Mapping[str, Any],
        key: str,
        content_type: str = "text/plain",
    ) -> httpx.Response:
        """``POST /v1/documents``: multipart ``file`` and JSON ``metadata`` with a key."""
        files = {"file": (filename, file_bytes, content_type)}
        # The metadata part is a plain form field (the receiver rejects it as a file part).
        data = {"metadata": json.dumps(metadata)}
        return self._http.post(
            "/v1/documents", data=data, files=files, headers={"Idempotency-Key": key}
        )

    def processing(self, document_id: str) -> httpx.Response:
        return self._http.get(f"/v1/documents/{document_id}/processing")

    def version_index_status(self, document_id: str, version_id: str) -> str | None:
        """The ``index_status`` of one version from the processing view, or None if not listed."""
        response = self.processing(document_id)
        if response.status_code != 200:
            return None
        for entry in response.json()["versions"]["items"]:
            if entry["version_id"] == version_id:
                status: str = entry["index_status"]
                return status
        return None

    def download(self, document_id: str, version_id: str) -> httpx.Response:
        return self._http.get(f"/v1/documents/{document_id}/versions/{version_id}/content")

    # -- search ------------------------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        mode: str = "keyword",
        limit: int = 10,
        collection_ids: list[str] | None = None,
    ) -> httpx.Response:
        body: dict[str, Any] = {"query": query, "mode": mode, "limit": limit}
        if collection_ids is not None:
            body["filters"] = {"collection_ids": collection_ids}
        return self._http.post("/v1/knowledge/search", json=body)
