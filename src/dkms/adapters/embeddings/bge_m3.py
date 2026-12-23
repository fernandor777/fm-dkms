"""BGE-M3 dense embedding provider and startup/readiness checks (MVP-020b, ADR 008).

Import-safe: this module imports only the standard library, pydantic-settings configuration and
DKMS domain/model-artifact code. torch and sentence_transformers are imported only inside
`default_loader`, so the API image (no `ml` extra) and unit tests can import it.

Load path, in order: verify every pinned file in the manifest (size + SHA-256) -> load the
pytorch_model.bin with `weights_only=True` from the local directory, `trust_remote_code=False`,
`local_files_only=True`, CPU only -> dense CLS pooling with L2 normalization (from the model's
own modules). No download is ever attempted: the fetch code is not imported here.

Threads: `torch.set_num_threads` uses `DKMS_EMBEDDING_TORCH_THREADS` when set, otherwise
min(os.cpu_count(), 4). The setting is process-wide and applied once at load.

Concurrency: one lock serializes every model call in the process. Queries wait at most
`query_timeout_seconds` for it and then fail with EmbeddingUnavailable; a running forward pass
is not interrupted (Python cannot preempt torch), so the timeout bounds waiting, not compute.
"""

from __future__ import annotations

import importlib
import math
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import normalize_embedding_text, preprocessing_hash
from dkms.model_artifacts.manifest import (
    ModelArtifactError,
    ModelManifest,
    default_model_dir,
    load_manifest,
    require_verified,
    verify_model_dir,
)
from dkms.ports.embeddings import (
    EmbeddingError,
    EmbeddingInputError,
    EmbeddingUnavailable,
    ProfileValues,
    mismatched_profile_fields,
)

EMBEDDING_DIMENSIONS: Final = 1024
MAX_TOKENS: Final = 512  # PREPROCESSING_SPEC: tokenizer max_length 512 including special tokens
BATCH_SIZE: Final = 4  # plan 8.3: batch initially 4 on CPU
NORM_TOLERANCE: Final = 1e-3
MAX_DEFAULT_THREADS: Final = 4
_ARTIFACTS_FAILED_MESSAGE: Final = (
    "embedding model artifacts are unavailable; restart the process after repairing them"
)
_LOADER_FAILED_MESSAGE: Final = "embedding model failed to load; restart the process to retry"


class EncoderModel(Protocol):
    """The subset of SentenceTransformer used by the provider (stubs implement this too)."""

    def encode(self, sentences: list[str], **kwargs: Any) -> Any: ...


@dataclass(frozen=True)
class LoadedEncoder:
    model: EncoderModel
    inference_mode: Callable[[], AbstractContextManager[object]]


EncoderLoader = Callable[[Path, int | None], LoadedEncoder]


def _resolved_threads(requested: int | None) -> int:
    if requested is not None:
        return requested
    return min(os.cpu_count() or 1, MAX_DEFAULT_THREADS)


def default_loader(model_dir: Path, torch_threads: int | None) -> LoadedEncoder:
    """Load the verified local model. Heavy imports happen here and nowhere else."""
    torch = importlib.import_module("torch")
    st_module = importlib.import_module("sentence_transformers")
    torch.set_num_threads(_resolved_threads(torch_threads))
    model = st_module.SentenceTransformer(
        str(model_dir),
        device="cpu",
        trust_remote_code=False,
        local_files_only=True,
        # transformers defaults to weights_only=True; passed explicitly so the policy is visible.
        model_kwargs={"weights_only": True},
    )
    model.max_seq_length = MAX_TOKENS
    return LoadedEncoder(
        model=model,
        inference_mode=lambda: torch.inference_mode(),
    )


