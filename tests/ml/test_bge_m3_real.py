"""Real BGE-M3 provider tests (marker `ml`, MVP-020b). Run only in the test-ml image.

They load the pinned, hash-verified weights from DKMS_MODELS_DIR with the network disabled
(compose `network_mode: none`, plus an in-process socket guard). Missing or corrupt artifacts
FAIL here; they are never skipped, because a skipped ML gate cannot prove retrieval works.
Timing and peak RSS are printed; run with `pytest -s` to see them.
"""

from __future__ import annotations

import math
import resource
import socket
import sys
import time
from collections.abc import Iterator
from typing import Any

import pytest

from dkms.adapters.embeddings.bge_m3 import BgeM3EmbeddingProvider, provider_from_settings
from dkms.config import Settings
from dkms.domain.embedding_spec import preprocessing_hash

pytestmark = pytest.mark.ml

EN = "Building permit application for a residential property"
ES = "Solicitud de permiso de construcción para una propiedad residencial"
UNRELATED = "The recipe calls for two cups of flour and a pinch of salt."


def _peak_rss_mib() -> float:
    # ru_maxrss is KiB on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.fixture(scope="module")
def loaded_provider() -> Iterator[tuple[BgeM3EmbeddingProvider, dict[str, Any]]]:
    seen: list[tuple[str, Any]] = []
    import torch

    real_load = torch.load

    def recording_load(*args: Any, **kwargs: Any) -> Any:
        seen.append((str(args[0]) if args else "?", kwargs.get("weights_only", "<default>")))
        return real_load(*args, **kwargs)

    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access attempted during the ML test")

    original_socket = socket.socket
    torch.load = recording_load  # type: ignore[assignment]
    socket.socket = refuse  # type: ignore[misc,assignment]
    try:
        settings = Settings(_env_file=None)
        provider = provider_from_settings(settings)
        started = time.perf_counter()
        provider.load()
        load_seconds = time.perf_counter() - started
        rss_after_load = _peak_rss_mib()
        info: dict[str, Any] = {
            "load_seconds": load_seconds,
            "rss_after_load_mib": rss_after_load,
            "torch_load_calls": list(seen),
            "python": sys.version.split()[0],
        }
        yield provider, info
    finally:
        torch.load = real_load  # type: ignore[assignment]
        socket.socket = original_socket  # type: ignore[misc]


def test_weights_load_offline_with_weights_only(
    loaded_provider: tuple[BgeM3EmbeddingProvider, dict[str, Any]],
) -> None:
    provider, info = loaded_provider
    assert provider.is_loaded
    assert provider.model_revision == "5617a9f61b028005a4858fdac845db406aefb181"
    assert provider.preprocessing_hash == preprocessing_hash()
    weight_calls = [c for c in info["torch_load_calls"] if c[0].endswith("pytorch_model.bin")]
    assert weight_calls, "pytorch_model.bin was not read through torch.load"
    assert all(flag is True for _, flag in weight_calls), weight_calls
    print(
        f"\n[ml] load_seconds={info['load_seconds']:.2f} "
        f"peak_rss_after_load_mib={info['rss_after_load_mib']:.0f} "
        f"torch_load_weights_only={[f for _, f in weight_calls]}"
    )


def test_three_texts_give_finite_unit_vectors_and_similarity_ordering(
    loaded_provider: tuple[BgeM3EmbeddingProvider, dict[str, Any]],
) -> None:
    provider, _ = loaded_provider
    started = time.perf_counter()
    en, es, other = provider.embed_documents([EN, ES, UNRELATED])
    elapsed = time.perf_counter() - started
    for vector in (en, es, other):
        assert len(vector) == 1024
        assert all(math.isfinite(x) for x in vector)
        assert abs(math.sqrt(_dot(vector, vector)) - 1.0) <= 1e-3
    sim_es_en = _dot(es, en)
    sim_unrelated_en = _dot(other, en)
    sim_unrelated_es = _dot(other, es)
    print(
        f"\n[ml] embed_documents(3) seconds={elapsed:.2f} "
        f"cos(es,en)={sim_es_en:.4f} cos(unrelated,en)={sim_unrelated_en:.4f} "
        f"cos(unrelated,es)={sim_unrelated_es:.4f} peak_rss_mib={_peak_rss_mib():.0f}"
    )
    assert sim_es_en > sim_unrelated_en
    assert sim_es_en > sim_unrelated_es


def test_query_path_is_identical_to_document_path(
    loaded_provider: tuple[BgeM3EmbeddingProvider, dict[str, Any]],
) -> None:
    provider, _ = loaded_provider
    started = time.perf_counter()
    as_query = provider.embed_query(ES)
    query_seconds = time.perf_counter() - started
    as_document = provider.embed_documents([ES])[0]
    assert as_query == as_document
    print(f"\n[ml] embed_query seconds={query_seconds:.3f}")


def test_english_query_ranks_spanish_permit_document_first(
    loaded_provider: tuple[BgeM3EmbeddingProvider, dict[str, Any]],
) -> None:
    provider, _ = loaded_provider
    docs = provider.embed_documents([UNRELATED, ES])
    query = provider.embed_query("How do I apply for a building permit?")
    scores = [_dot(query, d) for d in docs]
    print(f"\n[ml] cross-lingual scores unrelated={scores[0]:.4f} spanish={scores[1]:.4f}")
    assert scores[1] > scores[0]


def test_batch_larger_than_four_is_complete_and_consistent(
    loaded_provider: tuple[BgeM3EmbeddingProvider, dict[str, Any]],
) -> None:
    provider, _ = loaded_provider
    texts = [f"Expediente de permiso número {i} para edificio comercial." for i in range(9)]
    started = time.perf_counter()
    batch = provider.embed_documents(texts)
    elapsed = time.perf_counter() - started
    assert len(batch) == 9
    single = [provider.embed_query(t) for t in texts]
    max_diff = max(
        abs(a - b)
        for va, vs in zip(batch, single, strict=True)
        for a, b in zip(va, vs, strict=True)
    )
    print(
        f"\n[ml] batch(9) seconds={elapsed:.2f} max_abs_diff_batch_vs_single={max_diff:.2e} "
        f"peak_rss_mib={_peak_rss_mib():.0f}"
    )
    assert max_diff < 1e-4


def test_very_long_input_is_tokenizer_truncated_not_rejected(
    loaded_provider: tuple[BgeM3EmbeddingProvider, dict[str, Any]],
) -> None:
    provider, _ = loaded_provider
    long_text = " ".join(["cláusula de presupuesto y plazo"] * 1500)
    (vector,) = provider.embed_documents([long_text])
    assert len(vector) == 1024
    assert abs(math.sqrt(_dot(vector, vector)) - 1.0) <= 1e-3
