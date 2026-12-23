# Progress ledger

Setup checkpoint (plan section 11.2)
- Claude Code CLI: 2.1.318
- Driver: Sonnet 5.5 (claude-sonnet-5-5)
- Workers: Agent tool with model=haiku (Haiku 5.5), effort=medium, requested explicitly by the user.
  Note: the harness agent tool exposes only the alias `haiku`; exact ID mapping is not verifiable from inside the session.
- Host observations: Docker server 28.3.3 present; Python 3.12.3 (plan pins 3.12.14); `uv` NOT installed (MVP-001/002 must address).

Issue: MVP-001
Status: ACCEPTED
Driver: Sonnet 5.5 (claude-sonnet-5-5)
Worker: Agent-tool alias `haiku` (Haiku 5.5), effort medium
CLI: Claude Code 2.1.318
Files: scripts/preflight.sh, docs/environment.md
Contracts changed: none
Validation: `bash scripts/preflight.sh` exit 0 (0 required failures, 4 warnings: RAM 15 GiB <16, no cgroup limit file, host tesseract lacks spa, PyPI 5s probe flaky); docker-hidden PATH and bad DOCKER_HOST runs exit 1 (driver re-ran after review fixes).
Not run / blockers: none. uv 0.13.7 and Python 3.12.14 were installed by the driver (uv in ~/.local/uv-venv, symlinked to ~/.local/bin).
Next: MVP-002

Issue: MVP-002
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: pyproject.toml, uv.lock, .python-version, .gitignore, src/dkms/__init__.py, docs/adr/001-runtime-lock.md
Contracts changed: none (sdist include list added in pyproject; CPU-torch switch only proposed in ADR, PyPI baseline kept)
Validation: driver re-ran `uv lock --check` exit 0 (189 packages, 890 hashes). Worker: frozen sync, base import check, `python -m build`, ml --dry-run all exit 0; no resolver warnings.
Not run / blockers: ML runtime import/inference not proven (MVP-020/031). PyPI torch pulls ~2.45 GB CUDA wheels; CPU wheel 2.15.0+cpu (209 MB) exists on the PyTorch CPU index; decide in MVP-004/020.
Next: MVP-003

