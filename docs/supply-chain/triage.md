# Triage of the MVP-032e scan (point in time)

Scan: Grype v0.121.2 with its DB built 2026-11-08T06:19:57Z over the Syft SBOMs in `sbom/`. Counts
are Grype match records, not unique CVEs. Triaged by the driver from the raw Grype output on
2026-11-09. This is a triage of findings, not a statement that the images are safe. Nothing here
was exploited or tested for reachability; "not reachable" below means "not reachable by the
designed product path, unverified".

## Summary of decisions

| # | Finding | Images | Decision |
|---|---|---|---|
| 1 | Python 3.12.14 interpreter has fixed releases (3.12.15, 3.12.16; e.g. CVE-2026-19445 Critical, CVE-2026-115557 Critical, CVE-2026-19553, CVE-2026-82049 High) | api, s3dev, worker | **Action required before any pilot use.** Bump `PYTHON_IMAGE` in the Dockerfile to a patched 3.12.x digest, rebuild, rerun `make verify`, `make container-smoke`, `make supply-chain` and `make test-ml`. Not done in MVP-032 because it changes every image id, the lock digests and the ML evidence. |
| 2 | Debian bookworm packages with a published fix: `perl-base` 5.36.0-7+deb12u4, `libssl3`/`openssl` 3.0.22-1~deb12u1, `libexpat1`, `libxml2` (varies) | api, s3dev, worker, pgvector | Picked up by the same rebuild (item 1) when the Debian snapshot date (`DEBIAN_SNAPSHOT`) and base image are refreshed. Re-scan after the rebuild. |
| 3 | Debian packages with **no fix available** (`libc6`, `libc-bin`, `libsqlite3-0`, `libblkid1`/`libmount1`/`bsdutils`, `libcurl4`, `libglib2.0-0`, `libxml2`) | all Debian-based | **Accepted for the synthetic-data pilot**, revisit on each rebuild. No application code calls these directly except through Python/Tesseract/OpenCV; no fix exists to apply. |
| 4 | `ffmpeg` 8.1.1 libraries (about 40 records, many High) bundled inside the `opencv-python-headless` wheel (`opencv_python_headless.libs/libav*.so`) | worker | **Accepted, not reachable by the designed path (unverified).** The product ingests PDF, DOCX, TXT and MD; it never decodes audio or video. The libraries come from a locked wheel, so the fix is a locked dependency bump, not an image patch. Revisit when `opencv-python-headless` is updated. |
| 5 | `pip` 25.0.1 in the image venv (several Medium advisories) | api, s3dev, worker | **Accepted, low risk**: pip is not used at runtime and containers run read-only. Candidate cleanup: remove pip from runtime images. |
| 6 | Go standard library `go1.24.6` inside the pgvector/Postgres image (35 C/H records, fixes in 1.24.11+) | pgvector | Third-party image. Pinned by digest. Refresh the pinned `pgvector` digest when a patched tag is chosen. Dev/test database only; production Postgres is the operator's choice. |
| 7 | nginx-unprivileged 1.28.2-r1 and Alpine packages (`curl`, `libcurl`, `libcrypto3`/`libssl3`, `nginx` 1.28.3 fixes, `libexpat`, ...): 212 C/H records, 201 with a fix | nginx-gateway | **Action required before the gateway fronts anything real.** The gateway example is pinned by digest for reproducibility; replace the digest with a current patched `nginx-unprivileged` build, rerun `scripts/ci-gateway.sh` and re-scan. Most of the curl/libcurl findings are not reachable from nginx itself (curl is not used by the config), unverified. |
| 8 | Python application dependencies (types `python`, ignoring pip) | api, s3dev, worker | **No Critical, High or Medium finding in the scan** for locked application packages. This only says the DB had no match at scan time. |

## Licenses

See `licenses.md` (generated). Python packages in the worker image with copyleft-family licenses,
reviewed by the driver (not legal advice):

| Package | License | Note |
|---|---|---|
| psycopg 3.3.8, psycopg-binary 3.3.8 | LGPL-3.0-only | Used as an unmodified dynamically installed library. Review before redistributing images. |
| autocommand 2.2.2 | LGPL-3.0 | Transitive tooling dependency. |
| certifi 2026.10.23, tqdm 4.70.1 | MPL-2.0 (tqdm: MPL-2.0 AND MIT) | File-level copyleft; unmodified. |

GPL/LGPL entries in the Debian layers are OS packages (shell, perl, glibc and similar). They are
distributed as part of the base images and are not linked into the application. Component counts
without a license value are mostly Syft file-type entries, not packages. If images will be
redistributed outside the pilot team, have the license list reviewed by whoever owns that decision.

## Not covered

No runtime scanning, no source-code analysis, no signature or provenance verification, and no
scan of the model weights. The scan depends on one vulnerability DB snapshot.
