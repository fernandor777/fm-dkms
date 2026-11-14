"""Search vocabulary, command and candidates (plan sections 7.3, 8.4)."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from dkms.domain import ValidationError, validate_opaque_id, validate_text
from dkms.domain.currency import check_as_of_pair

MAX_SEARCH_QUERY_CHARS: Final = 2000
MAX_SEARCH_LIMIT: Final = 50
DEFAULT_SEARCH_LIMIT: Final = 10
MAX_SEARCH_FILTER_ITEMS: Final = 20
MAX_SEARCH_VERSION_IDS: Final = 20
MAX_SEARCH_SNIPPET_CHARS: Final = 600
MAX_DOCUMENT_TYPE_CHARS: Final = 64
MAX_REFERENCE_TYPE_CHARS: Final = 64
MAX_REFERENCE_ID_CHARS: Final = 256


class SearchMode(StrEnum):
    KEYWORD = "keyword"
    SEMANTIC = "semantic"
    HYBRID = "hybrid"


class VersionScope(StrEnum):
    PUBLISHED = "published"
    EXPLICIT = "explicit"


class ScoreType(StrEnum):
    KEYWORD_RANK = "keyword_rank"
    COSINE_SIMILARITY = "cosine_similarity"
    RRF = "rrf"


@dataclass(frozen=True)
class SearchFilters:
    collection_ids: tuple[UUID, ...] | None
    document_types: tuple[str, ...]
    reference_type: str | None
    reference_id: str | None
    version_ids: tuple[UUID, ...]  # only allowed with explicit scope
    # S11-015e: keep documents that are IN_FORCE or UNKNOWN on this date (off when None).
    valid_on: date | None = None


@dataclass(frozen=True)
class SearchCommand:
    query: str
    mode: Literal["keyword", "semantic", "hybrid"]
    filters: SearchFilters
    version_scope: Literal["published", "explicit"]
    limit: int
    # S11-015e: the date the validity statuses are computed for. None until resolved: the API
    # resolves it (``effective_as_of``) before the search, so the response can echo it.
    as_of: date | None = None


@dataclass(frozen=True)
class Candidate:
    chunk_id: UUID
    document_id: UUID
    version_id: UUID
    rank_value: float


def validate_search_command(
    command: SearchCommand,
    *,
    max_query_chars: int = MAX_SEARCH_QUERY_CHARS,
    max_limit: int = MAX_SEARCH_LIMIT,
) -> None:
    """Validate a SearchCommand. Empty ``collection_ids`` is rejected, not treated as none."""
    validate_text(command.query, field="query", max_chars=max_query_chars, multiline=True)
    _enum_or_fail(SearchMode, command.mode, "mode")
    _enum_or_fail(VersionScope, command.version_scope, "version_scope")
    if not 1 <= command.limit <= max_limit:
        raise ValidationError(f"limit must be between 1 and {max_limit}", field="limit")

    filters = command.filters
    if filters.collection_ids is not None:
        _validate_unique_ids(
            filters.collection_ids, "collection_ids", max_items=MAX_SEARCH_FILTER_ITEMS
        )
    if len(filters.document_types) > MAX_SEARCH_FILTER_ITEMS:
        raise ValidationError("too many document_types", field="document_types")
    for doc_type in filters.document_types:
        validate_text(doc_type, field="document_types", max_chars=MAX_DOCUMENT_TYPE_CHARS)
    if (filters.reference_type is None) != (filters.reference_id is None):
        raise ValidationError(
            "reference_type and reference_id must be supplied together", field="reference_type"
        )
    if filters.reference_type is not None and filters.reference_id is not None:
        validate_opaque_id(
            filters.reference_type, field="reference_type", max_chars=MAX_REFERENCE_TYPE_CHARS
        )
        validate_opaque_id(
            filters.reference_id, field="reference_id", max_chars=MAX_REFERENCE_ID_CHARS
        )

    # Both dates given and different is an inconsistent request (S11-015e): refused, not resolved.
    check_as_of_pair(command.as_of, filters.valid_on)

    if command.version_scope == "published":
        if filters.version_ids:
            raise ValidationError(
                "version_ids are only allowed with version_scope=explicit", field="version_ids"
            )
    else:
        _validate_unique_ids(filters.version_ids, "version_ids", max_items=MAX_SEARCH_VERSION_IDS)


def _validate_unique_ids(values: tuple[UUID, ...], field: str, *, max_items: int) -> None:
    """Supplied ID filters must be non-empty, bounded and free of duplicates."""
    if not values:
        raise ValidationError(f"{field} must not be empty when supplied", field=field)
    if len(values) > max_items:
        raise ValidationError(f"at most {max_items} {field} are allowed", field=field)
    if len(set(values)) != len(values):
        raise ValidationError(f"{field} must not repeat", field=field)


def _enum_or_fail(enum_type: type[StrEnum], value: str, field: str) -> None:
    try:
        enum_type(value)
    except ValueError as exc:
        raise ValidationError(f"{field} has an unsupported value", field=field) from exc
