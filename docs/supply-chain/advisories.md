# Advisory scan (MVP-032e)

> **Point-in-time result.** These counts and records were produced at the time of the scan
> recorded below, from the Grype vulnerability database with the build date shown. They depend on
> that database and on the SBOM, and they will change as advisories are added or revised. This is
> **not a security assurance**: a missing finding does not mean the image is free of
> vulnerabilities, and a listed finding has not been triaged or judged exploitable here.
>
> Scope: OS packages and Python packages recorded in the image SBOM only. Source code is not
> analysed, nothing is scanned at runtime, and no signatures or provenance attestations are checked.

Generated (UTC): `20261223T133827Z`

## Tools and database

- Syft `1.57.0` (image `ghcr.io/anchore/syft@sha256:3c70e6d5979364cefdc22b51617a78fd264574d3bd6b4f84a351204147025e2a`)
- Grype `0.121.2` (image `ghcr.io/anchore/grype@sha256:6a36234da13f9faa327306ac0b3dab3405cfa2b4eb20c8f904125a8707863913`)
- Grype vulnerability DB at scan time: built `2026-12-23T06:20:21Z`, schema `v6.1.11`
- Scan inputs: CycloneDX SBOMs produced by Syft from `docker save` tarballs; Grype ran on the SBOMs with `--network none` and the DB cache from the step above.

## Summary (Grype match records per severity)

| Image | Reference | Critical | High | Medium | Low | Negligible | Unknown | Total | Critical+High | C+H with fix |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| dkms-api | dkms/api:dev | 14 | 130 | 240 | 34 | 91 | 2 | 511 | 144 | 52 |
| dkms-s3dev | dkms/s3dev:dev | 14 | 130 | 240 | 34 | 91 | 2 | 511 | 144 | 52 |
| dkms-worker | dkms/worker:dev | 29 | 276 | 465 | 78 | 160 | 4 | 1012 | 305 | 98 |
| dkms-embedder | dkms/embedder:dev | 16 | 206 | 397 | 68 | 91 | 2 | 780 | 222 | 77 |
| nginx-gateway | nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8 | 53 | 210 | 118 | 16 | 0 | 3 | 400 | 263 | 254 |
| postgres-pgvector | pgvector/pgvector:0.8.7-pg16-bookworm@sha256:0dd3149a06e4579a0d70d8fef9945636cd514005e7237deb27f9b67886f8dc4f | 17 | 181 | 291 | 66 | 132 | 0 | 687 | 198 | 69 |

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
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151128 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151129 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpam-modules | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-modules-bin | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-runtime | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam0g | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119586 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154739 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154740 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | login | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | passwd | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-148636 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42497 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48959 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48962 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57432 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-7017 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-9538 | none | no |
| High | python | 3.12.14 | binary | CVE-2026-19553 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | python | 3.12.14 | binary | CVE-2026-82049 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.0b1 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | 1:1.2.13.dfsg-1+deb12u1 | yes |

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
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151128 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151129 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpam-modules | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-modules-bin | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-runtime | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam0g | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119586 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154739 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154740 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | login | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | passwd | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-148636 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42497 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48959 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48962 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57432 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-7017 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-9538 | none | no |
| High | python | 3.12.14 | binary | CVE-2026-19553 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | python | 3.12.14 | binary | CVE-2026-82049 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.0b1 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | 1:1.2.13.dfsg-1+deb12u1 | yes |

## dkms-worker

