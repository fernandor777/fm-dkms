# ADR 019: The embedding model runs in its own service

Status: accepted (user-approved plan). Date: 2026-12-23.

## Context

The API image has no `ml` extra and `compose.yaml` mounts no models for it, so `semantic` and `hybrid`
search answered 503 on the dev stack while the worker indexed vectors normally. Loading the model in
the API as well would hold a second copy of it and tie its scaling to the API. No test ran a
semantic search through the shipped images.

## Decision

- A new internal service, `dkms.embedder` (image target `embedder`), loads the model. The API and
  the worker call it over HTTP through the existing `EmbeddingProvider` port
  (`DKMS_EMBEDDING_BACKEND=http`). The wire contract is in `docs/contracts.md`.
- It runs the existing BGE-M3 provider: same weights, hash verification and preprocessing.
- What it runs is chosen by `DKMS_EMBEDDER_BACKEND` from a registry
  (`dkms.embedder.backends.BACKENDS`). Only `bge_m3` and `fake` exist. The service checks the output of
  every backend (count, 1024 dimensions, finite, unit norm).
- Every response carries the model identity. Clients refuse another model id or revision, or wrong
  dimensions, and refuse a response whose identity changed since the last one. The tenant profile
  check is unchanged.
- A shared bearer token, required in production. No published port.
- Each replica runs one model call at a time and gives a waiting query the next turn; a waiting
  document batch goes first after 8 queries in a row. A query can still wait for the batch already running. Separate query and document URLs
  (`DKMS_EMBEDDING_SERVICE_DOCUMENT_URL`) allow separate pools.
- The in-process `bge_m3` client backend stays the default setting and is used by the ML tests and
  evaluation. `compose.yaml` uses `http`, under profile `ml`; plain `make infra-up` runs keyword-only
  (`DKMS_SEARCH_SEMANTIC_ENABLED=false`).

## Failure behaviour (added after review)

- **Readiness.** The API reports the embedder under `models` but stays ready without it, so that an
  embedder outage does not take reads, uploads and keyword search out of rotation. This changes ADR
  011's rule for this one check.
- **Worker.** It retries a batch for about two minutes, and claims no job while the service is down.
  It logs the reason once when it stops claiming (again if the reason changes) and once when it
  resumes. A rejected token or another model at startup makes it exit at once.
- **Load failure.** The service exits non-zero.
- **Fake backend.** It declares the real model's identity, so every response names the backend and
  clients refuse `fake` outside `DKMS_ENVIRONMENT=test`.

## Document batch size

A query waits for the model call already running, so the service gives the model one chunk at a time
(`DKMS_EMBEDDER_DOCUMENT_BATCH_SIZE`, default 1). Measured in the image on an 8-core host with 4
torch threads, three indexing clients, 60 s per case, one run each:

| Batch | Query wait, median / max | Chunks/s, ~500-token chunks | Chunks/s, uneven chunks |
|---|---|---|---|
| 1 | 0.6 s / 1.2 s | 0.84 | 1.37 |
| 2 | 1.1 to 1.4 s / 2.2 s | 0.79 | 1.03 |
| 4 | 2.9 s / 3.5 s | 0.99 | 1.00 |

Throughput figures are coarse. A GPU or a remote backend would likely favour a larger value.

## Switching models

The service is the easy part. A different model also needs:

- A backend registered in `dkms.embedder.backends`, with its own artifact pinning.
- `DKMS_EMBEDDING_MODEL_ID` and `DKMS_EMBEDDING_MODEL_REVISION` on the clients.
- `seed-profile` and the pipeline fingerprint (`application/pipeline.py`), which now use the BGE-M3
  identity and preprocessing hash, and a new active profile per tenant.
- 1024 dimensions, or a migration of the vector column.
- The chunker's tokenizer, which is BGE-M3's and runs in the worker.
- A full reindex and an evaluation run.

A remote backend also needs rate-limit handling, their own batch size, its own yield
rule and a readiness that reflects later failures. An external API backend also sends document text outside the deployment. That needs a data-protection
decision, its own ADR, secrets handling, rate limits and a way to pin the remote model version.

## Consequences

- Semantic search works on the dev stack after `make build-ml`, `make models-fetch` and
  `make infra-up-ml`.
- One more service and an internal network hop. If it is down, `semantic` and `hybrid` answer 503
  and indexing jobs retry.
- Replicas are stateless (`--scale embedder=N`), each holding its own copy of the model. Compose only
  spreads requests by name resolution; real load balancing is the platform's.
- Traffic between the services carries document text without TLS, as the rest of the dev stack does
  (DKMS-019; deferred to a later sprint).
- The worker image still has the `ml` extra, for parsing and the tokenizer.
- The supply-chain reports cover the `embedder` image. Its packages are a subset of the worker's;
  `docs/supply-chain/triage.md` records the difference in exposure.
