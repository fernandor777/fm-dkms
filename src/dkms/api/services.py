"""Lazy application service container for the HTTP layer (MVP-012b).

``create_app`` stores one :class:`ServiceContainer` on ``app.state.services``. Nothing is built
at import or application construction: the first call to :meth:`ServiceContainer.documents`
creates the lazy SQLAlchemy engine, the S3 object store and the :class:`DocumentService`. Engine
and store creation open no connection (psycopg and boto3 clients connect on first use).

One :class:`_UploadBackend` (engine, sessionmaker, S3 store) belongs to each container and is built
once, on the first service that needs it. Both upload services are built from it, so a container
has one engine and one pool. ``close()`` disposes that engine at application shutdown.

Tests inject ready-made services (``ServiceContainer(settings, document_service=...,
version_service=...)``) to use a throwaway database, a fake or flaky store, or synchronization
hooks.

Configuration errors (missing ``DKMS_DATABASE_URL`` or S3 settings) raise
:class:`ServicesNotConfiguredError`; the route maps it to a sanitized 500 problem.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeVar
from uuid import UUID

from dkms.application.audit_recorder import AuditRecorder
from dkms.application.read_service import ReadService
from dkms.application.tenant_calendar import TenantCalendar
from dkms.application.upload_protocol import AcceptedUpload
from dkms.config import Settings
from dkms.domain.documents import CreateDocumentCommand, NewVersionCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session, sessionmaker

    from dkms.application.collection_service import CollectionService
    from dkms.application.document_relation_service import DocumentRelationService
    from dkms.application.document_visibility_service import DocumentVisibilityService
    from dkms.application.reindex_service import ReindexResult
    from dkms.application.search_service import CitedChunk
    from dkms.domain.search import SearchCommand
    from dkms.ports.embeddings import EmbeddingProvider
    from dkms.ports.object_store import ObjectStore

__all__ = [
    "DocumentAcceptor",
    "ServiceContainer",
    "Reindexer",
    "ReadService",
    "Searcher",
    "ServicesNotConfiguredError",
    "VersionAppender",
]

logger = logging.getLogger("dkms.api.services")


class ServicesNotConfiguredError(RuntimeError):
    """Required infrastructure settings are missing or invalid. The message is fixed text."""


class DocumentAcceptor(Protocol):
    """The part of ``DocumentService`` used by the upload route."""

    def accept_initial_upload(
        self,
        identity: IdentityContext,
        command: CreateDocumentCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload: ...


class VersionAppender(Protocol):
    """The part of ``VersionService`` used by the version append route."""

    def authorize_target(
        self, identity: IdentityContext, document_id: UUID, idempotency_key: str
    ) -> None: ...

    def append_version(
        self,
        identity: IdentityContext,
        document_id: UUID,
        command: NewVersionCommand,
        upload: ValidatedUpload,
        idempotency_key: str,
        claimed_sha256: str | None = None,
    ) -> AcceptedUpload: ...


class Reindexer(Protocol):
    """The part of ``ReindexService`` used by the reindex route (MVP-023b)."""

    def request_reindex(
        self, identity: IdentityContext, document_id: UUID, version_id: UUID
    ) -> ReindexResult: ...


class Searcher(Protocol):
    """The part of ``SearchService`` used by the search route (MVP-027, audit MVP-028b2)."""

    def search_cited(
        self, identity: IdentityContext, command: SearchCommand
    ) -> list[CitedChunk]: ...

    def record_invalid_request(
        self, identity: IdentityContext, body: Mapping[str, object]
    ) -> None: ...


_T = TypeVar("_T")


@dataclass(frozen=True)
class _UploadBackend:
    """Engine, sessionmaker and S3 store shared by one container's upload services."""

    engine: Engine
    session_factory: sessionmaker[Session]
    store: ObjectStore


