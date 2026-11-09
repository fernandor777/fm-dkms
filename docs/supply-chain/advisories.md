# Advisory scan (MVP-032e)

> **Point-in-time result.** These counts and records were produced at the time of the scan
> recorded below, from the Grype vulnerability database with the build date shown. They depend on
> that database and on the SBOM, and they will change as advisories are added or revised. This is
> **not a security assurance**: a missing finding does not mean the image is free of
> vulnerabilities, and a listed finding has not been triaged or judged exploitable here.
>
> Scope: OS packages and Python packages recorded in the image SBOM only. Source code is not
> analysed, nothing is scanned at runtime, and no signatures or provenance attestations are checked.

Generated (UTC): `20261109T050941Z`

## Tools and database

- Syft `1.57.0` (image `ghcr.io/anchore/syft@sha256:3c70e6d5979364cefdc22b51617a78fd264574d3bd6b4f84a351204147025e2a`)
- Grype `0.121.2` (image `ghcr.io/anchore/grype@sha256:6a36234da13f9faa327306ac0b3dab3405cfa2b4eb20c8f904125a8707863913`)
- Grype vulnerability DB at scan time: built `2026-11-08T06:19:57Z`, schema `v6.1.10`
- Scan inputs: CycloneDX SBOMs produced by Syft from `docker save` tarballs; Grype ran on the SBOMs with `--network none` and the DB cache from the step above.

## Summary (Grype match records per severity)

| Image | Reference | Critical | High | Medium | Low | Negligible | Unknown | Total | Critical+High | C+H with fix |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| dkms-api | dkms/api:dev | 12 | 76 | 133 | 22 | 86 | 0 | 329 | 88 | 27 |
| dkms-s3dev | dkms/s3dev:dev | 12 | 76 | 133 | 22 | 86 | 0 | 329 | 88 | 27 |
| dkms-worker | dkms/worker:dev | 24 | 160 | 200 | 30 | 150 | 2 | 566 | 184 | 44 |
| nginx-gateway | nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8 | 46 | 166 | 91 | 13 | 0 | 3 | 319 | 212 | 201 |
| postgres-pgvector | pgvector/pgvector:0.8.7-pg16-bookworm@sha256:0dd3149a06e4579a0d70d8fef9945636cd514005e7237deb27f9b67886f8dc4f | 9 | 115 | 161 | 44 | 124 | 0 | 453 | 124 | 39 |

Counts are Grype match records. One vulnerability can match several packages or locations, so counts are not unique CVE totals.

## dkms-api

- Reference: `dkms/api:dev`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-12087 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-13221 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119374 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42497 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48959 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48962 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57432 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-7017 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-9538 | none | no |
| High | python | 3.12.14 | binary | CVE-2026-19553 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | python | 3.12.14 | binary | CVE-2026-82049 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.0b1 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-76844 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | none | no |

## dkms-s3dev

- Reference: `dkms/s3dev:dev`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-12087 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-13221 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119374 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42497 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48959 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48962 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57432 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-7017 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-9538 | none | no |
| High | python | 3.12.14 | binary | CVE-2026-19553 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | python | 3.12.14 | binary | CVE-2026-82049 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.0b1 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-76844 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | none | no |

## dkms-worker

