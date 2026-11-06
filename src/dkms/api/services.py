"""Lazy application service container for the HTTP layer (MVP-012b).

``create_app`` stores one :class:`ServiceContainer` on ``app.state.services``. Nothing is built
at import or application construction: the first call to :meth:`ServiceContainer.documents`
creates the lazy SQLAlchemy engine, the S3 object store and the :class:`DocumentService`. Engine
and store creation open no connection (psycopg and boto3 clients connect on first use).

Tests inject a ready-made document service (``ServiceContainer(settings, document_service=...)``)
to use a throwaway database, a fake or flaky store, or synchronization hooks.

Configuration errors (missing ``DKMS_DATABASE_URL`` or S3 settings) raise
:class:`ServicesNotConfiguredError`; the route maps it to a sanitized 500 problem.
"""

from __future__ import annotations

import logging
import threading
from typing import Protocol

from dkms.application.document_service import AcceptedUpload
from dkms.config import Settings
from dkms.domain.documents import CreateDocumentCommand, ValidatedUpload
from dkms.domain.identity import IdentityContext

__all__ = [
    "DocumentAcceptor",
    "ServiceContainer",
    "ServicesNotConfiguredError",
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
    ) -> AcceptedUpload: ...


class ServiceContainer:
    """Builds application services on first use and caches them (thread-safe)."""

    def __init__(
        self,
        settings: Settings,
        *,
        document_service: DocumentAcceptor | None = None,
    ) -> None:
        self._settings = settings
        self._documents: DocumentAcceptor | None = document_service
        self._lock = threading.Lock()

    @property
    def settings(self) -> Settings:
        return self._settings

    def documents(self) -> DocumentAcceptor:
        if self._documents is None:
            with self._lock:
                if self._documents is None:
                    self._documents = _build_document_service(self._settings)
        return self._documents


def _build_document_service(settings: Settings) -> DocumentAcceptor:
    # Imported here so that create_app does not load SQLAlchemy engines or boto3 clients.
    from dkms.adapters.db.session import (
        DatabaseNotConfiguredError,
        build_engine,
        build_sessionmaker,
    )
    from dkms.adapters.storage.s3 import S3ObjectStore
    from dkms.application.document_service import DocumentService

    if settings.storage_backend != "s3":
        raise ServicesNotConfiguredError("object storage backend is not configured")
    # The store is built first: it is the cheaper check, and a failure here leaves no engine to
    # clean up. Once the engine exists, any later failure disposes it before propagating.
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
    try:
        return DocumentService(build_sessionmaker(engine), store, settings)
    except BaseException:
        engine.dispose()
        raise