def _open_backend(settings: Settings) -> _UploadBackend:
    """Build the store, then the engine. Configuration errors are sanitized."""
    # Imported here so that create_app does not load SQLAlchemy engines or boto3 clients.
    from dkms.adapters.db.session import (
        DatabaseNotConfiguredError,
        build_engine,
        build_sessionmaker,
    )
    from dkms.adapters.storage.s3 import S3ObjectStore

    if settings.storage_backend != "s3":
        raise ServicesNotConfiguredError("object storage backend is not configured")
    # The store is built first: it is the cheaper check, and a failure here leaves no engine to
    # clean up.
    try:
        store = S3ObjectStore(settings)
    except ValueError as exc:
        logger.error("object store configuration rejected error=%s", type(exc).__name__)
        raise ServicesNotConfiguredError("required services are not configured") from None
    try:
        engine = build_engine(settings)
    except (DatabaseNotConfiguredError, ValueError) as exc:
        logger.error("database configuration rejected error=%s", type(exc).__name__)
        raise ServicesNotConfiguredError("required services are not configured") from None
    return _UploadBackend(engine, build_sessionmaker(engine), store)


class ServiceContainer:
    """Builds application services on first use and caches them (thread-safe).

    Lock: ``self._lock`` (re-entrant) guards every field below. ``documents()`` and ``versions()``
    run their builders under it, and the builders pull the backend through ``_get_backend``.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        document_service: DocumentAcceptor | None = None,
        version_service: VersionAppender | None = None,
        read_service: ReadService | None = None,
        collection_service: CollectionService | None = None,
        document_visibility_service: DocumentVisibilityService | None = None,
        document_relation_service: DocumentRelationService | None = None,
        reindex_service: Reindexer | None = None,
        search_service: Searcher | None = None,
        tenant_calendar: TenantCalendar | None = None,
    ) -> None:
        self._settings = settings
        # One calendar for every service of this container: "today" in DKMS_TENANT_TIMEZONE
        # (S11-015e).
        self._calendar = (
            tenant_calendar
            if tenant_calendar is not None
            else TenantCalendar.from_settings(settings)
        )
        self._documents: DocumentAcceptor | None = document_service
        self._versions: VersionAppender | None = version_service
        self._reads: ReadService | None = read_service
        self._collections: CollectionService | None = collection_service
        self._document_visibility: DocumentVisibilityService | None = document_visibility_service
        self._document_relations: DocumentRelationService | None = document_relation_service
        self._reindex: Reindexer | None = reindex_service
        self._search: Searcher | None = search_service
        self._audit: AuditRecorder | None = None
        self._backend: _UploadBackend | None = None
        self._built_services = 0
        self._lock = threading.RLock()

    @property
    def settings(self) -> Settings:
        return self._settings

    def tenant_calendar(self) -> TenantCalendar:
        """The calendar behind ``as_of`` defaults and the echoed search date (no I/O)."""
        return self._calendar

    def documents(self) -> DocumentAcceptor:
        if self._documents is None:
            with self._lock:
                if self._documents is None:
                    self._documents = self._build(
                        lambda: _build_document_service(self._settings, self._get_backend)
                    )
        return self._documents

    def versions(self) -> VersionAppender:
        if self._versions is None:
            with self._lock:
                if self._versions is None:
                    self._versions = self._build(
                        lambda: _build_version_service(self._settings, self._get_backend)
                    )
        return self._versions

    def reads(self) -> ReadService:
        if self._reads is None:
            with self._lock:
                if self._reads is None:
                    self._reads = self._build(
                        lambda: _build_read_service(
                            self._settings, self._get_backend, self._calendar
                        )
                    )
        return self._reads

    def collections(self) -> CollectionService:
        if self._collections is None:
            with self._lock:
                if self._collections is None:
                    self._collections = self._build(
                        lambda: _build_collection_service(
                            self._settings, self._get_backend, self._calendar
                        )
                    )
        return self._collections

    def document_visibility(self) -> DocumentVisibilityService:
        if self._document_visibility is None:
            with self._lock:
                if self._document_visibility is None:
                    self._document_visibility = self._build(
                        lambda: _build_document_visibility_service(
                            self._settings, self._get_backend, self._calendar
                        )
                    )
        return self._document_visibility

    def document_relations(self) -> DocumentRelationService:
        if self._document_relations is None:
            with self._lock:
                if self._document_relations is None:
                    self._document_relations = self._build(
                        lambda: _build_document_relation_service(self._settings, self._get_backend)
                    )
        return self._document_relations

    def reindex(self) -> Reindexer:
        if self._reindex is None:
            with self._lock:
                if self._reindex is None:
                    self._reindex = self._build(
                        lambda: _build_reindex_service(self._settings, self._get_backend)
                    )
        return self._reindex

    def search(self) -> Searcher:
        if self._search is None:
            with self._lock:
                if self._search is None:
                    self._search = self._build(
                        lambda: _build_search_service(
                            self._settings, self._get_backend, self._calendar
                        )
                    )
        return self._search

    def audit_recorder(self) -> AuditRecorder:
        """Short-transaction audit writer for upload rejections (MVP-028b1), on the shared engine.

        Raises ``ServicesNotConfiguredError`` when the database is not configured.
        """
        if self._audit is None:
            with self._lock:
                if self._audit is None:
                    self._audit = AuditRecorder(self._get_backend().session_factory)
        return self._audit

    def probe_database(self) -> None:
        """Readiness: one ``SELECT 1`` on a pooled connection, rolled back at once.

        Raises ``ServicesNotConfiguredError`` or a driver error; callers map any failure to
        ``unavailable`` and never expose the message.
        """
        from sqlalchemy import text

        with self._get_backend().engine.connect() as connection:
            connection.execute(text("SELECT 1")).scalar_one()

    def probe_storage(self) -> None:
        """Readiness: bounded bucket reachability through ``ObjectStore.ping``."""
        self._get_backend().store.ping()

    def close(self) -> None:
        """Dispose the shared engine (application shutdown). Services built earlier stop working."""
        with self._lock:
            backend, self._backend = self._backend, None
        if backend is not None:
            backend.engine.dispose()

    # ------------------------------------------------------------------ helpers (lock held)

    def _get_backend(self) -> _UploadBackend:
        with self._lock:
            if self._backend is None:
                self._backend = _open_backend(self._settings)
            return self._backend

    def _build(self, build: Callable[[], _T]) -> _T:
        """Run one service builder. A failure disposes the engine only if no service uses it."""
        try:
            service = build()
        except BaseException:
            with self._lock:
                if self._built_services == 0 and self._backend is not None:
                    backend, self._backend = self._backend, None
                    backend.engine.dispose()
            raise
        with self._lock:
            self._built_services += 1
        return service


def _build_document_service(
    settings: Settings, get_backend: Callable[[], _UploadBackend]
) -> DocumentAcceptor:
    from dkms.application.document_service import DocumentService

    backend = get_backend()
    return DocumentService(backend.session_factory, backend.store, settings)


def _build_version_service(
    settings: Settings, get_backend: Callable[[], _UploadBackend]
) -> VersionAppender:
    from dkms.application.version_service import VersionService

    backend = get_backend()
    return VersionService(backend.session_factory, backend.store, settings)


def _build_read_service(
    settings: Settings,
    get_backend: Callable[[], _UploadBackend],
    calendar: TenantCalendar | None = None,
) -> ReadService:
    backend = get_backend()
    resolved = calendar if calendar is not None else TenantCalendar.from_settings(settings)
    return ReadService(backend.session_factory, backend.store, settings, calendar=resolved)


def _build_reindex_service(
    settings: Settings, get_backend: Callable[[], _UploadBackend]
) -> Reindexer:
    from dkms.application.reindex_service import ReindexService

    backend = get_backend()
    return ReindexService(backend.session_factory, settings)


def _build_collection_service(
    settings: Settings,
    get_backend: Callable[[], _UploadBackend],
    calendar: TenantCalendar | None = None,
) -> CollectionService:
    from dkms.application.collection_service import CollectionService

    backend = get_backend()
    return CollectionService(
        backend.session_factory,
        sharing=settings.tenant_sharing_policy(),
        calendar=calendar if calendar is not None else TenantCalendar.from_settings(settings),
    )


def _build_document_visibility_service(
    settings: Settings,
    get_backend: Callable[[], _UploadBackend],
    calendar: TenantCalendar | None = None,
) -> DocumentVisibilityService:
    from dkms.application.document_visibility_service import DocumentVisibilityService

    backend = get_backend()
    return DocumentVisibilityService(
        backend.session_factory,
        sharing=settings.tenant_sharing_policy(),
        calendar=calendar if calendar is not None else TenantCalendar.from_settings(settings),
    )


def _build_document_relation_service(
    settings: Settings, get_backend: Callable[[], _UploadBackend]
) -> DocumentRelationService:
    from dkms.application.document_relation_service import DocumentRelationService

    backend = get_backend()
    return DocumentRelationService(backend.session_factory)


def build_query_embedder(settings: Settings) -> EmbeddingProvider | None:
    """The query-side provider for semantic/hybrid search, or ``None`` when it cannot be built.

    ``search_semantic_enabled=false`` yields ``None`` without touching the model configuration.
    Mirrors the worker: ``embedding_backend=fake`` is an explicit, non-production choice and yields
    the labelled fake provider. Otherwise the pinned BGE-M3 provider is built from the manifest
    only; no weights load here. The first query loads them, inside its bounded embedding call. A
    missing or invalid model configuration yields ``None``, so semantic/hybrid return 503 and
    keyword search is unaffected. The reason is logged as a class name only.
    """
    from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
    from dkms.model_artifacts.manifest import ManifestError, ModelArtifactError

    if not settings.search_semantic_enabled:
        # Keyword-only mode: no provider exists, so the search service raises the same
        # EmbeddingUnavailable (503 EMBEDDING_UNAVAILABLE) as a missing model. No model load.
        return None
    if settings.embedding_backend == "fake":
        try:
            return FakeEmbeddingProvider(settings)
        except ValueError:
            return None
    if settings.embedding_backend == "http":
        from dkms.adapters.embeddings.http import http_provider_from_settings

        # No I/O here: an unreachable service makes each query fail with 503, and recover later.
        return http_provider_from_settings(settings)
    try:
        from dkms.adapters.embeddings.bge_m3 import provider_from_settings

        return provider_from_settings(settings)
    except (ModelArtifactError, ManifestError, OSError, ValueError) as exc:
        logger.warning("query embedding provider unavailable error=%s", type(exc).__name__)
        return None


def _build_search_service(
    settings: Settings,
    get_backend: Callable[[], _UploadBackend],
    calendar: TenantCalendar | None = None,
) -> Searcher:
    from dkms.application.search_service import SearchService, service_embedding_timeout
    from dkms.domain.identifiers import parse_identifier_kinds

    backend = get_backend()
    audit_key = (
        settings.audit_hash_key.get_secret_value().encode("utf-8")
        if settings.audit_hash_key is not None
        else None
    )
    return SearchService(
        backend.session_factory,
        embedder=build_query_embedder(settings),
        # The service waits a margin longer than the provider's own query timeout (derived).
        embedding_timeout_seconds=service_embedding_timeout(
            settings.embedding_query_timeout_seconds
        ),
        embedding_max_inflight=settings.embedding_query_max_inflight,
        audit_hash_key=audit_key,
        # S11-014d: the same enabled kinds as indexing (DKMS_IDENTIFIER_PATTERNS) and w_id.
        identifier_kinds=parse_identifier_kinds(settings.identifier_patterns),
        identifier_weight=settings.search_identifier_weight,
        calendar=calendar if calendar is not None else TenantCalendar.from_settings(settings),
    )
