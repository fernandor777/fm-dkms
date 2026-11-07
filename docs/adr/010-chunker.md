# ADR 010: Token-aware chunker and its pipeline identity

Status: accepted (MVP-019). Date: 2026-11-06.

## Context

MVP-019 turns parsed blocks into retrievable chunks (plan 8.3). Chunks must respect the BGE-M3
limit of 512 tokens including special tokens, keep canonical character offsets, carry real page
and bbox provenance and be reproducible. The chunking rules change which chunks exist, so they
must be part of the pipeline fingerprint: a stored job or generation built with other rules
must not look current.

## Decision

- **Algorithm (`CHUNKER_ALGORITHM_VERSION` = 1).** Budget = `max_tokens - special_token_overhead`
  (512 - 2 = 510 content tokens for BGE-M3). A block that fits alone is packed with following
  blocks of the same `section_path` while the chunk still fits. A block that does not fit is split
  into token windows of the budget size with `overlap_tokens` (64) overlap, taken from tokenizer
  offsets. Windows are never packed with other blocks. The full algorithm is in
  `docs/contracts.md` (Chunking MVP-019).
- **Why chunks span the `\n\n` separators.** `content == canonical_text[char_start:char_end]` is
  the citation contract (plan 8.3). A packed chunk is therefore one contiguous canonical slice,
  and its separators are part of it. The alternative (joining block texts with another separator)
  would make the stored content differ from the canonical text, and offsets would no longer map
  to the citation source. The cost is that a chunk's content includes the blank line between
  blocks, which the embedding model sees as whitespace.
- **Token counts are real.** `token_count` is the content token count of the exact chunk string
  plus the special-token overhead, re-counted on the final text (a window's re-tokenized slice can
  cost more than the same tokens inside the full text). The tokenizer adapter (`hf_tokenizer.py`)
  uses the library's offsets with no reconstruction from subwords.
- **Tokenizer identity in the fingerprint.** The pipeline fingerprint (`application/pipeline.py`)
  adds a `chunking` object: `algorithm_version`, `max_tokens` (512), `overlap_tokens` (64),
  `special_token_overhead` (2) and `tokenizer` (`file` `tokenizer.json`, `sha256`). The digest is
  read from `models/manifest.json` through the manifest loader. A manifest that cannot be read, or
  that does not list `tokenizer.json`, raises `ManifestError`; there is no default digest.
  Changing any of these values changes the fingerprint, so jobs and generations built under other
  rules are not treated as current. Changing the chunker's behavior requires bumping
  `CHUNKER_ALGORITHM_VERSION`.
- **Images.** The API and test images copy `models/manifest.json` (and nothing else from
  `models/`), because the fingerprint is computed in the API service constructors. The
  `.dockerignore` keeps `models/*` out except that file.
- **Limits.** `max_chunks` (default 5000) is enforced by raising `TOO_MANY_CHUNKS`, never by
  truncation.

## Parser identity in the fingerprint (schema 2)

The fingerprint also records the parsers, so a parser, OCR or artifact change never looks current
under an old job. `pipeline_identity()["parsers"]` has two entries:

- `text`: `id` (`dkms-text`) and `version` (`PARSER_VERSION` in `adapters/parsing/text.py`).
- `docling`: `id` (`docling`), `version` (`DOCLING_VERSION` = `2.147.0`, the `docling==` pin in
  `pyproject.toml`) and `options_hash`. The hash is `options_hash_for(_options_payload(...))` from
  `adapters/parsing/docling.py`, the same payload the parser records. It covers the manifest digest
  (which lists the pinned Docling artifacts), the six caps, and the OCR options (Tesseract version
  line, traineddata SHA-256 pins, scale, languages).

Why: a Docling bump, an OCR pin change or a parser version bump must produce a new fingerprint
(plan stage-1 gate: tuning needs a new fingerprint). Otherwise reindexing and idempotency would treat
outputs from different parsers as equivalent.

How it stays computable in the API: `docling_parser_identity()` is pure. It reads only static pins
and the manifest, and imports no Docling code, so the API image (which has no Docling or Tesseract)
computes the same value as the worker. The constants are read at call time, not bound as defaults.

Keeping versions in sync: a unit test (`test_docling_version_constant_matches_the_pyproject_pin`)
compares `DOCLING_VERSION` with the `pyproject.toml` pin. The `DoclingDocumentParser` constructor
raises `ModelArtifactError` when no version is injected and the installed `docling` differs from
`DOCLING_VERSION`, so a recorded fingerprint can never disagree with the installed parser. An ML test
(`tests/ml/test_docling_native.py`) asserts the same on the worker image; it is not run on the host.

Existing jobs keep the fingerprints they were created with. The schema bump to 2 changes every new
job's fingerprint, which is intended: there is no deployed data (pre-release), so no migration is
needed.

## Consequences

- Any change to the chunk rules, the tokenizer files or the special-token count is a new pipeline
  fingerprint, which triggers reindexing through the normal job path.
- Any change to the text or Docling parser versions, the OCR pins or the Docling artifact digests is
  a new pipeline fingerprint as well (see "Parser identity in the fingerprint").
- The host unit suite uses a deterministic fake tokenizer and never imports `tokenizers`. The
  real tokenizer is tested only with the `ml` marker in the test-ml image.
- The chunker has no ANN or retrieval quality claims. Those belong to MVP-031.
