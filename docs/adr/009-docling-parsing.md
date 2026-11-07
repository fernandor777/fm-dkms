# ADR 009: Docling native PDF and DOCX parsing with pinned local artifacts

Status: accepted (MVP-018a). Date: 2026-11-06.

## Context

MVP-018 adds PDF and DOCX extraction through Docling (plan 3.2, 3.3 and MVP-018). The
`ml` extra pins `docling==2.147.0`, but a Python pin does not pin the model files Docling
downloads by default from Hugging Face on first use. Those downloads are mutable (`main`) and
would make a worker fetch code and weights at runtime. The plan requires a verified local
artifacts path, no remote enrichment and no implicit fetch at runtime.

## Decision

- Use Docling 2.147.0 with **explicit local artifacts** for the layout and table-structure models
  only. The five files, their repositories (`docling-project/docling-layout-heron` and
  `docling-project/docling-models`), their commit revisions, SHA-256 hashes, sizes and licenses are
  recorded in `models/manifest.json` (`docling` and `docling_sources`). Files are fetched only by
  `make models-fetch`, from the pinned revision URLs, through the same code as the BGE files.
- Verify those artifacts with the manifest before every conversion, and fail with
  `ModelArtifactError` when they are missing or corrupt. The adapter never downloads.
- Disable OCR (`do_ocr` false), remote services, picture description and enrichment. Set
  `HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE` for the duration of each call.
- Check DOCX expansion from the ZIP central directory and a bounded streamed read before Docling
  opens the file. Pages are checked with Docling's `max_num_pages` and after conversion.
- Keep Docling output reduced to plain blocks with the MVP-017 normalization and offsets. Use
  typed public error codes. A locator for PDF blocks records page, bbox and origin.
- Extend the artifact locator schema compatibly (optional `page`, `bbox`, `origin`, optional
  lines) within `schema_version` 1, and extend the manifest with `docling_sources`. Both are
  recorded in `docs/contracts.md`.

## Consequences

- Runtime is reproducible and offline. A missing or changed file fails closed instead of being fetched.
- About 384 MB of Docling layout and TableFormer weights are added under `models/cache/docling`
  (gitignored). The PDF model load is included in the first conversion (about 8.6 s wall, about
  1.46 GiB peak RSS for the 2-page fixture on the test host).
- The `docling_sources` licenses are `Apache-2.0` (layout) and `CDLA-Permissive-2.0` (TableFormer).
  They are data-model licenses from the repository tags, not a legal review.
- The Dockerfile `worker` stage sets `DOCLING_ARTIFACTS_PATH=/models/docling`, which does not match
  the layout `<DKMS_MODELS_DIR>/docling` (`/models/cache/docling`). The adapter passes the explicit
  path, so the value is not used, but the variable should be corrected in a later image change.
- Image and lock files are not changed by this decision.

## Deferred

- **OCR (MVP-018b).** Tesseract `eng`/`spa` will be enabled in a later subtask with its own pinned
  data files and a recorded SHA-256 for each traineddata file.
- **Subprocess isolation (MVP-018c).** The adapter is a plain in-process class here. MVP-018c runs
  it in a child process with a timeout, memory and CPU limits, and a parent heartbeat.

## Alternatives rejected

- **Docling's default lazy download on first use.** Downloads at runtime from mutable revisions,
  which breaks offline operation and the pinned-artifact rule. Rejected.
- **Network-based lazy loading with a cache.** Same problems plus a network dependency in the worker.
  Rejected.
- **Pinning only the Python package.** Does not pin model weights. Rejected.
