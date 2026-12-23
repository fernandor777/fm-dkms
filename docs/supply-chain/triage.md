# Triage of the MVP-032e scan (point in time)

Scan: Grype v0.121.2 over the Syft SBOMs in `sbom/`, run 2026-12-23; the DB build date is in
`advisories.md`. Counts are Grype match records, not unique CVEs. This is a triage of findings, not
a statement that the images are safe. Nothing here was exploited or tested for reachability; "not
reachable" below means "not reachable by the designed product path, unverified".

Decisions marked **Proposed** were drafted on 2026-12-23 and await driver review. The others carry
over from the driver triage of 2026-11-09, applied to the new records.

## Summary of decisions

| # | Finding | Images | Decision |
|---|---|---|---|
| 1 | Python 3.12.14 interpreter has fixed releases (3.12.15, 3.12.16; CVE-2026-19445 and CVE-2026-115557 Critical, CVE-2026-19553 and CVE-2026-82049 High) | api, s3dev, worker, embedder | **Action required before any pilot use.** Bump `PYTHON_IMAGE` in the Dockerfile to a patched 3.12.x digest, rebuild, rerun `make verify`, `make container-smoke`, `make supply-chain` and `make test-ml`. Still not done. |
| 2 | Debian packages with a published fix: `libc6`/`libc-bin`, `libssl3`/`openssl`, `perl-base`, PAM, `util-linux` and `libmount1`/`libblkid1`, `login`/`passwd`, `apt`, `zlib1g`, `libpcre2`; also `libexpat1`, `libtiff6`, `libbrotli1`, `libsasl2` (worker) | all Debian-based | Picked up by the same rebuild (item 1) when `DEBIAN_SNAPSHOT` and the base image are refreshed. Re-scan after the rebuild. |
| 3 | Debian packages with **no fix available**: `libc6`, `libssl3`/`openssl`, `perl`, Kerberos (`libkrb5*`, `libk5crypto3`, `libgssapi-krb5-2`), `libsqlite3-0`, ncurses, `gzip`, `libtasn1-6`, and in the worker `libcurl4`, `libglib2.0-0`, `libxml2`, Tesseract and X11 libraries | all Debian-based | **Accepted for the synthetic-data pilot** (**Proposed** for the records new in this scan), revisit on each rebuild. The application does not use Kerberos or call these libraries directly; no fix exists to apply. |
| 4 | `ffmpeg` 8.1.1 libraries (77 Critical/High records, about twice the 2026-11 scan) bundled inside the `opencv-python-headless` wheel | worker, embedder | **Accepted for the worker, proposed for the embedder; not reachable by the designed path (unverified).** Neither service decodes audio or video, and the embedder takes text only. The fix is a locked dependency bump. |
| 5 | `transformers` 5.22.1, GHSA-p9cj-vqc4-6qf6 (High), fixed in 5.25.0: model-pin bypass in `transformers serve` | worker, embedder | **Proposed: accept until the next dependency update.** DKMS loads the pinned local model in-process and never runs `transformers serve`. The bump changes a pinned version, so it needs its own change and ML tests. |
| 6 | `filelock` 4.2.9 (fixed in 4.3.0) and `pillow` 13.0.0 (no fix), Medium and Low only | worker, embedder | **Proposed: take `filelock` with item 5**; watch `pillow`. |
| 7 | `pip` 25.0.1 in the image venv (Medium advisories) | api, s3dev, worker, embedder | **Accepted, low risk**: pip is not used at runtime and containers run read-only. Candidate cleanup: remove pip from runtime images. |
| 8 | Go standard library `go1.24.6` inside the pgvector/Postgres image (38 Critical/High records) | pgvector | Third-party image, pinned by digest. Refresh the digest when a patched tag is chosen. Dev/test database only; production Postgres is the operator's choice. |
| 9 | nginx-unprivileged 1.28.2-r1 and Alpine packages: 263 Critical/High records, 254 with a fix | nginx-gateway | **Action required before the gateway fronts anything real.** Replace the digest with a current patched build, rerun `scripts/ci-gateway.sh` and re-scan. Still not done. |

## The embedder image

Its Python packages are the worker's and its Debian packages are a subset of them (no OCR or
libmagic packages), so it adds no record that the worker does not have. It differs in exposure: it
is a network service. It listens on the internal network only, over plain HTTP, requires a token
and takes text. The four interpreter records of item 1 concern TLS server callbacks, outbound TLS
and `tarfile` extraction, none of which it uses (unverified). Re-check this when TLS is added
(DKMS-019): a server that sets `sni_callback` would be affected by CVE-2026-19445 on 3.12.14.

## Licenses

See `licenses.md` (generated). Python packages in the worker and embedder images with copyleft-family licenses,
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
