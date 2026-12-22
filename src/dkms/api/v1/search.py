"""Search route (plan 7.1, 7.3, 8.4; MVP-027): ``POST /v1/knowledge/search``.

Body: ``SearchRequest`` (defaults mode=hybrid, filters empty, version_scope=published, limit=10).
Success is 200 ``SearchResponse`` with ``next_cursor=null``; an empty result is 200 with
``results=[]``. The service runs off the event loop and owns one read transaction for scope,
candidates and hydration (see ``dkms.application.search_service``).

Errors:

- 422 ``VALIDATION_ERROR``: request or domain validation failed, or the query text is not
  embeddable (empty after normalization). Fixed text, no input echoed.
- 404 ``NOT_FOUND``: any unauthorized, missing, archived or mixed collection/version filter. One
  body for every cause, with no IDs.
- 503 ``EMBEDDING_UNAVAILABLE``: semantic or hybrid could not obtain a valid query embedding (no
  provider, timeout, profile mismatch, invalid vector). There is no fallback to another mode or to
  fake vectors. Keyword mode never calls the provider.

Query text is never logged. No answer is generated; ``snippet`` is plain text cut from the chunk.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import replace
from functools import partial
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from dkms.adapters.db.scope import ScopeNotFound
from dkms.api.dependencies import get_identity, get_services
from dkms.api.errors import PROBLEM_MEDIA_TYPE, ErrorCode, ProblemDetails, ProblemError
from dkms.api.schemas.currency import CurrencyView
from dkms.api.schemas.search import SearchRequest, SearchResponse, SearchResult, SearchSource
from dkms.api.services import Searcher, ServiceContainer, ServicesNotConfiguredError
from dkms.application.search_service import CitedChunk
from dkms.domain import ValidationError
from dkms.domain.currency import count_stale, effective_as_of
from dkms.domain.identity import IdentityContext
from dkms.domain.search import MAX_SEARCH_SNIPPET_CHARS, SearchMode
from dkms.ports.embeddings import EmbeddingError, EmbeddingInputError

__all__ = ["router", "snippet_for"]


class _AuditedSearchRoute(APIRoute):
    """Audits a search body rejected by schema validation (422) before the handler runs.

    The 422 response itself is produced by the application's normal validation handler and is
    unchanged. The audit is best effort: a failure here never alters the response.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def audited(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                await run_in_threadpool(partial(_record_invalid, request, exc.body))
                raise

        return audited


def _record_invalid(request: Request, body: object) -> None:
    """Best-effort SEARCH_EXECUTED for a rejected body. Only runs with a resolvable identity."""
    try:
        identity = get_identity(request)
        services: ServiceContainer = get_services(request)
        if not isinstance(body, dict):
            body = {}
        services.search().record_invalid_request(identity, body)
    except Exception:
        return


router = APIRouter(route_class=_AuditedSearchRoute)

SCOPE_NOT_FOUND_DETAIL: Final = "Search scope not found."
EMBEDDING_UNAVAILABLE_DETAIL: Final = (
    "Query embedding is unavailable. Use mode=keyword, which does not need it."
)
QUERY_NOT_EMBEDDABLE_DETAIL: Final = "Query text cannot be embedded. Send a non-empty query."
INDEX_NOTE: Final = (
    "Results reflect the currently published index for each document at query time. This is a "
    "ranked top-k list: it is not exhaustive and carries no total count."
)

_PROBLEM_CONTENT: dict[str, Any] = {
    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}
}


def _problem_response(description: str) -> dict[str, Any]:
    return {"model": ProblemDetails, "description": description, "content": _PROBLEM_CONTENT}


SEARCH_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "model": SearchResponse,
        "description": (
            "Ranked results (possibly empty). Keyword, semantic and hybrid share this schema; "
            "score_type names the score: keyword_rank, cosine_similarity or rrf."
        ),
    },
    401: _problem_response("Identity headers missing or invalid."),
    404: _problem_response(
        "NOT_FOUND: a collection or explicit version filter is missing, not readable by the "
        "caller, archived, or mixed with a valid one. The same body in every case."
    ),
    422: _problem_response("VALIDATION_ERROR: the request body or its filters are invalid."),
    500: _problem_response("Internal error, or the service is not configured."),
    503: _problem_response(
        "EMBEDDING_UNAVAILABLE: semantic or hybrid search has no valid query embedding. Keyword "
        "search still works."
    ),
}


def snippet_for(content: str) -> str:
    """Plain-text snippet: the first 600 Unicode characters of the chunk content (no markup)."""
    return content[:MAX_SEARCH_SNIPPET_CHARS]


def _result(item: CitedChunk) -> SearchResult:
    document_url = f"/v1/documents/{item.document_id}"
    return SearchResult(
        document_id=item.document_id,
        version_id=item.version_id,
        version_number=item.version_number,
        extraction_id=item.extraction_id,
        chunk_id=item.chunk_id,
        title=item.title,
        snippet=snippet_for(item.content),
        page_start=item.page_start,
        page_end=item.page_end,
        section_path=list(item.section_path),
        source_locator=item.source_locator,
        score=item.score,
        score_type=item.score_type,
        source=SearchSource(
            document_url=document_url,
            version_content_url=f"{document_url}/versions/{item.version_id}/content",
        ),
        currency=CurrencyView.from_domain(item.currency),
    )


@router.post(
    "/knowledge/search",
    tags=["search"],
    responses=SEARCH_RESPONSES,
    summary="Search authorized published knowledge (keyword, semantic or hybrid)",
    response_model=SearchResponse,
)
async def search_knowledge(
    body: SearchRequest,
    identity: Annotated[IdentityContext, Depends(get_identity)],
    services: Annotated[ServiceContainer, Depends(get_services)],
) -> SearchResponse:
    """Ranked search over the published index, limited to what you may read. It returns at most
    `limit` results, with no total and no next page. `mode` is `keyword`, `semantic` or `hybrid`;
    the last two answer 503 when query embedding is unavailable, with no fallback. Scores compare
    only within one response.
    """
    try:
        searcher: Searcher = services.search()
    except ServicesNotConfiguredError:
        raise ProblemError(ErrorCode.INTERNAL_ERROR) from None
    command = body.to_domain()
    try:
        # The date of every validity_status: as_of, else valid_on, else today (tenant zone).
        # Resolved here, once, so the response echoes the same date the hits were judged on.
        as_of = effective_as_of(
            command.as_of, command.filters.valid_on, services.tenant_calendar().today()
        )
        command = replace(command, as_of=as_of)
        items = await run_in_threadpool(partial(searcher.search_cited, identity, command))
    except ScopeNotFound:
        raise ProblemError(ErrorCode.NOT_FOUND, SCOPE_NOT_FOUND_DETAIL) from None
    except ValidationError:
        raise ProblemError(ErrorCode.VALIDATION_ERROR) from None
    except EmbeddingInputError:
        # The query text itself cannot be embedded (empty after normalization): a caller error.
        raise ProblemError(ErrorCode.VALIDATION_ERROR, QUERY_NOT_EMBEDDABLE_DETAIL) from None
    except EmbeddingError:
        raise ProblemError(ErrorCode.EMBEDDING_UNAVAILABLE, EMBEDDING_UNAVAILABLE_DETAIL) from None
    return SearchResponse(
        query=body.query,
        mode=SearchMode(command.mode),
        results=[_result(item) for item in items],
        next_cursor=None,
        stale_result_count=count_stale(item.currency for item in items),
        index_note=INDEX_NOTE,
        as_of=as_of,
    )
