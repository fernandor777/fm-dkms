# Supply-chain evidence (MVP-032e)

Point-in-time SBOMs, a Grype advisory scan, a license summary and an image manifest for the images
this project builds and runs. This is evidence for triage. It is not a security assurance.

## Files

| File | Meaning |
| --- | --- |
| `sbom/<name>.cdx.json` or `sbom/<name>.cdx.json.gz` | CycloneDX JSON SBOM from Syft for each image. Gzipped (`gzip -9 -n`) when larger than 1.5 MB. |
| `advisories.md` | Grype match counts per image by severity, the Critical and High records, and the Grype DB build date and tool versions. |
| `licenses.md` | License values per image from the SBOM, missing or unknown values, and strong-copyleft families flagged for review. |
| `image-manifest.json` | Per image: reference, image id, repo digests, created time, size, base image (from the Dockerfile `PYTHON_IMAGE` ARG), SBOM sha256, `uv.lock` sha256, git commit, tool versions. |
| `triage.md` | Driver triage of the scan and license review: what must be fixed before pilot use, what is accepted and why. |

Images covered: `dkms-api` (`dkms/api:dev`), `dkms-s3dev` (`dkms/s3dev:dev`), `dkms-worker`
(`dkms/worker:dev`), `dkms-embedder` (`dkms/embedder:dev`), `nginx-gateway` (the nginx-unprivileged image pinned in `compose.test.yaml`),
and `postgres-pgvector` (the pgvector image pinned in `compose.yaml`). The external references are
read from the Compose files, not copied here.

Tools (digest-pinned in `scripts/supply_chain.sh`): Syft `v1.57.0` and Grype `v0.121.2`. The exact
versions and the Grype DB build date used for a scan are recorded in `advisories.md` and
`image-manifest.json`.

## How to regenerate

Prerequisites: Docker, and the four `dkms/*:dev` images already built (`make build` for api and
s3dev, `make build-ml` for worker and embedder). The script never builds images. Network is needed for the
image pulls and the Grype vulnerability DB download.

```bash
make supply-chain                       # same as scripts/supply_chain.sh
scripts/supply_chain.sh --out DIR       # write the committed summaries to DIR instead
```

Exit codes: 0 success, 1 a step failed, 2 a required image or Docker is missing.

Raw heavy outputs (image tarballs are deleted after scanning; full SBOMs, Grype JSON, DB status and
tool version JSON) go to `.ci-logs/supply-chain-<UTC timestamp>/`, which is not committed.

Process: `docker save` each image to a tarball; Syft reads it read-only and writes CycloneDX JSON;
Grype scans that SBOM with `--network none` and the DB downloaded in a separate step. Tool
containers run with `--cap-drop ALL`, `--read-only` and `no-new-privileges`. The Docker socket is
never mounted.

Check the committed shape without Docker or network: `make test-unit` (runs
`tests/unit/test_supply_chain_docs.py`).

## Limits

- **Point in time and database-dependent.** Findings depend on the Grype DB build date recorded in
  `advisories.md` and on the SBOM. A later DB or a later scan can change every count.
- **Not a security assurance.** Zero or few findings does not mean an image is secure or free of
  vulnerabilities. Counts are Grype match records, not unique CVEs, and nothing here is triaged.
- **Scope.** OS packages and Python packages recorded in the image SBOM only. No source code
  analysis, no runtime scanning, no signature or provenance attestation, and no check of the
  running containers.
- **License data is only as good as Syft's detection.** Many components have no license value.
  The lists in `licenses.md` are for follow-up. Copyleft flags are for driver review and are not
  legal advice.
- **Grype limitations reported during the scan.** Grype may warn that Go binaries lack function
  symbols, which can produce module-level false positives. Grype also applies its built-in ignore
  rules, which are listed in its output configuration.
- **Local images have no repo digest.** `dkms/*:dev` images are built locally, so
  `image-manifest.json` records an empty `repo_digests` for them. Their image id is the reference.
- **Not run in CI.** This is a manual evidence step. It is not part of `make check` or `make verify`.
