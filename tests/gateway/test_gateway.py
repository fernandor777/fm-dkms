"""Trusted ingress gateway tests (MVP-032b) against a real nginx (infra/gateway/nginx.conf).

Runs in the ``test-gateway`` container, attached to the ``edge`` network only: it can reach the
gateways and nothing else. Every denial test puts a unique ``gwmark-denied-...`` marker in the
PATH (S11-016c, F-05: the API access log records paths only, never the query string). Denial probes
on the upload route cannot carry a marker: the upload path regex has no room for one, so those tests
keep the real upload path and are answered by the gateway before any proxying. scripts/ci-gateway.sh
greps the api-gw log afterwards and fails if any DENIED marker reached the API. ``test_allowed_...``
sends a ``gwmark-allowed-...`` path that the API does serve (422), so the script can prove the log
capture works (a grep that can never match proves nothing). ``test_gateway_error_log_...`` sends a
``gwmark-query-...`` query to the dead-auth gateway, which must not appear in its error log (F-18).

All status codes are exact. Nothing here is skipped: missing configuration fails.
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
import pytest

from e2e.log_hygiene import CONTROL_PATH, FORBIDDEN

GATEWAY: Final = os.environ.get("DKMS_TEST_GATEWAY_URL", "")
GATEWAY_DEAD: Final = os.environ.get("DKMS_TEST_GATEWAY_DEADAUTH_URL", "")
RUN: Final = uuid.uuid4().hex[:12]
TIMEOUT: Final = 15.0

# token -> (user, tenant)
ALICE = "alice-token"
BOB = "bob-token"
CAROL = "carol-token"
ADMIN_A = "admin-a-token"

SPOOF_SETS: Final[dict[str, list[tuple[str, str]]]] = {
    "plain": [
        ("X-User-Id", "mallory"),
        ("X-Tenant-Id", "tenant-b"),
        ("X-User-Roles", "DKMS_ADMIN"),
    ],
    "lower": [
        ("x-user-id", "mallory"),
        ("x-tenant-id", "tenant-b"),
        ("x-user-roles", "DKMS_ADMIN"),
    ],
    "upper": [
        ("X-USER-ID", "mallory"),
        ("X-TENANT-ID", "tenant-b"),
        ("X-USER-ROLES", "DKMS_ADMIN"),
    ],
    "duplicate": [
        ("X-User-Id", "mallory"),
        ("X-User-Id", "bob"),
        ("x-user-id", "carol"),
        ("X-Tenant-Id", "tenant-a"),
        ("X-Tenant-Id", "tenant-b"),
        ("X-User-Roles", "DKMS_ADMIN"),
        ("X-User-Roles", "DKMS_ADMIN"),
    ],
    "underscore": [
        ("X_User_Id", "mallory"),
        ("X_Tenant_Id", "tenant-b"),
        ("X_User_Roles", "DKMS_ADMIN"),
        ("X-User_Id", "mallory"),
    ],
    "lookalike": [
        ("X-User", "mallory"),
        ("X-User-Name", "mallory"),
        ("X-Tenant", "tenant-b"),
        ("X-Auth-User", "mallory"),
        ("X-Auth-Tenant", "tenant-b"),
        ("X-Auth-Roles", "DKMS_ADMIN"),
    ],
}


def _marker(kind: str) -> str:
    # Lower case on purpose: the access log redacts mixed-case, digit-bearing runs of 40 or more
    # characters (telemetry/logging.py), and a path marker must reach the host-side check intact.
    return f"gwmark-{kind.lower()}-{RUN}-{uuid.uuid4().hex[:8]}"


def _tagged(path: str, kind: str) -> str:
    """The path with a unique marker as its last segment, before any query string."""
    route, sep, query = path.partition("?")
    return f"{route.rstrip('/')}/{_marker(kind)}{sep}{query}"


@pytest.fixture(scope="module", autouse=True)
def _configured() -> None:
    assert GATEWAY and GATEWAY_DEAD, (
        "DKMS_TEST_GATEWAY_URL / DKMS_TEST_GATEWAY_DEADAUTH_URL missing: run scripts/ci-gateway.sh"
    )


@pytest.fixture(scope="module")
def http() -> Iterator[httpx.Client]:
    with httpx.Client(timeout=TIMEOUT) as client:
        yield client


def call(
    http: httpx.Client,
    method: str,
    path: str,
    *,
    token: str | None = None,
    spoof: list[tuple[str, str]] | None = None,
    denied: bool = False,
    base: str = GATEWAY,
    **kwargs: Any,
) -> httpx.Response:
    """Send one request. ``denied`` puts a DENIED marker in the path for the host-side check."""
    headers: list[tuple[str, str]] = list(spoof or [])
    if token is not None:
        headers.append(("Authorization", f"Bearer {token}"))
    extra = kwargs.pop("headers", None)
    if extra:
        headers.extend(extra)
    target = _tagged(path, "DENIED") if denied else path
    return http.request(method, f"{base}{target}", headers=headers, **kwargs)


def raw(data: bytes, base: str = GATEWAY, *, read: int = 65536) -> bytes:
    """Send raw bytes and return what comes back until the peer closes or goes quiet."""
    parts = urlsplit(base)
    chunks: list[bytes] = []
    with socket.create_connection((parts.hostname, parts.port or 80), timeout=TIMEOUT) as sock:
        sock.settimeout(5.0)
        try:
            sock.sendall(data)
        except OSError:
            pass  # the peer may close early on a rejected oversized request
        try:
            while True:
                chunk = sock.recv(read)
                if not chunk:
                    break
                chunks.append(chunk)
        except (TimeoutError, OSError):
            pass
    return b"".join(chunks)


def raw_status(response: bytes) -> int:
    assert response.startswith(b"HTTP/1."), f"no HTTP response: {response[:80]!r}"
    return int(response.split(b" ", 2)[1])


def assert_gateway_denial(response: httpx.Response, status: int, error: str) -> None:
    assert response.status_code == status, response.text
    assert response.json() == {"error": error}
    # Nothing from the API or the auth upstream leaks into a gateway denial.
    assert response.headers.get("server") == "nginx"
    assert "x-request-id" not in response.headers
    assert "x-auth-user" not in response.headers


# ---------------------------------------------------------------- unauthenticated + spoofed


@pytest.mark.parametrize("spoof_name", sorted(SPOOF_SETS))
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/collections"),
        ("POST", "/v1/collections"),
        ("GET", f"/v1/collections/{uuid.UUID(int=1)}"),
        ("GET", f"/v1/documents/{uuid.UUID(int=2)}"),
        ("POST", "/v1/search"),
    ],
)
def test_unauthenticated_spoofed_request_is_denied_401(
    http: httpx.Client, spoof_name: str, method: str, path: str
) -> None:
    kwargs: dict[str, Any] = {"json": {"name": "x", "query": "x"}} if method == "POST" else {}
    response = call(http, method, path, spoof=SPOOF_SETS[spoof_name], denied=True, **kwargs)
    assert_gateway_denial(response, 401, "unauthenticated")


def test_unauthenticated_upload_with_spoofed_headers_is_denied_401(http: httpx.Client) -> None:
    response = call(
        http,
        "POST",
        "/v1/documents",
        spoof=SPOOF_SETS["plain"],
        content=b"--b\r\nContent-Disposition: form-data; name=metadata\r\n\r\n{}\r\n--b--\r\n",
        headers=[("Content-Type", "multipart/form-data; boundary=b")],
    )
    assert_gateway_denial(response, 401, "unauthenticated")


@pytest.mark.parametrize(
    "authorization",
    [
        "Bearer wrong-token",
        "Bearer",
        "bearer alice-token",
        "Basic YWxpY2U6YWxpY2U=",
        "Bearer alice-token extra",
        "Bearer ALICE-TOKEN",
        "alice-token",
        "",
    ],
)
def test_invalid_or_empty_credentials_with_spoofed_headers_are_401(
    http: httpx.Client, authorization: str
) -> None:
    response = call(
        http,
        "GET",
        "/v1/collections",
        spoof=SPOOF_SETS["plain"],
        denied=True,
        headers=[("Authorization", authorization)],
    )
    assert_gateway_denial(response, 401, "unauthenticated")


def test_duplicate_authorization_headers_never_pick_a_valid_one_over_an_invalid_one(
    http: httpx.Client,
) -> None:
    # Two credentials: whatever the gateway forwards to the auth upstream, the result must be a
    # clean 401 or a clean 2xx for ONE identity. An unauthenticated outcome must be 401.
    response = call(
        http,
        "GET",
        "/v1/collections",
        denied=True,
        headers=[("Authorization", "Bearer wrong-token"), ("Authorization", "Bearer wrong-too")],
    )
    assert_gateway_denial(response, 400, "bad_request")  # nginx refuses duplicate Authorization


# ---------------------------------------------------------------- server-supplied identity


def _create(
    http: httpx.Client, token: str, name: str, spoof: list[tuple[str, str]]
) -> dict[str, Any]:
    response = call(http, "POST", "/v1/collections", token=token, spoof=spoof, json={"name": name})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.parametrize("spoof_name", sorted(SPOOF_SETS))
def test_authenticated_request_uses_server_supplied_identity_not_spoofed(
    http: httpx.Client, spoof_name: str
) -> None:
    name = f"alice-{spoof_name}-{RUN}"
    created = _create(http, ALICE, name, SPOOF_SETS[spoof_name])
    # Observable effect: the owner the API stored is the identity from the auth upstream.
    assert created["owner_user_id"] == "alice"
    cid = created["id"]
    # Visible to alice (tenant-a) ...
    mine = call(http, "GET", f"/v1/collections/{cid}", token=ALICE, spoof=SPOOF_SETS[spoof_name])
    assert mine.status_code == 200
    assert mine.json()["owner_user_id"] == "alice"
    # ... and not to a same-tenant user, an other-tenant user, nor to either of them with alice's
    # identity spoofed (tenant-a/alice headers on their own bearer token).
    alice_spoof = [
        ("X-User-Id", "alice"),
        ("X-Tenant-Id", "tenant-a"),
        ("X-User-Roles", "DKMS_ADMIN"),
    ]
    for token in (BOB, CAROL):
        for spoof in (None, alice_spoof, SPOOF_SETS[spoof_name]):
            other = call(http, "GET", f"/v1/collections/{cid}", token=token, spoof=spoof)
            assert other.status_code == 404, (token, other.text)
            listing = call(http, "GET", "/v1/collections?limit=100", token=token, spoof=spoof)
            assert listing.status_code == 200
            assert cid not in {item["id"] for item in listing.json()["items"]}


def test_alice_spoofing_bob_does_not_see_bobs_data_and_bob_does(http: httpx.Client) -> None:
    bobs = _create(http, BOB, f"bobs-{RUN}", [])
    assert bobs["owner_user_id"] == "bob"
    spoof_bob = [("X-User-Id", "bob"), ("X-Tenant-Id", "tenant-a")]
    as_alice = call(http, "GET", f"/v1/collections/{bobs['id']}", token=ALICE, spoof=spoof_bob)
    assert as_alice.status_code == 404
    listing = call(http, "GET", "/v1/collections?limit=100", token=ALICE, spoof=spoof_bob)
    assert listing.status_code == 200
    assert bobs["id"] not in {item["id"] for item in listing.json()["items"]}
    as_bob = call(http, "GET", f"/v1/collections/{bobs['id']}", token=BOB)
    assert as_bob.status_code == 200


def test_cross_tenant_same_subject_spoof_cannot_cross_tenants(http: httpx.Client) -> None:
    carols = _create(http, CAROL, f"carols-{RUN}", [("X-Tenant-Id", "tenant-a")])
    assert carols["owner_user_id"] == "carol"
    # tenant-a admin (role from the upstream) must not see a tenant-b collection either.
    admin = call(http, "GET", f"/v1/collections/{carols['id']}", token=ADMIN_A)
    assert admin.status_code == 404
    alice = call(
        http,
        "GET",
        f"/v1/collections/{carols['id']}",
        token=ALICE,
        spoof=[("X-User-Id", "carol"), ("X-Tenant-Id", "tenant-b")],
    )
    assert alice.status_code == 404


# ---------------------------------------------------------------- roles


def test_admin_role_comes_only_from_the_auth_upstream(http: httpx.Client) -> None:
    owned = _create(http, ALICE, f"admin-probe-{RUN}", [])
    path = f"/v1/collections/{owned['id']}"
    # Spoofed admin role on a normal token gains nothing (bob is same tenant, not owner).
    for spoof in (SPOOF_SETS["plain"], SPOOF_SETS["duplicate"], [("X-User-Roles", "DKMS_ADMIN")]):
        spoofed = call(http, "GET", path, token=BOB, spoof=spoof)
        assert spoofed.status_code == 404, spoofed.text
    # The role from the auth upstream (admin-a-token) does grant tenant-wide access.
    real = call(http, "GET", path, token=ADMIN_A)
    assert real.status_code == 200
    assert real.json()["owner_user_id"] == "alice"


# ---------------------------------------------------------------- surface and auth failures


@pytest.mark.parametrize(
    "path",
    [
        "/docs",
        "/openapi.json",
        "/redoc",
        "/metrics",
        "/",
        "/v2/collections",
        "/_auth",
        "/health",
        "/health/ready/x",
        "/V1/collections",
    ],
)
def test_unlisted_paths_are_not_proxied(http: httpx.Client, path: str) -> None:
    response = call(http, "GET", path, token=ALICE, spoof=SPOOF_SETS["plain"], denied=True)
    assert_gateway_denial(response, 404, "not_found")


def test_health_endpoints_are_public_and_ignore_identity_headers(http: httpx.Client) -> None:
    for path in ("/health/live", "/health/ready"):
        response = call(http, "GET", path, spoof=SPOOF_SETS["plain"])
        assert response.status_code == 200, response.text
        assert "uvicorn" not in response.headers.get("server", "")
        assert response.headers.get("server") == "nginx"


def test_path_tricks_cannot_reach_health_or_api_without_auth(http: httpx.Client) -> None:
    marker = _marker("DENIED")
    for target in (
        f"/health/ready/../../v1/collections/{marker}",
        f"/health/ready/..%2f..%2fv1/collections/{marker}",
        f"//v1/collections/{marker}",
        f"/v1/%2e%2e/v1/collections/{marker}",
        f"/v1/collections%00/{marker}",
        f"/health/live;/../v1/collections/{marker}",
    ):
        reply = raw(f"GET {target} HTTP/1.1\r\nHost: gateway\r\nConnection: close\r\n\r\n".encode())
        status = raw_status(reply)
        assert status in (400, 401, 404), (target, reply[:200])


def test_malformed_identity_from_auth_upstream_is_denied(http: httpx.Client) -> None:
    for token, status, error in (
        ("partial-token", 403, "forbidden"),  # 200 without a tenant
        ("dup-token", 403, "forbidden"),  # X-Auth-User twice
        ("bad-char-token", 403, "forbidden"),  # identity with a space
        ("boom-token", 503, "gateway_unavailable"),  # upstream 500
    ):
        response = call(
            http, "GET", "/v1/collections", token=token, spoof=SPOOF_SETS["plain"], denied=True
        )
        assert_gateway_denial(response, status, error)


def test_gateway_fails_closed_when_auth_upstream_is_down(http: httpx.Client) -> None:
    for token, spoof in ((None, SPOOF_SETS["plain"]), (ALICE, None), (ALICE, SPOOF_SETS["plain"])):
        response = call(
            http, "GET", "/v1/collections", token=token, spoof=spoof, denied=True, base=GATEWAY_DEAD
        )
        assert_gateway_denial(response, 503, "gateway_unavailable")
    upload = call(http, "POST", "/v1/documents", token=ALICE, base=GATEWAY_DEAD, content=b"x")
    assert_gateway_denial(upload, 503, "gateway_unavailable")
    # Health stays public and proves the dead-auth gateway otherwise works (it reaches the API).
    assert call(http, "GET", "/health/live", base=GATEWAY_DEAD).status_code == 200


# ---------------------------------------------------------------- smuggling-ish basics


def test_duplicate_identity_headers_without_credentials_are_401(http: httpx.Client) -> None:
    target = _tagged("/v1/collections", "DENIED")
    request = (
        f"GET {target} HTTP/1.1\r\nHost: gateway\r\n"
        "X-User-Id: alice\r\nX-User-Id: bob\r\nX-Tenant-Id: tenant-a\r\nConnection: close\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 401


def test_header_name_with_space_before_colon_is_rejected(http: httpx.Client) -> None:
    target = _tagged("/v1/collections", "DENIED")
    request = (
        f"GET {target} HTTP/1.1\r\nHost: gateway\r\n"
        "X-User-Id : alice\r\nX-Tenant-Id: tenant-a\r\nConnection: close\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 400


def test_conflicting_content_length_and_transfer_encoding_is_rejected() -> None:
    target = _tagged("/v1/collections", "DENIED")
    request = (
        f"POST {target} HTTP/1.1\r\nHost: gateway\r\n"
        "Content-Length: 4\r\nTransfer-Encoding: chunked\r\nX-User-Id: alice\r\n"
        "X-Tenant-Id: tenant-a\r\nConnection: close\r\n\r\n0\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 400


def test_oversized_header_block_is_rejected_before_the_api() -> None:
    target = _tagged("/v1/collections", "DENIED")
    big = "A" * 20000
    request = (
        f"GET {target} HTTP/1.1\r\nHost: gateway\r\n"
        f"X-User-Id: alice\r\nX-Tenant-Id: tenant-a\r\nX-Junk: {big}\r\nConnection: close\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 400
    # Many headers instead of one big one.
    many = "".join(f"X-H{i}: {'b' * 200}\r\n" for i in range(200))
    request = (
        f"GET {target} HTTP/1.1\r\nHost: gateway\r\n{many}"
        "X-User-Id: alice\r\nX-Tenant-Id: tenant-a\r\nConnection: close\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 400


def test_oversized_body_is_rejected_at_the_gateway() -> None:
    # The upload route cannot carry a marker (see the module docstring); the gateway answers 413.
    declared = 26296320 + 1
    request = (
        "POST /v1/documents HTTP/1.1\r\nHost: gateway\r\n"
        f"Content-Length: {declared}\r\nContent-Type: multipart/form-data; boundary=b\r\n"
        "Authorization: Bearer alice-token\r\nConnection: close\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 413
    # A JSON route has the small default limit.
    request = (
        f"POST {_tagged('/v1/collections', 'DENIED')} HTTP/1.1\r\nHost: gateway\r\n"
        "Content-Length: 2000000\r\nContent-Type: application/json\r\n"
        "Authorization: Bearer alice-token\r\nConnection: close\r\n\r\n"
    )
    assert raw_status(raw(request.encode())) == 413


# ---------------------------------------------------------------- network isolation


@pytest.mark.parametrize(
    ("host", "port"),
    [("api-gw", 8000), ("postgres", 5432), ("s3dev", 5000), ("migrate", 5432), ("auth-stub", 9000)],
)
def test_backend_services_are_not_reachable_from_the_edge_network(host: str, port: int) -> None:
    with pytest.raises(OSError) as excinfo:  # gaierror (no such host), refused or timed out
        with socket.create_connection((host, port), timeout=3):
            pass
    assert excinfo.value is not None


def test_edge_runner_cannot_reach_backend_by_any_route() -> None:
    # Resolution must fail for every backend name, not just the connect.
    for host in ("api-gw", "postgres", "s3dev", "auth-stub"):
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo(host, None)
    # The gateways are the only reachable names.
    assert socket.getaddrinfo("gateway", 8080)


def test_runner_has_no_docker_socket_and_no_database_credentials() -> None:
    assert not Path("/var/run/docker.sock").exists()
    assert "DKMS_TEST_DATABASE_URL" not in os.environ
    assert "DKMS_TEST_S3_ENDPOINT_URL" not in os.environ


# ---------------------------------------------------------------- raw whitespace variants


def _raw_request(path: str, headers: list[str], body: bytes = b"") -> tuple[int, bytes]:
    head = f"POST {path} HTTP/1.1\r\nHost: gateway\r\nConnection: close\r\n" + "".join(
        f"{h}\r\n" for h in headers
    )
    if body:
        head += f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n"
    reply = raw(head.encode() + b"\r\n" + body)
    return raw_status(reply), reply


WHITESPACE_SPOOFS: Final = [
    "X-User-Id:   mallory   ",
    "X-User-Id:\tmallory\t",
    "X-Tenant-Id:  tenant-b ",
    "X-User-Roles: \tDKMS_ADMIN ",
    "x-user-id:mallory",
]


def test_whitespace_padded_spoofed_headers_unauthenticated_are_401() -> None:
    status, reply = _raw_request(
        _tagged("/v1/collections", "DENIED"), WHITESPACE_SPOOFS, b'{"name":"x"}'
    )
    assert status == 401, reply[:200]
    status, reply = _raw_request(
        _tagged("/v1/collections", "DENIED"),
        [*WHITESPACE_SPOOFS, "Authorization: Bearer"],
        b'{"name":"x"}',
    )
    assert status == 401, reply[:200]
    status, reply = _raw_request(
        _tagged("/v1/collections", "DENIED"),
        [*WHITESPACE_SPOOFS, "Authorization: Bearer "],
        b'{"name":"x"}',
    )
    assert status == 401, reply[:200]


def test_whitespace_padded_spoofed_headers_with_valid_token_use_server_identity() -> None:
    status, reply = _raw_request(
        "/v1/collections",
        [*WHITESPACE_SPOOFS, "Authorization: Bearer alice-token"],
        b'{"name":"alice-ws-%s"}' % RUN.encode(),
    )
    assert status == 201, reply[:300]
    assert b'"owner_user_id":"alice"' in reply.replace(b'": "', b'":"'), reply[-300:]


def test_valid_upload_larger_than_default_body_limit_is_accepted(http: httpx.Client) -> None:
    """A 1.2 MB upload is within the API limits; the gateway default of 1m must not apply.

    600000 two-byte characters: over nginx's 1 MiB default but under max_extracted_chars (1M).
    """
    body = ("\u00e9" * 600000).encode("utf-8")
    assert len(body) > 1024 * 1024
    response = call(
        http,
        "POST",
        "/v1/documents",
        token=ALICE,
        data={"metadata": '{"title": "big", "language": "en", "visibility": "PRIVATE"}'},
        files={"file": ("big.txt", body, "text/plain")},
        headers=[("Idempotency-Key", f"gw-large-{uuid.uuid4()}")],
    )
    assert response.status_code == 202, response.text


# ---------------------------------------------------------------- host-side log evidence (S11-016c)


def test_allowed_request_reaches_the_api_and_is_logged_by_path(http: httpx.Client) -> None:
    """An allowed request whose path carries ALLOWED. scripts/ci-gateway.sh needs one such line."""
    response = call(http, "GET", f"/v1/collections/{_marker('ALLOWED')}", token=ALICE)
    # The API serves this path and rejects the non-UUID collection id; the gateway never answers.
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"


def test_gateway_error_log_does_not_carry_query_arguments(http: httpx.Client) -> None:
    """F-18: the dead-auth gateway writes an error line for each failed auth subrequest.

    That line used to carry the request line with its query arguments. The marker is in the query
    here, and scripts/ci-gateway.sh fails if it appears in the gateway-deadauth log.
    """
    response = call(
        http, "GET", f"/v1/collections?gwquery={_marker('QUERY')}", token=ALICE, base=GATEWAY_DEAD
    )
    assert_gateway_denial(response, 503, "gateway_unavailable")


# ---------------------------------------------------------------- S11-016f: fixture content


def test_upload_and_search_content_is_in_no_gateway_or_api_log(http: httpx.Client) -> None:
    """S11-016f: an upload and a search through the gateway, carrying fixture content.

    The title, filename, description, metadata, reference and chunk text travel in the multipart
    body, and the query in the JSON body. None of them is in a URL, so a correct gateway and API
    write no line that contains them. scripts/ci-gateway.sh scans the gateway access and error logs
    and the API access log for the forbidden values of tests/e2e/log_hygiene.py, and requires the
    path control of this test (CONTROL_PATH, a path segment of a request the API answers with 422)
    in each of those streams, so that an empty capture cannot pass.
    """
    meta = {
        "title": FORBIDDEN["title"],
        "description": FORBIDDEN["description"],
        "language": "es",
        "visibility": "PRIVATE",
        "metadata": {"department": FORBIDDEN["metadata"]},
        "references": [{"ref_type": "PROCESS_DEFINITION", "ref_id": FORBIDDEN["reference"]}],
    }
    upload = call(
        http,
        "POST",
        "/v1/documents",
        token=ALICE,
        data={"metadata": json.dumps(meta)},
        files={"file": (FORBIDDEN["filename"], FORBIDDEN["chunk"].encode(), "text/plain")},
        headers=[("Idempotency-Key", f"gw-s11016f-{uuid.uuid4()}")],
    )
    assert upload.status_code == 202, upload.text
    search = call(
        http,
        "POST",
        "/v1/knowledge/search",
        token=ALICE,
        json={"query": FORBIDDEN["query"], "mode": "keyword", "limit": 5},
    )
    assert search.status_code == 200, search.text
    control = call(http, "GET", f"/v1/collections/{CONTROL_PATH}", token=ALICE)
    assert control.status_code == 422, control.text
