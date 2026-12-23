"""Collaborator factory for the worker's real indexing pipeline (MVP-021c).

:func:`build_pipeline` turns :class:`Settings` into an :class:`IndexingPipelineHandler`:

- object store: ``S3ObjectStore`` (``storage_backend=s3``; the fake store is not in the worker);
- parsing: ``ParsingStep.from_settings`` (isolated child process);
- tokenizer: the pinned BGE-M3 ``tokenizer.json`` via ``load_tokenizer_from_settings``;
- chunker: ``TokenAwareChunker`` with ``Settings.max_chunks``;
- embeddings: ``provider_from_settings`` (BGE-M3), or ``FakeEmbeddingProvider`` when
  ``embedding_backend=fake`` (refused in production by Settings and by the provider itself).

The keyword overrides exist for tests that inject fakes. The worker entry point passes none.
Building opens no database connection and loads no model weights; the caller loads the BGE-M3
model at startup (``worker/main.py``).

Configuration problems raise :class:`WiringError` with fixed text; no path, DSN or secret is echoed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from dkms.adapters.embeddings.bge_m3 import provider_from_settings
from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.adapters.embeddings.http import http_provider_from_settings
from dkms.adapters.indexing.chunker import TokenAwareChunker
from dkms.adapters.indexing.fake_tokenizer import FakeWordTokenizer
from dkms.adapters.indexing.hf_tokenizer import load_tokenizer_from_settings
from dkms.adapters.storage.s3 import S3ObjectStore
from dkms.application.indexing_service import IndexingService
from dkms.application.job_queue import JobQueue
from dkms.application.publication_service import (
    LEASE_LOST,
    VERSION_STATE,
    PublicationDenied,
    PublicationService,
)
from dkms.application.refresh_lexical_service import RefreshLexicalService
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import Settings
from dkms.domain.indexing import GenerationReceipt
from dkms.domain.jobs import JobKind, JobLease
from dkms.model_artifacts.manifest import ManifestError, ModelArtifactError
from dkms.ports.chunker import Chunker
from dkms.ports.embeddings import EmbeddingProvider
from dkms.ports.object_store import ObjectStore
from dkms.ports.tokenizer import TokenizerPort
from dkms.worker.dispatch import KindDispatchHandler
from dkms.worker.handlers import JobFailure, JobHandler, RetryableJobError, TerminalJobError
from dkms.worker.parsing_step import ParsingStep
from dkms.worker.pause_seam import PauseHook, pause_hook_from_settings
from dkms.worker.pipeline import IndexingPipelineHandler, PublishFn
from dkms.worker.refresh_lexical import RefreshLexicalHandler

__all__ = [
    "PipelineComponents",
    "WiringError",
    "build_pipeline",
    "build_service",
    "publication_failure",
    "publish_adapter",
]


class WiringError(Exception):
    """A required collaborator cannot be built from the configuration. The message is fixed text."""


@dataclass(frozen=True)
class PipelineComponents:
    # The worker's job handler: a KindDispatchHandler (S11-014e2) over the indexing pipeline.
    handler: JobHandler
    embedder: EmbeddingProvider


def build_object_store(settings: Settings) -> ObjectStore:
    if settings.storage_backend != "s3":
        raise WiringError("object storage backend is not configured for the worker")
    try:
        return S3ObjectStore(settings)
    except ValueError:
        raise WiringError("object storage configuration is invalid") from None


# Retries of one batch while the embedder service is unavailable: about two minutes.
EMBED_RETRY_DELAYS: Final = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 30.0, 30.0)


def build_tokenizer(settings: Settings) -> TokenizerPort:
    # Test-only (ADR 013): the test image has no BGE-M3 tokenizer, so a fake-backend worker in the
    # test environment uses the deterministic word tokenizer. Every other configuration loads the
    # pinned tokenizer.
    if settings.environment == "test" and settings.embedding_backend == "fake":
        return FakeWordTokenizer()
    try:
        return load_tokenizer_from_settings(settings)
    except (ModelArtifactError, ManifestError):
        raise WiringError("tokenizer artifacts are missing or invalid") from None
    except ImportError:
        raise WiringError("the tokenizer package is not installed in this image") from None


def build_embedder(settings: Settings) -> EmbeddingProvider:
    if settings.embedding_backend == "fake":
        try:
            return FakeEmbeddingProvider(settings)
        except ValueError:
            raise WiringError("the fake embedding backend is not allowed here") from None
    if settings.embedding_backend == "http":
        return http_provider_from_settings(settings)
    try:
        return provider_from_settings(settings)
    except (ModelArtifactError, ManifestError):
        raise WiringError("embedding model configuration is invalid") from None


def publication_failure(denial: PublicationDenied) -> JobFailure:
    """Map a publication denial to the handler failure contract (MVP-022).

    ``LEASE_LOST`` is retryable (another claim owns the job). ``VERSION_STATE`` and every other
    denial are terminal, with the code prefixed ``PUBLICATION_``.
    """
    if denial.code == LEASE_LOST:
        return RetryableJobError(LEASE_LOST)
    if denial.code == VERSION_STATE:
        return TerminalJobError("PUBLICATION_" + VERSION_STATE)
    return TerminalJobError("PUBLICATION_" + denial.code)


def publish_adapter(service: PublicationService) -> PublishFn:
    """The handler's ``publish`` callable: runs the fenced publication, maps denials to failures."""

    def publish(lease: JobLease, receipt: GenerationReceipt) -> None:
        try:
            service.publish(lease, receipt)
        except PublicationDenied as denial:
            raise publication_failure(denial) from None

    return publish


