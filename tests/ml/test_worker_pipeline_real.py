"""Real worker parsing, chunking and embedding chain (MVP-021c, marker `ml`). Run in test-ml only.

Chain under test, with every stage real: ``ParsingStep`` (isolated child process, the real text
parser for TXT and the real Docling native path for a PDF), the pinned BGE-M3 ``tokenizer.json`` via
``load_tokenizer_from_settings``, ``TokenAwareChunker`` and the BGE-M3 provider with the pinned
weights from DKMS_MODELS_DIR, offline (compose ``network_mode: none``).

What is NOT exercised here: PostgreSQL and the S3 emulator. The test-ml image has neither, so the
generation staging and fenced writes are covered by tests/integration/test_worker_pipeline_e2e.py
(with a fake embedder). This test proves that real vectors have the contract shape and norm and
that retrieval scores are plausible. It does not prove retrieval quality.

Missing or corrupt artifacts FAIL, never skip.
"""

from __future__ import annotations

import math
import resource
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from dkms.adapters.embeddings.bge_m3 import BgeM3EmbeddingProvider, provider_from_settings
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.adapters.indexing.hf_tokenizer import HfTokenizer, load_tokenizer_from_settings
from dkms.config import Settings
from dkms.domain.indexing import ParsedDocument
from dkms.worker.parsing_step import ParsingStep
from fixtures.documents.builders import SPANISH_PHRASE, build_native_pdf

pytestmark = pytest.mark.ml

REPO_ROOT = Path(__file__).resolve().parents[2]
SPANISH_TXT = REPO_ROOT / "tests" / "fixtures" / "parsing" / "spanish.txt"
MAX_TOKENS = 512
OVERLAP_TOKENS = 64
UNRELATED = "The recipe calls for two cups of flour and a pinch of salt."


def _peak_rss_mib() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0  # KiB on Linux


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


@pytest.fixture(scope="module")
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture(scope="module")
def provider(settings: Settings) -> Iterator[BgeM3EmbeddingProvider]:
    built = provider_from_settings(settings)
    started = time.monotonic()
    built.load()
    print(f"\nbge-m3 load {time.monotonic() - started:.1f}s peak_rss={_peak_rss_mib():.0f}MiB")
    yield built


@pytest.fixture(scope="module")
def tokenizer(settings: Settings) -> HfTokenizer:
    return load_tokenizer_from_settings(settings)


@pytest.fixture(scope="module")
def step(settings: Settings) -> ParsingStep:
    return ParsingStep.from_settings(settings)


@pytest.fixture(scope="module")
def native_pdf(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("worker-ml") / "native.pdf"
    path.write_bytes(build_native_pdf())
    return path


def _chunks_and_vectors(
    parsed: ParsedDocument, tokenizer: HfTokenizer, provider: BgeM3EmbeddingProvider
) -> tuple[list, list[list[float]]]:
    chunker = TokenAwareChunker(tokenizer, max_chunks=5000)
    chunks = chunker.chunk(
        parsed, extraction_id=uuid4(), max_tokens=MAX_TOKENS, overlap_tokens=OVERLAP_TOKENS
    )
    vectors = provider.embed_documents([chunk.content for chunk in chunks])
    return list(chunks), vectors


def _assert_contract(chunks: list, vectors: list[list[float]], tokenizer: HfTokenizer) -> None:
    assert chunks, "the parsed document produced no chunks"
    assert len(vectors) == len(chunks)
    for chunk, vector in zip(chunks, vectors, strict=True):
        assert len(vector) == 1024
        assert all(math.isfinite(x) for x in vector)
        assert abs(math.sqrt(sum(x * x for x in vector)) - 1.0) <= 1e-3
        assert chunk.token_count <= MAX_TOKENS
        # The chunker's count is the real tokenizer's count with special tokens (MVP-019).
        assert tokenizer.encode(chunk.content).count + tokenizer.special_token_overhead == (
            chunk.token_count
        )


def test_spanish_txt_is_parsed_chunked_and_embedded_with_real_components(
    step: ParsingStep, tokenizer: HfTokenizer, provider: BgeM3EmbeddingProvider
) -> None:
    parsed = step.run(SPANISH_TXT, "text/plain", language_hint="es", should_stop=lambda: False)
    started = time.monotonic()
    chunks, vectors = _chunks_and_vectors(parsed, tokenizer, provider)
    print(f"\nspanish txt: {len(chunks)} chunks embedded in {time.monotonic() - started:.2f}s")
    _assert_contract(chunks, vectors, tokenizer)


def test_native_pdf_keeps_pages_and_produces_contract_vectors(
    step: ParsingStep,
    tokenizer: HfTokenizer,
    provider: BgeM3EmbeddingProvider,
    native_pdf: Path,
) -> None:
    parsed = step.run(native_pdf, "application/pdf", language_hint="es", should_stop=lambda: False)
    assert SPANISH_PHRASE in parsed.canonical_text
    assert any(block.page_start == 1 for block in parsed.blocks)
    chunks, vectors = _chunks_and_vectors(parsed, tokenizer, provider)
    _assert_contract(chunks, vectors, tokenizer)
    assert any(chunk.page_start == 1 for chunk in chunks)


def test_permit_query_scores_its_own_passage_above_unrelated_text(
    step: ParsingStep,
    tokenizer: HfTokenizer,
    provider: BgeM3EmbeddingProvider,
    tmp_path: Path,
) -> None:
    """A sanity check with a passage that is actually about permits (not a quality benchmark)."""
    passage = (
        "Requisitos para el permiso de construcción: plano del sitio, memoria de cálculo "
        "estructural y pago de las tasas municipales antes de iniciar la obra.\n"
    )
    path = tmp_path / "permiso.txt"
    path.write_text(passage, encoding="utf-8")
    parsed = step.run(path, "text/plain", language_hint="es", should_stop=lambda: False)
    chunks, vectors = _chunks_and_vectors(parsed, tokenizer, provider)
    _assert_contract(chunks, vectors, tokenizer)
    query = provider.embed_query("requisitos para obtener un permiso de construcción")
    unrelated = provider.embed_query(UNRELATED)
    best = max(_dot(query, vector) for vector in vectors)
    print(f"\nbest chunk score {best:.3f} vs unrelated {_dot(query, unrelated):.3f}")
    assert best > _dot(query, unrelated)