- Reference: `dkms/worker:dev`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | libbrotli1 | 1.0.9-2+b6 | deb | CVE-2026-111497 | 1.0.9-2+deb12u1 | yes |
| Critical | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-10536 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-11856 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-18924 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-19931 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-86414 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8924 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8927 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92388 | none | no |
| Critical | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58016 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | libtiff6 | 4.5.0-6+deb12u4 | deb | CVE-2026-52490 | none | no |
| Critical | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-6653 | none | no |
| Critical | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-12087 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-13221 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-107695 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-107696 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-52296 | 9.0 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-52297 | 9.0 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-64830 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-64831 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-64832 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-64833 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-64834 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-64835 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-65703 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-65704 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-65705 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-65706 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-66036 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-66039 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-66040 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-66041 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-70628 | 9 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-70632 | 9 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-8461 | 8.1.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-96611 | 9.0 | yes |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-107928 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-12064 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-13608 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-6276 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-80230 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-82209 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8286 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-86409 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-86410 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-87864 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-87865 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8932 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92389 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92390 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92391 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-94266 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2024-28757 | 2.5.0-1+deb12u4 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2025-59375 | 2.5.0-1+deb12u5 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-113351 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-115506 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-117610 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-118370 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-25210 | 2.5.0-1+deb12u4 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-41080 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-45186 | 2.5.0-1+deb12u4 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-66046 | 2.5.0-1+deb12u4 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-77214 | 2.5.0-1+deb12u5 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-93990 | 2.5.0-1+deb12u4 | yes |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-16118 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58010 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58011 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58012 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58013 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58014 | none | no |
| High | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58015 | none | no |
| High | libgomp1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgomp1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libharfbuzz0b | 6.0.0+dfsg-3 | deb | CVE-2023-25193 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libldap-2.5-0 | 2.5.13+dfsg-5 | deb | CVE-2023-2953 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsasl2-2 | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsasl2-modules-db | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119374 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88047 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88048 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88051 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88052 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88053 | none | no |
| High | libtiff6 | 4.5.0-6+deb12u4 | deb | CVE-2023-52355 | none | no |
| High | libtiff6 | 4.5.0-6+deb12u4 | deb | CVE-2026-12912 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libx11-6 | 2:1.8.4-2+deb12u2 | deb | CVE-2026-88806 | none | no |
| High | libx11-data | 2:1.8.4-2+deb12u2 | deb | CVE-2026-88806 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-74860 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86138 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86140 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86142 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86143 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86144 | none | no |
| High | libxrender1 | 1:0.9.10-1.1 | deb | CVE-2026-88807 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42497 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48959 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48962 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57432 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-7017 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-9538 | none | no |
| High | python | 3.12.14 | binary | CVE-2026-19553 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | python | 3.12.14 | binary | CVE-2026-82049 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.0b1 | yes |
| High | tesseract-ocr | 5.3.0-2 | deb | CVE-2026-88047 | none | no |
| High | tesseract-ocr | 5.3.0-2 | deb | CVE-2026-88048 | none | no |
| High | tesseract-ocr | 5.3.0-2 | deb | CVE-2026-88051 | none | no |
| High | tesseract-ocr | 5.3.0-2 | deb | CVE-2026-88052 | none | no |
| High | tesseract-ocr | 5.3.0-2 | deb | CVE-2026-88053 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-76844 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | none | no |

## nginx-gateway

