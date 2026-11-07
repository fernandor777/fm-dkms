"""Reusable parsing step for job handlers (MVP-018c seam; the pipeline itself is MVP-021).

:class:`ParsingStep` runs :class:`SubprocessDocumentParser` and converts the outcome into the
worker's failure contract (:mod:`dkms.worker.handlers`):

- a ``ParseError`` becomes ``RetryableJobError`` when its ``retryable`` flag is set and
  ``TerminalJobError`` otherwise, always carrying the public ``ParseErrorCode`` value;
- ``ParseInterrupted`` (cancel or stop) becomes a retryable ``PARSE_INTERRUPTED``.

A handler that uses this step must forward its own ``cancel()`` to :meth:`ParsingStep.cancel`
(the scheduler calls ``cancel`` on the handler at the shutdown deadline). The step holds no DB
transaction and records no job state.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

from dkms.adapters.parsing.text import ParseError
from dkms.config import Settings
from dkms.domain.indexing import ParsedDocument
from dkms.worker.handlers import JobFailure, RetryableJobError, TerminalJobError
from dkms.worker.subprocess_parser import ParseInterrupted, SubprocessDocumentParser

__all__ = ["PARSE_INTERRUPTED_CODE", "ParsingStep", "failure_for_parse_error"]

PARSE_INTERRUPTED_CODE: Final = "PARSE_INTERRUPTED"


def failure_for_parse_error(error: ParseError) -> JobFailure:
    """Public code plus the error's own retryability. Never carries the message."""
    if error.retryable:
        return RetryableJobError(error.code.value)
    return TerminalJobError(error.code.value)


class ParsingStep:
    def __init__(self, parser: SubprocessDocumentParser, *, timeout_seconds: int) -> None:
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be at least 1")
        self._parser = parser
        self._timeout_seconds = timeout_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> ParsingStep:
        return cls(
            SubprocessDocumentParser.from_settings(settings),
            timeout_seconds=settings.parser_timeout_seconds,
        )

    def run(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        should_stop: Callable[[], bool],
    ) -> ParsedDocument:
        """Parse in the child. Raises :class:`JobFailure` subclasses only."""
        try:
            return self._parser.parse(
                input_file,
                mime_type,
                language_hint=language_hint,
                timeout_seconds=self._timeout_seconds,
                should_stop=should_stop,
            )
        except ParseInterrupted:
            raise RetryableJobError(PARSE_INTERRUPTED_CODE) from None
        except ParseError as exc:
            raise failure_for_parse_error(exc) from None

    def cancel(self) -> None:
        self._parser.cancel()