- Reference: `dkms/worker:dev`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | ffmpeg | 8.1.1 | binary | CVE-2026-135736 | 9.1 | yes |
| Critical | ffmpeg | 8.1.1 | binary | CVE-2026-135743 | 9.1 | yes |
| Critical | libbrotli1 | 1.0.9-2+b6 | deb | CVE-2026-111497 | 1.0.9-2+deb12u1 | yes |
| Critical | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-10536 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-11856 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-18924 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-19931 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-86414 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8924 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8926 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8927 | none | no |
| Critical | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92388 | none | no |
| Critical | libglib2.0-0 | 2.74.6-2+deb12u9 | deb | CVE-2026-58016 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | libtiff6 | 4.5.0-6+deb12u4 | deb | CVE-2026-52490 | 4.5.0-6+deb12u5 | yes |
| Critical | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-6653 | none | no |
| Critical | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-12087 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-13221 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151128 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151129 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-107695 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-107696 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125181 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125196 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125201 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125202 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125203 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125204 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125208 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125209 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125210 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125211 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125212 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125213 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125214 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125218 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125219 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125222 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125227 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125229 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125233 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125235 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125239 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125241 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125244 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125249 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125250 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125251 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125256 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125257 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125259 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125260 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125262 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125267 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125269 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135706 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135709 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135722 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135723 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135725 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135734 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135737 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135738 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135739 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135740 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135742 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-137907 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151019 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151021 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151025 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151029 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151034 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151035 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151036 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151040 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151041 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151042 | none | no |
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
| High | ffmpeg | 8.1.1 | binary | CVE-2026-70628 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-70632 | 9 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-8461 | 8.1.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-96611 | 7.1.5, 8.0.3, 8.1.2 | yes |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-107928 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-111951 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-12064 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-124334 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-13608 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-6276 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-80230 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-82209 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8286 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-86409 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-86410 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-87862 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-87863 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-87864 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-87865 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-8932 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92389 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92390 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-92391 | none | no |
| High | libcurl4 | 7.88.1-10+deb12u15 | deb | CVE-2026-94266 | none | no |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2024-28757 | 2.5.0-1+deb12u4 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2025-59375 | 2.5.0-1+deb12u5 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-102633 | 2.5.0-1+deb12u5 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-113351 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-115506 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-117610 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-118370 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-137992 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-141595 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-141596 | 2.5.0-1+deb12u6 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-25210 | 2.5.0-1+deb12u4 | yes |
| High | libexpat1 | 2.5.0-1+deb12u3 | deb | CVE-2026-41080 | 2.5.0-1+deb12u6 | yes |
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
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libharfbuzz0b | 6.0.0+dfsg-3 | deb | CVE-2023-25193 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libldap-2.5-0 | 2.5.13+dfsg-5 | deb | CVE-2023-2953 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpam-modules | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-modules-bin | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-runtime | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam0g | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsasl2-2 | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsasl2-modules-db | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119586 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154739 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154740 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88047 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88048 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88051 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88052 | none | no |
| High | libtesseract5 | 5.3.0-2 | deb | CVE-2026-88053 | none | no |
| High | libtiff6 | 4.5.0-6+deb12u4 | deb | CVE-2023-52355 | none | no |
| High | libtiff6 | 4.5.0-6+deb12u4 | deb | CVE-2026-12912 | 4.5.0-6+deb12u5 | yes |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libx11-6 | 2:1.8.4-2+deb12u2 | deb | CVE-2026-88806 | none | no |
| High | libx11-data | 2:1.8.4-2+deb12u2 | deb | CVE-2026-88806 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-74860 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86138 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86140 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86142 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86143 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86144 | none | no |
| High | libxrender1 | 1:0.9.10-1.1 | deb | CVE-2026-88807 | none | no |
| High | login | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | passwd | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-148636 | none | no |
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
| High | transformers | 5.22.1 | python | GHSA-p9cj-vqc4-6qf6 | 5.25.0 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | 1:1.2.13.dfsg-1+deb12u1 | yes |

## dkms-embedder

- Reference: `dkms/embedder:dev`

### Critical and High findings

