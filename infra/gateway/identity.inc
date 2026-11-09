# Proxy settings for the gated named locations (reached only after auth_request succeeded).
# Fail closed: a 2xx from the auth upstream without a valid user and tenant is a denial.
if ($identity_ok != 1) {
    return 403;
}

include /etc/nginx/dkms/proxy-clean.inc;
proxy_set_header X-User-Id $auth_user;
proxy_set_header X-Tenant-Id $auth_tenant;
proxy_set_header X-User-Roles $auth_roles;
