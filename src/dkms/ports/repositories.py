"""Repository ports used by application services (plan sections 6, 8.4).

Repositories receive an injected session, never commit, and return frozen DTOs.
"""

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from dkms.domain.identity import IdentityContext
from dkms.domain.search import Candidate, SearchCommand


class SearchRepository(Protocol):
    def keyword_candidates(
        self,
        identity: IdentityContext,
        command: SearchCommand,
        *,
        candidate_limit: int,
    ) -> list[Candidate]: ...

    def vector_candidates(
        self,
        identity: IdentityContext,
        command: SearchCommand,
        embedding: Sequence[float],
        *,
        embedding_profile_id: UUID,
        candidate_limit: int,
    ) -> list[Candidate]: ...