def prepare_texts(texts: Sequence[str]) -> list[str]:
    """The single preprocessing path for documents AND queries (PREPROCESSING_SPEC).

    Non-strings and inputs empty after normalization are rejected; nothing is silently dropped.
    Tokenizer truncation to MAX_TOKENS (512, special tokens included) happens in the model.
    """
    prepared: list[str] = []
    for index, text in enumerate(texts):
        if not isinstance(text, str):
            raise EmbeddingInputError(f"input {index} is not a string")
        normalized = normalize_embedding_text(text)
        if not normalized:
            raise EmbeddingInputError(f"input {index} is empty or whitespace-only")
        prepared.append(normalized)
    return prepared


def validate_vectors(rows: object, expected_count: int) -> list[list[float]]:
    """Plan 8.3 output contract. Any violation raises EmbeddingError; nothing is repaired."""
    if hasattr(rows, "tolist"):
        rows = rows.tolist()  # numpy/torch-like array -> nested lists
    if not isinstance(rows, list):
        raise EmbeddingError("embedding output is not a sequence of vectors")
    if len(rows) != expected_count:
        raise EmbeddingError(
            f"embedding count mismatch: expected {expected_count}, got {len(rows)}"
        )
    vectors: list[list[float]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, list):
            raise EmbeddingError(f"embedding {index} is not a vector")
        if len(row) != EMBEDDING_DIMENSIONS:
            raise EmbeddingError(
                f"embedding {index} has {len(row)} dimensions, expected {EMBEDDING_DIMENSIONS}"
            )
        values = [float(x) for x in row]
        if not all(math.isfinite(x) for x in values):
            raise EmbeddingError(f"embedding {index} contains non-finite values")
        norm = math.sqrt(sum(x * x for x in values))
        if norm == 0.0 or abs(norm - 1.0) > NORM_TOLERANCE:
            raise EmbeddingError(f"embedding {index} is not unit-normalized (norm={norm!r})")
        vectors.append(values)
    return vectors


class BgeM3EmbeddingProvider:
    """Dense BGE-M3 provider. Satisfies the EmbeddingProvider port structurally."""

    backend_name = "bge_m3"

    def __init__(
        self,
        *,
        manifest: ModelManifest,
        model_dir: Path,
        torch_threads: int | None = None,
        query_timeout_seconds: float = 10.0,
        loader: EncoderLoader | None = None,
    ) -> None:
        if manifest.model.id != EMBEDDING_MODEL_ID or manifest.model.revision != (
            EMBEDDING_MODEL_REVISION
        ):
            raise ModelArtifactError("manifest identity does not match the configured BGE-M3 pin")
        if query_timeout_seconds <= 0:
            raise ValueError("query_timeout_seconds must be positive")
        self._manifest = manifest
        self._model_dir = model_dir
        self._torch_threads = torch_threads
        self._query_timeout = query_timeout_seconds
        self._loader: EncoderLoader = loader or default_loader
        self._encoder: LoadedEncoder | None = None
        # Set by the first failed load. Later calls fail fast with this fixed message instead of
        # hashing the 2.27 GB weights again; only a process restart clears it (MVP-021c).
        self._load_failure: str | None = None
        self._load_lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._preprocessing_hash = preprocessing_hash()

    @property
    def model_id(self) -> str:
        return self._manifest.model.id

    @property
    def model_revision(self) -> str:
        return self._manifest.model.revision

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    @property
    def preprocessing_hash(self) -> str:
        return self._preprocessing_hash

    @property
    def is_loaded(self) -> bool:
        return self._encoder is not None

    def load(self) -> None:
        """Verify artifacts, then load the model once per process. Idempotent once loaded.

        The first failure is raised to the caller: :class:`ModelArtifactError` for verification,
        :class:`EmbeddingUnavailable` (chained) for a loader exception. A failed load is remembered
        and every later call raises :class:`EmbeddingUnavailable` at once, with no re-hash and no
        second loader attempt, until the process restarts.
        """
        with self._load_lock:
            if self._encoder is not None:
                return
            if self._load_failure is not None:
                raise EmbeddingUnavailable(self._load_failure)
            try:
                require_verified(self._manifest, self._model_dir)  # raises before any loader call
            except ModelArtifactError:
                self._load_failure = _ARTIFACTS_FAILED_MESSAGE
                raise
            try:
                self._encoder = self._loader(self._model_dir, self._torch_threads)
            except Exception as exc:
                self._load_failure = _LOADER_FAILED_MESSAGE
                raise EmbeddingUnavailable(_LOADER_FAILED_MESSAGE) from exc

    def _ensure_loaded(self) -> None:
        """Every artifact or loader failure surfaces as EmbeddingUnavailable on the call paths."""
        try:
            self.load()
        except ModelArtifactError as exc:
            raise EmbeddingUnavailable(_ARTIFACTS_FAILED_MESSAGE) from exc

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if len(texts) == 0:
            return []
        prepared = prepare_texts(texts)
        self._ensure_loaded()
        with self._model_lock:
            return self._encode(prepared)

    def embed_query(self, query: str) -> list[float]:
        prepared = prepare_texts([query])
        self._ensure_loaded()
        if not self._model_lock.acquire(timeout=self._query_timeout):
            raise EmbeddingUnavailable("embedding model is busy; query timed out")
        try:
            return self._encode(prepared)[0]
        finally:
            self._model_lock.release()

    def _encode(self, prepared: list[str]) -> list[list[float]]:
        encoder = self._encoder
        if encoder is None:  # load() always runs first; defensive for type narrowing
            raise EmbeddingUnavailable("embedding model is not loaded")
        with encoder.inference_mode():
            raw = encoder.model.encode(
                prepared,
                batch_size=BATCH_SIZE,
                normalize_embeddings=True,
                convert_to_numpy=True,
                output_value="sentence_embedding",
                precision="float32",
                show_progress_bar=False,
            )
        return validate_vectors(raw, expected_count=len(prepared))