Issue: MVP-003
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: src/dkms/{config,main}.py, src/dkms/api/*, src/dkms/adapters/db/session.py, Makefile, .env.example, tests/{conftest.py,unit/*,contract/*}
Contracts changed: extra ErrorCodes VALIDATION_ERROR, UNAUTHENTICATED, NOT_FOUND, HTTP_ERROR, INTERNAL_ERROR (beyond section 7.3 list) accepted by driver.
Validation: driver re-ran `make check` exit 0 and `make test-unit` 31 passed. Placeholder make targets exit nonzero.
Driver fix: worker's `ruff format .` had reformatted the plan/design markdown; reverted, Makefile now restricts ruff to `src tests`.
Not run / blockers: none. Readiness arrives in MVP-028.
Next: MVP-004 (split a: images/lock, b: compose harness)

Issue: MVP-004a (images/harness for base, api, s3dev, test; parent MVP-004 NOT yet accepted until 004b)
Status: ACCEPTED (subtask)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: Dockerfile, .dockerignore, compose.yaml, compose.test.yaml, scripts/{ci.sh,lock_images.py}, infra/{storage_init.py,images.lock.json}, tests/integration/*, Makefile, docs/environment.md
Validation: driver re-ran `make test-integration` exit 0 (6 passed, teardown 0), `git diff --exit-code uv.lock` 0. Worker: all four targets build; PG 16.15 (latest 16.x per postgresql.org 2026-11-05), pgvector 0.8.7; two concurrent test projects isolated; dev volume survives.
Not run / blockers: worker/test-ml targets, Tesseract eng+spa, OCR apt snapshot pins, CPU-vs-CUDA torch decision (004b). S3 emulator non-durable.
Next: MVP-004b

Issue: MVP-004 (parent) via 004a + 004b
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Contracts changed: ADR 002 - CPU-only torch 2.15.0+cpu and torchvision 0.29.2+cpu from the PyTorch CPU index (explicit index, linux marker); lock 189 -> 172 packages, no nvidia/triton.
Files (004b): Dockerfile (ocr/worker/test-ml targets), compose*.yaml (ml profile), Makefile (build-ml, test-ml-smoke), pyproject.toml, uv.lock, infra/images.lock.json, docs/adr/002-cpu-torch.md, docs/environment.md
Validation: driver re-ran `uv lock --check`, `make test-ml-smoke` (offline imports, tesseract eng/spa/osd, CPU torch, OCR keywords), `make check`, `make test-unit`. Worker: build-ml, test-integration exit 0.
Not run / blockers: real model weights (MVP-020); OCR accent fidelity (n-tilde, a-acute misread with a test font) to be measured on a real corpus in MVP-018/031. Docling layout/table artifacts still unpinned (MVP-020).
Next: MVP-005

Issue: MVP-005
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: src/dkms/{domain,ports,api/schemas}/*, tests/{factories.py,conftest.py,contract/*}, docs/contracts.md
Contracts changed: none vs plan; 10 recorded interpretations in docs/contracts.md. Driver decisions: job `step` stays nullable free text (plan: TEXT) with documented values chosen in MVP-016/021; explicit null search collection_ids treated as omitted.
Validation: driver re-ran `make check` exit 0, `make test-unit` 147 passed.
Next: MVP-006

Issue: MVP-006
Status: ACCEPTED (direct driver SQL review: all 413 lines read; fix packet applied)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: alembic.ini, migrations/*, scripts/migration_checksums.py, infra/postgres-init/01-roles.sql, src/dkms/adapters/db/models/*, tests/integration/*, compose*.yaml, Makefile, Dockerfile, scripts/ci.sh, docs/adr/003-migrations.md
Driver review fixes: DB metadata backstop 32 KiB (app enforces 16 KiB); upload_operations document_id/version_id immutable; missing dkms_runtime role fails hard; api compose uses dkms_runtime DSN; `make migrate` rebuilds the image.
Validation: driver re-ran `make check` 0 and `make test-integration` 0 (84 passed, no leftover containers).
Not run / blockers: missing-role case verified manually only (.ci-logs, not committed); `alembic check` not run; 0003 owns active-generation FK/trigger. Revision is forward-only.
Next: MVP-007

Issue: MVP-007
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: migrations/{sql,versions}/0002_collections.*, checksums.json, models/collections.py, tests/integration/test_migration_0002.py, ADR 003 section
Validation: driver re-ran `make check` 0, `make test-integration` 0 (147 passed). Worker: 0001->0002 on populated DB, dev `make migrate`, 2 integration runs.
Decisions: archived collections still accept memberships at DB level (API issue 015 returns COLLECTION_ARCHIVED 409); no TRUNCATE guard on memberships (PG refuses via FK; runtime lacks privilege).
Next: MVP-008

Issue: MVP-008
Status: ACCEPTED (direct driver SQL review: all 881 lines of 0003 read)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: migrations/{sql,versions}/0003_index_pipeline.*, checksums.json, models/{indexing,jobs}.py, src/dkms/cli/*, tests/integration/test_migration_0003.py, tests/unit/test_cli_profiles.py, Makefile (seed-profiles), ADR 003 section
Driver decisions: four 0001 tests rewritten to publish a READY generation first (new 5.2 rules); extra embedding-profile==generation-profile insert trigger accepted; PREPROCESSING_SPEC (NFC, CLS pooling, L2 norm, max_length 512) accepted; extraction BUILDING->READY allowed while generation READY (publication order independent).
Validation: driver re-ran make check 0 and make test-integration 0 (202 passed); worker ran twice, plus populated 0002->0003, dev make migrate.
App-level (not DB) checks left to MVP-022: chunk_count vs actual rows, embedding hash vs chunk hash, claim_generation vs job fence.
Next: MVP-009

Issue: MVP-009
Status: ACCEPTED (direct driver review of scope.py and trusted_headers.py)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: domain/{identity,authorization}.py, adapters/identity/trusted_headers.py, adapters/db/scope.py, api/dependencies.py, tests/{unit,security}/*, docs/contracts.md
Decisions: tenant is always the outer AND term (asserted on compiled SQL); duplicate roles header -> 401; whole `system:` user namespace reserved; get-by-id does not filter ARCHIVED (list does); SQL==pure-policy parity test over 5 identities; dkms.domain.authorization added to import-isolation test by driver.
Validation: driver re-ran make check 0, test-unit pass, test-integration 0.
Not run: gateway header-spoof test (MVP-032).
Next: MVP-010

Issue: MVP-010
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: adapters/storage/{s3,keys,errors}.py, ports/object_store.py (typed errors), tests/{unit,integration}, docs/contracts.md
Facts: moto 5.2.5 enforces If-None-Match:* (412) but does not validate ChecksumSHA256, so the adapter verifies size/SHA before any network call; keys = originals/<sha256(tenant)>/<doc>/<ver>.
Validation: driver re-ran make check 0 and make test-integration 0 (257 passed).
Open: real provider must honour If-None-Match (MVP-032 smoke); iter_objects aborts on objects lacking DKMS metadata (MVP-029 may need skip-and-log); boto3 untyped imports use per-import ignores.
Next: MVP-011

Issue: MVP-011
Status: ACCEPTED (pending review fixes below if any)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: src/dkms/api/upload/*, config.py (upload_multipart_overhead_bytes), main.py (BodyLimitMiddleware on upload routes), tests/unit/test_upload_*, tests/fixtures/uploads/builders.py, docs/contracts.md
Validation: driver re-ran make check 0, make test-unit 532 passed.
Deferred to worker (post-202): PDF page count/encryption in object streams, real decompressed DOCX sizes, DOCX XML well-formedness.
Next: MVP-012

Issue: MVP-012a (service layer; parent MVP-012 accepted after 012b route)
Status: ACCEPTED (subtask; direct driver review of document_service.py)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: application/{document_service,pipeline,unit_of_work}.py, adapters/db/repositories/*, api/errors.py (+STORAGE_UNAVAILABLE 503, recorded contract addition), ADR 004, tests
Protocol: precheck collections (no rows on failure) -> reserve (ON CONFLICT DO NOTHING + FOR UPDATE; updated_at is the fencing token) -> put object with no connection checked out -> optional lease refresh -> single final tx (operation lock, collections ORDER BY id FOR UPDATE, doc/version/pointer/refs/memberships/job/audit, COMMITTED + stored 202 body).
Deviations accepted: service raises UploadError (mapped to ProblemError in 012b); row_revision is 2 after creation; committed replay skips collection pre-check.
Validation: driver re-ran make check 0, make test-integration 0.
Next: MVP-012b

Issue: MVP-012 (012a + 012b)
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files (012b): api/v1/documents.py, api/services.py (lazy container), api/errors.py (UploadError handler), main.py (create_app(settings, *, services)), docs/api.md, tests
Validation: driver re-ran make check 0, test-unit 643, test-integration 0 (316 passed incl. 28 route tests: replay, 409 key reuse, concurrent same-key, storage 503 then retry, lost response, mid-upload disconnect, tenant isolation, temp cleanup).
Notes: unconfigured services -> 500 INTERNAL_ERROR (no generic 503 code); client disconnect -> 499.
Next: MVP-013

Issue: MVP-013
Status: ACCEPTED (direct driver review of version_service.py transaction sequence)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: application/{upload_protocol,version_service}.py (shared reserve/put/fence/replay/release protocol; document_service refactored onto it), api/v1/versions.py, api/services.py (single shared engine), repositories/documents.py (additive), ADR 005, docs, tests
Lock order: operation FOR UPDATE -> document FOR UPDATE (write predicate, ACTIVE) -> expected-pointer check (VERSION_CONFLICT) -> max+1 -> insert version -> pointer + row_revision -> job -> audit -> COMMITTED. search_version_id never touched.
Driver fix: parallel-append test counted the v1 upload's own PENDING job; assertion now counts jobs for versions after v1.
Validation: driver ran make check 0, test-unit 669, test-integration x2 exit 0 (373 passed).
Next: review fixes then MVP-014

Issue: MVP-014
Status: ACCEPTED (direct driver review of repositories/reads.py SQL)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: application/read_service.py, repositories/reads.py, api/v1/reads.py, schemas additions, ADR 006, docs/api.md, tests
Behavior: all reads authorized in SQL via scope predicates; download verifies HEAD size+SHA before headers, SHA at end, audits VERSION_DOWNLOADED / ACCESS_DENIED / DOWNLOAD_FAILED; archived docs hidden from list, readable by id; no totals.
Driver fix: MVP-013 unit test now expects GET and POST on /versions.
Validation: driver re-ran make check 0, test-unit 744, test-integration exit 0.
Open: no integration-level client-disconnect test for downloads (unit-level only).
Next: MVP-015

Issue: MVP-015
Status: ACCEPTED (direct driver review of collection_service.py lock sequences)
Driver: Sonnet 5.5; Worker: alias `haiku` (Haiku 5.5), effort medium; CLI 2.1.318
Files: application/collection_service.py, repositories/collections.py (CollectionLifecycleRepository), api/v1/collections.py, schemas/collections.py (additive), api/services.py, ADR 007, docs, tests (35 integration + 42 unit)
Lock order: collection row FOR UPDATE -> document FOR SHARE (write predicate) -> ON CONFLICT DO NOTHING; archive/PATCH take the same collection lock, so attach-vs-archive serializes and never adds after archive.
Precedence: PATCH 404 > If-Match 412 > ARCHIVED 409 > context 422; attach: 404 collection > 409 archived > 404 document.
Validation: driver re-ran make check 0, test-unit, test-integration exit 0.
Open (for user review): archived document attach returns 404 DOCUMENT_NOT_FOUND (no DOCUMENT_ARCHIVED code in plan); CollectionHooks test seam in production code; collections.py route imports private _document_view from reads.py.
Issue: Post-MVP-015 review fixes (not a backlog issue)
Status: ACCEPTED (fixes committed by driver after MVP-015 review)
Driver: Sonnet 5.5 (commit trailers); Worker: not recorded in this ledger
Commit: a50008f fix(upload) release refreshed reservation token on failure; 5e3e35d fix(download) open object stream before response headers; f32bd83 fix(upload) reject PDFs lacking minimal structure; 02d243a docs(env) host API runs as dkms_runtime, migrator DSN is shell-only; b41dcf3 fix(db) serialize search-pointer and active-generation checks
Files: src/dkms/application/upload_protocol.py, src/dkms/api/v1/reads.py, src/dkms/application/read_service.py, src/dkms/api/upload/validation.py, .env.example, README.md, docs/environment.md, docs/adr/003-migrations.md, docs/adr/004-upload-acceptance.md, docs/contracts.md, migrations/{sql,versions}/0004_publication_lock.*, migrations/checksums.json, tests (upload, download, PDF validation, migration 0004)
Contracts changed: ADR 004 amendment (minimal PDF structure: final %%EOF, in-range startxref, /Root, trailer or xref-stream marker; docs/contracts.md PDF row updated). ADR 003 "Revision 0004" (publication pointer lock). Migration 0004_publication_lock adds a pg_advisory_xact_lock on hashtextextended('dkms_pub:'||tenant||':'||version) in the three 0003 publication trigger functions. This is an unplanned schema revision: plan section 4.2 lists only 0001-0003. MVP-022 publication locking must account for it.
Validation: driver re-ran unit 809 passed, integration 444 passed (run twice), `make check` green. The search-pointer / active-generation skew was reproduced on 0003 by a forced-interleaving test, not by the natural commit-time race.
Not run / blockers: none recorded.
Next: MVP-016

Issue: MVP-016 Implement leased worker queue and retry lifecycle (016a, 016b, 016c)
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agents following dkms-implementer.md)
Commit: eac02c1 feat(MVP-016a); 175789e feat(MVP-016b); 2df4863 feat(MVP-016c)
Dependencies: MVP-008, MVP-009
Files: src/dkms/application/job_queue.py, src/dkms/adapters/db/repositories/jobs.py, src/dkms/worker/{__init__,__main__,handlers,scheduler,main}.py, tests/unit/test_job_queue_logic.py, test_worker_scheduler.py, test_worker_main.py, tests/integration/test_job_queue.py, test_worker_shell.py, docs/contracts.md
Contracts changed: docs/contracts.md "Worker job queue": JobQueue transaction ownership (plan 6 exception), DB-clock fence, job/version status mapping, LEASE_EXPIRED reaper, worker shell. Job `step` stays opaque (MVP-021 defines it). Refinement of the issue text: claim, retry and failure change version index_status/error_code only while no READY generation is active, so a failed reindex never alters a published version.
Validation: driver re-ran unit 857 passed and make check green after each subtask; agent runs of make test-integration: 460 (016a), 470 (016b), 474 (016c) passed, 0 failed. Concurrency covered with real Postgres barriers (no sleeps); simulated SIGTERM process tests (idle exit 0 under 5 s; in-flight job abandoned with lease left LEASED).
Acceptance: two workers never share a valid lease; expired lease reclaimed with higher claim_generation; stale heartbeat False and stale fail raises LeaseLost; retries obey the cap; expired jobs at max attempts are terminalized; no idle-in-transaction backend during the handler; idle worker exits promptly.
Not run / blockers: no real parser (MVP-018/021); compose worker service is still a placeholder (wiring in MVP-021); make verify not run. Known limit: a handler that ignores should_stop after a lost lease is abandoned but its thread keeps running while the loop continues (MVP-018's child-process kill closes this).
Next: MVP-017

Issue: MVP-017 Parse UTF-8 text and Markdown into canonical artifacts
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: see git log (feat(MVP-017))
Dependencies: MVP-005, MVP-011
Files: src/dkms/adapters/parsing/{__init__,text,artifact}.py, tests/unit/test_text_parser.py, test_text_artifact.py, tests/fixtures/parsing/*, docs/contracts.md
Contracts changed: docs/contracts.md "Canonical text artifacts (MVP-017)": artifact schema_version 1, heading-path rule (heading blocks include their own title), offsets are half-open code-point indices after NFC and LF normalization, typed ParseError codes (INVALID_UTF8, NUL_BYTE, CONTROL_CHARACTER, EMPTY_TEXT, TEXT_TOO_LARGE, UNSUPPORTED_MIME_TYPE).
Validation: driver re-ran unit 957 passed and make check green; driver spot-checked CRLF, NFC-shortening offsets, fenced code, setext and error codes. No integration tests needed (no DB).
Acceptance: deterministic output, accents preserved, headings nested, no invented pages, invalid UTF-8 typed error, block offsets match canonical text.
Not run / blockers: not wired into the worker (MVP-021). The control-character pattern is copied from api/upload/validation.py (a test asserts equality) because that module imports the HTTP layer.
Next: MVP-020 (pulled ahead of 018/019 by user decision: models manifest and BGE-M3 provider, needs one network prefetch)

Issue: MVP-020 Prefetch model artifacts and implement BGE-M3 provider (020a, 020b; pulled ahead of 018/019 by user decision)
Status: ACCEPTED for the BGE-M3 scope (the Docling artifact entries remain reserved for MVP-018)
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agents following dkms-implementer.md)
Commit: f7f5ddd feat(MVP-020a); see git log feat(MVP-020b)
Dependencies: MVP-002, MVP-004, MVP-005
Files: models/manifest.json, src/dkms/model_artifacts/*, src/dkms/cli/artifacts.py, src/dkms/adapters/embeddings/bge_m3.py, src/dkms/ports/embeddings.py, src/dkms/domain/embedding_spec.py, src/dkms/config.py, compose.yaml, compose.test.yaml, tests/unit/test_embedding_*.py, tests/ml/test_bge_m3_real.py, docs/adr/008-bge-m3-weights.md, docs/contracts.md
Contracts changed: ADR 008 (the pinned BAAI/bge-m3 revision has no safetensors; verified pytorch_model.bin is loaded weights-only, offline; user decision). docs/contracts.md "Model artifacts" and "Embedding provider". New optional Settings: embedding_manifest_path, embedding_torch_threads, embedding_query_timeout_seconds. Compose mounts ./models read-only at /models for the ml services.
Validation: driver re-ran unit 1045 passed, make check green, and the real-model ml tests in the test-ml image with network none: 6 passed (agent run: load 7.9 s offline, ru_maxrss about 966 MiB after load and about 2.1 GiB peak after the first embed, doc batch of 3 in 0.31 s, query 0.155 s, cos(es,en) 0.91 vs 0.44-0.46 unrelated). Hashes cross-checked against Hugging Face LFS sha256 for the 3 LFS files. make test-ml-smoke exit 0.
Acceptance: finite unit-norm 1024-dim vectors; same preprocessing on document and query paths; missing or corrupt artifacts raise ModelArtifactError and never download; profile mismatch raises; production rejects the fake backend (existing guard, now tested).
Not run / blockers: `make test-ml` is still the MVP-031 placeholder (the exact compose command was run instead); make test-integration was not re-run for 020b (Settings additions have defaults). Not wired into any pipeline or API yet (MVP-021/027/028). Docling artifacts not pinned (MVP-018). Redirect allowlist for the fetch is limited to hosts observed in a real fetch (huggingface.co, us.aws.cdn.hf.co); the 7 non-LFS manifest files have local-only hashes (the HF API gives no sha256 for them).
Next: MVP-018 (split 018a native PDF/DOCX parsing, 018b OCR, 018c subprocess isolation), then MVP-019

Issue: MVP-018 Add real PDF/DOCX parsing and bilingual OCR (018a native Docling, 018b Tesseract OCR, 018c isolated child process)
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agents following dkms-implementer.md)
Commit: 5134665 feat(MVP-018a); 732845a feat(MVP-018b); see git log feat(MVP-018c)
Dependencies: MVP-004, MVP-017 (and the pulled-forward MVP-020 manifest)
Files: src/dkms/adapters/parsing/{docling,tesseract,text,artifact}.py, src/dkms/worker/{subprocess_parser,parse_child,parsing_step}.py, src/dkms/model_artifacts/*, models/manifest.json, src/dkms/config.py, tests/unit/test_docling_*.py, test_subprocess_parser.py, test_parsing_step.py, tests/ml/test_docling_native.py, test_docling_ocr.py, test_subprocess_parser.py, tests/fixtures/documents/builders.py, docs/adr/009-docling-parsing.md, docs/contracts.md
Contracts changed: ADR 009 (Docling 2.147.0 with pinned local artifacts: docling-project/docling-layout-heron @ 8f39ad3c, docling-project/docling-models @ fc0f2d45 tableformer accurate, 384 MB; Tesseract 5.3.0 eng+spa with traineddata SHA-256 pinned in code). Manifest schema gained docling_sources. Artifact locator extended within schema_version 1 (page, bbox, origin, ocr). New ParseErrorCodes (ENCRYPTED_DOCUMENT, CORRUPT_DOCUMENT, TOO_MANY_PAGES, DOCX_LIMIT_EXCEEDED, NO_EXTRACTABLE_TEXT, OCR_UNAVAILABLE, PARSE_TIMEOUT, PARSE_RESOURCE_LIMIT, PARSE_CHILD_FAILED, ...). New Settings: parser_timeout_seconds=300, parser_memory_limit_mb=6144. Child environment is an allowlist (no DSNs, migration or S3 credentials).
Validation: driver re-ran unit 1200 passed, make check green, real ml tests in test-ml with network none: 37 passed (native PDF/DOCX, English and Spanish scans with accents recovered, blank scan -> NO_EXTRACTABLE_TEXT, timeout kills the process group with no leftover processes, memory cap -> PARSE_RESOURCE_LIMIT, encrypted/corrupt/zip-bomb codes). Agent runs: make test-integration 474 passed, make test-ml-smoke ok. Measurements: native PDF 9.6 s cold through the child, scanned 8.4 s, DOCX 4.4 s; RLIMIT_AS cap 6144 MiB OK, 4096 and lower fail (VmPeak about 4.8 GiB).
Acceptance: native PDF text, DOCX paragraphs and tables, scanned Spanish and English extract expected phrases with page and bbox provenance; encrypted/corrupt/oversized/timed-out fail predictably; no implicit artifact fetch (network none).
Not run / blockers / known limits: (1) infra/images.lock.json not regenerated (scripts/lock_images.py needs make infra-up; images were rebuilt); (2) Dockerfile worker stage sets DOCLING_ARTIFACTS_PATH=/models/docling, which does not match <DKMS_MODELS_DIR>/docling (unused, the adapter passes an explicit path); (3) scripts/smoke Spanish OCR probe uses Pillow's default font so accents render as boxes (smoke proves little about accents; real accent test is in tests/ml); (4) OCR is detected per page, so every block on a page that needed OCR carries ocr=true; no per-block OCR confidence (Docling gives none); (5) PARSE_CHILD_FAILED is retryable on every attempt (bounded by max_attempts); (6) if the worker is SIGKILLed the child is bounded only by RLIMIT_CPU; (7) OCR failure counting uses a logger handler, safe only because each parse runs in its own child; (8) licenses are repository tags only, no legal review; (9) not wired into the worker pipeline (MVP-021 must forward its handler's cancel() to ParsingStep.cancel()).
Next: MVP-019 (token-aware chunking; real BGE tokenizer files are already pinned in models/manifest.json)

Issue: MVP-019 Implement token-aware chunking with deterministic provenance
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: see git log feat(MVP-019)
Dependencies: MVP-017, MVP-018 (tokenizer files pinned by MVP-020a)
Files: src/dkms/adapters/indexing/{chunker,hf_tokenizer}.py, src/dkms/ports/tokenizer.py, src/dkms/domain/indexing.py, src/dkms/application/pipeline.py, src/dkms/model_artifacts/manifest.py, Dockerfile, .dockerignore, tests/unit/test_chunker.py, test_hf_tokenizer_adapter.py, test_pipeline_fingerprint.py, tests/ml/test_chunker_real_tokenizer.py, tests/fixtures/tokenizers.py, docs/adr/010-chunker.md, docs/contracts.md
Contracts changed: ADR 010 and docs/contracts.md "Chunking (MVP-019)": packing within a section including the "\n\n" separators, token windows with overlap, chunk locator {block_ordinals, bboxes?, ocr?, window?}, ChunkingError codes (NO_EXTRACTABLE_TEXT, TOO_MANY_CHUNKS, TOKEN_LIMIT_EXCEEDED, NO_PROGRESS, COVERAGE_VIOLATION, OFFSET_MISMATCH). The pipeline fingerprint now includes the chunker algorithm version, max/overlap tokens, special-token overhead and the tokenizer.json SHA-256 from models/manifest.json, so existing job fingerprints change (pre-release, no published data). API and test images now COPY models/manifest.json.
Validation: driver re-ran unit 1233 passed, make check green, make test-integration 474 passed (rebuilt api/test images with the manifest copy), and the 7 real-tokenizer ml tests in test-ml with network none: 7 passed (agent run: 44 ml tests total). token_count equals the real tokenizer's count with special tokens for every chunk; no chunk over 512; about 64 tokens overlap on a 10k-token Spanish text; emoji, combining marks and CJK offsets are character indices; Docling PDF fixture keeps pages.
Acceptance: same extraction ID and settings give identical IDs, hashes and offsets; a new extraction ID gives new IDs; no chunk exceeds the limit; long paragraphs progress; empty blocks skipped; changing chunker config changes the fingerprint.
Not run / blockers: not wired into the worker pipeline (MVP-021 must map ChunkingError to job failures, pass Settings.max_chunks, and give the worker image a manifest path); only tokenizer.json is verified at chunker load (not the 2 GB weights); a chunk may begin with a space when the tokenizer's first token covers whitespace (content still equals the canonical slice).
Next: MVP-021 (worker pipeline and private generation staging; needs the MVP-016 queue, 017/018 parsers, 019 chunker, 020 provider; first decide the job step vocabulary and wire ParsingStep.cancel())

Issue: Review fixes for MVP-016 to MVP-020 (Sonnet 5.5 code review of 3cdd2e4..81609af; fixes A to G)
Status: ACCEPTED (7 commits, one per fix)
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agents following dkms-implementer.md)
Commit: 03306d8 (A), 210cc59 (B), 514562d (C), d0450e1 (D), b823d52 (E), 66e9136 (F), b779b4c (G)
Dependencies: MVP-016 to MVP-020
Files: src/dkms/worker/{scheduler,main,handlers,subprocess_parser,parse_child}.py, src/dkms/config.py, src/dkms/application/pipeline.py, src/dkms/adapters/parsing/{docling,tesseract}.py, .env.example, docs/contracts.md, docs/adr/004, 010, tests/unit/*, tests/ml/test_docling_native.py
Contracts changed: worker exits after abandoning a job (cancel() is permanent for the process); child argv gains optional --parent-pid and arms PR_SET_PDEATHSIG; worker startup sweeps dkms-parse-* directories older than 1 hour; a heartbeat that keeps failing for lease_seconds counts as a lost lease; test seams honored only when DKMS_ENVIRONMENT=test; Settings defaults lease 300 s and max attempts 5 (plan 8.2; were 120 and 3); pipeline fingerprint schema 2 adds a parsers block (text parser version; Docling 2.147.0, OCR pins, artifact digests and caps through options_hash), computed from static pins; the Docling parser refuses to start if the installed release is not DOCLING_VERSION.
Fixes: (A, P2) after any abandon (deadline or lost lease) run_once sets stop so the worker stops claiming and exits; the sticky cancel flag no longer poisons later jobs and the abandoned handler thread never overlaps a new job. (B) a negative return code while cancel/should_stop was requested raises ParseInterrupted instead of the terminal PARSE_RESOURCE_LIMIT. (C) orphan child and leaked temp dirs after a worker SIGKILL. (D) local lease expiry on failing heartbeats. (E) test seams gated on environment=test. (F) config defaults per plan. (G) parser identity in the fingerprint: bumping Docling, the OCR pins or the text parser version now yields a new fingerprint.
Validation: driver re-ran unit and contract tests after each fix (1253 after C, 1265 after E, 1273 after G), make check green, and reverted the production change to confirm the new tests fail (A: lease-lost test; B: cancel race tests; C: real kernel parent-death test; D, E, G: revert checks by the agents). Agent runs of make test-integration after A, D, E, F and G: 474 passed each.
Acceptance: each finding from the review is fixed with a test that fails without the fix, except fix A test (a) (a regression guard: the deadline path already stops when the stop event is set; the lease-lost test (b) fails without the fix).
Not run / blockers: no ML tests were run for these fixes (tests/ml/test_docling_native.py::test_installed_docling_matches_the_fingerprint_version and the Docling constructor guard are unproven against the real image); the parent-death signal covers the parse child only, not its grandchildren (Tesseract), and is tied to the thread that spawned it; the stale-directory sweep covers only the system temp directory; the local lease check runs only when a heartbeat raises (up to one heartbeat interval late) and does not cover a heartbeat call that hangs; BgeM3 first-query load timeout (P3, bge_m3.py load/embed_query holds the load lock while hashing 2.27 GB, only ModelArtifactError mapped to EmbeddingUnavailable) is deferred to MVP-021 where model loading is wired into startup; unverified review suspicions left open: whether SentenceTransformer model_kwargs weights_only is honored by transformers 5.22.1 (only tests/ml/test_bge_m3_real.py can show), chunker token counts on raw text vs whitespace-normalized embedding text, page_start/page_end ordering in build_parsed_document, check_file follows symlinks.
Next: MVP-021 (worker pipeline and private generation staging)

Open items (carried forward)
- Deferred review item for MVP-021: BGE-M3 load at startup with a bounded wait; map every loader exception to EmbeddingUnavailable; do not rehash 2 GB on every failed call.
- MVP-015 (for user review): archived document attach returns 404 DOCUMENT_NOT_FOUND; no DOCUMENT_ARCHIVED code exists in the plan.
- MVP-015 (for user review): CollectionHooks test seam lives in production code.
- MVP-015 (for user review): collections.py route imports private _document_view from reads.py.
- Makefile:48 `infra-smoke` uses the dkms role for DKMS_TEST_DATABASE_URL. Left as is.

Issue: MVP-021a Generation staging repositories and fenced job step
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: feat(MVP-021a) (see git log)
Dependencies: MVP-016, MVP-019, MVP-020
Files: src/dkms/adapters/db/repositories/indexing.py, jobs.py, application/job_queue.py (set_step), domain/jobs.py (JobStep), adapters/storage/keys.py (derived_artifact_key), docs/contracts.md, tests (unit + 27 integration)
Contracts changed: docs/contracts.md "Generation staging (MVP-021a)"; JobStep vocabulary DOWNLOAD/PARSE/CHUNK/EMBED/STAGE/PUBLISH; no migration.
Validation: driver re-ran make check (0), make test-unit (1307 passed), make test-integration (exit 0).
Acceptance: every staging write fenced (LeaseLost on stale), one generation per claim, tsvectors in SQL from fixed language allowlist, vectors validated, composite-FK lineage enforced, mark_generation_failed fence-free but claim/BUILDING scoped.
Not run / blockers: no barrier-based concurrent staging test (sequential interleavings only); pure argument validation runs before the fence lock (accepted).
Next: MVP-021b

Issue: MVP-021b Pipeline orchestration (private staging)
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: feat(MVP-021b) (see git log)
Dependencies: MVP-021a
Files: src/dkms/application/indexing_service.py, worker/pipeline.py, adapters/db/repositories/indexing.py (load_source_version, load_active_embedding_profile, caller-supplied IDs), adapters/parsing/artifact.py (optional identity block), docs/contracts.md, tests (32 unit, 7 integration)
Contracts changed: artifact gains optional top-level "identity" (additive, schema_version 1); typed codes LEASE_LOST, JOB_INTERRUPTED, SOURCE_UNAVAILABLE, SOURCE_HASH_MISMATCH, EMBEDDING_PROFILE_MISSING/MISMATCH, EMBEDDING_INPUT_INVALID, EMBEDDING_OUTPUT_INVALID, STAGING_COUNT_MISMATCH, TOO_MANY_CHUNKS, ARTIFACT_WRITE_FAILED, PUBLICATION_PENDING.
Validation: driver re-ran make check (0), make test-unit (1339 passed), make test-integration (508 passed, exit 0).
Acceptance: private generation staged with counts/vectors/artifact; no READY/active/search pointer/SUCCEEDED written; failure marks generation FAILED; lost lease stops staging; no txn during IO/parse/embed.
Not run / blockers: real parser/BGE smoke (021c); no barrier race test for double staging; default publish raises PUBLICATION_PENDING until MVP-022; tokenizer_identity must be wired in 021c; EMBED_BATCH_SIZE is a constant.
Next: MVP-021c

Issue: MVP-021c Worker wiring and pipeline proof
Status: ACCEPTED (MVP-021 complete: a, b, c)
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md; one fix packet)
Commit: feat(MVP-021c) (see git log)
Dependencies: MVP-021b
Files: src/dkms/worker/{main,wiring}.py, adapters/embeddings/{bge_m3,fake}.py, config.py (embedding_load_timeout_seconds), compose.yaml, Dockerfile, .env.example, docs/{contracts,environment}.md, tests (unit, integration e2e + worker shell, ml)
Contracts changed: docs/contracts.md "Worker wiring (MVP-021c)"; worker loads BGE-M3 at startup with bounded wait (exit 1, no claims on failure); a failed load is remembered (fail fast, restart to retry); document/query paths map artifact/loader errors to EmbeddingUnavailable.
Validation: driver re-ran make check (0), make test-unit (1365 passed), make test-integration (513 passed, exit 0). Agent ran ML smoke, network none: 48 passed (real parser, tokenizer, chunker, BGE-M3).
Acceptance: real handler selected by default; queued TXT staged privately (295 chunks over 3 groups), never SUCCEEDED, generation FAILED after PUBLICATION_PENDING; injected outage after group 1 leaves no READY rows; retry uses fresh IDs; terminal parse failure -> DEAD with original untouched.
Not run / blockers: ML smoke does not exercise IndexingService/Postgres with the real model; docker `up worker` end to end and worker image build with new CMD not verified; worker has no fake object store.
Next: MVP-022 (parent-reviewed)

Issue: MVP-022 Publish fenced complete generations atomically (parent-reviewed)
Status: ACCEPTED
Driver: Sonnet 5.5 (algorithm specified and SQL/lock order reviewed line by line); Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: feat(MVP-022) (see git log)
Dependencies: MVP-021
Files: src/dkms/adapters/db/repositories/publication.py, application/publication_service.py, worker/{wiring,pipeline,scheduler,handlers}.py, application/job_queue.py + repositories/jobs.py (is_succeeded), docs/contracts.md, tests (19 integration, 12 unit + updated 021 tests)
Contracts changed: docs/contracts.md "Fenced publication (MVP-022)": one txn, lock order job->document->version->search version->generation->extraction; pointer rule table; replay/idempotency by claim_generation; PublicationDenied codes (LEASE_LOST retryable, others terminal PUBLICATION_*); a handler's normal return is accepted only if the job is SUCCEEDED for its claim; IndexingPipelineHandler requires an explicit publish.
Validation: driver re-ran make check (0), make test-unit (1379 passed), make test-integration (533 passed, exit 0).
Acceptance: rollback before commit exposes nothing; repeated publish returns the committed result with one audit row; v2-before-v1 never regresses; pending/failed v2 leaves v1 searchable; reindex of the searchable version swaps its generation without moving the pointer; historical reindex never promotes; wrong worker, expired lease, stale claim, wrong count/profile/fingerprint/hash and another document's generation all denied with unchanged state; two concurrent publications serialize with no deadlock.
Not run / blockers: INTEGRITY denial is unit-tested only (no integration scenario produces a deferred trigger violation); a real deadlock/serialization error would surface as OperationalError and retry via the queue; no ML run with the real model through publication.
Next: MVP-023

Issue: MVP-023a Processing status and active evidence reads
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: feat(MVP-023a) (see git log)
Dependencies: MVP-014, MVP-022
Files: src/dkms/api/v1/processing.py, adapters/db/repositories/processing.py, application/read_service.py (processing/extraction/chunks), api/schemas/{processing,common}.py, tests (12 integration, 20 unit wiring, 2 snapshots), tests/integration/helpers_indexing.py, docs/api.md, docs/contracts.md
Contracts changed: additive DTOs ExtractionView/ExtractionBlockView/ChunkView; generation-bound ordinal cursors (stale generation -> 422); denied processing/extraction/chunks reads audited as ACCESS_DENIED; last_error_detail always null.
Validation: driver re-ran make check (0), make test-unit (1401 passed), make test-integration (545 passed, exit 0).
Acceptance: evidence only from the version's active READY generation/extraction; staging/FAILED rows and ids never in responses; Bob 404 identical to absent; same-tenant admin ok; TENANT-visible readable; SUPERSEDED version evidence readable; 409 INDEX_NOT_READY; no object keys in bodies; pagination stable.
Not run / blockers: 503/500 storage mapping only unit-tested; no 64 MiB artifact cap test; extraction reloads the whole artifact per page; v1/processing.py imports private helpers from reads.py (same open item as collections).
Next: MVP-023b (reindex)

Issue: MVP-023b Reindex endpoint (MVP-023 complete: a, b)
Status: ACCEPTED
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: feat(MVP-023b) (see git log)
Dependencies: MVP-023a, MVP-022
Files: src/dkms/application/reindex_service.py, api/v1/reindex.py, repositories/jobs.py (insert_pending_reindex_job, is_active_job_conflict), repositories/documents.py, api/services.py, api/schemas/processing.py (ReindexAccepted), docs/api.md, docs/contracts.md, tests (21 integration, 10 unit, 1 snapshot)
Contracts changed: additive POST .../reindex; 202 ReindexAccepted; uniform 404 for read-only/other-tenant/archived/wrong pairing; 409 REINDEX_ALREADY_RUNNING from the partial unique index; REINDEX_REQUESTED audit action; denials are not audited (write-path convention).
Validation: driver re-ran make check (0), make test-unit (1412 passed), make test-integration (566 passed, exit 0).
Acceptance: reindex of a READY version creates one PENDING job with no new version and no pointer/status change; barrier race gives one 202 and one 409; failed reindex leaves the version READY and searchable; historical reindex does not promote; Bob/read-only/other-tenant get 404.
Not run / blockers: worker-run tests call IndexingService.stage + PublicationService.publish directly (no Scheduler run_once for a REINDEX job, no real BGE-M3).
Next: MVP-024 (parent-reviewed security gate)

Issue: MVP-024 Shared authorized search scope (parent-reviewed security gate)
Status: ACCEPTED
Driver: Sonnet 5.5 (design specified; predicate reviewed line by line); Worker: Haiku 5.5 medium (general-purpose agent following dkms-implementer.md)
Commit: feat(MVP-024) (see git log)
Dependencies: MVP-015, MVP-022
Files: src/dkms/adapters/db/scope.py (ScopeNotFound, SearchScope, search_read_transaction, resolve_scope, eligible_chunks_stmt, eligible_chunk_ids_subquery, hydrate_chunks_stmt), tests/unit/test_search_scope_sql.py (12, no DB), tests/integration/test_search_scope.py (29), docs/contracts.md "Shared search scope (MVP-024)"
Contracts changed: none to schema/API. SearchScope can only be built by resolve_scope; requires a REPEATABLE READ READ ONLY session (checked); domain validation errors stay ValidationError, authorization/existence failures are ScopeNotFound (whole request -> uniform 404 in MVP-027).
Validation: driver re-ran make check (0), make test-unit (1424 passed), make test-integration (595 passed, exit 0).
Acceptance: exact eligible chunk-ID sets for owner, other user, same-tenant admin and other tenant; published vs explicit (SUPERSEDED) scope; staging, FAILED, archived-document and other-tenant chunks excluded; mixed valid+invalid collection or version ids fail the whole request; membership changes apply on the next call without reindex; shared chunk appears once under OR across collections; hydration re-applies the scope; injection strings stay bound values; snapshot stays consistent across a concurrent detach/archive.
Not run / blockers: no embeddings/profile join yet (MVP-026); resolve_scope takes a SearchCommand, not bare SearchFilters; EXISTS subqueries use correlate_except so callers must not expect collection tables in an outer FROM.
Next: MVP-025 (lexical and exact-identifier candidates)

Issue: MVP-021–024 review follow-up (uncommitted)
Status: IMPLEMENTED
Changes: bounded per-process validated-artifact LRU (four entries, estimated 32 MiB); per-request authorization and generation-bound cursors retained. Added a real-worker offline CPU model integration smoke and deferred integrity rollback and extraction storage-error tests. No schema, API or model change.
Validation: `make check` passed; `make test-unit` passed 1,432 tests (including 8 cache tests). `make test-integration` passed 598 tests after one earlier run failed an existing heartbeat timing probe under concurrent benchmarking; the isolated rerun passed. Real worker/model publication and reindex smoke passed (one test, 48.82 s).
Limitations: cache budget is estimated per process; cold reads, oversized cache bypass and cross-process requests can still read and parse the whole artifact. Performance benchmarking deferred by request.

Issue: MVP-025 Lexical and exact-identifier candidates
Status: ACCEPTED (with review fixes below)
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent)
Commit: 6b147b8 feat(MVP-025)
Files: src/dkms/adapters/db/postgres_search.py, docs/contracts.md, tests (integration test_postgres_search, unit test_postgres_search_sql)
Contracts changed: docs/contracts.md lexical branch plus exact-identifier anchor branch (UNION ALL, disjoint, LIMIT 50 after scope).
Next: MVP-026

Issue: MVP-026 Exact dense retrieval and RRF fusion
Status: ACCEPTED (with review fixes below)
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent)
Commit: 6c1a12c feat(MVP-026)
Files: adapters/db/postgres_vector.py, application/search_service.py, domain/fusion.py, docs/contracts.md, tests (integration test_vector_search, unit test_rrf_fusion, test_vector_search_sql)
Contracts changed: docs/contracts.md "Dense retrieval and fusion (MVP-026)".
Next: MVP-027

Issue: MVP-027 Search endpoint with citations
Status: ACCEPTED (with review fixes below)
Driver: Sonnet 5.5; Worker: Haiku 5.5 medium (general-purpose agent)
Commit: de89fe9 feat(MVP-027)
Files: api/v1/search.py, api/services.py, application/search_service.py, docs/{api,contracts}.md, tests (integration test_api_search, unit test_api_search_wiring, contract snapshot search_operation.json)
Contracts changed: additive POST /v1/knowledge/search with citations; OpenAPI snapshot added.
Next: MVP-028

Issue: MVP-025–027 review fixes (six findings; one commit per group)
Status: ACCEPTED
Commits: dc83efb (provider failures -> 503 EMBEDDING_UNAVAILABLE, non-embeddable query -> 422); 5fd9938 (bounded in-flight query embeddings, new setting DKMS_EMBEDDING_QUERY_MAX_INFLIGHT=2, service timeout = provider timeout + 1.0 s); 2455b59 (generations under a non-active embedding profile are never compared, counted and logged once, documented); 5404f8b (test gaps: candidate caps after scope, explicit-version scope, filters with exact hits, cross-tenant anchors, RRF disagreement; exact_match no longer makes a title/filename/reference hit a lexical candidate; is_identifier_like requires a digit or an inner connector so a trailing "?" no longer changes ranking; search() and search_cited() share _ranked_snapshot); c7f3350 (context managers annotated Generator, no behaviour change).
Validation: for 5404f8b make check exit 0, make test-unit 1530 passed, make test-integration 662 passed exit 0 (log .ci-logs/review-fix-4/make-test-integration-3.log). For c7f3350 make check exit 0, make test-unit 1530 passed.
Observed (not guaranteed): lexical accent folding is on for the spanish config only; the und (simple) config does not fold accents.
Not run / blockers: the cold BGE-M3 load may exceed the 10 s query timeout (review finding, not measured); no real-model run through the search endpoint.
Next: MVP-028

Issue: MVP-028 Complete audit, health and operational telemetry (028a telemetry, 028b1 audit vocabulary/read/upload audits, 028b2 search audit/JOB_DEAD/metrics hooks, 028c readiness/keyword-only/ADR 011)
Status: ACCEPTED
Driver: Sonnet 5.5; Workers: Haiku 5.5 medium (general-purpose agent), no escalations. Driver fixes: unreachable duplicate return in domain/audit.query_hash; missing db_engine fixture in tests/integration/test_readiness_028c.py.
Files: telemetry/{logging,metrics}.py, domain/audit.py, application/{audit_recorder,job_gauges}.py, api/v1/health.py (GET /health/ready), ObjectStore.ping, config (audit_hash_key, search_semantic_enabled, readiness_timeout_seconds), docs/adr/011, docs/{api,contracts,environment}.md.
Contracts changed: additive GET /health/ready; audit action vocabulary (SEARCH_EXECUTED, JOB_DEAD, UPLOAD_REJECTED, read actions); DKMS_AUDIT_HASH_KEY (>=32 bytes, required in production).
Validation: make check exit 0; make test-unit 1656 passed; make test-integration 689 passed exit 0 (.ci-logs/mvp-028c/driver-integration.log).
Decisions/limits: readiness models check verifies presence and size only (full SHA at load, ADR 011); log lines carry exception type, not tracebacks; metrics have no exposition endpoint (log snapshot in worker loop only, deferred per ADR 011); ACCESS_DENIED rows keep opaque requested IDs; only search_cited is audited. No real BGE-M3 readiness run (MVP-031).
Next: MVP-029

Issue: MVP-029 Reconcile abandoned uploads and staging generations (029a keys + typed conflict, 029b upload sweep, 029c generation sweep, 029d CLI/report/docs)
Status: ACCEPTED
Driver: Sonnet 5.5; Workers: Haiku 5.5 medium (general-purpose agent), no model escalations. Commits: db69ad0 (029a), aaa0dc9 (029b), a7060f2 (029c), this commit (029d).
Driver changes: FAILED generations also wait out the grace period (created_at is the only age; a just-failed generation may still have a zombie worker writing output) and one new test; applied-count assertion fix in the CLI integration test (applied counts actions performed: abandon + delete = 2).
Contracts changed: new 409 UPLOAD_KEY_ABANDONED (ADR 012; IDEMPOTENCY_KEY_REUSED wins over it); reconcile report schema v1 (docs/contracts.md, contract snapshot reconcile_report.json); CLI `python -m dkms.cli reconcile uploads|generations [--apply] [--grace-hours] [--limit] [--page-size]`; audit actions UPLOAD_ABANDONED, ORIGINAL_ORPHAN_DELETED, GENERATION_ABANDONED, GENERATION_OUTPUT_DELETED (actor system:reconcile). No migration.
Validation: make check exit 0; make test-unit 1729 passed; make test-integration 727 passed exit 0 (.ci-logs/mvp-029d/driver-integration.log).
Limits: races are sequenced with hooks (before_lock + joined threads), not free-running concurrency (MVP-030 covers cross-process); active_pointer skip is code-only (unreachable through the API); objects under a derived prefix without a DB row are not discovered (no bucket listing by design); Compose command in docs/environment.md not executed; report `reason` is an exception class name for error results.
Next: MVP-030

Issue: MVP-030 Prove isolation, concurrency and recovery end to end (030a runner/seam/ci-e2e, 030b authz matrix + leakage, 030c acceptance 1.1, 030d recovery/concurrency, 030e make verify)
Status: ACCEPTED (with the scope limits below)
Driver: Sonnet 5.5; Workers: Haiku 5.5 medium for 030a-030c, Sonnet 5.5 medium for 030d (planned escalation for concurrency design). Commits: 4746b3a, fd86f79, a568f0b, b18ac31, this commit (030e).
Files: tests/e2e/* (runner, client, db, world, authz_matrix, scenarios, 4 test modules), src/dkms/worker/pause_seam.py (inert unless DKMS_ENVIRONMENT=test, ADR 013), fake word tokenizer (test env + fake backend only), scripts/ci-e2e.sh, scripts/verify.sh, Makefile test-e2e/verify.
Contracts changed: none (docs/api.md source_locator text corrected to match contracts.md).
Validation: make verify exit 0 (.ci-logs/verify-1794130976-888028): check exit 0; test-unit 1741 passed; test-integration 727 passed; test-e2e 3 of 3 runs green (507 passed each in the last worker-reported gate).
Covered: 21-route authorization matrix (468 cases, 6 personas) with route-enumeration guard (driver mutation-checked: missing row and rogue route both fail); cross-tenant/admin/TENANT-visibility leakage; acceptance 1.1 items 1,3-7 and the text-only part of 2; SIGKILL at before_parse/after_extraction/before_publish, stale publication fenced, response lost after commit, concurrent appends (5 rounds), attach vs archive (5 rounds), v1/v2 completion inversion (v1 ends SUPERSEDED with a READY generation, per publication_service), reindex while searching.
Not proven / limits: scanned EN/ES PDF and real-model semantic quality (MVP-031); DKMS_PARSER_BACKEND=text_only does not stop PDF/DOCX reaching Docling (parser chosen by MIME in worker/parse_child.py; decide before MVP-031); unaccented Spanish keyword matching is not promised by the docs; no kill point inside staging batches (only before_publish); attach-vs-archive test does not force both outcomes; e2e tests in test_acceptance_1_1 depend on file order; per-process logs only kept for failing runs. Aggregate authorization for write denials is not audited (api.md).
Next: MVP-031 (real OCR/embedding quality and capacity gate)

Issue: MVP-031 Real parser/model quality and resource acceptance (031a corpus/queries, 031b runner/metrics/compose, 031c make test-ml/docs)
Status: ACCEPTED for the pilot thresholds, with the limits below (not a production-quality claim)
Driver: Sonnet 5.5; Workers: Haiku 5.5 medium (031a, 031b), no escalations. Commits: 1aba569 (031a), this commit (031b/031c).
Driver changes: Pillow is not in the dev venv, so corpus byte-regeneration tests moved to tests/ml (validate() has regenerate=False for unit use); `make test-ml` limited to tests/ml (the ML integration test needs Postgres and keeps `make test-ml-integration`); per-file `service_seconds` added to the runner because the worker's indexing seconds included queue wait; Dockerfile test-ml stage copies eval/.
Files: eval/{corpus/build.py,corpus/manifest.json,queries.json,loader.py,metrics.py,runner.py}, scripts/ci-ml-eval.sh, compose.test.yaml (eval-ml, worker-real profile), Makefile (test-ml), docs/evaluation.md, docs/evaluation-report.json.
Contracts changed: none.
Validation: make check exit 0; make test-unit 1786 passed; `make test-ml` exit 0 (.ci-logs/mvp-031c/test-ml.log): 54 ml tests passed offline, then evaluation PASSED (.ci-logs/dkms-eval-1794148938-1228048). Earlier standalone run also PASSED (dkms-eval-1794148361-1220588).
Results: Recall@5 1.00 (29 scored), exact-ID 8/8 at rank 1, unauthorized hits 0, isolation 3/3 empty, evidence accuracy 0.931, 1024-dim vectors on all chunks, OCR phrases EN 2/2 ES 1/1, 14 queries found beyond token overlap; search p50/p95 188/234 ms; BGE-M3 cold load 9.8-13.7 s; worker cgroup peak 2.12-3.62 GiB; evaluation process RSS 2.04 GiB; per-file worker time 0.7 s (TXT/MD) to 11.8 s (native PDF).
Limits: 10 documents of 1-2 chunks, so top-5 covers half the corpus and Recall@5 = 1.0 is a weak signal; synthetic clean scans, only 3 OCR phrases; queries written by the corpus authors; two runs on one host with a 1.5 GiB peak-memory spread; search API has no include_history field (history queries use explicit version ids); runner is not under mypy (17 pre-existing type errors in eval/); _service_seconds has no unit test; one unexplained single make test-unit failure before the final runs (not reproduced in 4 reruns, output not captured). DKMS_PARSER_BACKEND=text_only still does not stop PDF/DOCX reaching Docling; unaccented Spanish keyword matching still not promised.
Not run: make verify after MVP-031 (it does not include test-ml), harder/larger corpus, real scanned documents, API process memory measured separately from the evaluation process.
Next: MVP-032 (CI/build and trusted ingress boundary)

Issue: Review follow-ups for MVP-028..031 (Sonnet 5.5 code review of 4f5f2fc..8292e24; fixes by Haiku 5.5 medium, driver-verified)
Status: ACCEPTED
Fixed: (1) `make verify` refuses DKMS_E2E_REPEAT < 3 and records `e2e_repeat=N` in summary.txt (commit 1688340); (2) reconcile `--limit` is now per phase (ABANDONED/FAILED settled rows can no longer starve IN_PROGRESS/BUILDING rows; at most 2x limit per run), two new integration tests, driver-verified to fail on the old shared budget (2 failed, 727 passed) and pass on the fix; (3) Dockerfile `test` stage now copies eval/ (MVP-031 regression: the integration image failed to collect tests/unit/test_eval_*.py and tests/ml/test_eval_corpus_regen.py; the earlier MVP-031 commit only fixed the test-ml stage, so `make test-integration` and `make verify` were broken between 1aba569 and this commit).
Validation: make check exit 0; make test-unit 1786 passed; make test-integration 729 passed exit 0 (.ci-logs/fix-reconcile-budget/driver-integration.log); revert check .ci-logs/fix-reconcile-budget/revert-check.log.
Not fixed (review findings, deferred): redaction denylist is exact-match only and has no value scrubber (plan for MVP-032 hardening); ci-e2e.sh ignores a failed compose teardown; unbounded denial audit rows and unclamped search 422 `limit`; reconcile dry-run takes row locks; applied counts abandon and delete separately; no advisory lock between concurrent --apply runs; metric inc raises on a bad label; settled ABANDONED/FAILED rows still cost one object check per run until a retirement marker exists (needs migration + ADR). make verify and make test-e2e were not rerun after the Dockerfile change.

Issue: Review follow-ups 2 (redaction hardening 669fc41 + fix; CI teardown failure exit 3)
Status: ACCEPTED
Fixed: log redaction now matches key fragments (password/secret/token/api_key/dsn/...), drops filename/title/object_key/content, scrubs credentialed URLs, Bearer/Basic, `password=...`, JWTs, hex runs and random mixed-case 40+ char tokens, and reduces exceptions/objects to type names. Driver corrections to the worker's version: lower-case identifiers (request ids like reconcile-<uuid>, snake_case metric names) are no longer redacted; UUID/date/Decimal/Enum args stay readable and safe lazy args are kept (the first make verify caught 4 integration failures caused by `operation_id=UUID`). Teardown: ci.sh, ci-e2e.sh, ci-ml-integration.sh and ci-ml-eval.sh exit 3 when `down -v` fails after a green run (suite failure code kept), print the leaked project and the manual cleanup command, and write teardown_exit_code.txt.
Validation: make check exit 0; make test-unit 1811 passed; make verify exit 0 (.ci-logs/verify-1794154841-1306913): integration 729 passed, e2e 3 of 3 runs green. Teardown logic verified with a stub docker only; no real teardown failure was exercised.
Known gaps: bare URL values without credentials are logged as is; the `token` key fragment would drop a count field like `input_tokens`; exit_code.txt keeps the suite code when only teardown fails.
Remaining review findings still deferred: unbounded denial audit rows and unclamped search 422 limit; reconcile dry-run row locks; `applied` double counting; no advisory lock between concurrent --apply runs; metric inc raises on a bad label; settled ABANDONED/FAILED rows rescanned each run.

Issue: MVP-032 CI/build and trusted ingress boundary (032a dev identity 9cc1fa7, 032b gateway 86d8f96, 032c hardening and smokes 82141ee, 032d repo checks and CI 0aa0a2e, 032e supply chain 8eda822, 032f S3 container contract fe6498c)
Status: PARTIALLY ACCEPTED. Everything below is accepted EXCEPT the real S3 provider smoke, which the project owner deferred (not run, not claimed). The issue's own acceptance for "selected pilot provider" is therefore OPEN/BLOCKED; the pilot is limited to synthetic or non-sensitive data.
Implemented: (a) DKMS_DEV_IDENTITY dev-only fixture, rejected when DKMS_ENVIRONMENT=production; (b) nginx trusted-ingress gateway example with auth_request, header overwrite, fail-closed behaviour and a 78-test real-proxy suite (spoofed headers, unauthenticated denial, API unreachable from the ingress network, API log proof that denied requests never arrive, negative controls); driver found and fixed two bugs the worker's tests missed (`location ^~ /v1/` and the /_auth body limit made every upload over 1 MB fail with 413); (c) cap_drop ALL and no-new-privileges on all runtime services, make wheel-smoke, make container-smoke (installed packages vs uv.lock, nonroot, read-only, no baked secrets, base-digest and lock hash vs images.lock.json); (d) scripts/repo_checks.py (single Alembic head, OpenAPI snapshot docs/openapi.json, lock cleanliness), make repo-checks and ci-local, docs/ci.md provider-neutral stages and a GitHub Actions reference workflow with SHA-pinned actions (actionlint clean, never run on GitHub); (e) Syft/Grype SBOMs, advisory scan, license summary, image manifest and a driver triage in docs/supply-chain/; (f) SeaweedFS 4.53 (auth on, private bucket) contract run of the real S3ObjectStore: 16 existing adapter tests plus 23 new provider tests, 39 passed; the same suite fails 8 tests on Moto (accepts anonymous access, wrong credentials and a wrong checksum).
Validation: final make verify exit 0 (.ci-logs/verify-1794203145-1579484): check 0, unit 1852 passed, integration 729 passed (1 deselected), e2e 3 of 3 runs 507 passed; make test-s3-provider exit 0 (39 passed); scripts/ci-gateway.sh 78 passed; make test-ml-integration exit 0 (1 passed); make container-smoke, wheel-smoke, repo-checks exit 0.
Fixed along the way: ci-ml-eval.sh and ci-ml-integration.sh teardown did not pass --profile to `compose down`, leaking worker-real containers for 14 hours while reporting teardown exit 0 (now fixed, containers removed); make test-integration had been failing at collection since 0aa0a2e (tests/unit/test_repo_checks.py needs scripts/, absent from the test image), so the test service now runs tests/integration and tests/security explicitly.
OPEN before real use (docs/supply-chain/triage.md): bump the Python 3.12.14 base image to a patched 3.12.x (Critical/High fixes exist); replace the stale nginx-unprivileged digest (212 Critical/High records, 201 with a fix); psycopg is LGPL-3.0 (review before redistributing images). Accepted for the synthetic pilot: Debian packages with no fix, ffmpeg bundled in opencv-python-headless (not decoded by the product, unverified), pip in runtime images.
Not run / not proven: real S3 provider (IAM, encryption at rest, TLS, durability, retention); TLS; a real authentication provider (the test stub is not authentication); GitHub Actions workflow; make test-ml after the compose hardening (only test-ml-integration was rerun); the dev compose stack at runtime with cap_drop; upload scanning/quarantine and backup/restore evidence (required if real or government data is used).
Next: MVP-033 (operations, demo and CLI handoff). The MVP cannot be called complete: MVP-033 is not done and the real-provider smoke is deferred.

## Stage 1.1 (planned)

Issue: S11-000a — Status: ACCEPTED (driver reviewed diff; make check exit 0)
Next: S11-000b

Issue: S11-000b — Status: ACCEPTED (definitions reviewed; live smoke NOT RUN)
Files: .claude/agents/dkms-implementer-hi.md (claude-haiku-5-5, effort high), .claude/agents/dkms-implementer-sonnet.md (claude-sonnet-5-5, effort medium, fallback only), .claude/agents/dkms-advisor.md (claude-opus-5-5, effort medium, read-only tools).
Validation: frontmatter check (two '---' delimiters, keys name/description/model/effort/tools) on all three; `make check` exit 0 (worker-run log).
Not run: read-only smoke task per new agent to confirm the model and effort actually used. The agent types now load in this session, so the smoke is pending; no write task goes to dkms-implementer-hi until it passes.
Moved to BACKLOG by the user on 2026-11-14: the live smoke of the three agents is run only when the user commands it. Until then dkms-implementer (Haiku medium) and dkms-implementer-hi (Haiku high) are used as already exercised in this session.
Next: S11-001 (ADR-014 as-built mapping; advisor-assisted).

Issue: S11-001 — Status: ACCEPTED (advisory by dkms-advisor on Opus; driver decided and wrote ADR-014 in fca9a42)
Files: docs/adr/014-stage11-as-built-mapping.md
Decisions: generation lifecycle kept as BUILDING/READY/FAILED with ACTIVE derived from the pointer; generation_embedding_status table added in 0005; upload_operations kept with added columns; WORKER_CRASH_LOOP for dead jobs; new search_vector_simple column; user decision: migrations 0005+ are reversible (supersedes ADR-003 for them only).
Validation: documentation only; no code or schema change. make check not rerun for this docs-only commit.
Next: S11-012b (migration 0005, Haiku high, driver reviews SQL).

Issue: S11-012b — Status: ACCEPTED (driver reviewed SQL, checksums and tests)
Files: migrations/sql/0005_generation_embedding_status.sql, migrations/versions/0005_generation_embedding_status.py, migrations/checksums.json (2 additions; no released digest changed), tests/integration/test_migration_0005.py, HEAD_REVISION bumped in tests/integration/{conftest.py,test_migration_0001..0003.py}.
Design beyond brief (accepted): backfill aborts on any READY generation with missing embeddings (locks index_generations, chunks, chunk_embeddings); insert requires the generation's own profile; COMPLETE and FAILED terminal; COMPLETE rows undeletable; runtime gets SELECT/INSERT and UPDATE(state, embedding_count, completed_at) only; downgrade drops only the new table and its functions.
Validation: make check exit 0 (worker run); make test-integration exit 0 (735 passed, 1 deselected); test_migration_0005.py 6 passed; checksums --check ok (10 entries).
Open for S11-012c: a BUILDING or FAILED generation with a status row must have that row deleted before the generation; the status row FK has no cascade.
Next: S11-012c (publication and search on the published-generation join, Haiku high).

Issue: S11-012c — Status: ACCEPTED (driver reviewed publication order and search join)
Files: src/dkms/adapters/db/repositories/publication.py (insert_complete_status), src/dkms/application/publication_service.py (one insert inside the fenced transaction, after READY and before activation), src/dkms/adapters/db/postgres_vector.py (COMPLETE join in semantic candidates only), tests/integration/test_generation_status_publication.py (5 tests).
Design decision: no code path deletes index_generations rows (grep: none), so the cleanup requirement is moot and no DELETE grant was added to dkms_runtime. Revisit if a generation-delete path is ever added.
Validation: make check exit 0; make test-integration exit 0 (740 passed, 1 deselected); make repo-checks exit 0 (8/8); no OpenAPI change.
Next: S11-013a (poison-job fixture, Haiku high).

Issue: S11-013a — Status: ACCEPTED (driver reviewed reaper change and test edits)
Files: src/dkms/application/job_queue.py (WORKER_CRASH_LOOP_CODE at the three reaper sites; LEASE_EXPIRED_CODE kept as legacy), docs/contracts.md, tests/integration/test_poison_job_dead_letter.py (3 tests), tests/unit/test_job_queue_logic.py (+2), tests/integration/test_job_queue.py and tests/integration/test_audit_028b2.py (assertions moved from LEASE_EXPIRED to WORKER_CRASH_LOOP; intended behaviour change).
Stale-worker publish rejection: covered by existing fencing tests (test_indexing_repository.py, test_publication.py), not re-tested in this ticket.
Validation: make check exit 0; make test-integration exit 0 (743 passed, 1 deselected); make repo-checks exit 0; uv run pytest tests/unit/test_job_queue_logic.py exit 0 (23 passed).
Next: S11-013b (parser timeout < lease validation, Haiku medium).

Issue: S11-013b — Status: ACCEPTED (driver reviewed diff; defaults changed per user decision, recorded in ADR-014 addendum)
Files: src/dkms/config.py (parser_timeout default 300 -> 240; strict parser < lease check), .env.example, docs/adr/014 (addendum), docs/contracts.md (stale defaults), tests/unit/test_settings.py, tests/unit/test_subprocess_parser.py, tests/e2e/runner.py (DKMS_PARSER_TIMEOUT_SECONDS=5 under the 10 s e2e lease).
Intentionally unchanged: docs/adr/009-docling-parsing.md (accepted ADR, historical default mention).
Validation: make check exit 0; make test-unit exit 0 (1856 passed); make test-e2e exit 0 (3 of 3 runs green, 507 passed per run). make test-integration not required (no integration test depends on the old default).
Next: S11-013c (Content-Digest and idempotency expiry; Sonnet-free, Haiku high; driver reviews).

Issue: S11-013c — Status: ACCEPTED with two recorded limitations (driver reviewed diff and documentation)
Files: migrations/{sql,versions}/0006_upload_idempotency.*, migrations/checksums.json (0006 reblessed while unreleased), src/dkms/{config.py, domain/documents.py, adapters/db/models/uploads.py, adapters/db/repositories/uploads.py, application/{upload_protocol,document_service,version_service}.py, api/services.py, api/upload/{__init__,receiver,validation}.py, api/v1/{documents,versions}.py}, docs/adr/012 (addendum: key epochs, Content-Digest, downgrade refusal), docs/contracts.md (S11-013c section), tests (test_document_upload_service, test_migration_0006, test_upload_content_digest_api, test_content_digest, plus fixture updates).
Decisions: key epoch per user choice (expired key starts epoch+1; old row kept as history); Content-Digest is the RFC 9530 full-body sha-256 (user choice); digest mismatch is checked before the object write, so no orphan is created; TTL default 48 h via DKMS_IDEMPOTENCY_TTL_HOURS.
Limitations (recorded): (1) migration 0006 downgrade refuses while any key_epoch > 1 row exists, so 0006 is reversible only in that case; this is a deliberate refusal, not data loss. (2) A retry that rebuilds the multipart body with a new boundary gets 409 IDEMPOTENCY_KEY_REUSED when it sends the new digest; documented in contracts.md. Guard trigger does not yet cover the new columns (runtime has no UPDATE grant on them; optional hardening).
Validation: migration_checksums --check exit 0 (12 entries); make check exit 0; make test-unit exit 0 (1869 passed); make test-integration exit 0 (770 passed, 1 deselected); make repo-checks exit 0 (8/8; OpenAPI unchanged).
Next: S11-011a (migration 0007 tenant visibility; plan numbers shift by one).

Issue: S11-013e — Status: ACCEPTED (driver reviewed metric definitions and cardinality)
Files: src/dkms/telemetry/metrics.py (dkms_dead_jobs_total{error_code} closed set with OTHER; dkms_idempotency_conflicts_total{reason}; non-raising inc_bounded), src/dkms/application/job_queue.py and upload_protocol.py (increments after commit / in error factories), docs/contracts.md (metrics list), telemetry and integration tests.
Note: the per-metric series test bound moved from 16 to MAX_SERIES_PER_METRIC (64); the dead-job label set exceeds 16 values.
Validation: make check exit 0; make test-unit exit 0 (1893 passed); make test-integration exit 0 (773 passed, 1 deselected).
Next: S11-011a (migration 0007 collections visibility; Haiku high).

Issue: S11-011a — Status: ACCEPTED (driver reviewed migration scope and naming)
Files: migrations/sql/0007_collection_visibility.sql, migrations/versions/0007_collection_visibility.py, migrations/checksums.json, tests/integration/test_migration_0007.py, HEAD pins (conftest and test_migration_0001/0003/0005/0006), test_migration_0002.py (TENANT cases moved to 0007).
Deviation accepted: revision is 0007_collection_visibility (not 0007_collection_tenant_visibility), because alembic_version.version_num is varchar(32).
Decisions: collections.visibility CHECK becomes PRIVATE or TENANT; the identity guard now allows visibility changes only between PRIVATE and TENANT and still blocks id, tenant_id, owner_user_id, created_by, created_at, parent_id; name stays writable as before; GRANT UPDATE (visibility) to dkms_runtime added; downgrade refuses while any TENANT collection exists and changes nothing.
Validation: migration_checksums --check exit 0; make check exit 0; make repo-checks exit 0 (8/8); make test-integration exit 0 (794 passed; 23 in test_migration_0007).
Next: S11-011b (predicate consolidation, Haiku high; driver reviews the SQL).

Issue: S11-011b — Status: ACCEPTED (driver reviewed SQL, call sites and association rule)
Files: src/dkms/adapters/db/scope.py (collection read/search/membership predicates), repositories/{collections,reads}.py, application/{collection_service,read_service}.py, domain/authorization.py, tests/integration/test_tenant_visibility_predicates.py (19 tests), tests/security/test_authorization_sql.py (source guard, search structure), tests/integration/test_api_collections.py (association expectations changed per rule), tests/unit/test_authorization_policy.py, docs/adr/007-collections.md (addendum).
Decisions: association requires document READ (not write) and collection MANAGE; a PRIVATE document of another user stays refused; cross-tenant refused both ways. ACTIVE lifecycle is kept separate from the read predicate, so archived collections stay readable by the owner.
Known gap for S11-011c: CollectionVisibility enum lacks TENANT, so GET of a TENANT collection returns 500 until the API enum and OpenAPI are updated.
Not in scope yet: purge_state predicate (S11-016).
Validation: make check exit 0; make test-unit exit 0 (1893 passed); make test-integration exit 0 (821 passed, 1 deselected); make repo-checks exit 0 (8/8).
Next: S11-011c (API: PATCH document visibility, TENANT on collection POST/PATCH and the enum; additive OpenAPI diff).

Issue: S11-011c — Status: ACCEPTED (driver reviewed service, predicates, endpoint, edited tests)
Files: domain/{collections,visibility,audit,authorization}.py, adapters/db/scope.py (listing predicates mine/shared; read SQL unchanged), application/{document_visibility_service,collection_service,document_service}.py, config.py, api/{schemas,v1,services}, docs/{openapi.json,contracts.md,api.md,environment.md,adr/014}, .env.example, tests (unit 32, integration 9; contract snapshots regenerated, enum/probe cases adjusted for TENANT).
Decisions: PATCH /v1/documents/{id} (If-Match, owner or admin only, others 404, same value = no-op); optional sharing gate DKMS_TENANT_VISIBILITY_REQUIRES_ROLE (default off, DKMS_ADMIN only role); 403 uses HTTP_ERROR; GET /v1/collections scope mine|shared|all (default all unchanged); OpenAPI additive.
Open (non-blocking): GET document sends no ETag header; two OpenAPI summaries stale ('private'); dedicated 403 code optional; make test-e2e and authz_matrix not run (S11-011d).
Validation: make check exit 0; make test-unit 1925 passed; make test-integration 830 passed; make repo-checks 8/8; migration_checksums --check exit 0.
Next: S11-011d (HTTP security and e2e tests; Haiku medium).

Issue: S11-011d — Status: ACCEPTED (driver reviewed report, matrix changes and evidence; no src change)
Files: tests/security/test_tenant_sharing_http.py (10 items), tests/e2e/{authz_matrix,world,test_authz_matrix}.py (PATCH document route and 24 cases; attach expectation WRITE_DOC -> READ_DOC per S11-011b; route count 21 -> 22; 4 scratch-resource e2e tests; search positive controls use limit 50).
Evidence: hidden members are byte-identical in the member list; PRIVATE and cross-tenant objects return the uniform 404; scope=shared never lists another user's PRIVATE collection; audit metadata is exactly {old, new}.
Not run: mutation probe (a deliberately broken predicate) for the new tests; make repo-checks (no API change).
Validation: make check exit 0; make test-unit 1925 passed; make test-integration 840 passed; make test-e2e exit 0 (3 of 3 runs, 535 passed each; the first attempt failed on the three stale/window items now fixed).
Next: S11-014a (migration 0008 lexical).

Issue: S11-014a — Status: ACCEPTED (driver reviewed SQL, grants, triggers, claim filter)
Files: migrations/{sql,versions}/0008_lexical_search.*, checksums.json, models (ChunkRow.search_vector_simple nullable, ChunkIdentifierRow), domain JobKind.REFRESH_LEXICAL (additive OpenAPI/snapshots), repositories/jobs.py (CLAIM_SQL claims only INDEX_VERSION and REINDEX_VERSION), tests/integration/test_migration_0008.py (49) and HEAD pins, ADR-014 addendum.
Decisions accepted: plain CREATE INDEX (not CONCURRENTLY; migrations run in one transaction); search_vector_simple stays NULLABLE (chunks immutable; NOT NULL deferred to the S11-014e new-generation copy); runtime gets SELECT/INSERT/DELETE on chunk_identifiers (DELETE guarded, refused for READY); identifier rows insertable only into BUILDING generations; downgrade refuses only while REFRESH_LEXICAL jobs exist, keeps extensions.
Renumbering: the lexical migration is 0008, so currency/validity (S11-015a) becomes 0009 and erasure (S11-016b) becomes 0010.
For S11-014c: verify to_tsvector with dkms_* configs works as dkms_runtime (not only the migrator).
For S11-014e: uq_processing_jobs_one_active_per_version covers all kinds, so a pending REFRESH_LEXICAL job blocks INDEX/REINDEX for the version; decide dedup and ordering with the advisor.
Validation: make check exit 0; make test-unit 1925 passed; make test-integration 889 passed; migration_checksums --check exit 0 (16); make repo-checks 8/8. Not run: make test-e2e.
Next: S11-014b (identifier patterns, pure code; Haiku high).

Issue: S11-014b — Status: ACCEPTED (driver spot-checked the three acceptance variants and a mixed text; 321 tests)
Files: src/dkms/domain/identifiers.py (stdlib only), tests/unit/test_identifiers_s11_014b.py, config.py (identifier_patterns), docs/environment.md, .env.example.
Decisions: norm = NFKD, upper, keep A-Z0-9; precedence BOE > PERMIT > CADASTRAL > ARTICLE > GENERIC; PERMIT_CASE allows one 2-3 letter infix (LIC-ES-2023-0098); text capped at 64 KiB by truncation; fingerprint hashes version, normalization rule and pattern sources; linear regexes (a quadratic GENERIC regex was found and fixed by the worker).
Accepted false positives: 'art. 12.3' and 'art. 123' share a norm; 'Fecha:12-05-2026' is a GENERIC_CODE; 'Plan 2026/2027' is a PERMIT_CASE; compact 14/18/20 alphanumeric runs are CADASTRAL_REF. Cadastral shapes are synthetic (no real samples in the corpus).
For S11-014c: include the enabled identifier kinds and pattern_set_fingerprint() in pipeline_fingerprint.
Validation: make check exit 0; make test-unit 2246 passed; make repo-checks 8/8.
Next: S11-014c (indexing write path and fingerprint).

Issue: S11-014c — Status: ACCEPTED with a recorded transitional regression (fixed by S11-014d, the next task)
Files: repositories/indexing.py (lexical_config_for en->dkms_en, es->dkms_es, und->dkms_simple; search_vector_simple; chunk_identifiers rows incl. TITLE/DOCUMENT_REF on ordinal 0 only, in the fenced staging transaction), application/{indexing_service,pipeline}.py (PIPELINE_SCHEMA_VERSION 3, 'lexical' block with kinds and pattern fingerprint), docs/{contracts,adr/014}, tests (unit 37 new, integration 10 new, existing pins/signatures updated).
Driver decisions: (1) the pinned und accent expectation and the contracts.md accent note were updated by the driver (dkms_simple folds accents, design 7.6); (2) TRANSITIONAL REGRESSION: the lexical query still uses each chunk's own legacy config, so an accented query can miss FTS recall on chunks indexed with dkms_es until S11-014d switches the query side (the identifier_vector branch masks single literal words). Accepted only because Stage 1.1 is pre-release and S11-014d follows immediately; do not release between 014c and 014d.
Validation: make check exit 0; make test-unit 2283 passed; make test-integration exit 0 (899 passed after the pin fix; first run had that one failure); make repo-checks 8/8; make test-e2e exit 0 (3 of 3, 535 passed each, worker run).
Next: S11-014d (query side: both language configs, simple vector, identifier branch exact then trigram >= 0.6, three-branch RRF w_id=2.0; Haiku high; driver reviews SQL). Legacy chunks (search_vector_simple IS NULL) must keep matching on their own legacy config until refreshed.

Issue: S11-014d — Status: ACCEPTED (driver reviewed identifier SQL: all candidates join eligible_chunks_stmt, tenant term bound, no interpolation)
Files: adapters/db/{postgres_search,scope}.py (new vs legacy FTS predicate; dkms_es||dkms_en and dkms_simple; identifier exact + trigram), domain/fusion.py (three-branch RRF, w_id 2.0), application/search_service.py, config.py (DKMS_SEARCH_IDENTIFIER_WEIGHT), api/services.py, docs (contracts, ADR-014 addendum, environment, api, .env.example), tests (integration 22, unit new files).
Decisions: legacy chunks (search_vector_simple IS NULL) keep the Stage 1 predicate until REFRESH_LEXICAL (this closes the S11-014c transitional regression for new chunks); trigram fallback is partial input only (starts_with, strictly longer stored norm, % at 0.6, query norm length >= 5, no exact row in scope, max 4 norms), a deviation from design 7.6 chosen by the driver after e2e showed sibling markers (mvp030cenv1/2) matching; exact identifier hits rank ahead; keyword mode keeps score type keyword_rank (identifier-only chunks score 0.0); no API schema change.
Known flakes seen (not caused by this change): tests/unit/test_subprocess_parser.py::test_child_is_killed_when_its_parent_is_sigkilled (ProcessLookupError, passed on rerun); tests/integration/test_reconcile_uploads.py::test_uploader_that_finalizes_before_the_sweep_locks_is_left_intact (thread timing, passed alone and on rerun). Both go to the S11-017 flake list.
Validation: make check exit 0; make test-unit 2331 passed; make test-integration exit 0 on rerun (921 passed); make repo-checks 8/8; make test-e2e exit 0 (3 of 3, 535 each; first e2e attempt failed on sibling-marker trigram, fixed by the partial-input rule).
Next: S11-014e (REFRESH_LEXICAL; advisor design review first).

Issue: S11-014e (advisor design review, Opus): copy-generation path accepted. New BUILDING generation and extraction row per refresh (copy parser fields and object keys, no object IO), chunks re-inserted through insert_chunks_batch (new lexical vectors and identifier rows), embeddings copied by INSERT..SELECT joined on ordinal (no model call), generation_embedding_status NOT copied (publication inserts COMPLETE), publication with expected_active_generation_id check-and-swap; two-phase claim (indexing first, refresh capped by DKMS_REFRESH_LEXICAL_MAX_LEASED default 1); dispatch by JobKind; run_key uuid5(source_generation_id, lexical_fp); uq_processing_jobs_one_active_per_version unchanged; search_vector_simple stays nullable (no NOT NULL, no NOT VALID check). Open risks R1-R5 recorded in the advisor report (structured_json key shared with a retired generation; keyword superset to confirm on golden queries; pending backlog blocks user reindex, use waves; identifier_patterns drift API vs worker; design says in place, as-built is copy).
Sub-tickets: e1 migration 0009 + fingerprint write; e2 JobLease.kind, dispatch, two-phase claim; e3 copy path service/handler and publication check-and-swap; e4 backfill CLI, runbook, ADR; e5 end-to-end refresh tests.

Issue: S11-014e1 — Status: ACCEPTED (driver reviewed trigger design and write path)
Files: migrations/{sql,versions}/0009_generation_lexical_fp.*, checksums.json (0009 reblessed while unreleased), models/indexing.py, application/{pipeline,indexing_service}.py, repositories/indexing.py (required lexical_fingerprint), ADR-014 addendum, tests (integration 32 new, unit 20 new; HEAD pins).
Decisions: index_generations.lexical_fingerprint char(64) NULL; new trigger refuses any change of the value for every role and status (the 0003 guard does not cover BUILDING rows); NULL means stale; downgrade drops only the column objects. RENUMBERING: S11-015a currency migration is now 0010, S11-016b erasure migration is 0011.
Validation: make check exit 0; make test-unit 2351 passed; make test-integration exit 0 (953 passed); checksums --check exit 0 (18); make repo-checks 8/8. Not run: make test-e2e (no behavior change on the search path), mutation probe on the new trigger.
Next: S11-014e2.

Issue: S11-014e2 — Status: ACCEPTED (driver reviewed both claim statements, lock and cap; reran make check and make test-unit on the final tree)
Files: domain/jobs.py (JobLease.kind), repositories/jobs.py (REFRESH_CLAIM_SQL, advisory lock key 0x444B4D5352464C31), application/job_queue.py (two-phase claim), worker/dispatch.py (KindDispatchHandler, placeholder refresh handler), worker/{wiring,main,scheduler}.py, config.py (DKMS_REFRESH_LEXICAL_MAX_LEASED default 1, 0 disables), telemetry/metrics.py (two new dead-job codes), docs, tests (unit 28, integration 20; JobLease constructions in existing tests updated).
Decisions: index jobs always win (a refresh is not claimed while any index job is due, even one another transaction has locked); cap counts live leases database-wide; lock and claim are separate statements so the count sees the previous claim.
Probe: removing the advisory lock fails the deterministic lock-wait test (the threaded race test alone did not detect it). Not probed: the index-first NOT EXISTS guard.
Note: tests/integration/test_migration_0008.py test f exercises raw CLAIM_SQL, which still excludes REFRESH_LEXICAL; its name remains true only for CLAIM_SQL.
Validation: make check exit 0; make test-unit 2379 passed; make test-integration exit 0 (973 passed); make repo-checks 8/8; make test-e2e exit 0 (3 of 3, 535 each).
Next: S11-014e3 (copy-generation handler and publication check-and-swap).

Issue: S11-014e3 — Status: ACCEPTED (driver reviewed copy SQL, publication guard, failure paths; blocker resolved by driver decision)
Files: application/refresh_lexical_service.py, worker/refresh_lexical.py (real handler replaces the placeholder), repositories/{indexing,jobs}.py (source reads, copy_embeddings_batch INSERT..SELECT joined on ordinal and content hash, fenced succeed), application/publication_service.py (expected_active_generation_id guard under the version lock, GENERATION_MISMATCH), adapters/parsing/artifact.py (rebind_artifact), worker/{dispatch,wiring}.py, telemetry/metrics.py (new dead-job codes), docs (ADR-014 addendum, contracts, environment), tests (unit and integration for copy, rebind, kill mid-copy, lease theft, mismatch, tenant isolation, reconciler cleanup of a failed claim).
Driver decision (blocker): the first version reused the source structured_json key, so GET extraction returned 500 for a refreshed version (ReadService identity check). Chosen: option (a), one explicit object read of the source artifact and one write of a rebound copy under the NEW generation's own key (no transaction open during IO; no parsing, chunking or embedding; chunk ids = uuid5(new extraction id, ordinal)). The read-path identity check stays strict. This also resolves advisor risk R1.
Handoff to S11-014e4: the enqueuer must set the refresh job's pipeline_fingerprint to the SOURCE generation's pipeline_fingerprint (the preflight refuses a mismatch).
Validation: make check exit 0; make test-unit 2463 passed; make test-integration exit 0 (996 passed, 0 xfail); make repo-checks 8/8; make test-e2e exit 0 (3 of 3, 535 each; e2e creates no refresh jobs). Not run: mutation probes of copy, rebind and guard.
Next: S11-014e4 (backfill CLI and enqueue, runbook, ADR).

Issue: S11-014e4 — Status: ACCEPTED (driver reviewed the guarded INSERT: source fingerprint, key, predicates repeated, ON CONFLICT without target)
Files: cli/refresh_lexical.py (enqueue [--apply --limit --tenant-id --retry-dead --page-size], status; runtime DSN only; dry run in a READ ONLY transaction; counts-only output), application/refresh_lexical_backfill.py, repositories/refresh_backfill.py, domain/audit.py (REFRESH_LEXICAL_ENQUEUED, actor system:reconcile), docs/runbooks/{refresh-lexical-backfill,README}.md, ADR-014/contracts/environment/README, tests (unit 56, integration 15 incl. end to end legacy -> enqueue -> worker refresh -> current).
Driver decisions: archived documents are refreshed too (harmless, no exclusion); audit actor system:reconcile accepted; --limit bounds eligible versions per run; waves for R3.
ACKNOWLEDGED RISK (ADR-014 decision 6): once any REFRESH_LEXICAL job exists, migration 0008 cannot be downgraded in place (its downgrade refuses by design; processing_jobs has no DELETE); rollback after the first enqueue is roll-forward or restore. Documented in the runbook.
Open: R4 (API vs worker DKMS_IDENTIFIER_PATTERNS drift) has no runtime guard, documented only; e3 helper _stage_legacy calls monkeypatch.undo() on the shared fixture (footgun, S11-017 cleanup with moving helpers to helpers_indexing).
Validation: make check exit 0; make test-unit 2519 passed; make test-integration exit 0 (1011 passed); make repo-checks 8/8. Not run: make test-e2e, mutation probes.
Next: S11-014f (golden corpus extension and gates).

Issue: S11-014f — Status: ACCEPTED WITH OPEN ITEM (real-model Stage 1.1 gates NOT EVALUABLE; keyword gates enforced and passing)
Files: eval/{corpus/build.py,corpus/manifest.json,queries.json,loader.py,metrics.py,runner.py,stage_1_1.py,baseline_stage1.json}, docs/evaluation.md, tests (integration test_eval_lexical_s11_014f, unit test_eval_stage_1_1).
Corpus: 10 -> 35 documents (GENERATOR_VERSION mvp-031a-2), 32 -> 80 queries (Stage 1 objects unchanged, pinned by hash). Edited pins: test_eval_corpus_regen document mix, identifiers test kind map, corpus_sha256, runner SEARCH_LIMIT 10 -> 50.
Measured (keyword, real PostgreSQL): Recall@10 1.00 (47 scored; Stage 1 reproduction 0.66), exact_id_accuracy 1.00 (20), accent_recall@10 1.00 (12), english_regression 0 violations (6), identifier_negative_clean pass. Real models (make test-ml): MVP-031 acceptance passed, Recall@10 1.00 (74), accent 1.00, exact-ID 1.00, no Stage 1 rank changed; latency p50/p95 37.8/251 ms.
OPEN (not claimed passed): the real-model Recall@10-vs-Stage-1 gate and per-query English gate have no real-model Stage 1 baseline (MVP-031 recorded Recall@5 only), so the runner fails closed and make test-ml exits non-zero. Closing it needs a Stage 1 code run on this corpus; deferred to S11-017.
Known: eval mypy has 16 pre-existing errors (make check covers src only); API caps version_ids at 20, history queries list the 10 Stage 1 versions; GP-form tie group rule in exact-ID gate.
Validation: make check 0; make test-unit 2614 passed; make test-integration 0 (1012 passed); make repo-checks 8/8. Not run: make test-e2e, make verify.
Next: S11-015a (migration 0010; backlog doc renumbering 0010/0011).

Issue: S11-015a — Status: ACCEPTED (driver reviewed the 0010 SQL, grants and downgrade)
Files: migrations/{sql,versions}/0010_validity_relations.*, checksums.json (20 entries), tests/integration/test_migration_0010.py (25), ADR-014 addendum, backlog renumbering (0010 validity, 0011 purge). HEAD_REVISION pins in test_migration_0001..0009 and conftest moved to 0010; test_migration_0007 snapshot() now selects the 16 0001 document columns; test_migration_0009 targets its own revision instead of head.
Behaviour: documents.valid_from/valid_to + ck_documents_valid_range; dkms_runtime gets UPDATE on those two columns only; document_relations with composite tenant FKs, no-self CHECK, PK, target index, runtime SELECT/INSERT/DELETE (no UPDATE). Downgrade never refuses and loses all relations and validity dates (documented).
Open for S11-015b/c: ORM models for the new columns/table (plus ORM-vs-DB column test); no no-update trigger on relations (grants only).
Validation: make check 0; make test-unit 2614 passed; make test-integration 0 (1037 passed); make repo-checks 8/8; checksums --check 0. Not run: make test-e2e, mutation probes.
Next: S11-015b (currency block and stale_result_count).

Issue: S11-015b — Status: ACCEPTED (driver reviewed the join and the unchanged predicates; one driver decision applied)
Files: domain/currency.py, adapters/db/currency.py (LEFT OUTER join on current_version_id, composite tenant key), api/schemas/currency.py, search_service/read_service/reads.py, api/v1/{search,reads}.py, ORM DocumentRow validity columns + DocumentRelationRow, docs (ADR-014, contracts, api, openapi additive), tests (unit 33, integration 14 + ORM mapping test). scope.py untouched.
Behaviour: every search hit and GET /v1/documents/{id} carry the currency block (is_latest_version, current_version_number, newer_version_status when not latest, valid_from/valid_to); SearchResponse.stale_result_count counts returned non-latest hits. legally_superseded and validity_status are NOT present yet (S11-015d/e).
Driver decision: READY current revision omits newer_version_status (publication sets READY with the pointer, so it is a historical hit, not pending). Worker had mapped READY to PROCESSING; changed, tests and docs updated.
Edited existing pins: test_api_search_wiring, test_api_reads_wiring, contract schema tests and two snapshots (additive), docs/openapi.json (required arrays + GET document response model).
Validation: make check 0; make test-unit 2648 passed; make test-integration 0 (1052 passed on the worker's tree; after the READY change the currency tests were re-run, exit 0); make repo-checks 8/8 (before the READY change, no schema effect); worker make test-e2e 3 of 3. Not run: mutation probes, EXPLAIN/p95 (S11-015f).
Next: S11-015c (PATCH validity, relations endpoints, audit).

Issue: S11-015c — Status: ACCEPTED (driver reviewed the relation repository: the read predicate is applied only to the other end; writes locked FOR NO KEY UPDATE on the source)
Files: domain/{validity,relations}.py, adapters/db/repositories/relations.py, application/document_relation_service.py, api/{schemas,v1}/relations.py, PATCH /v1/documents/{id} (visibility, valid_from, valid_to; renamed set_visibility -> update), upload metadata valid_from/valid_to, audit DOCUMENT_VALIDITY_CHANGED / DOCUMENT_RELATION_ADDED / DOCUMENT_RELATION_REMOVED, docs (ADR-014, contracts, api, openapi), tests (unit 55, integration 21, security 9, e2e authz matrix +168 cases). scope.py untouched, no migration.
Driver decisions: DELETE relation also requires READ on the target (no existence leak); relation list unpaginated and not audited; 409 uses HTTP_ERROR; 202 upload response unchanged; PATCH body visibility now optional in OpenAPI (server still rejects null and empty body).
Edited existing pins: two contract snapshots (additive), authz matrix route count 22 -> 25 and the e2e world scratch-relation setup.
Not covered: live race test for reverse-direction relation creates (lock SQL pinned by unit test only); mutation probes.
Validation: make check 0; make test-unit 2703 passed; make test-integration 0 (1082 passed); make repo-checks 8/8; make test-e2e 3 of 3 (703 each).
Next: S11-015d (legally_superseded only via readable documents).

Issue: S11-015d — Status: ACCEPTED (driver reviewed the EXISTS and the scope.py change line by line)
Files: adapters/db/scope.py (document_read_predicate gained an optional entity argument, default DocumentRow, same terms), adapters/db/currency.py (legally_superseded_exists, correlated by tenant and id, SUPERSEDES/REPEALS only, source judged by document_read_predicate on an alias), domain/currency.py, api/schemas/currency.py, reads.py, read_service.py, search_service.py, docs (ADR-014, contracts, api, openapi additive), tests (integration 16, security alias test, unit).
Behaviour: currency.legally_superseded is true iff a readable source (caller's read predicate) has SUPERSEDES or REPEALS to the document; omitted otherwise (design example shows false, acceptance says absent; we omit). stale_result_count counts non-latest OR superseded once per result. The EXISTS is a SELECT column only; the WHERE of search and document statements is unchanged (pinned).
Probe: replacing the read predicate in the EXISTS with a non-null test fails 4 tests; restored and verified.
Planner note for S11-015f: for tenant-wide search the planner hashes the tenant's SUPERSEDES/REPEALS rows once per statement instead of probing per hit; bounded by relation rows, measure in the p95 test.
Edited existing tests (forced): test_currency.py (mapping, split rejection test, add_currency signature, where-clause comparison), search_response snapshot (+1 optional property).
Validation: make check 0; make test-unit 2706 passed; make test-integration 0 (1100 passed); make repo-checks 8/8; make test-e2e 3 of 3 (703 each).
Next: S11-015e (validity_status, as_of, filters.valid_on).

Issue: S11-015e — Status: ACCEPTED (driver reviewed valid_on_predicate: NULL-safe, inclusive valid_to, applied in _constrain, not in document_read_predicate)
Files: domain/currency.py (pure validity_status), application/tenant_calendar.py (injectable clock, DKMS_TENANT_TIMEZONE, default UTC, validated at Settings construction), scope.py (valid_on_predicate, SearchScope.valid_on), search/read services, api schemas and routes (SearchRequest.as_of, filters.valid_on, response as_of, GET /v1/documents/{id}?as_of=, GET /v1/documents?valid_on=), docs (api, contracts, environment, ADR-014, openapi additive, .env.example), tests (unit 58, integration 23).
Behaviour: currency.validity_status always present (IN_FORCE, NOT_YET_IN_FORCE, EXPIRED, UNKNOWN); valid_on keeps IN_FORCE and UNKNOWN; as_of and valid_on both given and different is 422; one deployment-wide time zone, not per tenant.
Open choice: SEARCH_EXECUTED audit filter_counts does not count valid_on (recorded in ADR-014).
Edited existing tests (forced): test_currency, test_api_search_wiring, test_api_reads_wiring, contract schema tests, three snapshots (additive), test_currency_s11_015b exact dict pins (+validity_status). test_validity_status_is_not_accepted_in_stage_1_1 became a required-enum test.
Validation: make check 0; make test-unit 2764 passed; make test-integration 0 (1123 passed); make repo-checks 8/8; make test-e2e 3 of 3 (703 each). Not run: mutation probes of valid_on and the status function.
Next: S11-015f (acceptance tests, p95 overhead < 10%).

Issue: S11-015f — Status: ACCEPTED (scope reduced by the user: performance work moved to backlog; DKMS-015 p95 < 10% NOT MEASURED, NOT claimed)
Files: docs/evidence/s11-015-acceptance.md (13 acceptance bullets mapped to tests; p95 row reads MOVED TO BACKLOG, NOT MEASURED), tests/integration/test_currency_chain_s11_015f.py (2: HTTP chain v2 QUEUED, PROCESSING, FAILED, then published; inverted validity range 422 with no state change), backlog doc (Backlog section: S11-000b smoke and performance tests, user-led).
Not run: p95 and EXPLAIN of the legally_superseded EXISTS (the ADR-014 planner note stays unverified), hybrid end to end with real models, mutation probes of the new tests.
Validation: make check 0; make test-unit 2764 passed; make test-integration 0 (1125 passed); make repo-checks 8/8.
S11-015 (a-f) complete except the backlogged performance gate.
Next: S11-016a (data inventory).

Issue: S11-016a — Status: ACCEPTED (audit only; no production code changed)
Files: docs/data-inventory.md (17 tables, 190 columns, object roots, log streams, caches, metrics, backups, 29 ranked findings: High 4, Medium 13, Low 5, Info 7), tests/integration/test_data_inventory_s11_016a.py (3: schema table and column set equals the doc, object-key symbols equal the doc; negative probes by the worker fail as expected), compose.test.yaml (one read-only bind mount of the inventory file into the test service, driver accepted).
High findings: F-01 unhandled DB error prints SQLAlchemy bind values (title, metadata) on uvicorn.error (reproduced; fix hide_parameters, S11-016c); F-02 READY generations, chunks, extractions cannot be deleted (triggers; runtime has no DELETE on 10 tables); F-03 title and original_filename are NOT NULL, immutable, so no tombstone; F-04 upload_operations keeps unsalted SHA-256 over title and metadata, is never deleted; design 3c names a non-existent idempotency_keys.
Driver scoping decision: F-02, F-03, F-04 are purge-EXECUTION obstacles (Stage 2). S11-016b stays at purge_state, legal_hold and the read predicates; the obstacles go into ADR-015 (S11-016e) as decisions for Stage 2, not into 0011.
Routing: 016b F-19 optional only; 016c F-01, F-05, F-06, F-07, F-12, F-16, F-18, F-20; 016d as-built prefixes, derived_document_prefix (F-08), title copies (F-15), upload_operations and processing_jobs in the plan; 016e F-09, F-10, F-13, F-14, F-17 and the errata (design prefix tenants/<t>/documents/<id> is wrong, as-built originals/ and derived/).
Not run: bucket scan (no populated bucket), nginx error log (needs gateway image), real deployment versioning, backups, WAL, replicas, e2e log scan (S11-016f).
Validation: make check 0; make test-unit 2764 passed; make test-integration 0 (1128 passed); make repo-checks 8/8.
Next: S11-016b (migration 0011).

Issue: S11-016b — Status: ACCEPTED (driver reviewed 0011 SQL, the two scope.py predicates and each raw-SQL gate)
Files: migrations/{sql,versions}/0011_purge_readiness.* (purge_state TEXT NULL with CHECK PURGE_REQUESTED|PURGED, legal_hold BOOLEAN NOT NULL DEFAULT false; no grant, trigger or index; checksums 22), scope.py (purge gate is the second top-level AND term of document_read_predicate and document_write_predicate, applies to admins too, alias kept), raw-SQL gates in repositories indexing, publication, processing, refresh_backfill, ORM mapping, tests (migration 23, purge readiness 16, authorization SQL guard +3), docs (data-inventory machine blocks 192 columns, contracts, ADR-014 addendum with a 57-row reader audit).
Behaviour: a document with any purge_state is a uniform 404 for owner, admin and other members on every read and write surface; queued index jobs fail SOURCE_UNAVAILABLE, refresh preflight refuses, publication refuses (VERSION_STATE), backfill skips; legal_hold is stored only. Reconciler keeps operating on purged rows on purpose (Stage 2 relies on it).
Mutation probes (restored): read predicate 8 tests fail, write predicate 6, publication lock 2, source load 2, backfill join 1, active_evidence 1. Not probed: chunk_page gate, refresh source read gate.
Edited existing tests: HEAD pins moved to 0011 (conftest, migration tests 0001-0008), authorization SQL text pins gained the purge term, test_currency EXISTS text pin.
Open for ADR-015 (S11-016e): (1) dkms_runtime has table-level INSERT on documents, so a runtime INSERT could set purge_state or legal_hold; the app never does; decide column-level grant or a Stage 2 guard. (2) Downgrading 0011 after a purge was requested makes the document readable again; not a rollback option once Stage 2 purge starts. (3) A purge mid-flight leaves BUILDING generation rows until the reconciler fails them; Stage 2 purge must delete those derived rows too.
Validation: make check 0; make test-unit 2764 passed; make test-integration 0 (1170 passed); make repo-checks 8/8; make test-e2e 3 of 3 (703 each). Not run: make test-ml, make verify.
Next: S11-016c (leak fixes F-01, F-05, F-06, F-07, F-12, F-16, F-18, F-20).

Issue: S11-016c — Status: ACCEPTED (driver reviewed the temp-dir sweep safety rule and the cache-control middleware; mutation probes per fix reported)
Fixed (inventory section 9 updated): F-01 hide_parameters plus uvicorn logs through the DKMS JSON handler with RedactingFilter (telemetry/uvicorn_log_config.json); F-05 access log without query string (AccessLogPathFilter, no route change); F-06 user= and tenant= removed from the nginx log format; F-07 shared startup sweep (adapters/temp_dirs.py: real dirs only, no symlinks, mtime > 1 h) for dkms-parse-*, dkms-stage-* in the worker and dkms-upload-* in the API; F-11 log_error_verbosity=terse in compose.yaml and compose.test.yaml (measured: one DETAIL line before, none after); F-12 artifact cache key includes document_id plus invalidate(document_id); F-16 parse stderr as byte count only; F-18 gateway error_log warn -> crit (leak reproduced before); F-20 Cache-Control private, no-store on /v1 JSON and problem responses (OpenAPI unchanged).
Driver decisions: (1) nginx error_log crit accepted: connection and upstream error lines are no longer written, status stays visible in the access log; (2) PostgreSQL STATEMENT lines still show literal values for simple-protocol statements (app uses bind params); log_min_error_statement deferred to ADR-015; (3) Cache-Control not documented per route in OpenAPI; (4) ADR-015 inputs: log retention windows, cache TTL for purge, log_min_error_statement. Residual: cli seed-profile engine and migrations/env.py do not set hide_parameters.
Edited existing tests: test_artifact_cache (signature), test_worker_main (sweep rename), tests/gateway/test_gateway.py (markers lower case and in the path, +2 tests), scripts/ci-gateway.sh (new host checks exit 6, 7, 8).
Found during work: the access-line redaction masks mixed-case long tokens, so the first upper-case gateway markers were redacted and a denial check would have passed blindly; fixed with lower-case markers and pinned by a unit test.
Validation: make check 0; make test-unit 2793 passed; make test-integration 0 (1176 passed); make repo-checks 8/8; make test-e2e 3 of 3 (703 each); make test-gateway 0 (80 passed). Not run: make test-ml, make test-s3-provider, make verify.
Next: S11-016d (dkms purge-plan).

Issue: S11-016d — Status: ACCEPTED (driver reviewed the repository SQL: SELECT-only, key columns, every statement tenant-filtered; read-only transaction first statement)
Files: cli/purge_plan.py, application/purge_plan.py (single verdict mapping cross-checked against the inventory), adapters/db/repositories/purge_plan.py, ObjectStore port additions (list_objects, list_object_versions, StorageVersionsNotListable) and S3 implementation, keys.derived_document_prefix (F-08), docs (runbook purge-plan, README, environment, contracts, ADR-014 addendum, inventory status lines for F-08, F-10, F-13, F-15, F-19), tests (unit 79, integration 9).
Behaviour: `python -m dkms.cli purge-plan --tenant-id T --document-id UUID`; runtime DSN; REPEATABLE READ, READ ONLY transaction ending before bucket IO; document must exist in the tenant (exit 1, no plan otherwise); report lists 17 inventory tables plus the unattributed audit row, objects found/missing/orphans with prefix listing and bucket versions (or an explicit "not enumerated" reason), legal hold flag, 16 not_enumerable external categories. Ids and keys only; 8 planted markers (title, filename, metadata, description, reference, chunk text, identifier text) absent from output.
Evidence: DB and bucket byte-identical before and after two runs (MD5 over all tables, ETags); independent owner-SQL and raw boto3 check matches for 13 places and the object sets. Probes: verdict change and a non-READ-ONLY statement each fail a test.
Driver confirmations: withheld non-builder keys; tenant_id printed; no --json-only; upload_operations located by document_id; originals listed under the document prefix.
Open: production bucket versioning state (F-10) must be recorded before a purge relies on the plan; the "not enumerated" path is tested only with a stubbed client (SeaweedFS behaviour unverified, profile not run); fixture checks cover one document (the 100% scan is S11-016f).
Validation: make check 0; make test-unit 2883 passed; make test-integration 0 (1185 passed); make repo-checks 8/8. Not run: make test-e2e (no API change), make test-gateway, make test-ml, make verify.
Next: S11-016e (ADR-015 and backup-retention, drafted by the advisor), then S11-016f.

Issue: S11-016e — Status: ACCEPTED AS PROPOSAL (documentation only; no policy decided)
Files: docs/adr/015-erasure-readiness.md (drafted by the Opus advisor, finalized by the driver; status PROPOSED), docs/runbooks/backup-retention.md, docs/data-inventory.md (S11-016e status paragraph).
Content: errata E1-E5 to design 5.5 (as-built prefixes, upload_operations not idempotency_keys, ADR number clash with 013); Stage 2 options for F-02 (recommended: dkms_purge role with a role-and-row-state exception in each guard), F-03 (recommended: placeholder tombstone values; correction: only original_filename is immutable) and F-04 (recommended: purge deletes the document's upload_operations rows after the idempotency window); ADR-014 S11-016b open items; crypto-shredding decision point (not in Stage 1.1); retention parameters; what Stage 1.1 does not guarantee.
DECISION-NEEDED-FROM-USER (nothing decided): retention windows, F-14 owner/creator in the tombstone, crypto-shredding, log_min_error_statement=PANIC, cache TTL for purge. Not verified by the drafter: idempotency TTL default, a possible reverse generation trigger in 0003.
Validation: documentation only; make check not affected beyond the inventory test (re-run below).
Next: S11-016f (purge-plan vs independent scan 100%; log and audit scan of an E2E run).

Issue: S11-016f — Status: ACCEPTED (strict completeness test passes without edits to its expectations; the one finding was fixed in the plan, not hidden)
Files: tests/integration/test_purge_plan_complete_s11_016f.py (10), tests/e2e/{log_hygiene.py,test_log_hygiene_s11_016f.py}, tests/gateway/test_gateway.py (+1), scripts/{ci-e2e.sh,ci-gateway.sh} (new host hygiene checks, exit 6 and 9), tests/unit/test_purge_plan_s11_016f.py (6), docs/evidence/s11-016-acceptance.md, inventory and ADR-014 addenda.
Bullet 1 (purge-plan vs independent scan): independent DB scan (information_schema FK walk, uuid-column rule, case-insensitive text search of all text/json/jsonb/uuid columns) and raw boto3 ListObjectVersions over the whole bucket equal the plan in both directions for a rich fixture (3 versions incl. a refreshed one and a FAILED generation, 2 collections, relations both ways, idempotent upload plus replay, reindex, searches, orphan and missing objects, two negative controls). Comparator controls prove the comparators detect a planted drop, invention and orphan removal. MET for the fixture document, not proven for every document; the scan rules are the same author's, pinned by docs and unit tests.
F-30 (new, Low): the scan found an audit row (DOCUMENT_RELATION_ADDED on the other document, this document only in metadata.target_document_id) that the plan did not list. Driver decision: widen the plan. purge-plan now lists audit rows naming the document through the four identifier metadata keys the writers use (target_document_id, version_id, job_id, generation_id; pinned by an AST walk of every metadata literal under src/dkms), verdict KEEP (identifiers and action codes, accountability record). Inventory 2.3 and F-13 updated.
Disclosed edits: test_purge_plan_s11_016d forbidden-column check now covers the SELECT list (the new statement names metadata in its filter and returns only id, action, document_id; each statement must still start with SELECT); the 016f test helper compares the non-document audit rows with the new place.
Bullet 2 (log and audit scan): API log (all starts), worker logs (three starts incl. SIGKILL and lease recovery), audit_events, processing_jobs, upload_operations, document_versions error columns, PostgreSQL server log and Compose logs, gateway access and error logs, pytest output of each e2e run: no title, filename, description, metadata value, chunk text, query text or reference value found, with planted-marker positive controls (control found 6 times in compose.log). NOT scanned: real OCR and real BGE-M3 (text parser and fake embedder used), production log sinks, Docker and host logs, backups, WAL, replicas, object versions outside the test bucket, base64 and JSON-escaped forms. No mutation probe of the S11-016c production fixes was run.
Validation: make check 0; make test-unit 2889 passed; make test-integration 0 (1195 passed); make repo-checks 8/8; make test-e2e 3 of 3 (706 each, host log hygiene exit 0); make test-gateway 0 (81 passed, before the F-30 change which does not touch the gateway). Not run: make test-ml, make verify.
S11-016 (a-f) complete. Policy decisions of ADR-015 remain PROPOSED.
Next: S11-017 (regression, rehearsal, release gate).

Issue: S11-017a — Status: ACCEPTED (migration rehearsal; synthetic Stage 1 data, not a copy of a real database)
Files: tests/integration/test_migration_rehearsal_s11_017a.py (2), docs/evidence/s11-017-rehearsal.md, docs/runbooks/migration-rehearsal.md (+ README row). No production code or migration changed.
Method: Stage 1 baseline = commit f05e781 (last commit at head 0004). DB migrated to 0004 with the real alembic CLI and seeded in Stage 1 row shapes (17 documents, 18 versions incl. FAILED and BUILDING, 18 generations, 42 chunks from the golden corpus, fake 1024-dim embeddings, 21 jobs incl. 2 DEAD, uploads, audit, collections). BEFORE = raw SQL repeating the Stage 1 predicates at 0004 (no app code), AFTER = the current SearchService. 23 queries x 4 identities = 89 cases.
Results: upgrade to 0011: 89/89 cases equal (chunk ids, order, exact float scores) and 4/4 searchable sets equal; 0004-column digests of every table unchanged by upgrade and by downgrade to 0004; re-upgrade equal. Oracle cross-check outside CI: the real Stage 1 code from f05e781 against a 0004 copy gives identical sets, ids and scores for all 89 cases (validates the BEFORE SQL). REFRESH_LEXICAL on 2 documents: 2 jobs SUCCEEDED with exactly 2 object reads and 2 writes, keyword results a superset, non-refreshed hits identical; the only gain was the accent form "edificacion" (alice and ops, es-07). Downgrade to 0004 with a refresh job is refused ("cannot downgrade 0008 while REFRESH_LEXICAL jobs exist") atomically across 0011..0008 (full-state fingerprint identical); downgrade to 0008 works; data loss asserted per migration (0011 purge/legal_hold, 0010 validity and relations, 0009 fingerprints, 0008 identifiers and simple vectors, 0006 epoch columns, 0005 generation status recreated).
Driver decisions on the findings: (1) the current application cannot run below 0011, so API and worker MUST be stopped before any downgrade below 0011 (runbook says so; recorded here, no code guard added); (2) a database-only copy is not enough for REFRESH_LEXICAL: the copy bucket must hold the same keys (runbook step 2; the missing-object path REFRESH_SOURCE_INVALID was NOT exercised); (3) design observation: Stage 1 'spanish' already folds many accents through Snowball, so the measured gain of dkms_es is narrower than the design sentence; some forms still missed Stage 1 ("zonificacion publica"); (4) after a downgrade to 0009 and re-upgrade every generation is stale and the backfill must run again.
Not run: a real Stage 1 database copy or pg_dump/restore (procedure written, not executed), make test-e2e, test-ml, test-s3-provider, test-gateway, real-model gate. Fake embeddings: retrieval quality not claimed.
Validation: make check 0; make test-unit 2889 passed; make test-integration 0 (1197 passed); make repo-checks 8/8.
Next: S11-017b (matrices, flakes, helper cleanup), 017c (OpenAPI diff, runbooks), 017d final ledger.

Issue: S11-017b — Status: ACCEPTED (test-only and docs; no production, migration or API change)
Files: docs/evidence/s11-017-matrix.md (31 rows: 18 Stage 1, 13 Stage 1.1; 106 cited references, 105 PASSED in run logs, 1 NOT RUN), docs/evidence/s11-017-flakes.md, tests/integration/helpers_{audit,currency,queue,refresh_lexical,worker_pipeline}.py and tests/unit/helpers_scheduler.py (pure moves; no test module imports another test module any more), _stage_legacy footgun fixed at the source (own MonkeyPatch context), two flake fixes.
Gates run: make verify exit 0 (check; unit 2889; integration 1197 passed, 1 deselected ml test; e2e 3 of 3, 706 each, log hygiene 0); make repo-checks 8/8; make test-gateway 0 (81 passed); make test-s3-provider 0 (39 passed, SeaweedFS pinned by digest; a test server, not a production provider); make test-ml exit 2 by design: ml tests 54 passed, then the eval runner fails closed (accent_recall_at_10 1.00 and exact_id_accuracy 1.00 pass; english_regression and recall_at_10_not_below_stage_1 NOT EVALUABLE, no real-model Stage 1 baseline). Integration count identical before and after the helper move (1197; node ids equal after UUID normalisation). Two earlier verify attempts failed on defects the worker introduced in the helper move and were fixed (disclosed).
Flakes (both reproduced under CPU stress, root-caused, fixed test-side, assertions unchanged): test_child_is_killed_when_its_parent_is_sigkilled failed with ProcessLookupError (ESRCH) inside _alive (pre-fix 1/30 under 16 CPU burners, post-fix 30/30 and 30/30); test_uploader_that_finalizes_before_the_sweep_locks_is_left_intact failed because the uploader committed before the sweep scanned (pre-fix 2/30 under stress, post-fix 30/30; the uploader now waits for the sweep's scan event). Samples of 30 are small; the claim rests on the code change.
Not run: make test-ml-integration (real BGE-M3 worker kill and reindex, deselected from make test-integration); real OCR beyond make test-ml; backup/restore demo; TLS, real auth provider, upload scanning. Performance rows: moved to backlog by the user, not measured. Design row "second ACTIVE generation insert" maps to the version pointer plus immutability rejects (ADR-014: ACTIVE is derived).
Next: S11-017c (OpenAPI diff, runbooks, README flows).

Issue: S11-017c — Status: ACCEPTED (docs, scripts and tests only; no production, migration or OpenAPI change)
Files: scripts/openapi_compat.py (stdlib; rules in the docstring; BREAKING vs ADDITIVE), tests/unit/test_openapi_compat_s11_017c.py (112), tests/fixtures/openapi_stage1_f05e781.json (verbatim from f05e781, hash-checked), docs/evidence/{s11-017-openapi-diff.md,s11-017-stage1-client.md}, docs/runbooks/{dead-jobs.md,visibility-changes.md} (+ index, backup-retention now indexed), README API section (Stage 1.1 flows), docs/api.md factual gaps (sharing gate 403, Content-Digest and 48 h replay window, PATCH collections 403, accent folding for new vs legacy chunks, partial identifier matching).
Backward compatibility: OpenAPI Stage 1 (f05e781) -> current: 0 BREAKING, 36 ADDITIVE (sensitivity: reversed comparison gives 31 BREAKING). Known changes classified by the rules, not special-cased.
Stage 1 client check (PARTIAL): the Stage 1 tests/contract and tests/unit, unmodified, run against the current src: 1726 passed, 96 failed, 31 errors; control against Stage 1 src 1852 passed, 0 failed. All 127 non-passing classified: internal constructors that gained required fields (JobLease.kind, CollectionFacts.visibility, currency), moved helper, test fakes lacking new arguments, additive OpenAPI snapshot drift, intended behaviour (visibility now accepted), ADR-014 changes (parser timeout 300 to 240, fingerprint schema 2 to 3); none a real client incompatibility. NOT RUN: Stage 1 tests/integration, e2e, security, gateway against an isolated 0004 database.
Driver decisions on the findings: (1) PATCH visibility schema allows null while the server returns 422: left as is, would need its own ticket; (2) Content-Digest is not declared in OpenAPI (the diff cannot see it): left open, recommend declaring it as an optional header; (3) ADR-014 typo PARSER_TIMEOUT corrected to PARSE_TIMEOUT by the driver; (4) README status and make-target table were stale and were corrected by the driver (Stage 1.1 status, real targets, demo still a stub); (5) scripts/openapi_compat.py is not linted by make check (Makefile out of scope here): recorded; (6) runbook facts: no API route enqueues REFRESH_LEXICAL; the gateway request id is not the audit request_id.
Validation: make check 0; make test-unit 3001 passed; make repo-checks 8/8. Not run: make test-integration (nothing it runs was touched).
Next: S11-017d (final ledger, real-model baseline decision).

Issue: S11-017e — Status: ACCEPTED (closes the two NOT EVALUABLE gates of S11-014f)
Files: eval/baseline_stage1.json (measurements.real_model_full: Stage 1 code at f05e781 on the 35-document corpus and 74 scored queries, real BAAI/bge-m3 and real parsers; Recall@10 0.783784 = 58 of 74, per-query hit_at_10, provenance), tests/unit/test_eval_stage_1_1.py (shape test pinning query ids and corpus hash to the committed corpus), docs/evaluation.md, docs/evidence/s11-017-real-baseline.md.
Method: git archive of f05e781 mounted over the repo's compose with a scratch-only override (PYTHONPATH), migrated to 0004, same runner and corpus, no harness adaptation, eval code, corpus and thresholds untouched.
Results (current code, make test-ml attempt 2, exit 0): recall_at_10_not_below_stage_1 1.000 (74 of 74) versus baseline 0.784: passed; english_regression 6 of 6, 0 violations: passed; exact_id_accuracy 1.00 (20), accent_recall_at_10 1.00 (12), identifier_negative_clean pass; MVP-031 acceptance passed. 16 queries missed by Stage 1 now hit; 0 Stage 1 hits lost; the 29 MVP-031 queries hit in both with no rank change.
Observations: Stage 1 code scores 0.784 Recall@5 on the extended 74 queries, below the MVP-031 0.80 threshold that was set for the original 29; thresholds left unchanged, acceptance on the current code passes. One Stage 1 run, one current run, one host (i5-1135G7, 15 GiB); chunk ids are random so tie order can vary; Stage 1 variance unknown. models-verify was not re-run in this session.
OPEN FLAKE (not resolved): make test-ml attempt 1 exit 2: tests/ml/test_subprocess_parser.py::test_memory_cap_below_the_working_set_is_a_typed_resource_limit expected PARSE_RESOURCE_LIMIT, got PARSE_CHILD_FAILED; that test alone passed twice, and make test-ml attempt 2 passed 54 of 54. Cause unknown (subprocess_parser.py last changed in S11-016c, which stopped logging child stderr). Smallest next step: run that test repeatedly in the test-ml image with the child's exit code and exception captured.
Validation: make check 0; make test-unit 3002 passed; make repo-checks 8/8; make test-ml exit 0 on the second attempt (54 ml tests and the evaluation), exit 2 on the first (flake above).
Next: S11-017d (final ledger entry).

Issue: S11-017d — Status: ACCEPTED. STAGE 1.1 IMPLEMENTED, NOT RELEASED FOR REAL DATA.
Scope delivered (tickets S11-011 to S11-017; S11-012/013 were accepted earlier in the session): tenant visibility (PRIVATE/TENANT for documents and collections, one SQL read predicate), generations and fencing, poison jobs and idempotency, Spanish/English lexical search with identifiers and REFRESH_LEXICAL backfill, version currency and legal validity with relations, erasure readiness (purge_state and legal_hold (purge_state excludes a document from every read; legal_hold is stored and reported only), leak fixes, read-only purge-plan, ADR-015 proposal). Migrations 0005 to 0011 are reversible with the documented limits (a refresh job blocks the 0008 downgrade; downgrades below 0011 need the API and worker stopped).
Evidence in docs/evidence/: s11-015-acceptance.md, s11-016-acceptance.md, s11-017-matrix.md (31 requirement rows), s11-017-rehearsal.md, s11-017-openapi-diff.md (0 BREAKING, 36 ADDITIVE against Stage 1 f05e781), s11-017-stage1-client.md, s11-017-flakes.md, s11-017-real-baseline.md; docs/data-inventory.md; runbooks for dead jobs, visibility changes, refresh-lexical backfill, purge-plan, migration rehearsal and backup retention.
Last full gate run (S11-017b, before the later docs-only commits and the 017e baseline): make verify exit 0 (check; unit 2889; integration 1197; e2e 3 of 3, 706 each); make test-gateway 81 passed; make test-s3-provider 39 passed (SeaweedFS test server); make repo-checks 8/8. After 017c and 017e: make check 0, make test-unit 3002 passed, make repo-checks 8/8, make test-ml exit 0 on the second attempt. make verify was NOT re-run on the final tree.
NOT CLAIMED / OPEN (read this before any real-data decision):
1. "Real data ready" is NOT claimed. Open from Stage 1 and design 15.4: TLS and encrypted object storage, a real auth provider, upload scanning and quarantine, S3 provider smoke against a production provider (only a SeaweedFS test server ran), backup/restore demonstration, and MVP-033 (the demo workflow).
2. A written retention and erasure position with the data protection officer is NOT agreed: ADR-015 is PROPOSED. Policy decisions pending the user: retention windows, F-14 owner and creator in the tombstone, crypto-shredding, log_min_error_statement, cache TTL for purge. No purge executes; F-02, F-03, F-04 (purge-execution obstacles) are open for Stage 2.
3. Performance is NOT measured (moved to backlog by the user): DKMS-015 p95 overhead, the tenant-wide legally_superseded plan, other latency checks. S11-000b live smoke of the three agents is backlog too.
4. Open flake: tests/ml test_memory_cap_below_the_working_set_is_a_typed_resource_limit failed once (PARSE_CHILD_FAILED instead of PARSE_RESOURCE_LIMIT), cause unknown; make test-ml attempt 2 passed 54 of 54. The two earlier flakes (subprocess parser kill test, reconcile uploads timing test) were fixed test-side; 30-run samples are small.
5. Known limits: the migration rehearsal used synthetic data and fake embeddings, not a real Stage 1 copy (the pg_dump/restore procedure is written, not run); Stage 1 integration, e2e and security suites were not run against a 0004 database; the real-model baseline is one run per side on one host; mutation probes were done for the security-sensitive changes listed in each ticket entry and not elsewhere; make test-ml-integration (real worker kill and reindex) was not run.
6. Accepted residuals: R4 API vs worker DKMS_IDENTIFIER_PATTERNS drift has no runtime guard; a pending refresh blocks a user reindex of that version (409); documents are not exposed to ETag on GET; two OpenAPI summaries still say "private"; PATCH visibility schema allows null while the server returns 422; Content-Digest is not declared in OpenAPI; eval/ has pre-existing mypy errors and scripts/openapi_compat.py is not linted by make check; runtime INSERT on documents is table-level (can set purge_state; the app never does; ADR-015 section 3.1); the real Stage 1 search quality on the extended 74 queries is 0.784 Recall@5/10 (acceptance threshold 0.80 was set for the original 29).
Commits (S11-011c to S11-017e): 0eb1edb, fab4d97, 3ff7973, 25d22df, 98cdc70, 5bcaa27, bcd99ab, e2dbc7e, ee839fc, a65b149, 069917f, c1a8e11, a7107f7, 9c60acf, 4c97f63, 6b99251, 690f9d0, ce74398, 6e286a9, bccbd64, fccd620, 214cfd2, 286a90c, 11a41ff, 609d8ab, a62691d, 4f37c69.
Next: none scheduled. User-led backlog: performance tests and the S11-000b smoke; policy decisions for ADR-015.

Addendum to S11-017d (final-tree verification, 2026-11-14): make verify re-run on the final tree at 9347226 (clean working tree): exit 0 (check 0; unit 3002 passed; integration 1197 passed, 1 deselected ml test; e2e 3 of 3 runs, 706 passed each, host log hygiene exit 0). Artifacts: .ci-logs/verify-1794689948-3812960. This closes the "make verify was NOT re-run on the final tree" statement above. Everything else under NOT CLAIMED / OPEN is unchanged; make test-ml-integration, the Stage 1 suites against a 0004 database, and the ml memory-cap flake remain open.

Addendum to S11-017d (ml memory-cap flake, 2026-11-14): tests/ml/test_subprocess_parser.py::test_memory_cap_below_the_working_set_is_a_typed_resource_limit was run 30 times in a row in the ml container (single test, one container, log .ci-logs/memcap-loop.log): 0 failures of 30. Together with the earlier passing rerun and make test-ml attempt 2, the single failure seen (PARSE_CHILD_FAILED instead of PARSE_RESOURCE_LIMIT) has not recurred. Decision (user): leave it as open and unexplained, no code or test change. The cause is still unknown; hypothesis only: a native allocation failure under RLIMIT_AS that the child does not type. If it recurs, capture the child return code and stderr before changing anything. A PARSE_CHILD_FAILED there is retryable, so an oversized file could be retried until dead instead of failing fast.

Addendum to S11-017d (backlog, 2026-11-14): the user asked for three open evidence gaps to be added to the Stage 1.1 backlog (S11-018a make test-ml-integration; S11-018b Stage 1 integration, e2e and security suites against a 0004 database upgraded to 0011; S11-018c real pg_dump/restore rehearsal with real embeddings). See "Backlog (open Stage 1.1 evidence, not scheduled)" in docs/plan/DKMS_Stage1.1_Implementation_Issues.md. Not run; not claimed.

Addendum to S11-017d (backlog, 2026-11-14): the user asked for the open decision items to be added to the Stage 1.1 backlog (S11-019a to S11-019k: ADR-015 retention windows, F-14, crypto-shredding, log_min_error_statement, cache TTL, purge options F-02/F-03/F-04, legal-hold behaviour, OpenAPI diff tooling, accepted residuals, the extended-corpus recall threshold, real-data readiness). See "Backlog (decisions needed from the user, not scheduled)" in docs/plan/DKMS_Stage1.1_Implementation_Issues.md. Nothing is decided or claimed.

Addendum (backlog, 2026-11-14): documentation and tooling follow-ups found while writing the README were added to the Stage 1.1 backlog as S11-020a to S11-020j (stale ADR statuses, make help regex, CHANGELOG/CONTRIBUTING/SECURITY, production checklist, ci.md and evaluation.md, ledger wording of the 0.784 figure, live check of the README dev-stack path, api.md port, readability review, docs/reviews). Not started. The OpenAPI If-Match mismatch was delegated to a worker separately.

Addendum (OpenAPI, 2026-11-14): docs/openapi.json now marks If-Match as required for PATCH /v1/documents/{document_id}; runtime unchanged (a missing header still returns 428). Worker: dkms-implementer-hi; driver reviewed the diff (one-line snapshot change, hidden generated parameter plus openapi_extra, unit test updated). Evidence: make check 0, make test-unit 3002 passed, make repo-checks 8/8, scripts/openapi_compat.py against the Stage 1 snapshot 0 BREAKING and 36 ADDITIVE (the document PATCH is a new operation there, so the flag is not compared). Not run: integration, e2e, gateway. No ADR (documentation accuracy of a Stage 1.1 route). Collection PATCH/DELETE have the same mismatch: backlog S11-020k.

Issue: review02 finding 1 (parser child could read the worker's secrets) — Status: ACCEPTED (2026-12-22)
Driver: Sonnet 5.6, which also wrote the code (the dkms-implementer agent was not available in the session, so there was no separate worker or independent review).
Files: src/dkms/worker/process_hardening.py (new), src/dkms/worker/main.py, src/dkms/worker/subprocess_parser.py (docstrings), docs/contracts.md, tests/unit/test_process_hardening.py (new), tests/unit/test_worker_main.py.
Change: the worker marks itself non-dumpable before loading settings; on Linux a failure stops startup (exit 1). No schema, API or version change.
Validation: make ci-local 0 (3007 unit and contract tests, repo checks 8/8); make test-integration 0 (1197 passed, 1 deselected); make test-e2e 0 (3 of 3 runs); make build-ml 0. In the dkms/worker:dev image with compose's restrictions (non-root, read-only, cap_drop ALL, no-new-privileges), a child read the parent's environ without hardening and was denied with it; mem was denied in both. That probe called harden_process() from a script, not from a running worker.
Note: the first make test-integration run failed while building ("image dkms/api:dev already exists": services sharing one tag build in parallel). Integration and e2e passed with COMPOSE_PARALLEL_LIMIT=1 COMPOSE_BAKE=false; scripts not changed.
Not run: make test-ml, test-ml-integration, test-gateway, test-s3-provider.
Open: not a sandbox. The child keeps the worker's user, file access and network; running the parser in a separate user or container without network is not designed (needs an ADR).

Issue: review02 finding 2 (short outages dead-lettered jobs) — Status: ACCEPTED (2026-12-22)
Driver: Sonnet 5.6, which also wrote the code (the dkms-implementer agent was not available in the session, so there was no separate worker or independent review). Plan approved by the user.
Files: src/dkms/application/job_queue.py, docs/adr/016-retry-backoff.md (new), docs/contracts.md, docs/runbooks/dead-jobs.md, README.md (ADR range), tests/unit/test_job_queue_logic.py, tests/integration/test_job_queue.py, tests/integration/helpers_refresh_lexical.py.
Change: retry delay is uniform(u/2, u) with u = min(900, 30 * 4**(attempts-1)) seconds; about 13 to 26 minutes of waiting before DEAD at 5 attempts (ADR-016). No schema, API or config change.
Validation: make ci-local 0 (3008 unit and contract tests); make test-integration 0 (1197 passed, 1 deselected); make test-e2e 0 (3 of 3 runs). Compose runs used COMPOSE_PARALLEL_LIMIT=1 COMPOSE_BAKE=false.
Not run: make test-ml, test-ml-integration, test-gateway, test-s3-provider. No real outage was simulated against a running stack.
Open: outages longer than the schedule still end in DEAD; a shutdown interruption still consumes an attempt (review02 finding 3).

Issue: review02 finding 3 (worker shutdown consumed job attempts) — Status: ACCEPTED (2026-12-22)
Driver: Sonnet 5.6, which also wrote the code (no separate worker or independent review). Plan, including the exception to the attempt limit, approved by the user.
Files: src/dkms/adapters/db/repositories/jobs.py, src/dkms/application/job_queue.py, src/dkms/worker/scheduler.py, docs/adr/017-shutdown-release.md (new), docs/adr/016-retry-backoff.md, docs/contracts.md, docs/runbooks/dead-jobs.md, README.md (ADR range), tests/unit/{helpers_scheduler,test_worker_scheduler,test_parsing_step}.py, tests/integration/test_job_queue.py, tests/e2e/test_acceptance_1_1.py.
Change: an interruption reported after a stop request releases the job (RETRY_WAIT, due at once, attempts - 1) instead of recording a failure. No schema, API or config change.
Validation: make ci-local 0 (3012 unit and contract tests, repo checks 8/8); make test-integration 0 (1199 passed, 1 deselected); make test-e2e 0 (3 of 3 runs).
Not run: make test-ml, test-ml-integration, test-gateway, test-s3-provider.
Open: a missed shutdown deadline or a killed worker still counts the attempt.

Issue: review02 finding 4 (compose did not restart the worker) — Status: ACCEPTED (2026-12-22)
Driver: Sonnet 5.6, which also wrote the change (no separate worker or independent review). Plan approved by the user.
Files: compose.yaml (worker service), docs/contracts.md, tests/unit/test_compose_worker.py (new).
Change: worker restart: unless-stopped and stop_grace_period: 45s (compose's default of 10 s was shorter than the 30 s shutdown deadline). No code, schema or ADR change.
Validation: make ci-local 0 (3014 unit and contract tests). Live check with the real worker image and local models in a throwaway compose project (own volume, removed afterwards): SIGTERM to PID 1 gave a clean exit and compose restarted the worker (restart count 1); after compose stop it stayed exited (code 0). The live check did not interrupt a job or trigger an abandon.
Not run: integration, e2e and ml suites (no source code changed).
Open: a worker that cannot start now restarts repeatedly instead of stopping.

Issue: independent review of the review02 fixes (follow-ups) — Status: ACCEPTED (2026-12-22)
Reviewer: a Sonnet subagent (read and run only). It found no high-severity bug. Driver: Sonnet 5.6 wrote the follow-ups; they were not reviewed again.
Files: Makefile (infra-down), docs/environment.md, docs/contracts.md, docs/adr/017-shutdown-release.md, tests/unit/test_compose_worker.py, tests/integration/test_job_queue.py.
Change: make infra-down also stops the ml-profile worker; documented that a same-user parent of the worker defeats the hardening, with a compose guard test; added a release test for a version with an active generation; recorded the process-group shutdown limit.
Validation: make ci-local 0 (3015 unit and contract tests); make test-integration 0 (1200 passed, 1 deselected). e2e not run (no source code changed). make infra-down checked as a dry run only.
Open: the process-group shutdown case was not reproduced.

Issue: OpenAPI completeness and descriptions — Status: ACCEPTED (2026-12-22)
Driver: Sonnet 5.6, which also wrote the change (no separate worker or independent review). Plan approved by the user.
Change: upload bodies, identity security schemes, If-Match on collection PATCH/DELETE, Content-Digest, tags (ADR-018); descriptions for all 25 operations and all response and request fields, request examples; corrected the outdated collection visibility text in docs/api.md. Request handling unchanged.
Validation: make ci-local 0 (3022 unit and contract tests); make test-integration 0 (1200 passed, 1 deselected); make test-e2e 0 (3 of 3 runs). In a throwaway compose project (removed afterwards), curl sent an upload and a version append the way the document declares them (202, 202), a metadata part sent as a file was refused (422) and no identity gave 401. The Swagger UI page was served (200) but not used in a browser.
Compatibility: the Stage 1 baseline test now accepts an exact list of 24 entries.

Issue: design v0.4.0 — Status: DRAFT written (2026-12-22), awaiting user review
Driver: Sonnet 5.6, which also wrote the text (no separate worker or independent review).
Files: docs/design/DKMS_Technical_Design_v0.4.0.md (new; v0.3.0 unchanged), AGENTS.md, CLAUDE.md, README.md (baseline pointer).
Change: as-built contracts, Stage 1.2 pilot readiness (proposed, DKMS-018..025), Stage 2 split into 2a-2d. Documentation only.
Not run: tests other than the repo checks. The as-built statements come from ADRs, the ledger and targeted source searches, not a full audit.
Open: upload reservation lease (15 minutes, fixed); owners for Stage 1.2; .claude/agents definitions still name v0.3.0.

Issue: README and access-rule wording (2026-12-22) — Status: ACCEPTED
Driver: Sonnet 5.6, which also wrote the change (no separate worker or independent review).
Change: README brought up to date and its ADR table removed (user request). Corrected the collection attach and read-filter rules in README, docs/api.md and the OpenAPI descriptions; the code was already right. Request handling unchanged.
Validation: make ci-local. Not run: integration, e2e; README commands.

Issue: embedder service (ADR 019, 2026-12-23) — Status: ACCEPTED (not independently reviewed)
Driver: Sonnet 5.6, which also wrote the change (the named worker is not available in this session).
Change: semantic and hybrid search answered 503 on the dev stack (API image without the model). The model now runs in an `embedder` service with a backend registry; API and worker call it over HTTP. New target `embedder`, `make infra-up-ml`, `make test-stack-ml`. `compose.yaml`: volume name overridable (DEV_PG_VOLUME); plain `infra-up` is keyword-only.
Evidence: scripts/stack_smoke.py failed with 503 before the change and passes after; two replicas each served queries; real-model vectors through the service against in-process: min cosine 0.9999999, max element difference 3e-7. make ci-local, test-integration (1200 passed), test-e2e, test-gateway, test-ml-integration, container-smoke pass.
Not run: test-ml, eval-ml, supply-chain, s3-provider, lock_images.
Open: supply-chain reports omit the embedder image; no TLS between services (DKMS-019, deferred to a later sprint by the owner); other backends are a seam only.

Issue: embedder service review fixes (2026-12-23) — Status: ACCEPTED
Driver: Sonnet 5.6. Review of 9219d17 by an Opus 5.6 subagent.
Change: query priority decided at the model slot; API stays ready without the embedder; batch retries and no claims during an outage; exit on load failure; client-side normalization; embedder needs no audit key; fake backend refused; worker waits for the document URL only; chunked bodies and blank tokens refused.
Open (from the review): the API's profile check reads the cached identity, not the one returned with the vector (narrow window during a rollout); permanent service errors (401, model mismatch) are retried like outages; remote backends need rate-limit handling and a configurable batch size.

Issue: embedder document batch size (2026-12-23) — Status: ACCEPTED
Change: new DKMS_EMBEDDER_DOCUMENT_BATCH_SIZE, default 1 (was a fixed 4). Query wait with three indexing clients: median 2.9 s to 0.6 s, max 3.5 s to 1.2 s (ADR 019).
Validation: make ci-local, stack smoke, real-model vector comparison. Not rerun: integration, e2e, gateway, ML integration (they do not run the embedder service).

Issue: embedder misconfiguration diagnosis (2026-12-23) — Status: ACCEPTED (not independently reviewed)
Driver: Sonnet 5.6, which also wrote the change.
Change: a rejected token (401) at worker startup exits at once, like a wrong model. While idle, the worker logs why it stops claiming jobs once (again if the reason changes) and once when it resumes. Jobs wait as before.
Validation: make ci-local. Not rerun: integration, e2e, gateway, ML integration, stack smoke.

## 2026-12-23: supply-chain evidence covers the embedder image

Done: `scripts/supply_chain.sh` scans `dkms/embedder:dev` (4e817af); images rebuilt, `make supply-chain` rerun, triage updated.
Found: the embedder adds no record over the worker. New since 2026-11-09: more Debian and bundled-ffmpeg records, `transformers` 5.22.1 GHSA-p9cj-vqc4-6qf6 (High, fixed in 5.25.0).
Open: driver review of the triage rows marked Proposed; Python base image and nginx digest updates (required before pilot use).

## 2026-12-23: full check run on the embedder branch

Added `scripts/run_checks.py` (selectable checks, PASS / FAIL / NOT RUN report).
Ran at fe01650 plus the script, its test, Makefile lint paths and one docs note (no `src/` change): integration 1200 passed / 1 deselected, e2e 3 x 706 passed, gateway 81, ml-integration 1, ml 54 passed and evaluation PASSED, container-smoke and stack-ml passed. ci-local failed once on a bad Makefile edit made for the script, then passed (3061).
Manual, throwaway stack: two embedder replicas both served queries (8 and 6); a worker with a wrong token exited 1 after 3 s; a running worker logged the 401 once, resumed and indexed after the token was restored.
Not run: s3-provider, lock_images, load test.
