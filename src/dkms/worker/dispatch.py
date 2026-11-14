"""Dispatch of a leased job to the handler for its kind (S11-014e2, ADR-014).

:class:`KindDispatchHandler` is the worker's job handler. It runs the handler registered for
``lease.kind`` with the same ``should_stop`` and returns or raises what that handler does. A kind
without a handler fails terminally with ``UNSUPPORTED_JOB_KIND``.

:class:`RefreshLexicalPlaceholderHandler` stands in for REFRESH_LEXICAL until S11-014e3 replaces it.
It fails every such job terminally, so the dispatch path is testable and nothing succeeds by
accident.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Final

from dkms.domain.jobs import JobKind, JobLease
from dkms.worker.handlers import AbandonableJobHandler, JobHandler, TerminalJobError

__all__ = [
    "REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE",
    "UNSUPPORTED_JOB_KIND_CODE",
    "KindDispatchHandler",
    "RefreshLexicalPlaceholderHandler",
]

REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE: Final = "REFRESH_LEXICAL_NOT_IMPLEMENTED"
UNSUPPORTED_JOB_KIND_CODE: Final = "UNSUPPORTED_JOB_KIND"


class RefreshLexicalPlaceholderHandler:
    """Placeholder for REFRESH_LEXICAL until S11-014e3. Fails every job terminally."""

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        raise TerminalJobError(REFRESH_LEXICAL_NOT_IMPLEMENTED_CODE)


class KindDispatchHandler:
    """``JobHandler`` that routes each leased job to the handler registered for its kind.

    ``cancel()`` (the optional abandon hook) is forwarded to the handler that is running, when that
    handler implements it. The dispatcher holds no database transaction and records no job state.
    """

    def __init__(self, handlers: Mapping[JobKind, JobHandler]) -> None:
        self._handlers: dict[JobKind, JobHandler] = dict(handlers)
        self._active: JobHandler | None = None

    def handler_for(self, kind: JobKind) -> JobHandler | None:
        """The handler registered for ``kind``, or None when the kind is not dispatched."""
        return self._handlers.get(kind)

    def handle(self, lease: JobLease, should_stop: Callable[[], bool]) -> None:
        handler = self._handlers.get(lease.kind)
        if handler is None:
            raise TerminalJobError(UNSUPPORTED_JOB_KIND_CODE)
        self._active = handler
        handler.handle(lease, should_stop)

    def cancel(self) -> None:
        active = self._active
        if isinstance(active, AbandonableJobHandler):
            active.cancel()
