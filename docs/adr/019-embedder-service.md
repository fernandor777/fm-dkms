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
- Queries go ahead of document batches inside one replica. Separate query and document URLs
  (`DKMS_EMBEDDING_SERVICE_DOCUMENT_URL`) allow separate pools.
- The in-process `bge_m3` client backend stays the default setting and is used by the ML tests and
  evaluation. `compose.yaml` uses `http`, under profile `ml`; plain `make infra-up` runs keyword-only
  (`DKMS_SEARCH_SEMANTIC_ENABLED=false`).

## Switching models

The service is the easy part. A different model also needs:

- A backend registered in `dkms.embedder.backends`, with its own artifact pinning.
- `DKMS_EMBEDDING_MODEL_ID` and `DKMS_EMBEDDING_MODEL_REVISION` on the clients.
- `seed-profile` and the pipeline fingerprint (`application/pipeline.py`), which now use the BGE-M3
  identity and preprocessing hash, and a new active profile per tenant.
- 1024 dimensions, or a migration of the vector column.
- The chunker's tokenizer, which is BGE-M3's and runs in the worker.
- A full reindex and an evaluation run.

An external API backend also sends document text outside the deployment. That needs a data-protection
decision, its own ADR, secrets handling, rate limits and a way to pin the remote model version.

## Consequences

- Semantic search works on the dev stack after `make build-ml`, `make models-fetch` and
  `make infra-up-ml`.
- One more service and an internal network hop. If it is down, `semantic` and `hybrid` answer 503
  and indexing jobs retry.
- Replicas are stateless (`--scale embedder=N`), each holding its own copy of the model. Compose only
  spreads requests by name resolution; real load balancing is the platform's.
- Traffic between the services carries document text without TLS, as the rest of the dev stack does
  (DKMS-018).
- The worker image still has the `ml` extra, for parsing and the tokenizer.
- The supply-chain reports (`scripts/supply_chain.sh`) do not cover the `embedder` image yet. Its
  Python packages are the worker's.