def provider_from_settings(settings: Settings) -> BgeM3EmbeddingProvider:
    """Build the provider from configuration. Reads the manifest; loads no weights."""
    if settings.embedding_model_id != EMBEDDING_MODEL_ID or (
        settings.embedding_model_revision != EMBEDDING_MODEL_REVISION
    ):
        raise ModelArtifactError("configured embedding model identity is not the pinned BGE-M3")
    manifest = load_manifest(settings.embedding_manifest_path)
    return BgeM3EmbeddingProvider(
        manifest=manifest,
        model_dir=default_model_dir(settings.models_dir, manifest),
        torch_threads=settings.embedding_torch_threads,
        query_timeout_seconds=settings.embedding_query_timeout_seconds,
    )


@dataclass(frozen=True)
class ReadinessReport:
    ok: bool
    problems: tuple[str, ...]


def readiness(
    *,
    manifest: ModelManifest,
    model_dir: Path,
    profile: ProfileValues | Mapping[str, Any] | None = None,
) -> ReadinessReport:
    """ok/not-ok for MVP-028 health. Verifies files only; never imports torch or loads weights.

    Hashing the 2.27 GB weights file is not free: call this at startup or on a slow probe cadence.
    Problems name manifest paths and kinds only.
    """
    problems: list[str] = []
    result = verify_model_dir(manifest, model_dir)
    problems.extend(f"artifact {p.path}: {p.kind.value}" for p in result.problems)
    if result.problems:
        return ReadinessReport(ok=False, problems=tuple(problems))
    if (
        manifest.model.id != EMBEDDING_MODEL_ID
        or manifest.model.revision != EMBEDDING_MODEL_REVISION
    ):
        problems.append("manifest identity does not match the configured BGE-M3 pin")
    if profile is not None:
        diff = mismatched_profile_fields(
            model_id=manifest.model.id,
            model_revision=manifest.model.revision,
            dimensions=EMBEDDING_DIMENSIONS,
            preprocessing_hash=preprocessing_hash(),
            profile=profile,
        )
        problems.extend(f"profile field differs: {name}" for name in diff)
    return ReadinessReport(ok=not problems, problems=tuple(problems))
