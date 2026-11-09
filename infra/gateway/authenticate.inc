# Access-phase authentication for /v1/ locations (included from nginx.conf).
# Identity comes only from the auth upstream's response headers.
auth_request /_auth;
auth_request_set $auth_user $upstream_http_x_auth_user;
auth_request_set $auth_tenant $upstream_http_x_auth_tenant;
auth_request_set $auth_roles $upstream_http_x_auth_roles;
