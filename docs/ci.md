# CI contract (MVP-032d)

The CI contract is a short list of stages. Each stage only calls repository make targets or
scripts, so any CI provider can run it. `.github/workflows/ci.yml` is one reference
implementation for GitHub Actions; it is not the contract.

## Stages

| Stage | When | Commands (in order) | Needs |
|---|---|---|---|
| fast | every commit | `make check`, `make repo-checks`, `make test-unit` (`make ci-local` runs these three in order) | Python 3.12, uv at the Dockerfile `UV_VERSION` pin. No Docker, no network. |
| integration | every commit | `make test-integration`, `make test-gateway`, `make test-s3-provider`, `DKMS_E2E_REPEAT=3 make test-e2e` | Docker with Compose v2. Disposable projects only. `make test-s3-provider` (MVP-032f) runs the S3 adapter against SeaweedFS, a container test server, not a production provider. It is not part of `make verify`. |
| build smoke | every commit (or nightly) | `make build`, `make wheel-smoke`, `make container-smoke` | Docker with BuildKit. `container-smoke` needs the images from `make build`. |
| release gate | manual or scheduled only; **REQUIRED for release** | `make models-verify`, `make test-ml`, `make test-ml-integration` | Pre-provisioned model artifacts (`models/manifest.json`), about 8 GiB free RAM, Docker. |

The release gate is **not** run on ordinary commits. A release is not complete without a green
release gate on pre-provisioned model artifacts.
`make verify` runs check, unit, integration and e2e in one command and fails closed; it does not
replace the release gate.

`make repo-checks` (MVP-032d) runs `scripts/repo_checks.py`: one migration head (AST and
`alembic heads`), the OpenAPI snapshot `docs/openapi.json`, `uv lock --check` with uv.lock
hash stability, `infra/images.lock.json` and Dockerfile base-digest consistency, and migration
checksums. It is offline. A skipped sub-check (for example `not a git work tree`) is printed as
`skipped`; it is never reported as passed.

## Exit codes

- `0`: the command passed. A run with only skipped sub-checks still exits 0, but the summary says
  which checks were skipped.
- `1`: at least one check failed.
- `2`: usage error, or a required tool or image was missing. Nothing was checked.
- `3`: the test passed but Compose teardown failed (`scripts/ci-e2e.sh`); the leaked project name is printed.

A green run needs the stage's `exit_code.txt` to contain `0` and, for Compose stages,
`teardown_exit_code.txt` to contain `0`. The scripts write both into `.ci-logs/<project>/`.
A missing file counts as a failure.

## Artifacts

Upload `.ci-logs/**` for every stage. Upload it with `if: always()` (or the provider equivalent):
a failure needs the logs, and a green run needs the exit-code files as evidence. Retention of
14 days is enough for the pilot. Logs contain no secrets by design; do not add secret values to
the environment of any stage.

## Caching

- Cache the uv download cache and the Python installation at most, keyed by the Dockerfile
  `UV_VERSION` and `uv.lock`'s content hash.
- **Never cache a `uv.lock` change.** A run that changes `uv.lock` must fail (`make check` and the
  `make build` hash check). Do not restore a cached `.venv` across commits that changed `uv.lock`.
- Do not cache `models/`, Docker layers from a previous commit, or `.ci-logs/`.

## Security rules for every provider

- Read-only token permissions (`contents: read`). No secrets in the fast, integration or build
  stages. No `pull_request_target` or equivalent (it runs untrusted code with privileges).
- The release gate runs only on manual or scheduled triggers on a dedicated self-hosted runner
  (`dkms-ml` label in the reference workflow).
- Pin third-party actions or images by full commit SHA or digest, with the tag in a comment.
- Every job has a timeout. Non-release runs cancel superseded runs; release runs are never
  cancelled by a newer run.

## Reference: GitHub Actions

`.github/workflows/ci.yml` implements the stages as jobs `fast`, `integration`, `build-smoke`
and `release-gate` (`workflow_dispatch` and a weekly `schedule`). Action pins (resolved from
`git ls-remote` tags, lightweight tags, so the SHA is the commit):

- `actions/checkout` v7.0.1 `3d3c42e5aac5ba805825da76410c181273ba90b1`
- `actions/setup-python` v7.1.0 `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0`
- `actions/upload-artifact` v7.0.2 `cf430e030ddbb5b0abf93d22962f4752f3646cd9`

uv is installed with `pip install uv==<UV_VERSION from the Dockerfile>` so no extra action is needed.
`.github/actionlint.yaml` declares the self-hosted label. The workflow is checked with
`docker run --rm -v "$PWD:/w" -w /w rhysd/actionlint:1.7.7` (image digest
`sha256:887a259a5a534f3c4f36cb02dca341673c6089431057242cdc931e9f133147e9`). The workflow has
not been executed by any GitHub Actions runner.

## Quick local gate

`make ci-local` runs the fast stage in order and stops at the first failure. Use it as the
pre-push gate. It needs no Docker.
