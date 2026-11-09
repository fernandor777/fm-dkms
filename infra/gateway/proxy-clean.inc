# Common proxy settings. Shared by authenticated and health locations.
proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Request-Id $request_id;
proxy_set_header Forwarded "";
proxy_set_header X-Real-IP "";

# Credentials are consumed by the gateway and never forwarded to the API.
proxy_set_header Authorization "";
proxy_set_header Cookie "";

# Blank every client-supplied look-alike identity header. An empty value removes the header
# from the upstream request, so no client copy (any case, duplicated) survives. The three
# names the API reads (X-User-Id, X-Tenant-Id, X-User-Roles) are set exactly once per location:
# from the auth upstream in identity.inc, or blank in the health locations of nginx.conf.
# Look-alikes (nginx has no wildcard strip; see the known limit in nginx.conf).
proxy_set_header X-User "";
proxy_set_header X-User-Name "";
proxy_set_header X-User-Email "";
proxy_set_header X-User-Role "";
proxy_set_header X-User-Tenant "";
proxy_set_header X-User-Groups "";
proxy_set_header X-Tenant "";
proxy_set_header X-Tenant-Name "";
proxy_set_header X-Tenant-Roles "";
proxy_set_header X-Auth-User "";
proxy_set_header X-Auth-Tenant "";
proxy_set_header X-Auth-Roles "";

proxy_connect_timeout 3s;
proxy_send_timeout 30s;
# proxy_read_timeout is set per location (it differs for uploads).

# Do not leak backend/server identity.
proxy_hide_header Server;
proxy_hide_header X-Powered-By;
