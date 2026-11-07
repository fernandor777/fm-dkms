"""BGE-M3 provider behavior with a stub encoder (MVP-020b). No torch, no network, no weights."""

from __future__ import annotations

import hashlib
import math
import random
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.embeddings.bge_m3 import (
    BATCH_SIZE,
    EMBEDDING_DIMENSIONS,
    BgeM3EmbeddingProvider,
    LoadedEncoder,
    prepare_texts,
    provider_from_settings,
    readiness,
    validate_vectors,
)
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.model_artifacts.manifest import (
    ManifestFile,
    ModelArtifactError,
    ModelIdentity,
    ModelManifest,
    sha256_file,
)
from dkms.ports.embeddings import (
    EmbeddingError,
    EmbeddingInputError,
    EmbeddingUnavailable,
    check_profile_matches,
)


def _unit_vector(text: str) -> list[float]:
    seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed)
    raw = [rng.uniform(-1.0, 1.0) for _ in range(EMBEDDING_DIMENSIONS)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


class StubEncoder:
    """Deterministic stand-in for SentenceTransformer.encode. Records calls and concurrency."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._guard = threading.Lock()
        self.gate: threading.Event | None = None
        self.transform: Any = None  # optional callable(list[str]) -> Any

    def encode(self, sentences: list[str], **kwargs: Any) -> Any:
        with self._guard:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.calls.append(list(sentences))
            self.kwargs.append(kwargs)
        try:
            if self.gate is not None:
                self.gate.wait(timeout=5)
            if self.transform is not None:
                return self.transform(sentences)
            return [_unit_vector(s) for s in sentences]
        finally:
            with self._guard:
                self.in_flight -= 1


def _loader_for(stub: StubEncoder, calls: list[Path]) -> Any:
    def loader(model_dir: Path, threads: int | None) -> LoadedEncoder:
        calls.append(model_dir)
        return LoadedEncoder(model=stub, inference_mode=lambda: nullcontext())

    return loader


@pytest.fixture
def artifacts(tmp_path: Path) -> tuple[ModelManifest, Path]:
    """A synthetic manifest over small real files, so verify_model_dir runs for real."""
    model_dir = tmp_path / "BAAI--bge-m3" / EMBEDDING_MODEL_REVISION
    model_dir.mkdir(parents=True)
    entries = []
    for name, payload in (("config.json", b"{}\n"), ("pytorch_model.bin", b"weights-bytes")):
        (model_dir / name).write_bytes(payload)
        entries.append(
            ManifestFile(path=name, size_bytes=len(payload), sha256=sha256_file(model_dir / name))
        )
    manifest = ModelManifest(
        model=ModelIdentity(
            id=EMBEDDING_MODEL_ID,
            revision=EMBEDDING_MODEL_REVISION,
            license="MIT",
            license_source="test fixture",
            source_host="huggingface.co",
        ),
        files=tuple(sorted(entries, key=lambda e: e.path)),
    )
    return manifest, model_dir


def _provider(
    artifacts: tuple[ModelManifest, Path], stub: StubEncoder, timeout: float = 10.0
) -> BgeM3EmbeddingProvider:
    manifest, model_dir = artifacts
    return BgeM3EmbeddingProvider(
        manifest=manifest,
        model_dir=model_dir,
        query_timeout_seconds=timeout,
        loader=_loader_for(stub, []),
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_identity_attributes_follow_the_manifest_and_constants(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    provider = _provider(artifacts, StubEncoder())
    assert provider.model_id == EMBEDDING_MODEL_ID
    assert provider.model_revision == EMBEDDING_MODEL_REVISION
    assert provider.dimensions == 1024
    assert provider.preprocessing_hash == preprocessing_hash()
    assert not provider.is_loaded


def test_module_import_pulls_no_ml_packages() -> None:
    probe = (
        "import sys, dkms.adapters.embeddings.bge_m3 as m; "
        "bad = [n for n in ('torch', 'sentence_transformers', 'transformers', 'numpy') "
        "if n in sys.modules]; print(','.join(bad))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_failed_verification_raises_and_never_calls_the_loader(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    manifest, model_dir = artifacts
    (model_dir / "pytorch_model.bin").write_bytes(b"tampered-bytes")  # size and hash differ
    calls: list[Path] = []
    provider = BgeM3EmbeddingProvider(
        manifest=manifest,
        model_dir=model_dir,
        loader=_loader_for(StubEncoder(), calls),
    )
    with pytest.raises(ModelArtifactError) as info:
        provider.load()
    assert calls == []
    assert [p.path for p in info.value.problems] == ["pytorch_model.bin"]
    assert "pytorch_model.bin" in str(info.value)
    assert str(model_dir) not in str(info.value)  # no absolute paths in the message


def test_missing_weights_raise_before_loading(artifacts: tuple[ModelManifest, Path]) -> None:
    manifest, model_dir = artifacts
    (model_dir / "pytorch_model.bin").unlink()
    calls: list[Path] = []
    provider = BgeM3EmbeddingProvider(
        manifest=manifest, model_dir=model_dir, loader=_loader_for(StubEncoder(), calls)
    )
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_documents(["texto de prueba"])
    assert calls == []
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_query("consulta")
    assert calls == []


def test_model_is_loaded_once_per_process(artifacts: tuple[ModelManifest, Path]) -> None:
    manifest, model_dir = artifacts
    calls: list[Path] = []
    provider = BgeM3EmbeddingProvider(
        manifest=manifest, model_dir=model_dir, loader=_loader_for(StubEncoder(), calls)
    )
    provider.load()
    provider.load()
    provider.embed_query("uno")
    provider.embed_documents(["dos"])
    assert calls == [model_dir]


def test_vectors_have_contract_shape_and_norm(artifacts: tuple[ModelManifest, Path]) -> None:
    stub = StubEncoder()
    provider = _provider(artifacts, stub)
    vectors = provider.embed_documents(["Building permit", "Solicitud de permiso", "unrelated"])
    assert len(vectors) == 3
    for vector in vectors:
        assert len(vector) == 1024
        assert all(math.isfinite(x) for x in vector)
        assert abs(math.sqrt(sum(x * x for x in vector)) - 1.0) <= 1e-3
    assert stub.kwargs[0]["normalize_embeddings"] is True
    assert stub.kwargs[0]["batch_size"] == BATCH_SIZE == 4
    assert stub.kwargs[0]["precision"] == "float32"


def test_empty_list_returns_empty_without_touching_the_model(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    stub = StubEncoder()
    assert _provider(artifacts, stub).embed_documents([]) == []
    assert stub.calls == []


@pytest.mark.parametrize("bad", ["", "   ", "\r\n\t", " "])
def test_empty_or_whitespace_text_is_a_typed_input_error(
    artifacts: tuple[ModelManifest, Path], bad: str
) -> None:
    stub = StubEncoder()
    provider = _provider(artifacts, stub)
    with pytest.raises(EmbeddingInputError):
        provider.embed_documents(["ok", bad])
    with pytest.raises(EmbeddingInputError):
        provider.embed_query(bad)
    assert stub.calls == []


def test_non_string_input_is_rejected() -> None:
    with pytest.raises(EmbeddingInputError):
        prepare_texts(["fine", 3])  # type: ignore[list-item]


def test_shared_preprocessing_applies_nfc_and_whitespace_rules() -> None:
    assert prepare_texts(["  Hola\r\n  mundo\t ", "é"]) == ["Hola mundo", "é"]


def test_query_equals_document_vector_for_the_same_text(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    stub = StubEncoder()
    provider = _provider(artifacts, stub)
    text = "  Solicitud de permiso\r\nde construcción  "
    as_query = provider.embed_query(text)
    as_document = provider.embed_documents([text])[0]
    assert as_query == as_document
    # Equivalent surface forms reach the model as the same prepared string.
    assert stub.calls[0] == stub.calls[1] == ["Solicitud de permiso de construcción"]


def test_model_receives_nothing_but_normalized_text(artifacts: tuple[ModelManifest, Path]) -> None:
    stub = StubEncoder()
    provider = _provider(artifacts, stub)
    provider.embed_documents(["Plain English text"])
    assert stub.calls == [["Plain English text"]]  # no query or document prefix


@pytest.mark.parametrize(
    "bad_output",
    [
        lambda rows: rows[:-1],  # count short
        lambda rows: rows + rows[:1],  # count long
        lambda rows: [r[:-1] for r in rows],  # dimension short
        lambda rows: [[float("nan")] + r[1:] for r in rows],  # non-finite
        lambda rows: [[0.0] * 1024 for _ in rows],  # zero vector
        lambda rows: [[2.0 * x for x in r] for r in rows],  # not unit norm
        lambda rows: "not-a-sequence",
    ],
)
def test_invalid_model_output_raises_embedding_error(
    artifacts: tuple[ModelManifest, Path], bad_output: Any
) -> None:
    stub = StubEncoder()

    def transform(sentences: Sequence[str]) -> Any:
        return bad_output([_unit_vector(s) for s in sentences])

    stub.transform = transform
    provider = _provider(artifacts, stub)
    with pytest.raises(EmbeddingError):
        provider.embed_documents(["one", "two"])
    with pytest.raises(EmbeddingError):
        provider.embed_query("one")


def test_validate_vectors_accepts_tolist_arrays_and_rejects_partial_results() -> None:
    class ArrayLike:
        def __init__(self, rows: list[list[float]]) -> None:
            self._rows = rows

        def tolist(self) -> list[list[float]]:
            return self._rows

    good = [_unit_vector("a")]
    assert validate_vectors(ArrayLike(good), expected_count=1) == good
    with pytest.raises(EmbeddingError):
        validate_vectors(ArrayLike(good), expected_count=2)


def test_concurrent_calls_are_serialized(artifacts: tuple[ModelManifest, Path]) -> None:
    stub = StubEncoder()
    provider = _provider(artifacts, stub, timeout=30.0)
    errors: list[BaseException] = []

    def work(i: int) -> None:
        try:
            if i % 2:
                provider.embed_query(f"query {i}")
            else:
                provider.embed_documents([f"doc {i}", f"doc {i} b"])
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert stub.max_in_flight == 1
    assert len(stub.calls) == 12


def test_query_waits_at_most_the_timeout_then_reports_unavailable(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    stub = StubEncoder()
    stub.gate = threading.Event()
    provider = _provider(artifacts, stub, timeout=0.05)
    holder = threading.Thread(target=provider.embed_documents, args=(["long running"],))
    holder.start()
    deadline = time.monotonic() + 5
    while stub.in_flight == 0 and time.monotonic() < deadline:
        time.sleep(0.005)
    started = time.monotonic()
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_query("waiting")
    assert time.monotonic() - started < 2.0
    stub.gate.set()
    holder.join(timeout=10)
    assert provider.embed_query("after release") == _unit_vector("after release")


def test_provider_from_settings_rejects_a_changed_model_identity(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        embedding_model_revision="0" * 40,
        embedding_manifest_path=tmp_path / "manifest.json",
    )
    with pytest.raises(ModelArtifactError):
        provider_from_settings(settings)


def test_readiness_reports_not_ok_without_loading_when_artifacts_fail(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    manifest, model_dir = artifacts
    (model_dir / "config.json").unlink()
    report = readiness(manifest=manifest, model_dir=model_dir)
    assert report.ok is False
    assert report.problems == ("artifact config.json: missing",)


def test_readiness_ok_and_profile_checks(artifacts: tuple[ModelManifest, Path]) -> None:
    manifest, model_dir = artifacts
    profile = {
        "model_id": EMBEDDING_MODEL_ID,
        "model_revision": EMBEDDING_MODEL_REVISION,
        "dimensions": 1024,
        "preprocessing_hash": f"  {preprocessing_hash()}  ",  # CHAR(64) padding is stripped
    }
    assert readiness(manifest=manifest, model_dir=model_dir, profile=profile).ok is True
    profile["dimensions"] = 768
    report = readiness(manifest=manifest, model_dir=model_dir, profile=profile)
    assert report.ok is False
    assert report.problems == ("profile field differs: dimensions",)


def test_check_profile_matches_raises_on_mismatch(artifacts: tuple[ModelManifest, Path]) -> None:
    provider = _provider(artifacts, StubEncoder())
    good = {
        "model_id": EMBEDDING_MODEL_ID,
        "model_revision": EMBEDDING_MODEL_REVISION,
        "dimensions": 1024,
        "preprocessing_hash": preprocessing_hash(),
    }
    check_profile_matches(provider, good)
    bad = dict(good, model_revision="f" * 40, preprocessing_hash="a" * 64)
    with pytest.raises(EmbeddingError) as info:
        check_profile_matches(provider, bad)
    assert "model_revision" in str(info.value)
    assert "preprocessing_hash" in str(info.value)
    assert "f" * 40 not in str(info.value)  # values are never echoed


# -- startup and call-path failures (MVP-021c) -------------------------------------------


def _counting_loader(calls: list[Path], error: BaseException | None) -> Any:
    def loader(model_dir: Path, threads: int | None) -> LoadedEncoder:
        calls.append(model_dir)
        if error is not None:
            raise error
        return LoadedEncoder(model=StubEncoder(), inference_mode=lambda: nullcontext())

    return loader


def test_loader_exception_maps_to_embedding_unavailable_on_every_call_path(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    manifest, model_dir = artifacts
    calls: list[Path] = []
    provider = BgeM3EmbeddingProvider(
        manifest=manifest,
        model_dir=model_dir,
        loader=_counting_loader(calls, OSError("weights could not be mapped")),
    )
    with pytest.raises(EmbeddingUnavailable):
        provider.load()
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_documents(["texto de prueba"])
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_query("consulta")
    assert len(calls) == 1  # the failure is remembered: no second loader attempt


def test_failed_verification_fails_fast_without_rehashing_on_later_calls(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    manifest, model_dir = artifacts
    (model_dir / "pytorch_model.bin").write_bytes(b"tampered-bytes")
    calls: list[Path] = []
    provider = BgeM3EmbeddingProvider(
        manifest=manifest, model_dir=model_dir, loader=_counting_loader(calls, None)
    )
    with pytest.raises(ModelArtifactError):
        provider.load()  # the first failure keeps its typed cause for the startup log
    # Repairing the file does not help until the process restarts: no re-hash, no load.
    (model_dir / "pytorch_model.bin").write_bytes(b"weights-bytes")
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_documents(["texto de prueba"])
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_query("consulta")
    assert calls == []


def test_document_path_maps_artifact_errors_to_embedding_unavailable(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    manifest, model_dir = artifacts
    (model_dir / "config.json").unlink()
    provider = BgeM3EmbeddingProvider(
        manifest=manifest, model_dir=model_dir, loader=_counting_loader([], None)
    )
    with pytest.raises(EmbeddingUnavailable):
        provider.embed_documents(["texto de prueba"])


def test_successful_load_is_not_affected_by_the_failure_memory(
    artifacts: tuple[ModelManifest, Path],
) -> None:
    manifest, model_dir = artifacts
    calls: list[Path] = []
    provider = BgeM3EmbeddingProvider(
        manifest=manifest, model_dir=model_dir, loader=_counting_loader(calls, None)
    )
    provider.load()
    provider.load()
    assert len(calls) == 1
    assert provider.embed_documents(["texto"])[0] == _unit_vector("texto")
