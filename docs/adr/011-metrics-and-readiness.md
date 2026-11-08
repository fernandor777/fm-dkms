# ADR 011: Metrics, readiness, keyword-only mode and audit policy

Status: accepted (MVP-028). Date: 2026-11-08.

## Context

MVP-028 makes failures observable and changes traceable without leaking document text. It adds
audit rows for mutations, reads, downloads, searches and rejections, structured logs, an in-process
metrics registry, a liveness probe that depends on nothing, and a readiness probe that checks the
database, object storage and the configured model artifacts. Semantic search can be turned off
explicitly. The endpoint matrix (plan section 7.1) is frozen: no new route exists for metrics.

## Decision

### 1. Metrics registry (028a, `src/dkms/telemetry/metrics.py`)

- In-process registry with no new dependency: counters, gauges and histograms.
- Every metric declares its label names and a closed set of allowed values. The label guard rejects
  unknown label names, identifier-like names (tenant, user, document, version, job, request) and
  values outside the declared set. Cardinality is the product of the declared value sets.
- Metrics: `dkms_jobs{state=queued|dead}` (gauge, sampled from the database), `dkms_lease_lost_total`,
  `dkms_pipeline_duration_seconds{outcome=success|failure|lease_lost}`,
  `dkms_upload_failures_total{reason=validation|storage|conflict|internal}`,
  `dkms_search_failures_total{reason=embedding_unavailable|invalid|internal}`,
  `dkms_search_latency_seconds{mode=keyword|semantic|hybrid}`, `dkms_audit_write_failures_total`.
- **Exposition format: deferred.** No Prometheus text or JSON endpoint exists, and
  `python -m dkms.cli metrics` is not implemented. The only emission today is the worker's periodic
  `metrics_snapshot` structured log line (`application/job_gauges.py`, which carries the job gauges
  and the flat registry snapshot). The API process logs no snapshot line. A later ADR chooses the
  exposition format and the CLI, and must keep the label rules above.

### 2. Readiness (028c, `src/dkms/api/v1/health.py`)

- `GET /health/live` is unchanged: 200 `{"status":"ok"}`, no dependency.
- `GET /health/ready` is unauthenticated and outside `/v1`. Three checks run concurrently, each bounded
  by `DKMS_READINESS_TIMEOUT_SECONDS` (default 2.0, at most 30):
  - `db`: `SELECT 1` through the container's shared engine, in one short transaction.
  - `storage`: `ObjectStore.ping()`, a bucket HEAD with the adapter's connect and read timeouts. Any
    failure, including a missing bucket or denied access, is `StorageUnavailable`.
  - `models`: presence and size of the pinned embedding files listed in the manifest. This check
    **does not hash** files and **does not load or download** anything. Hashing the BGE-M3 weights
    (about 2 GB) cannot finish inside a two-second probe. Full SHA-256 verification remains in
    `require_verified` at model load and in the model CLI.
- Vocabulary (fixed): `ok | timeout | unavailable | missing | disabled`.
  - `missing`: a manifest file or the manifest itself is absent.
  - `unavailable`: a database or storage failure, an invalid manifest, a pinned identity mismatch or a size mismatch.
  - `disabled`: `models` only, when `DKMS_SEARCH_SEMANTIC_ENABLED=false` or `DKMS_EMBEDDING_BACKEND=fake`.
    `db` and `storage` are never `disabled`.
- Responses: 200 with `{"status":"ok","checks":{"db":…,"storage":…,"models":…}}` when every check is
  `ok` or `disabled`; otherwise 503 with `{"status":"unavailable", …}`.
- Bodies never carry exception text, DSNs, endpoints, bucket names, object keys or paths. Logs carry
  the exception class name only.
- A probe thread cannot be cancelled. `ReadinessGate` allows one abandoned probe per check: while it
  still runs, later calls report `timeout` without starting another thread.
- Services that are not configured report `db` and `storage` as `unavailable`.

### 3. Keyword-only mode (028c)

- `DKMS_SEARCH_SEMANTIC_ENABLED` (default `true`). When `false`, `build_query_embedder` returns no
  provider without reading the model configuration or loading weights. The search service then raises
  `EmbeddingUnavailable`, which the route maps to 503 `EMBEDDING_UNAVAILABLE` for `semantic` and
  `hybrid`. There is no silent fallback to keyword results.