def build_service(
    settings: Settings,
    *,
    unit_of_work: UnitOfWork,
    queue: JobQueue,
    object_store: ObjectStore | None = None,
    tokenizer: TokenizerPort | None = None,
    embedder: EmbeddingProvider | None = None,
    chunker: Chunker | None = None,
    parsing: ParsingStep | None = None,
    pause: PauseHook | None = None,
) -> IndexingService:
    """The staging service (stage only, no publication). Each keyword replaces one collaborator."""
    store = object_store if object_store is not None else build_object_store(settings)
    tok = tokenizer if tokenizer is not None else build_tokenizer(settings)
    embed = embedder if embedder is not None else build_embedder(settings)
    chunk = (
        chunker if chunker is not None else TokenAwareChunker(tok, max_chunks=settings.max_chunks)
    )
    parse = parsing if parsing is not None else ParsingStep.from_settings(settings)
    return IndexingService(
        unit_of_work,
        store,
        parse,
        chunk,
        embed,
        queue,
        settings,
        tokenizer_identity=tok.identity,
        embed_retry_delays=EMBED_RETRY_DELAYS if settings.embedding_backend == "http" else (),
        pause=pause if pause is not None else pause_hook_from_settings(settings),
    )


def build_pipeline(
    settings: Settings,
    *,
    unit_of_work: UnitOfWork,
    queue: JobQueue,
    object_store: ObjectStore | None = None,
    tokenizer: TokenizerPort | None = None,
    embedder: EmbeddingProvider | None = None,
    chunker: Chunker | None = None,
    parsing: ParsingStep | None = None,
    publish: PublishFn | None = None,
    pause: PauseHook | None = None,
) -> PipelineComponents:
    """The real job handler (stage, then fenced publication), behind kind dispatch (S11-014e2).

    INDEX_VERSION and REINDEX_VERSION run the indexing pipeline. REFRESH_LEXICAL runs the copy
    handler (S11-014e3): one read and one write on the object store (the same store), and never the
    embedder or the parser. Keywords replace collaborators.

    ``publish`` replaces the fenced publication step; tests use it to exercise the not-published
    path (``publication_pending``). It is never set by the worker entry point.
    """
    embed = embedder if embedder is not None else build_embedder(settings)
    hook = pause if pause is not None else pause_hook_from_settings(settings)
    # One store for both job kinds: the index pipeline and the refresh copy (one read, one write).
    store = object_store if object_store is not None else build_object_store(settings)
    service = build_service(
        settings,
        unit_of_work=unit_of_work,
        queue=queue,
        object_store=store,
        tokenizer=tokenizer,
        embedder=embed,
        chunker=chunker,
        parsing=parsing,
        pause=hook,
    )
    publication = PublicationService(unit_of_work)
    publish_fn = publish if publish is not None else publish_adapter(publication)
    pipeline = IndexingPipelineHandler(service, queue, publish=publish_fn, pause=hook)
    refresh = RefreshLexicalHandler(
        RefreshLexicalService(unit_of_work, queue, settings, store),
        queue,
        publication=publication,
        pause=hook,
    )
    dispatch = KindDispatchHandler(
        {
            JobKind.INDEX_VERSION: pipeline,
            JobKind.REINDEX_VERSION: pipeline,
            JobKind.REFRESH_LEXICAL: refresh,
        }
    )
    return PipelineComponents(handler=dispatch, embedder=embed)
