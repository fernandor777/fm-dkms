"""MVP-021c worker wiring: collaborator factory, fake embeddings, failure mapping (no network)."""

from __future__ import annotations

import math
import socket
from pathlib import Path
from typing import Any

import pytest

from dkms.adapters.embeddings.bge_m3 import EMBEDDING_DIMENSIONS, BgeM3EmbeddingProvider
from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.domain.jobs import JobKind
from dkms.worker import wiring
from dkms.worker.dispatch import KindDispatchHandler
from dkms.worker.parsing_step import ParsingStep
from dkms.worker.pipeline import IndexingPipelineHandler
from dkms.worker.refresh_lexical import RefreshLexicalHandler
from dkms.worker.wiring import WiringError, build_embedder, build_object_store, build_pipeline
from fixtures.tokenizers import WordTokenizer

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access attempted in a unit test")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _s3_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "s3_endpoint_url": "http://127.0.0.1:9",
        "s3_bucket": "dkms-test",
        "s3_access_key_id": "k",
        "s3_secret_access_key": "s",
    }
    values.update(overrides)
    return Settings(**values)


# -- fake embedding provider -----------------------------------------------------------


def test_fake_provider_has_the_seeded_profile_identity() -> None:
    provider = FakeEmbeddingProvider(Settings(_env_file=None))
    assert provider.model_id == EMBEDDING_MODEL_ID
    assert provider.model_revision == EMBEDDING_MODEL_REVISION
    assert provider.dimensions == EMBEDDING_DIMENSIONS == 1024
    assert provider.preprocessing_hash == preprocessing_hash()


def test_fake_vectors_are_finite_unit_norm_and_deterministic() -> None:
    provider = FakeEmbeddingProvider(Settings(_env_file=None))
    first = provider.embed_documents(["permiso de construcción", "building permit"])
    again = provider.embed_documents(["permiso de construcción", "building permit"])
    assert first == again
    assert len(first) == 2
    for vector in first:
        assert len(vector) == 1024
        assert all(math.isfinite(x) for x in vector)
        assert abs(math.sqrt(sum(x * x for x in vector)) - 1.0) < 1e-9
    assert provider.embed_query("permiso de construcción") == first[0]
    assert provider.embed_documents([]) == []


@pytest.mark.parametrize("bad", ["", "   "])
def test_fake_provider_rejects_empty_text_like_the_real_provider(bad: str) -> None:
    from dkms.ports.embeddings import EmbeddingInputError

    with pytest.raises(EmbeddingInputError):
        FakeEmbeddingProvider(Settings(_env_file=None)).embed_documents([bad])


def test_fake_provider_is_not_constructible_in_production() -> None:
    settings = Settings(
        _env_file=None,
        environment="production",
        audit_hash_key="test-audit-hash-key-0123456789abcdef-x",
        storage_backend="s3",
        parser_backend="docling",
        embedding_backend="bge_m3",
    )
    with pytest.raises(ValueError, match="production"):
        FakeEmbeddingProvider(settings)


def test_fake_backend_selects_the_fake_provider_outside_production() -> None:
    assert isinstance(
        build_embedder(Settings(_env_file=None, embedding_backend="fake")), (FakeEmbeddingProvider)
    )


# -- object store ----------------------------------------------------------------------


def test_worker_store_is_the_s3_adapter_and_needs_a_bucket() -> None:
    assert isinstance(build_object_store(_s3_settings()), S3ObjectStore)
    with pytest.raises(WiringError, match="object storage configuration is invalid"):
        build_object_store(_s3_settings(s3_bucket=None))


def test_fake_storage_backend_is_not_a_worker_store() -> None:
    with pytest.raises(WiringError, match="not configured for the worker"):
        build_object_store(Settings(_env_file=None, storage_backend="fake"))


# -- model and tokenizer artifact failures map to configuration errors -----------------


def test_missing_manifest_is_a_wiring_error_for_the_embedder(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        embedding_backend="bge_m3",
        embedding_manifest_path=tmp_path / "absent.json",
        models_dir=tmp_path,
    )
    with pytest.raises(WiringError, match="embedding model configuration is invalid") as info:
        build_embedder(settings)
    assert str(tmp_path) not in str(info.value)


def test_missing_manifest_is_a_wiring_error_for_the_tokenizer(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        embedding_manifest_path=tmp_path / "absent.json",
        models_dir=tmp_path,
    )
    with pytest.raises(WiringError, match="tokenizer artifacts"):
        wiring.build_tokenizer(settings)


def test_bge_embedder_is_built_without_loading_weights() -> None:
    settings = Settings(
        _env_file=None,
        embedding_manifest_path=REPO_ROOT / "models" / "manifest.json",
        models_dir=REPO_ROOT / "models" / "cache",
    )
    embedder = build_embedder(settings)
    assert isinstance(embedder, BgeM3EmbeddingProvider)
    assert not embedder.is_loaded


# -- full factory with injected fakes ---------------------------------------------------


class _UnusedUnitOfWork:
    pass


class _UnusedQueue:
    def heartbeat(self, lease: object, *, lease_seconds: int) -> bool:  # pragma: no cover
        raise AssertionError("not called while building")

    def set_step(self, lease: object, step: object) -> None:  # pragma: no cover
        raise AssertionError("not called while building")


def test_build_pipeline_wires_the_real_handler_and_real_parsing_step() -> None:
    settings = _s3_settings(environment="test", embedding_backend="fake")
    components = build_pipeline(
        settings,
        unit_of_work=_UnusedUnitOfWork(),  # type: ignore[arg-type]
        queue=_UnusedQueue(),  # type: ignore[arg-type]
        tokenizer=WordTokenizer(),
    )
    # S11-014e2: the worker handler dispatches by kind; the index kinds reach the pipeline.
    assert isinstance(components.handler, KindDispatchHandler)
    index_handler = components.handler.handler_for(JobKind.INDEX_VERSION)
    assert isinstance(index_handler, IndexingPipelineHandler)
    assert components.handler.handler_for(JobKind.REINDEX_VERSION) is index_handler
    assert isinstance(
        components.handler.handler_for(JobKind.REFRESH_LEXICAL), RefreshLexicalHandler
    )
    assert isinstance(components.embedder, FakeEmbeddingProvider)
    service = index_handler._service  # type: ignore[attr-defined]
    assert isinstance(service._parsing, ParsingStep)  # type: ignore[attr-defined]
    assert service._tokenizer_identity == WordTokenizer().identity  # type: ignore[attr-defined]