- Reference: `nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | brotli-libs | 1.2.0-r0 | apk | CVE-2026-111497 | 1.2.1-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-10536 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-11564 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-11856 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-18924 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-19931 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-86411 | 8.23.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-86413 | 8.23.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-86414 | 8.23.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-87861 | 8.23.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-87866 | 8.23.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-8924 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-8925 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-8926 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-8927 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-9079 | 8.22.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-92388 | 8.23.0-r0 | yes |
| Critical | curl | 8.17.0-r1 | apk | CVE-2026-94265 | 8.23.0-r0 | yes |
| Critical | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-31789 | 3.5.6-r0 | yes |
| Critical | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-34182 | 3.5.7-r0 | yes |
| Critical | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-63073 | 3.5.8-r0 | yes |
| Critical | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-75803 | 3.5.8-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-10536 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-11564 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-11856 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-18924 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-19931 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-86411 | 8.23.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-86413 | 8.23.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-86414 | 8.23.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-87861 | 8.23.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-87866 | 8.23.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-8924 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-8925 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-8926 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-8927 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-9079 | 8.22.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-92388 | 8.23.0-r0 | yes |
| Critical | libcurl | 8.17.0-r1 | apk | CVE-2026-94265 | 8.23.0-r0 | yes |
| Critical | libssl3 | 3.5.5-r0 | apk | CVE-2026-31789 | 3.5.6-r0 | yes |
| Critical | libssl3 | 3.5.5-r0 | apk | CVE-2026-34182 | 3.5.7-r0 | yes |
| Critical | libssl3 | 3.5.5-r0 | apk | CVE-2026-63073 | 3.5.8-r0 | yes |
| Critical | libssl3 | 3.5.5-r0 | apk | CVE-2026-75803 | 3.5.8-r0 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-15176 | none | no |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-42533 | 1.28.3-r6 | yes |
| Critical | zlib | 1.3.1-r2 | apk | CVE-2026-4738 | 1.4-r0 | yes |
| High | c-ares | 1.34.6-r0 | apk | CVE-2026-33630 | 1.34.8-r0 | yes |
| High | c-ares | 1.34.6-r0 | apk | CVE-2026-69184 | none | no |
| High | curl | 8.17.0-r1 | apk | CVE-2026-107928 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-107929 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-11352 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-11586 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-12064 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-13608 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-3805 | 8.19.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-5773 | 8.20.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-6276 | 8.20.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-80229 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-80230 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-80231 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-80255 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-82208 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-82209 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-8286 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-86409 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-86410 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-86412 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-86415 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-87862 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-87863 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-87864 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-87865 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-8932 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-9080 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-92386 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-92387 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-92389 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-92390 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-92391 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-92392 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-94266 | 8.23.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-9545 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-9546 | 8.22.0-r0 | yes |
| High | curl | 8.17.0-r1 | apk | CVE-2026-9547 | 8.22.0-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-14456 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-14457 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-18798 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-28387 | 3.5.6-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-28388 | 3.5.6-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-28389 | 3.5.6-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-28390 | 3.5.6-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-31790 | 3.5.6-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-34180 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-34181 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-34183 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-42764 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-45445 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-45447 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-54873 | none | no |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-54874 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-63072 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-63075 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-63076 | 3.5.8-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-72897 | none | no |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-7383 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-84782 | none | no |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-84784 | none | no |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-9076 | 3.5.7-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-107928 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-107929 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-11352 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-11586 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-12064 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-13608 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-3805 | 8.19.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-5773 | 8.20.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-6276 | 8.20.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-80229 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-80230 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-80231 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-80255 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-82208 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-82209 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-8286 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-86409 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-86410 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-86412 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-86415 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-87862 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-87863 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-87864 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-87865 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-8932 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-9080 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-92386 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-92387 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-92389 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-92390 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-92391 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-92392 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-94266 | 8.23.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-9545 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-9546 | 8.22.0-r0 | yes |
| High | libcurl | 8.17.0-r1 | apk | CVE-2026-9547 | 8.22.0-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-113351 | 2.10.0-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-115506 | 2.10.0-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-117610 | 2.10.0-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-118370 | 2.10.0-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-41080 | 2.8.1-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-45186 | 2.8.1-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-66046 | 2.8.4-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-76641 | 2.8.4-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-76956 | 2.8.4-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-76957 | 2.8.4-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-77214 | 2.9.0-r0 | yes |
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-93990 | 2.8.5-r0 | yes |
| High | libpng | 1.6.54-r0 | apk | CVE-2026-25646 | 1.6.55-r0 | yes |
| High | libpng | 1.6.54-r0 | apk | CVE-2026-33416 | 1.6.56-r0 | yes |
| High | libpng | 1.6.54-r0 | apk | CVE-2026-33636 | 1.6.56-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-14456 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-14457 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-18798 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-28387 | 3.5.6-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-28388 | 3.5.6-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-28389 | 3.5.6-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-28390 | 3.5.6-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-31790 | 3.5.6-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-34180 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-34181 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-34183 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-42764 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-45445 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-45447 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-54873 | none | no |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-54874 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-63072 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-63075 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-63076 | 3.5.8-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-72897 | none | no |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-7383 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-84782 | none | no |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-84784 | none | no |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-9076 | 3.5.7-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-53612 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-53613 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-53614 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-76642 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-78408 | 2.41.6-r1 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-78410 | 2.41.6-r0 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-6732 | 2.13.9-r1 | yes |
| High | musl | 1.2.5-r21 | apk | CVE-2026-107891 | 1.2.5-r24 | yes |
| High | musl | 1.2.5-r21 | apk | CVE-2026-40200 | 1.2.5-r23 | yes |
| High | musl-utils | 1.2.5-r21 | apk | CVE-2026-107891 | 1.2.5-r24 | yes |
| High | musl-utils | 1.2.5-r21 | apk | CVE-2026-40200 | 1.2.5-r23 | yes |
| High | nghttp2-libs | 1.68.0-r0 | apk | CVE-2026-27135 | 1.68.1 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-27651 | 1.28.3-r0 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-27654 | 1.28.3-r0 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-32647 | 1.28.3-r0 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-42055 | 1.28.3-r4 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-42945 | 1.28.3-r1 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-42946 | 1.28.3-r1 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-49975 | 1.28.3-r3 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-56434 | 1.28.3-r6 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-60005 | 1.28.3-r6 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-9256 | 1.28.3-r2 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-97629 | none | no |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-103111 | 10.49-r0 | yes |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-86145 | 10.48-r0 | yes |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-89157 | 10.48-r0 | yes |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-89161 | 10.48-r0 | yes |
| High | tiff | 4.7.1-r0 | apk | CVE-2026-4775 | 4.7.2-r0 | yes |
| High | zlib | 1.3.1-r2 | apk | CVE-2026-85091 | 1.3.2-r1 | yes |

## postgres-pgvector

- Reference: `pgvector/pgvector:0.8.7-pg16-bookworm@sha256:0dd3149a06e4579a0d70d8fef9945636cd514005e7237deb27f9b67886f8dc4f`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-6653 | none | no |
| Critical | locales | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | stdlib | go1.24.6 | go-module | GO-2026-4337 | 1.24.13, 1.25.7, 1.26.0-rc.3 | yes |
| Critical | stdlib | go1.24.6 | go-module | GO-2026-6604 | 1.26.9, 1.27.2 | yes |
| Critical | stdlib | go1.24.6 | go-module | GO-2026-6612 | 1.26.9 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libldap-2.5-0 | 2.5.13+dfsg-5 | deb | CVE-2023-2953 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | libsasl2-2 | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsasl2-modules-db | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119374 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-74860 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86138 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86140 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86142 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86143 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86144 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | perl-modules-5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | perl-modules-5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | stdlib | go1.24.6 | go-module | GO-2025-4006 | 1.24.8, 1.25.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2025-4007 | 1.24.9, 1.25.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2025-4009 | 1.24.8, 1.25.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2025-4013 | 1.24.8, 1.25.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2025-4155 | 1.24.11, 1.25.5 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4341 | 1.24.12, 1.25.6 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4601 | 1.25.8, 1.26.1 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4870 | 1.25.9, 1.26.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4918 | 1.25.10, 1.26.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4946 | 1.25.9, 1.26.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4947 | 1.25.9, 1.26.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4970 | 1.25.12, 1.26.5, 1.27.0-rc.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4971 | 1.25.10, 1.26.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4977 | 1.25.10, 1.26.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4981 | 1.25.10, 1.26.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-4986 | 1.25.10, 1.26.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-5026 | 1.25.13, 1.26.6, 1.27.0-rc.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-5037 | 1.25.11, 1.26.4 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-5038 | 1.25.11, 1.26.4 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-5972 | 1.25.13, 1.26.6, 1.27.0-rc.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6088 | 1.25.13, 1.26.6, 1.27.0-rc.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6089 | 1.25.13, 1.26.6, 1.27.0-rc.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6090 | 1.25.13, 1.26.6, 1.27.0-rc.3 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6603 | 1.26.9 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6605 | 1.26.9, 1.27.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6607 | 1.26.9, 1.27.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6608 | 1.26.9, 1.27.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6609 | 1.26.9, 1.27.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6610 | 1.26.9 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6611 | 1.26.9 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6613 | 1.26.9, 1.27.2 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-6617 | 1.26.9 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | none | no |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-78410 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-76844 | none | no |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | none | no |