| Severity | Package | Installed | Type | Vulnerability | Fix version | Fix available |
| --- | --- | --- | --- | --- | --- | --- |
| Critical | ffmpeg | 8.1.1 | binary | CVE-2026-135736 | 9.1 | yes |
| Critical | ffmpeg | 8.1.1 | binary | CVE-2026-135743 | 9.1 | yes |
| Critical | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-75803 | 3.0.22-1~deb12u1 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-12087 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-13221 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151128 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-151129 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42496 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57433 | 5.36.0-7+deb12u4 | yes |
| Critical | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-8376 | 5.36.0-7+deb12u4 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-115557 | 3.11.18, 3.12.16, 3.13.18, 3.14.10, 3.15.2, 3.16.0 | yes |
| Critical | python | 3.12.14 | binary | CVE-2026-19445 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-107695 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-107696 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125181 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125196 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125201 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125202 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125203 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125204 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125208 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125209 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125210 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125211 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125212 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125213 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125214 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125218 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125219 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125222 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125227 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125229 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125233 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125235 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125239 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125241 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125244 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125249 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125250 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125251 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125256 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125257 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125259 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125260 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125262 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125267 | 8.1.3, 9.0.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-125269 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135706 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135709 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135722 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135723 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135725 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135734 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135737 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135738 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135739 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135740 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-135742 | 9.1 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-137907 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151019 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151021 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151025 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151029 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151034 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151035 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151036 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151040 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151041 | none | no |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-151042 | none | no |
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
| High | ffmpeg | 8.1.1 | binary | CVE-2026-70628 | 8.1.3 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-70632 | 9 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-8461 | 8.1.2 | yes |
| High | ffmpeg | 8.1.1 | binary | CVE-2026-96611 | 7.1.5, 8.0.3, 8.1.2 | yes |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpam-modules | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-modules-bin | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-runtime | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam0g | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpcre2-8-0 | 10.42-1+deb12u1 | deb | CVE-2026-103111 | 10.42-1+deb12u2 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119586 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154739 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154740 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | libssl3 | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | login | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-54874 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63072 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-63076 | 3.0.22-1~deb12u1 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84782 | 3.0.22-1~deb12u2 | yes |
| High | openssl | 3.0.20-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | passwd | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-148636 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-42497 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48959 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-48962 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-57432 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-7017 | 5.36.0-7+deb12u4 | yes |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u3 | deb | CVE-2026-9538 | none | no |
| High | python | 3.12.14 | binary | CVE-2026-19553 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.8, 3.15.0rc3 | yes |
| High | python | 3.12.14 | binary | CVE-2026-82049 | 3.10.22, 3.11.17, 3.12.15, 3.13.16, 3.14.0b1 | yes |
| High | transformers | 5.22.1 | python | GHSA-p9cj-vqc4-6qf6 | 5.25.0 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | 1:1.2.13.dfsg-1+deb12u1 | yes |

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
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-113425 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-121810 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-123007 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-123633 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-123634 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-15176 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-42533 | 1.28.3-r6 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-93479 | 1.28.3-r8 | yes |
| Critical | nginx | 1.28.2-r1 | apk | CVE-2026-97205 | 1.28.3-r8 | yes |
| Critical | zlib | 1.3.1-r2 | apk | CVE-2026-4738 | 1.4-r0 | yes |
| High | busybox | 1.37.0-r30 | apk | CVE-2026-124747 | 1.37.0-r34 | yes |
| High | busybox | 1.37.0-r30 | apk | CVE-2026-140044 | 1.37.0-r31 | yes |
| High | busybox | 1.37.0-r30 | apk | CVE-2026-38753 | 1.37.0-r33 | yes |
| High | busybox | 1.37.0-r30 | apk | CVE-2026-38754 | 1.37.0-r32 | yes |
| High | busybox | 1.37.0-r30 | apk | CVE-2026-38755 | 1.37.0-r34 | yes |
| High | busybox-binsh | 1.37.0-r30 | apk | CVE-2026-124747 | 1.37.0-r34 | yes |
| High | busybox-binsh | 1.37.0-r30 | apk | CVE-2026-140044 | 1.37.0-r31 | yes |
| High | busybox-binsh | 1.37.0-r30 | apk | CVE-2026-38753 | 1.37.0-r33 | yes |
| High | busybox-binsh | 1.37.0-r30 | apk | CVE-2026-38754 | 1.37.0-r32 | yes |
| High | busybox-binsh | 1.37.0-r30 | apk | CVE-2026-38755 | 1.37.0-r34 | yes |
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
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-107493 | 3.5.10-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-107494 | 3.5.10-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-107496 | 3.5.9-r1 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-121482 | 3.5.10-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-124709 | 3.5.10-r0 | yes |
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
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-84786 | 3.5.10-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-88823 | 3.5.9-r1 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-9076 | 3.5.7-r0 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-95691 | 3.5.9-r1 | yes |
| High | libcrypto3 | 3.5.5-r0 | apk | CVE-2026-95692 | 3.5.9-r1 | yes |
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
| High | libexpat | 2.7.4-r0 | apk | CVE-2026-102633 | 2.9.0-r0 | yes |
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
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-107493 | 3.5.10-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-107494 | 3.5.10-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-107496 | 3.5.9-r1 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-121482 | 3.5.10-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-124709 | 3.5.10-r0 | yes |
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
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-84786 | 3.5.10-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-88823 | 3.5.9-r1 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-9076 | 3.5.7-r0 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-95691 | 3.5.9-r1 | yes |
| High | libssl3 | 3.5.5-r0 | apk | CVE-2026-95692 | 3.5.9-r1 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-53612 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-53613 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-53614 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-76642 | 2.41.6-r0 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-78408 | 2.41.6-r1 | yes |
| High | libuuid | 2.41.2-r0 | apk | CVE-2026-78410 | 2.41.6-r0 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-11979 | 2.13.9-r2 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-6732 | 2.13.9-r1 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-86138 | 2.13.9-r2 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-86139 | 2.13.9-r2 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-86140 | 2.13.9-r2 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-86142 | 2.13.9-r2 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-86143 | 2.13.9-r2 | yes |
| High | libxml2 | 2.13.9-r0 | apk | CVE-2026-86144 | 2.13.9-r2 | yes |
| High | libxslt | 1.1.43-r3 | apk | CVE-2026-125350 | 1.1.43-r4 | yes |
| High | libxslt | 1.1.43-r3 | apk | CVE-2026-87636 | 1.1.43-r4 | yes |
| High | libxslt | 1.1.43-r3 | apk | CVE-2026-9947 | 1.1.43-r4 | yes |
| High | musl | 1.2.5-r21 | apk | CVE-2026-107891 | 1.2.5-r24 | yes |
| High | musl | 1.2.5-r21 | apk | CVE-2026-40200 | 1.2.5-r23 | yes |
| High | musl-utils | 1.2.5-r21 | apk | CVE-2026-107891 | 1.2.5-r24 | yes |
| High | musl-utils | 1.2.5-r21 | apk | CVE-2026-40200 | 1.2.5-r23 | yes |
| High | nghttp2-libs | 1.68.0-r0 | apk | CVE-2026-27135 | 1.68.1 | yes |
| High | nginx | 1.28.2-r1 | apk | CVE-2026-118899 | 1.28.3-r8 | yes |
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
| High | pcre2 | 10.47-r0 | apk | CVE-2026-103111 | 10.49-r0 | yes |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-86145 | 10.48-r0 | yes |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-89157 | 10.48-r0 | yes |
| High | pcre2 | 10.47-r0 | apk | CVE-2026-89161 | 10.48-r0 | yes |
| High | ssl_client | 1.37.0-r30 | apk | CVE-2026-124747 | 1.37.0-r34 | yes |
| High | ssl_client | 1.37.0-r30 | apk | CVE-2026-140044 | 1.37.0-r31 | yes |
| High | ssl_client | 1.37.0-r30 | apk | CVE-2026-38753 | 1.37.0-r33 | yes |
| High | ssl_client | 1.37.0-r30 | apk | CVE-2026-38754 | 1.37.0-r32 | yes |
| High | ssl_client | 1.37.0-r30 | apk | CVE-2026-38755 | 1.37.0-r34 | yes |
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
| Critical | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-151128 | none | no |
| Critical | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-151129 | none | no |
| Critical | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2025-7458 | none | no |
| Critical | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-6653 | none | no |
| Critical | locales | 2.36-9+deb12u14 | deb | CVE-2026-5450 | none | no |
| Critical | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-151128 | none | no |
| Critical | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-151129 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-151128 | none | no |
| Critical | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-151129 | none | no |
| Critical | perl-modules-5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-151128 | none | no |
| Critical | perl-modules-5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-151129 | none | no |
| Critical | stdlib | go1.24.6 | go-module | GO-2026-4337 | 1.24.13, 1.25.7, 1.26.0-rc.3 | yes |
| Critical | stdlib | go1.24.6 | go-module | GO-2026-6604 | 1.26.9, 1.27.2 | yes |
| Critical | stdlib | go1.24.6 | go-module | GO-2026-6612 | 1.26.9 | yes |
| High | apt | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | bsdutils | 1:2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | gcc-12-base | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | gzip | 1.12-1 | deb | CVE-2026-41992 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54369 | none | no |
| High | libacl1 | 2.3.1-3 | deb | CVE-2026-54370 | none | no |
| High | libapt-pkg6.0 | 2.6.1 | deb | CVE-2026-109518 | 2.6.2 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libblkid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-bin | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc-l10n | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | libc6 | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libgcc-s1 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libgssapi-krb5-2 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libk5crypto3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5-3 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-107778 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-111423 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112314 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112320 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112321 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112322 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-112323 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-119079 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-137717 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144713 | none | no |
| High | libkrb5support0 | 1.20.1-2+deb12u5 | deb | CVE-2026-144714 | none | no |
| High | libldap-2.5-0 | 2.5.13+dfsg-5 | deb | CVE-2023-2953 | none | no |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libmount1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libncursesw6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libpam-modules | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-modules-bin | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam-runtime | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libpam0g | 1.5.2-6+deb12u2 | deb | CVE-2025-6020 | 1.5.2-6+deb12u3 | yes |
| High | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-148636 | none | no |
| High | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | libperl5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | libsasl2-2 | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsasl2-modules-db | 2.1.28+dfsg-10 | deb | CVE-2026-107161 | 2.1.28+dfsg-10+deb12u1 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libsmartcols1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-11824 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119373 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119379 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-119586 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154739 | none | no |
| High | libsqlite3-0 | 3.40.1-2+deb12u2 | deb | CVE-2026-154740 | none | no |
| High | libssl3 | 3.0.22-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | libssl3 | 3.0.22-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | libssl3 | 3.0.22-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | libssl3 | 3.0.22-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-102010 | none | no |
| High | libstdc++6 | 12.2.0-14+deb12u1 | deb | CVE-2026-95619 | none | no |
| High | libtasn1-6 | 4.19.0-2+deb12u1 | deb | CVE-2025-13151 | none | no |
| High | libtinfo6 | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | libuuid1 | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-74860 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86138 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86140 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86142 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86143 | none | no |
| High | libxml2 | 2.9.14+dfsg-1.3~deb12u6 | deb | CVE-2026-86144 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-136270 | 2.36-9+deb12u15 | yes |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-146837 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-146838 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-19499 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-5435 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-5928 | none | no |
| High | locales | 2.36-9+deb12u14 | deb | CVE-2026-84243 | none | no |
| High | login | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | mount | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | ncurses-base | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | ncurses-bin | 6.4-4 | deb | CVE-2025-69720 | none | no |
| High | openssl | 3.0.22-1~deb12u2 | deb | CVE-2026-107493 | none | no |
| High | openssl | 3.0.22-1~deb12u2 | deb | CVE-2026-107496 | none | no |
| High | openssl | 3.0.22-1~deb12u2 | deb | CVE-2026-120664 | none | no |
| High | openssl | 3.0.22-1~deb12u2 | deb | CVE-2026-84786 | none | no |
| High | passwd | 1:4.13+dfsg1-1+deb12u2 | deb | CVE-2026-150246 | 1:4.13.1+dfsg1-0+deb12u1 | yes |
| High | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-148636 | none | no |
| High | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | perl | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-148636 | none | no |
| High | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-82560 | none | no |
| High | perl-base | 5.36.0-7+deb12u4 | deb | CVE-2026-9538 | none | no |
| High | perl-modules-5.36 | 5.36.0-7+deb12u4 | deb | CVE-2026-148636 | none | no |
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
| High | stdlib | go1.24.6 | go-module | GO-2026-7037 | 1.26.12, 1.27.5 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-7051 | 1.26.12 | yes |
| High | stdlib | go1.24.6 | go-module | GO-2026-7052 | 1.26.12 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53613 | 2.38.1-5+deb12u4 | yes |
| High | util-linux-extra | 2.38.1-5+deb12u3 | deb | CVE-2026-53615 | 2.38.1-5+deb12u4 | yes |
| High | zlib1g | 1:1.2.13.dfsg-1 | deb | CVE-2026-85091 | 1:1.2.13.dfsg-1+deb12u1 | yes |
