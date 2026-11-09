# S3 provider contract smoke (MVP-032f)

**Status: container test server only. Not a production provider. The real pilot-provider smoke is
DEFERRED by the project owner.** Nothing in this document is evidence about a production or
pilot S3 provider.

## Purpose

`make test-s3-provider` runs the real S3 adapter (`src/dkms/adapters/storage/s3.py`,
`S3ObjectStore`) against SeaweedFS instead of Moto. SeaweedFS runs with authentication enabled
and a private bucket, so the adapter's conditional create, checksum handling, access denial,
paging and reachability checks are exercised against a second S3-compatible server. Moto is
still the default emulator for `make test-integration` and is not changed.

## Server under test

| Item | Value |
|---|---|
| Image | `chrislusf/seaweedfs:4.53@sha256:ccad23e18639c8b98cee17e7100b95830a06077b56d8e5b006d6dcf8ec5e94a0` |
| Version | `weed version` prints `30GB 4.53 4ab66fb76 linux amd64` (commit `4ab66fb76`) |
| Tag resolution | Tag `4.53` resolves to the same index digest (checked 2026-11-09 with `docker buildx imagetools`). |
| Comparison | Moto 5.2.5 from `uv.lock` (the existing `s3dev` service) |
| Client | boto3 1.43.125 from `uv.lock`, the same adapter code for both servers |

Hardening of the SeaweedFS service in `compose.test.yaml` (profile `s3-provider`):

- runs as the image's own non-root `seaweed` user (uid 1000); the image entrypoint would otherwise
  drop privileges with `su-exec`, which `cap_drop: ALL` forbids;
- read-only root filesystem; `/data` and `/tmp` are tmpfs (`/data` 4 GiB, owned by uid 1000);
- `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`;
- no published ports, default internal network only;
- authentication on through `infra/seaweedfs/s3.json`: one identity named
  `TEST-ONLY-dkms-s3-provider` with `Read`, `Write`, `List`, `Tagging` and `Admin` on the bucket
  `dkms-test`, and no anonymous grant. Its access key and secret are labelled test-only.

No hardening relaxation was needed: `container-smoke` checks the service like the others.

## How to run

```bash
make test-s3-provider      # scripts/ci-s3-provider.sh
```

The script starts a unique project (`dkms-s3p-<ts>-<pid>`), builds the runner and bucket-init
images, waits for SeaweedFS to be healthy, creates the bucket with `infra/storage_init.py`, runs
`pytest -v tests/integration/test_s3_adapter.py tests/s3_provider` in `test-s3-provider`, and then
tears down that project only (`down -v --remove-orphans --profile s3-provider`). Logs are under
`.ci-logs/<project>/`. The target is not part of `make verify`.

Negative control (auth disabled, not committed): start the same service with the identities
volume removed and no `-s3.config` argument, then run the same suite. The result is recorded in
the results section below.

## Results

Final run: `make test-s3-provider` (exit 0), logs in `.ci-logs/mvp-032f/`.

| Check | Tests | Result |
|---|---:|---|
| Existing adapter suite, unchanged (`tests/integration/test_s3_adapter.py`) | 16 | 16 passed |
| (a) conditional create: different bytes conflict, original intact (read back, sha256, metadata) | 1 | passed |
| (a) raw `If-None-Match: *` on an existing key returns 412 `PreconditionFailed` | 1 | passed |
| (a) same bytes again: idempotent success, one object | 1 | passed |
| (b) raw PUT with wrong `ChecksumSHA256`: 400 `BadDigest`, HEAD 404 | 1 | passed |
| (b) adapter size too large, too small, sha256 mismatch: `StorageIntegrityError`, HEAD 404 | 3 | passed |
| (c) anonymous GET, HEAD, LIST, PUT, DELETE denied with 403 (`AccessDenied`, except HEAD which has no body; object survives, nothing written) | 5 | passed |
| (d) wrong secret 403 `SignatureDoesNotMatch`; unknown key 403 `InvalidAccessKeyId`; adapter with wrong secret raises `StorageError` without leaking the secret or endpoint | 3 | passed |
| (e) 20 MiB and 25 MiB (`max_upload_bytes`) round-trip with matching sha256 | 2 | passed |
| (f) 300 keys listed 37 per page (9+ pages), prefix isolation, `older_than` cut-off | 1 | passed |
| (g) delete is idempotent; HEAD 404 afterwards | 1 | passed |
| (h) original and derived key helpers round-trip; generation prefix isolates siblings | 1 | passed |
| (i) `ping()` succeeds; inaccessible bucket gives `StorageUnavailable`; dead endpoint fails fast (under 10 s) without leaking the endpoint | 3 | passed |
| **Total** | **39** (16 adapter + 23 provider) | **39 passed, 0 skipped, 0 xfailed** |

Logs: `.ci-logs/mvp-032f/test-s3-provider-final.log` (exit 0) and
`.ci-logs/dkms-s3p-1794202959-1576363/` (teardown exit 0).

## Moto vs SeaweedFS: observed differences

Probes are raw boto3 requests run from the test image against each server. The probe script is
`.ci-logs/mvp-032f/diff_probe.py` (not committed). Status codes are the HTTP status and S3 error code.

Moto 5.2.5 is the existing `s3dev` service; SeaweedFS is 4.53. Both were probed with the same
raw boto3 script (`.ci-logs/mvp-032f/diff_probe.py`, logs `diff-probe-moto.log` and
`diff-probe-seaweedfs-final.log`).

