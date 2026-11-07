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

## Addendum: bilingual OCR (MVP-018b)

Status: accepted (MVP-018b). Date: 2026-11-06. This addendum extends the decision above; it does not
replace it. Where it conflicts with the text above, this addendum applies.

- **Engine.** Docling 2.147.0 Tesseract CLI engine (`TesseractCliOcrOptions`), with the system
  Tesseract 5.3.0 in the worker image (`tesseract-ocr` 5.3.0-2, `libtesseract5` 5.3.0-2,
  `tesseract-ocr-eng` and `tesseract-ocr-spa` 1:4.1.0-2, `tesseract-ocr-osd` 1:4.1.0-2). Languages are
  `eng` and `spa` in that order, always. The language hint does not change OCR.
- **Minimal OCR setting.** `OcrMode.DEFAULT` with `force_full_page_ocr` and
  `replace_broken_text_layer` both off, and `scale` 3.0. Docling then OCRs only the regions it selects
  (bitmaps and regions without visible text). Native-text pages without image regions are not OCR'd.
  Forcing full-page OCR was rejected: it re-reads native text and costs more time for no gain on the
  fixtures.
- **Local data and pins.** The system tessdata directory is passed explicitly. Nothing is downloaded.
  The pins are constants in `adapters/parsing/tesseract.py` (the Tesseract version line and the SHA-256 of
  `eng.traineddata` and `spa.traineddata`), not entries in `models/manifest.json`. The Tesseract data is
  shipped by Debian packages from the dated snapshot in the Dockerfile `ocr` stage, not from a Hugging
  Face revision, so the manifest schema (which describes revisions and licenses) was not extended for it.
  The pins are reviewed with the Dockerfile. Each parse verifies the installed files and the binary
  version against the pins and fails closed (`ModelArtifactError`) on any difference.
- **Observed in the image** (computed inside `dkms/test-ml:dev` on 2026-11-06):
  - `tesseract --version`: `tesseract 5.3.0` (leptonica 1.82.0).
  - `eng.traineddata` SHA-256 `7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2`.
  - `spa.traineddata` SHA-256 `6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464`.
  - `osd.traineddata` SHA-256 `9cf5d576fcc47564f11265841e5ca839001e7e6f38ff7f7aacf46d15a96b00ff` (present, not pinned).
  - Packages (`dpkg -l`): `libtesseract5` 5.3.0-2, `tesseract-ocr` 5.3.0-2, `tesseract-ocr-eng`
    1:4.1.0-2, `tesseract-ocr-osd` 1:4.1.0-2, `tesseract-ocr-spa` 1:4.1.0-2, `fonts-dejavu-core` 2.37-6
    (used only by the test fixtures).
  - Python: `docling` 2.147.0, `docling-core` 2.106.0, `pillow` 13.0.0.
- **Options hash.** The fingerprint now records `do_ocr: true` and the `ocr` object (engine, languages,
  mode, flags, scale, psm, Tesseract version line, traineddata hashes). The MVP-018a fingerprint is
  no longer produced.
- **Provenance.** PDF OCR blocks keep page, bbox and origin and carry `"ocr": true` in the locator. No
  `ocr_confidence` is recorded: Docling keeps per-word confidence only per cell and reports a per-page
  mean, neither of which is a per-block value. The `ocr_used` warning is added when any block is OCR'd.
  Limitation: Docling marks OCR per page, so every block on a page where OCR produced text is marked,
  including native blocks on a mixed page. The artifact schema stays at version 1 with optional
  locator keys.
- **Failures.** `OCR_UNAVAILABLE` is a new public code. It is not retryable for a missing binary, missing
  data or a converter that cannot start. It is retryable when a Tesseract run fails during a conversion;
  in that case the whole document fails rather than indexing partial OCR. Messages never include paths,
  stderr or content.
- **Not changed.** DOCX (no OCR of embedded images), the manifest schema, `uv.lock`, the Dockerfile,
  migrations. The Dockerfile's `DOCLING_ARTIFACTS_PATH=/models/docling` note from the original decision
  still applies.
- **Still deferred.** Subprocess isolation with timeouts and memory limits (MVP-018c). Per-region
  confidence, if a later decision needs it, would require a Docling-level hook and its own ADR.
