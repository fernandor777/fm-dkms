# ADR 002: CPU-only torch and torchvision for the ML extra on Linux

Status: accepted (driver decision, MVP-004b). Date: 2026-11-05. Amends ADR 001 (Torch section).

## Context

ADR 001 kept the PyPI `torch==2.15.0` baseline. On Linux x86_64 that pulls about 2.45 GB of
CUDA/Triton wheels (19 packages) that the CPU-only worker never uses. Plan 3.2 allows a CPU
distribution only with its exact version, index, hashes and lock changes recorded, and
without a global extra-index fallback.

## Decision

- `pyproject.toml` declares an explicit uv index `pytorch-cpu` (`https://download.pytorch.org/whl/cpu`,
  `explicit = true`). It is used only through `[tool.uv.sources]`, for two packages:
  `torch = { index = "pytorch-cpu", marker = "sys_platform == 'linux'" }` and
  `torchvision = { index = "pytorch-cpu", marker = "sys_platform == 'linux'" }`.
- The `ml` extra keeps `torch==2.15.0` and adds `torchvision==0.29.2`. On Linux uv resolves
  **`torch 2.15.0+cpu`** and **`torchvision 0.29.2+cpu`**. Non-Linux platforms keep the PyPI
  wheels (no CPU index there).
- No version was invented. The CPU index serves:
  - `torch-2.15.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl`, sha256
    `0955c7e3446326293f48af18fad67872fa31dee5a36a87690eb9e5be8b465be3`, 209,530,490 bytes (queried 2026-11-05).
  - `torchvision-0.29.2+cpu-py3-none-manylinux_2_28_x86_64.whl`, sha256
    `87631236a47be98ab21301e8cb4fc1cbb9325fe0aa7a022e18d2f894087b68c3` (lock entry).
- `uv.lock` regenerated with `uv lock` (uv 0.13.7). `uv lock --check` exit 0.

## Why torchvision needs its own pin

`torchvision` is only a transitive dependency (docling-ibm-models and sentence-transformers).
`[tool.uv.sources]` applies only to a project's direct dependencies, so the torch source alone
left torchvision on PyPI. The PyPI `torchvision 0.29.2` wheel links CUDA libraries
(`libcudart.so.13`, `libtorch_cuda.so`). Once the nvidia packages are gone it cannot load its
ops, and importing `sentence_transformers` fails:

```
RuntimeError: operator torchvision::nms does not exist
ModuleNotFoundError: Could not import module 'PreTrainedModel'
```

Observed on the first worker image (`make test-ml-smoke`, exit 2). Adding the direct pin and
its CPU source fixes it. A scratch lock with only the source entry still resolved PyPI `0.29.2`.

## Lock and size impact (measured)

| Item | Before (ADR 001) | After |
|---|---|---|
| `uv.lock` size | 318,991 bytes | 305,632 bytes (-13,359) |
| `uv.lock` sha256 | `ec59573829718d369db2e912d8dbeaa476f09484a47c8aa732982cf89ea17b02` | `db3c630ff17b0aa7949b3cb7de73002fec0a6db912f0cd5592c081436bc8b9be` |
| Packages in lock | 189 | 172 |
| nvidia-* / triton entries | 16 nvidia + triton | 0 |
| Linux x86_64 wheels removed | - | 19 packages, about 2,450 MB (nvidia-cudnn-cu13 519 MB, nvidia-cublas 405 MB, triton 286 MB, nvidia-cusolver 228 MB, nvidia-cufft 218 MB, nvidia-nccl-cu13 216 MB, others) |
| torch wheel (linux x86_64) | 539.2 MB (PyPI) | 209.5 MB (CPU index) |

The lock records no `size` for CPU wheel entries, so the sizes above are the index sizes from
the 2026-11-05 query. The worker image has no `nvidia/` or `triton/` directory under
site-packages. `torch` installs to 809 MB and `/app/.venv` to 1.9 GB in the earlier build.

The base install is unchanged: `uv sync --frozen --group dev` (no extras) installs no torch,
nvidia or triton. `make check` and `make test-unit` pass.

## Verification

- `uv lock --check`: exit 0. `make check`: exit 0. `make test-unit`: exit 0 (31 passed).
- `make build-ml`: exit 0 (worker `dkms/worker:dev` 2,143,146,212 bytes; test-ml 2,321,743,043 bytes); `uv.lock` unchanged by the build.
- `make test-ml-smoke` (no TESSDATA override): exit 0. Tesseract 5.3.0, languages eng/osd/spa, torch `2.15.0+cpu False`, offline imports of docling, sentence_transformers and torch under `--network none`, English OCR exact.
- `make test-integration`: exit 0 (6 passed).
- `infra/images.lock.json` worker section recorded by `scripts/lock_images.py` (`uv_lock_sha256` db3c630f...).

## Consequences

- The ML wheel footprint is about 2.45 GB smaller on Linux. The image runs torch on CPU; a GPU
  profile would need its own ADR and index.
- `make test-ml` (MVP-031) must run on a CPU host. The smoke asserts CUDA is unavailable.
- ADR 001 is amended by this decision for Linux only.