| Request (raw boto3) | Moto 5.2.5 | SeaweedFS 4.53 |
|---|---|---|
| Anonymous GET of an existing object | 403 (code `403`) | 403 `AccessDenied` |
| Anonymous HEAD of an existing object | 403 (code `403`) | 403 (code `403`) |
| Anonymous HEAD of a missing object | **404**: reveals that the key does not exist | 403: no existence oracle |
| Anonymous LIST of the bucket | **200: allowed** | 403 `AccessDenied` |
| Anonymous PUT of a new object | **200: object created** | 403 `AccessDenied`, nothing written |
| Anonymous DELETE of an existing object | 403 (code `403`) | 403 `AccessDenied`, object survives |
| LIST with a wrong secret | **200: accepted** | 403 `SignatureDoesNotMatch` |
| LIST with an unknown access key | **200: accepted** | 403 `InvalidAccessKeyId` |
| PUT with a wrong `ChecksumSHA256` | **200: object stored** (HEAD 200) | 400 `BadDigest`, nothing stored (HEAD 404) |
| Second PUT with `If-None-Match: *` | 412 `PreconditionFailed` | 412 `PreconditionFailed` (same) |
| DELETE of a missing key | 204 | 204 (same) |
| HEAD of a missing bucket (signed) | 404 | 403 (the identity has no grant on other buckets) |
| Adapter `stat` with a wrong secret | no error | `StorageError` (generic text, no secret or endpoint) |

The same 39-test suite on Moto gives **8 failed, 31 passed**. The 8 failures are the anonymous
GET, LIST, PUT and DELETE checks, the wrong-secret and unknown-key checks, the adapter wrong-secret
check and the wrong-`ChecksumSHA256` check. Log: `.ci-logs/mvp-032f/compare-moto-run.log`.
Moto's listing, paging, size, conditional-create and delete behaviour matched SeaweedFS, and the
adapter's 16 original tests pass on both.

On the new contract suite the same code path gives **8 failures on Moto (31 passed)** and **0 on
SeaweedFS**. The 8 Moto failures are the anonymous, wrong-secret, unknown-key and
wrong-`ChecksumSHA256` checks. The adapter's own 16 tests in `tests/integration/test_s3_adapter.py`
pass on both servers without edits.

Other SeaweedFS facts that affect operators:

- **Volume slots.** With the default `-volume.max=0`, SeaweedFS sizes its volume count from free
  disk space. A 1 GiB tmpfs gives one slot, and the filer's metadata-log volume can take it before the
  bucket's first volume is created. Bucket writes then fail with `No writable volumes` until the
  next volume is available. The compose file sets `-volume.max=8` and a 4 GiB tmpfs to avoid this.
  Before the fix, the first no-auth negative run failed in exactly this way, and the auth-enabled
  runs passed only because the bucket's volume was created first. The same race can recur.
- **Startup warning.** The server logs `Failed to load IAM configuration: no signing key found for
  STS service` at start. Identity-file authentication is still enforced (the denial checks pass).
  STS is not used and is not configured.
- **Unauthenticated IAM gRPC.** The log warns that the filer IAM gRPC service is unauthenticated when
  no `jwt.filer_signing.key` is set. The port is not published, but any service on the internal
  compose network can reach it. This is a limit of this test server.
- **Healthcheck.** The healthcheck treats an unsigned `403` as healthy. With auth disabled the
  container becomes `unhealthy` (see the negative control).

## Negative control

With auth disabled, the same suite run gives 8 failed and 31 passed. The 8 failures are exactly the
anonymous and wrong-secret access tests (`tests/s3_provider/test_access_control.py`). The
healthcheck reports `unhealthy` because it expects the `403`. Logs: `.ci-logs/mvp-032f/negative-control-auth-disabled.log`
and `.ci-logs/mvp-032f/negative-health.txt`.

## Limits

- **Container test server, not a provider.** The result says nothing about any production or
  pilot S3 service.
- **Test credentials only.** The identity and secret are test-only values in `infra/seaweedfs/s3.json`
  and in `compose.test.yaml`. No IAM policy is validated beyond the bucket-scoped actions in that file.
- **tmpfs storage.** Data lives in memory and is lost when the container stops. There is no durability
  or backup behaviour to test.
- **No TLS.** The endpoint is plain HTTP on the internal network.
- **Not tested:** versioning, object retention or lock, lifecycle rules, encryption at rest (SSE-S3
  is not configured, the server warns about its KEK), IAM policy evaluation, multi-node
  replication, throughput, cost, and objects above 25 MiB.

### Real pilot-provider smoke: DEFERRED

The project owner has deferred the real-provider smoke. When it is run, it must additionally verify:

1. IAM least privilege: a policy that grants only the adapter's actions on the one bucket, with a
   deny-by-default check.
2. Encryption at rest: the provider's setting, key ownership and rotation.
3. TLS: certificate validation from the API and worker, and rejection of plain HTTP.
4. Durability, backup and restore of originals, including a restore drill.
5. Retention and object lock, and whether deletes behave as the adapter expects.
6. Endpoint quirks: addressing style, region handling, support for `IfNoneMatch` and
   `ChecksumSHA256`, and the error codes returned for denial, missing bucket and bad digest.
7. Public-access blocking, bucket policy and logging/audit settings.
8. Cost, request and egress limits, and throttling behaviour under the adapter's retry settings.
