# Trusted ingress gateway example (MVP-032b)

The API reads identity from `X-User-Id`, `X-Tenant-Id` and optional `X-User-Roles` and does not
authenticate anyone (`src/dkms/adapters/identity/trusted_headers.py`). Header parsing is not
authentication: whoever can reach the API port can be any user. This example puts an nginx gateway in
front that authenticates through an upstream and sets those headers itself.

Files: `infra/gateway/nginx.conf` plus the `*.inc` and `upstream-auth.conf` snippets (mounted read-only
at `/etc/nginx/dkms`); test-only `tests/gateway/auth_stub.py`; compose services under profile `gateway`
in `compose.test.yaml`; tests in `tests/gateway/`.

## Header contract

| Direction | Header | Rule |
|---|---|---|
| Client to gateway | `Authorization: Bearer <token>` | Consumed by the gateway, sent only to the auth upstream, never to the API. |
| Auth upstream to gateway | `X-Auth-User`, `X-Auth-Tenant`, optional `X-Auth-Roles` | 200 plus these headers for a valid credential; 401/403 otherwise. |
| Gateway to API | `X-User-Id`, `X-Tenant-Id`, `X-User-Roles` | Always set from the `X-Auth-*` values, replacing every client copy (any case, duplicates). |

The gateway answers 403 when a 2xx upstream response lacks a user or tenant, repeats a header, or has
values outside `[A-Za-z0-9._@:-]{1,128}` (roles: `[A-Z_]+` list). Auth upstream timeouts, refused
connections and 5xx become 503. 401 and 403 from the upstream become 401/403 with a fixed JSON body.

Routing: `/health/live` and `/health/ready` are proxied without authentication (identity headers blanked);
`/v1/*` requires authentication; every other path (`/docs`, `/openapi.json`, ...) is a gateway 404.
`client_max_body_size` is 26296320 bytes on the two upload routes (25 MiB + 16384 metadata + 65536
multipart overhead, matching `upload_max_body_bytes`) and 1 MiB elsewhere.

## What it guarantees (and where it is proven)

All proven by `make test-gateway` against real nginx:

- Spoofed `X-User-*`/`X-Tenant-*` without valid credentials: 401, and the request never appears in the
  API log (host-side grep of unique `gwmark-denied-` markers in the path; the runner has no Docker access).
  The markers are in the path because the API access log has no query string (S11-016c).
- With a valid token, spoofed identity headers (case variants, duplicates, underscore names,
  whitespace padding) change nothing: the stored owner is the token's user, other users and tenants
  cannot read it, and a spoofed admin role gains nothing. The admin role works only when the upstream
  returns it.
- Malformed or missing identity from the upstream, and a dead auth upstream, fail closed.
- The edge runner cannot resolve or connect to `api-gw`, `postgres`, `s3dev` or `auth-stub`.

## What it does not guarantee

- No TLS: this example speaks plain HTTP. Terminate TLS in front of it.
- The auth stub is a public token table, not authentication. A real provider must replace it.
- Direct ingress is blocked here only by Docker network layout (the API is not on `edge`). A real
  deployment must enforce "only the gateway reaches the API" with network policy or firewalling.
  Nothing in nginx can do that.
- nginx cannot strip headers by wildcard. The three names the API reads are overwritten and a list of
  look-alikes is blanked, but an arbitrary unlisted `X-User-Foo` would be forwarded (the API ignores
  it). Underscore names are dropped by nginx (`underscores_in_headers off`), but the API would not
  treat `X_User_Id` as `X-User-Id` anyway, so that test is a defence-in-depth check, not a proof.
- Not proven by an HTTP test: that `Authorization` is not forwarded to the API (the API does not echo
  headers); this rests on the configuration (`proxy_set_header Authorization ""`).
- The "API never saw it" check relies on the uvicorn access log, which is path-only. A mixed-case
  path is redacted by the log filter (lower-case markers are used for that reason). nginx's own
  `Server: nginx` header remains (the upstream `Server` and `X-Powered-By` are hidden).
- Gateway logs (S11-016c): the access log has no `user=` or `tenant=` field. The error log is at `crit`
  so that no request line with a query string is written; connection and upstream errors are visible
  only through the access log (`status`, `auth=`). The host check fails with exit 7 if an identity
  field appears, and with exit 8 if a query argument of the probe is in the dead-auth gateway's error log.
- No rate limiting, WAF, upload scanning or request-id trust model beyond the gateway generating
  `X-Request-Id`.

## Running the test

```bash
make test-gateway          # or scripts/ci-gateway.sh
```

Exit codes: 0 pass; the pytest code on test failure; 4 if a denied request reached the API; 5 if the
log check saw no allowed request; 6 if the API access log has a query string or no access line (F-05);
7 if the gateway access log has a `user=` or `tenant=` field or no request line (F-06); 8 if the dead-auth
gateway error log has a query argument of the probe (F-18); 3 if teardown failed after a green run.
Logs: `.ci-logs/dkms-gw-*/` (including `gateway-deadauth.log`).
