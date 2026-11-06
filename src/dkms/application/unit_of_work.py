"""Short transaction boundary for application services (plan 2, 6).

``UnitOfWork.transaction()`` opens exactly one ``Session.begin()`` block: it commits once when the
block exits normally and rolls back on any exception. Callers must not perform object IO, parsing
or model calls inside the block.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session, sessionmaker


class UnitOfWork:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with self._session_factory.begin() as session:
            yield session
