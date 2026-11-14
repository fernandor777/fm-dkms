"""Search DTOs (plan sections 7.1, 7.3, 8.4).

Defaults: mode=hybrid, filters empty, version_scope=published, limit=10.
``collection_ids`` omitted means no collection filter; supplied empty is rejected.
``SearchRequest`` is the API form of the domain ``SearchCommand``.
"""

from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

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
    document_types: list[str] = Field(default_factory=list, max_length=MAX_SEARCH_FILTER_ITEMS)
    reference_type: str | None = Field(
        default=None, min_length=1, max_length=MAX_REFERENCE_TYPE_CHARS
    )
    reference_id: str | None = Field(default=None, min_length=1, max_length=MAX_REFERENCE_ID_CHARS)
    version_ids: list[UUID] = Field(default_factory=list, max_length=MAX_SEARCH_VERSION_IDS)
    # S11-015e: keep documents IN_FORCE or UNKNOWN on this ISO date. Off when omitted.
    valid_on: IsoDate | None = None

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

    query: str = Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)
    mode: SearchMode = SearchMode.HYBRID
    filters: SearchFiltersRequest = Field(default_factory=SearchFiltersRequest)
    version_scope: VersionScope = VersionScope.PUBLISHED
    limit: int = Field(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT)
    # S11-015e: the date of validity_status. Omitted: filters.valid_on, else today (tenant zone).
    as_of: IsoDate | None = None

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
    version_content_url: str


class SearchResult(StrictModel):
    document_id: UUID
    version_id: UUID
    version_number: int = Field(ge=1)
    extraction_id: UUID
    chunk_id: UUID
    title: str
    snippet: str = Field(max_length=MAX_SEARCH_SNIPPET_CHARS)
    page_start: int | None = Field(default=None, ge=1)
    page_end: int | None = Field(default=None, ge=1)
    section_path: list[str]
    source_locator: dict[str, JsonValue]
    score: float
    score_type: ScoreType
    source: SearchSource
    # S11-015b: currency of this hit's version (design 6.5). legally_superseded: S11-015d.
    currency: CurrencyView

    @model_validator(mode="after")
    def _check_page_order(self) -> Self:
        if self.page_start is not None and self.page_end is not None:
            if self.page_end < self.page_start:
                raise ValueError("page_end must be >= page_start")
        return self


class SearchResponse(StrictModel):
    query: str
    mode: SearchMode
    results: list[SearchResult]
    next_cursor: Literal[None] = None
    # S11-015b: results whose version is not the document's latest (is_latest_version false).
    stale_result_count: int = Field(ge=0)
    index_note: str | None = None
    # S11-015e: the date every validity_status was computed for (as_of, else valid_on, else today).
    as_of: date


def _mode_literal(value: SearchMode) -> Literal["keyword", "semantic", "hybrid"]:
    return value.value


def _scope_literal(value: VersionScope) -> Literal["published", "explicit"]:
    return value.value
