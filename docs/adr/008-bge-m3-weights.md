# ADR 008: BGE-M3 weights from the pinned revision's pytorch_model.bin

Status: accepted (user decision, MVP-020a). Date: 2026-11-06.

## Context

The application embeds with `BAAI/bge-m3` at the pinned revision
`5617a9f61b028005a4858fdac845db406aefb181` (`src/dkms/config.py`). At that revision the Hugging
Face repository ships `pytorch_model.bin` (2,271,145,830 bytes) and no `model.safetensors`. It
also ships an ONNX export under `onnx/`. The safetensors format is the preferred loader format
(plan 3.3), but this revision does not provide it. The model is MIT-licensed (Hugging Face
`cardData.license: mit` at the pinned revision).

## Decision

- Load the dense model from the pinned revision's `pytorch_model.bin`, after verifying its size and
  SHA-256 against `models/manifest.json`. Verification happens before any load.
- Load with a safe deserializer only: `torch.load(..., weights_only=True)` (or the equivalent in
  the loader used by MVP-020b). Never load pickle without `weights_only`.
- `trust_remote_code=False` everywhere. No custom model code is ever executed.
- Offline at runtime. Weights are fetched only by `make models-fetch` (`dkms.cli models fetch`),
  which refuses URLs off the pinned-revision pattern. Runtime never downloads, and a missing or
  corrupt artifact fails readiness rather than triggering a fetch.
- The manifest records exactly the files the loader needs (dense weights, configs, tokenizer,
  SentencePiece model). `colbert_linear.pt`, `sparse_linear.pt`, `onnx/*`, images and README are not
  used by DKMS and are not listed.

## Consequences and limits

- Pickle-based `.bin` weights carry a code-execution risk if the bytes are attacker-controlled.
  The mitigations are hash pinning to a reviewed revision and SHA-256 checked before load, plus
  `weights_only=True` which restricts deserialization to tensors and primitives. Any change to the
  pinned revision, the manifest hashes or the loader is a new ADR.
- The 2.27 GB file is loaded fully into memory, so RSS during model load is at least that size.
  MVP-020b records measured time and RSS.
- Hashes are pinned in `models/manifest.json`. A mismatch means the file is not the reviewed
  artifact and must not be loaded.

## Alternatives rejected

- **Convert to safetensors locally.** Would mean producing new bytes that no upstream revision
  matches. The hash pin would then certify a file no third party published, and the conversion step
  would need its own trust chain. Rejected for Stage 1.
- **ONNX Runtime (`onnx/model.onnx` + `model.onnx_data`).** A different inference stack with its
  own dependency, its own pooling and normalization behavior to prove equal to the PyTorch path,
  and a new lock. The plan fixes the SentenceTransformer/PyTorch stack. Rejected.
