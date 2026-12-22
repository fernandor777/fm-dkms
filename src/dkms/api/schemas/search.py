"""Search DTOs (plan sections 7.1, 7.3, 8.4).

Defaults: mode=hybrid, filters empty, version_scope=published, limit=10.
``collection_ids`` omitted means no collection filter; supplied empty is rejected.
``SearchRequest`` is the API form of the domain ``SearchCommand``.
"""

from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from dkms.api.schemas.common import IsoDate, StrictModel, domain_validation
from dkms.api.schemas.currency import CurrencyView
from dkms.domain import JsonValue
from dkms.domain.search import (
    DEFAULT_SEARCH_LIMIT,
    MAX_REFERENCE_ID_CHARS,
    MAX_REFERENCE_TYPE_CHARS,
    MAX_SEARCH_FILTER_ITEMS,
    MAX_SEARCH_LIMIT,
    MAX_SEARCH_QUERY_CHARS,
    MAX_SEARCH_SNIPPET_CHARS,
    MAX_SEARCH_VERSION_IDS,
    ScoreType,
    SearchCommand,
    SearchFilters,
    SearchMode,
    VersionScope,
    validate_search_command,
)

__all__ = [
    "SearchFiltersRequest",
    "SearchRequest",
    "SearchResponse",
    "SearchResult",
    "SearchSource",
]


class SearchFiltersRequest(StrictModel):
    collection_ids: list[UUID] | None = None
    """Only these collections (any of them). Omit for no filter; an empty list is rejected."""
    document_types: list[str] = Field(default_factory=list, max_length=MAX_SEARCH_FILTER_ITEMS)
    """Only these document types."""
    reference_type: str | None = Field(
        default=None, min_length=1, max_length=MAX_REFERENCE_TYPE_CHARS
    )
    """Goes together with reference_id."""
    reference_id: str | None = Field(default=None, min_length=1, max_length=MAX_REFERENCE_ID_CHARS)
    """Goes together with reference_type."""
    version_ids: list[UUID] = Field(default_factory=list, max_length=MAX_SEARCH_VERSION_IDS)
    """Versions to search; only with version_scope explicit."""
    # S11-015e: keep documents IN_FORCE or UNKNOWN on this ISO date. Off when omitted.
    valid_on: IsoDate | None = None
    """Keep only documents in force or undated on this date."""

    def to_domain(self) -> SearchFilters:
        return SearchFilters(
            collection_ids=None if self.collection_ids is None else tuple(self.collection_ids),
            document_types=tuple(self.document_types),
            reference_type=self.reference_type,
            reference_id=self.reference_id,
            version_ids=tuple(self.version_ids),
            valid_on=self.valid_on,
        )


class SearchRequest(StrictModel):
    """``POST /v1/knowledge/search`` body."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"query": "requisitos para cercas", "mode": "keyword", "limit": 5}]
        }
    )

    query: str = Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)
    """What to search for."""
    mode: SearchMode = SearchMode.HYBRID
    """keyword, semantic or hybrid."""
    filters: SearchFiltersRequest = Field(default_factory=SearchFiltersRequest)
    """Narrow the documents searched."""
    version_scope: VersionScope = VersionScope.PUBLISHED
    """published, or explicit with filters.version_ids."""
    limit: int = Field(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT)
    """Maximum number of results."""
    # S11-015e: the date of validity_status. Omitted: filters.valid_on, else today (tenant zone).
    as_of: IsoDate | None = None
    """Date used for validity_status; it does not filter. Must equal filters.valid_on if both are
    given."""

    def to_domain(self) -> SearchCommand:
        return SearchCommand(
            query=self.query,
            mode=_mode_literal(self.mode),
            filters=self.filters.to_domain(),
            version_scope=_scope_literal(self.version_scope),
            limit=self.limit,
            as_of=self.as_of,
        )

    @model_validator(mode="after")
    def _check_domain_rules(self) -> Self:
        with domain_validation():
            validate_search_command(self.to_domain())
        return self


class SearchSource(StrictModel):
    document_url: str
    """The document."""
    version_content_url: str
    """Download of the original version."""


class SearchResult(StrictModel):
    document_id: UUID
    """Document ID."""
    version_id: UUID
    """Version ID."""
    version_number: int = Field(ge=1)
    """Version number, starting at 1."""
    extraction_id: UUID
    """Extraction ID."""
    chunk_id: UUID
    """Matching chunk."""
    title: str
    """Title."""
    snippet: str = Field(max_length=MAX_SEARCH_SNIPPET_CHARS)
    """Plain text from the chunk."""
    page_start: int | None = Field(default=None, ge=1)
    """First page (PDF, from 1); null for other formats."""
    page_end: int | None = Field(default=None, ge=1)
    """Last page (PDF, from 1); null for other formats."""
    section_path: list[str]
    """Headings leading to this text, outermost first."""
    source_locator: dict[str, JsonValue]
    """Where the text is in the original: block ordinals and, when known, layout details."""
    score: float
    """Ranking score. Comparable only within one response."""
    score_type: ScoreType
    """What the score measures."""
    source: SearchSource
    """Where to read the document and its original."""
    # S11-015b: currency of this hit's version (design 6.5). legally_superseded: S11-015d.
    currency: CurrencyView
    """Whether the hit is current and in force."""

    @model_validator(mode="after")
    def _check_page_order(self) -> Self:
        if self.page_start is not None and self.page_end is not None:
            if self.page_end < self.page_start:
                raise ValueError("page_end must be >= page_start")
        return self


class SearchResponse(StrictModel):
    query: str
    """The query searched."""
    mode: SearchMode
    """Mode used."""
    results: list[SearchResult]
    """Matches, best first."""
    next_cursor: Literal[None] = None
    """Always null: results are not paged."""
    # S11-015b: results whose version is not the document's latest (is_latest_version false).
    stale_result_count: int = Field(ge=0)
    """Results that are not the latest version or are legally superseded."""
    index_note: str | None = None
    """Note about the index, when there is one."""
    # S11-015e: the date every validity_status was computed for (as_of, else valid_on, else today).
    as_of: date
    """Date the validity statuses were judged on."""


def _mode_literal(value: SearchMode) -> Literal["keyword", "semantic", "hybrid"]:
    return value.value


def _scope_literal(value: VersionScope) -> Literal["published", "explicit"]:
    return value.value