- Keyword search is unchanged. Readiness reports `models: disabled` and stays 200 when the database and storage are healthy.
- The worker is not changed by this flag. Indexing still builds its embedder from the configured
  backend, so the model artifacts remain needed on the worker. Keyword-only mode is an API switch.
- Production default stays `true`.

### 4. Audit key and query hash (028b2, `src/dkms/domain/audit.py`)

- `DKMS_AUDIT_HASH_KEY` is a secret of at least 32 bytes. It is required when `DKMS_ENVIRONMENT=production`
  and optional elsewhere. Without it, `SEARCH_EXECUTED` rows carry no `query_hash`, and the service logs
  one warning.
- Query hash definition: normalise the query (NFKC, whitespace collapsed and trimmed, casefolded), then
  `hex(HMAC-SHA256(subkey, normalised_query))` where `subkey = HMAC-SHA256(key, "dkms-audit-query-v1|" || tenant_id)`.
  Digests are 64 hex characters. The same query under two tenants gives different digests. The digest
  cannot be recomputed without the key.
- Rotating the key breaks equality with earlier hashes. Rotation is an explicit operational event.

### 5. Audit policy

| Path | Transaction | Audit failure |
|---|---|---|
| Mutations (document, version, collection, reindex, publication, job dead) | Same transaction as the change | The mutation aborts. Nothing is partially written. |
| Metadata reads and listings | Short separate transaction | Logged as `audit_write_failed` with the error class, counted in `dkms_audit_write_failures_total`. The response is unchanged. |
| Search (`SEARCH_EXECUTED`) | Short separate transaction | Same as reads. |
| Denials (`ACCESS_DENIED`) and upload rejections (`UPLOAD_REJECTED`) | Short separate transaction | Same as reads. Denial rows carry no foreign identifiers. |
| Download success (`VERSION_DOWNLOADED`) | Short separate transaction, before any byte is sent | **Fails closed**: the handle is closed and nothing is streamed. This is the MVP-014 contract, kept unchanged. |
| Download failure (`DOWNLOAD_FAILED`) | Short separate transaction | Logged and counted. Never raises. |

Missing identity (no `X-User-Id` or `X-Tenant-Id`) writes no audit row and invents no tenant. It logs
a WARNING `identity rejected` with the reason and the request ID; header values are never logged.

### 6. Logging

- JSON structured logs (`telemetry/logging.py`) with a redacting filter. Keys named like secrets, cookies,
  bodies, query or SQL are dropped, and long values are truncated.
- Key rules: exact denylist names plus any normalised key containing `password`, `secret`, `token`,
  `api_key`, `access_key`, `private_key`, `credential`, `authorization`, `cookie`, `dsn`, `database_url`
  or similar. Content names (`filename`, `title`, `object_key`, `s3_key`, `content`, `text`, `body`,
  `query`) are dropped, not truncated.
- Value rules, applied to every string after `%`-formatting and before the 256-character cut:
  URL credentials become `scheme://[REDACTED]@host`; `Bearer`/`Basic` tokens and `Authorization`
  values become `[REDACTED]`; `password=`/`secret=`-style pairs keep the key and redact the value;
  hex runs of 32+ and base64-like runs of 40+ become `[REDACTED_TOKEN]`. Exceptions and other objects
  are logged as their type name only, and lists are capped at 20 items.
- Never logged: raw document text, bodies, headers, secrets, raw SQL bind values, query text.

## Consequences

- Operators get readiness and a log-based metrics snapshot. They do not get a scrape endpoint yet.
- Keyword-only deployments keep search working and make the semantic outage explicit in readiness and
  in the search API.
- A slow object store or database turns readiness to 503 within the timeout. It never blocks liveness.
- Full artifact hashing is not part of readiness. Operators run the model verification command after
  installing or changing artifacts.

## Not proved here

- Real BGE-M3 readiness with the weights on disk (MVP-031). Readiness here is proved with the repository's
  own model directory listing and with the disabled mode.
- Metric exposition, the `metrics` CLI and their cardinality beyond the registry unit tests.
