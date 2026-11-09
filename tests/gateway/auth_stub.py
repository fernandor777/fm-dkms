"""TEST ONLY auth upstream for the gateway tests (MVP-032b). NOT authentication.

A fixed bearer-token table answered over plain HTTP, using only the standard library. It exists so
nginx's ``auth_request`` has something to talk to. Never deploy it: tokens are public, there is no
expiry, no TLS and no revocation. A real deployment replaces it with an authentication provider.

Protocol (what infra/gateway/nginx.conf expects from an auth upstream):
- ``GET /verify`` with ``Authorization: Bearer <token>``.
- Known token: 200 with ``X-Auth-User``, ``X-Auth-Tenant`` and optional ``X-Auth-Roles``.
- Anything else: 401. Client-supplied ``X-User-*`` / ``X-Tenant-*`` headers are ignored.
- ``GET /healthz``: 200 (container healthcheck).
Extra tokens that simulate a broken upstream (tests only): ``boom-token`` answers 500,
``partial-token`` answers 200 without a tenant, ``dup-token`` answers 200 with X-Auth-User twice,
``bad-char-token`` answers 200 with an identity containing a space.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# token -> (user, tenant, roles)
TOKENS: dict[str, tuple[str, str, str]] = {
    "alice-token": ("alice", "tenant-a", ""),
    "bob-token": ("bob", "tenant-a", ""),
    "carol-token": ("carol", "tenant-b", ""),
    "admin-a-token": ("admin-a", "tenant-a", "DKMS_ADMIN"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "auth-stub"
    sys_version = ""

    def _reply(self, status: int, headers: list[tuple[str, str]] | None = None) -> None:
        self.send_response(status)
        for name, value in headers or []:
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._reply(200)
            return
        if self.path != "/verify":
            self._reply(404)
            return
        authorization = self.headers.get("Authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme != "Bearer" or not token:
            self._reply(401)
            return
        if token == "boom-token":
            self._reply(500)
            return
        if token == "partial-token":
            self._reply(200, [("X-Auth-User", "alice")])
            return
        if token == "dup-token":
            self._reply(
                200,
                [("X-Auth-User", "alice"), ("X-Auth-User", "bob"), ("X-Auth-Tenant", "tenant-a")],
            )
            return
        if token == "bad-char-token":
            self._reply(200, [("X-Auth-User", "al ice"), ("X-Auth-Tenant", "tenant-a")])
            return
        entry = TOKENS.get(token)
        if entry is None:
            self._reply(401)
            return
        user, tenant, roles = entry
        headers = [("X-Auth-User", user), ("X-Auth-Tenant", tenant)]
        if roles:
            headers.append(("X-Auth-Roles", roles))
        self._reply(200, headers)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Never log the Authorization header; the request line is enough.
        print(
            f"auth-stub {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}",
            flush=True,
        )


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()  # noqa: S104
