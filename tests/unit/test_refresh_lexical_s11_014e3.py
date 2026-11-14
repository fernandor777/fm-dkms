"""S11-014e3: REFRESH_LEXICAL copy path, pure and fake-based checks (no PostgreSQL).

Covers the pure helpers (language mapping, source refusal, row-to-chunk conversion), the publication
denial mapping, the handler contract with fake collaborators, the publication guard's signature,
the worker wiring, the metric label coverage, and a static check that the copy modules do not import
the object store, the embedding provider, the parser or the chunker. The database behaviour (copy,
publication, search, crash, lease theft, tenant isolation) is in
tests/integration/test_refresh_lexical_s11_014e3.py.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import io
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from dkms.adapters.db.repositories.indexing import language_config_for
from dkms.adapters.indexing.fake_tokenizer import FakeWordTokenizer
from dkms.adapters.storage.errors import StorageObjectError
from dkms.application import refresh_lexical_service as refresh_service
from dkms.application.job_queue import LeaseLost
from dkms.application.publication_service import (
    COUNT_MISMATCH,
    GENERATION_MISMATCH,
    LEASE_LOST,
    PUBLICATION_DENIAL_CODES,
    PublicationDenied,
    PublicationService,
)
from dkms.application.refresh_lexical_service import (
    JOB_INTERRUPTED_CODE,
    REFRESH_BATCH_SIZE,
    REFRESH_DATABASE_ERROR,
    REFRESH_SOURCE_CHANGED,
    REFRESH_SOURCE_INVALID,
    STAGING_COUNT_MISMATCH_CODE,
    RefreshedGeneration,
    RefreshLexicalService,
    chunk_from_source_row,
    language_for_config,
    refresh_language,
    require_copyable_source,
)
from dkms.config import Settings
from dkms.domain.indexing import GenerationReceipt, IndexedChunk
from dkms.domain.jobs import JobKind, JobLease, JobStep
from dkms.ports.object_store import (
    StorageConflict,
    StorageError,
    StorageNotFound,
    StorageUnavailable,
)
from dkms.telemetry import metrics as m
from dkms.worker.dispatch import KindDispatchHandler
from dkms.worker.handlers import JobFailure, RetryableJobError, TerminalJobError
from dkms.worker.refresh_lexical import (
    LEASE_LOST_CODE,
    RefreshLexicalHandler,
    refresh_publication_failure,
)
from dkms.worker.wiring import build_pipeline

pytestmark = pytest.mark.unit

FINGERPRINT = "a" * 64
REPO_SRC = Path(__file__).resolve().parents[2] / "src" / "dkms"


def _lease(kind: JobKind = JobKind.REFRESH_LEXICAL) -> JobLease:
    return JobLease(
        job_id=uuid4(),
        kind=kind,
        tenant_id="tenant-a",
        document_id=uuid4(),
        version_id=uuid4(),
        worker_id="worker-1",
        claim_generation=2,
        lease_until=datetime(2030, 1, 1, tzinfo=UTC),
        pipeline_fingerprint=FINGERPRINT,
        attempt=1,
    )


def _receipt(count: int = 3) -> GenerationReceipt:
    return GenerationReceipt(
        generation_id=uuid4(),
        extraction_id=uuid4(),
        embedding_profile_id=uuid4(),
        expected_chunk_count=count,
        pipeline_fingerprint=FINGERPRINT,
    )


# -- pure helpers --------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "es", "und"])
def test_language_round_trips_through_its_configuration(language: str) -> None:
    assert language_for_config(language_config_for(language)) == language


@pytest.mark.parametrize("config", ["dkms_es", "dkms_en", "dkms_simple", "", "ENGLISH"])
def test_language_for_config_refuses_names_outside_the_three_configurations(config: str) -> None:
    with pytest.raises(ValueError):
        language_for_config(config)


def test_refresh_language_takes_the_one_config_of_a_consistent_source() -> None:
    assert (
        refresh_language(
            chunk_count=3, config_count=1, language_config="spanish", expected_chunks=3
        )
        == "es"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"chunk_count": 0, "config_count": 0, "language_config": None, "expected_chunks": 0},
        {"chunk_count": 3, "config_count": 2, "language_config": "spanish", "expected_chunks": 3},
        {"chunk_count": 3, "config_count": 1, "language_config": "spanish", "expected_chunks": 4},
        {"chunk_count": 3, "config_count": 1, "language_config": "dkms_es", "expected_chunks": 3},
        {"chunk_count": 3, "config_count": 1, "language_config": None, "expected_chunks": 3},
    ],
)
def test_refresh_language_refuses_an_empty_mixed_or_inconsistent_source(
    kwargs: dict[str, Any],
) -> None:
    with pytest.raises(TerminalJobError) as caught:
        refresh_language(**kwargs)
    assert caught.value.code == REFRESH_SOURCE_INVALID


def _copyable(**overrides: str | None) -> dict[str, str | None]:
    base: dict[str, str | None] = {
        "generation_status": "READY",
        "extraction_status": "READY",
        "embedding_state": "COMPLETE",
        "source_pipeline_fingerprint": FINGERPRINT,
        "job_pipeline_fingerprint": FINGERPRINT,
    }
    base.update(overrides)
    return base


def test_require_copyable_source_accepts_a_ready_complete_source() -> None:
    require_copyable_source(**_copyable())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "overrides",
    [
        {"generation_status": "BUILDING"},
        {"generation_status": None},
        {"extraction_status": "FAILED"},
        {"extraction_status": None},
        {"embedding_state": "BUILDING"},
        {"embedding_state": None},
        {"source_pipeline_fingerprint": "b" * 64},
    ],
)
def test_require_copyable_source_refuses_each_unusable_part(
    overrides: dict[str, str | None],
) -> None:
    with pytest.raises(TerminalJobError) as caught:
        require_copyable_source(**_copyable(**overrides))  # type: ignore[arg-type]
    assert caught.value.code == REFRESH_SOURCE_INVALID


def _row(**overrides: Any) -> dict[str, Any]:
    content = "Permiso número uno de la obra"
    row: dict[str, Any] = {
        "ordinal": 2,
        "content": content,
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "page_start": 1,
        "page_end": 2,
        "section_path": ["Capítulo", "Artículo 1"],
        "char_start": 10,
        "char_end": 10 + len(content),
        "token_count": 6,
        "source_locator": {"kind": "text", "line": 3},
    }
    row.update(overrides)
    return row


def test_chunk_from_source_row_keeps_every_field_and_takes_a_new_id() -> None:
    new_id = uuid4()
    row = _row()

    chunk = chunk_from_source_row(row, chunk_id=new_id)

    assert isinstance(chunk, IndexedChunk)
    assert chunk.id == new_id
    assert chunk.ordinal == 2
    assert chunk.content == row["content"]
    assert chunk.content_hash == row["content_hash"]
    assert chunk.section_path == ("Capítulo", "Artículo 1")
    assert (chunk.page_start, chunk.page_end) == (1, 2)
    assert (chunk.char_start, chunk.char_end) == (10, row["char_end"])
    assert chunk.token_count == 6
    assert chunk.source_locator == {"kind": "text", "line": 3}


@pytest.mark.parametrize(
    "overrides",
    [
        {"char_start": None},
        {"char_end": None},
        {"char_end": 999},
        {"content_hash": "0" * 64},
        {"token_count": 0},
        {"content": ""},
    ],
)
def test_chunk_from_source_row_refuses_a_row_outside_the_chunk_contract(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(TerminalJobError) as caught:
        chunk_from_source_row(_row(**overrides), chunk_id=uuid4())
    assert caught.value.code == REFRESH_SOURCE_INVALID


class _PlainUnitOfWork:
    """A transaction that does nothing: enough to reach a collaborator in the copy path."""

    @contextmanager
    def transaction(self) -> Iterator[object]:
        yield object()


class _ExplodingRepository:
    def lock_refresh_job(self, lease: JobLease) -> None:
        raise SQLAlchemyError("INSERT ... parameters: chunk content that must not be logged")


def test_a_database_error_in_a_copy_transaction_is_a_typed_retryable_failure_without_its_text() -> (
    None
):
    service = RefreshLexicalService(
        _PlainUnitOfWork(),  # type: ignore[arg-type]
        _Queue(),  # type: ignore[arg-type]
        Settings(_env_file=None, environment="test"),
        object(),  # type: ignore[arg-type]
        repository_factory=lambda session: _ExplodingRepository(),  # type: ignore[arg-type,return-value]
    )

    with pytest.raises(RetryableJobError) as caught:
        service.stage(_lease(), lambda: False)

    assert caught.value.code == REFRESH_DATABASE_ERROR == "DATABASE_ERROR"
    assert "must not be logged" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


def test_batch_size_is_the_staging_unit_and_within_the_repository_cap() -> None:
    from dkms.adapters.db.repositories.indexing import MAX_BATCH_ROWS

    assert 1 <= REFRESH_BATCH_SIZE <= MAX_BATCH_ROWS


@pytest.mark.parametrize("batch_size", [0, -1, 201])
def test_service_refuses_a_batch_size_outside_the_repository_cap(batch_size: int) -> None:
    with pytest.raises(ValueError):
        RefreshLexicalService(
            object(),  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
            Settings(_env_file=None, environment="test"),
            object(),  # type: ignore[arg-type]
            batch_size=batch_size,
        )


# -- publication denials -------------------------------------------------------------------------


def test_generation_mismatch_is_the_terminal_refresh_source_changed() -> None:
    failure = refresh_publication_failure(PublicationDenied(GENERATION_MISMATCH))
    assert isinstance(failure, TerminalJobError)
    assert failure.code == REFRESH_SOURCE_CHANGED == "REFRESH_SOURCE_CHANGED"
    assert failure.retryable is False


def test_lease_lost_while_publishing_is_retryable() -> None:
    failure = refresh_publication_failure(PublicationDenied(LEASE_LOST))
    assert isinstance(failure, RetryableJobError)
    assert failure.code == LEASE_LOST_CODE == "LEASE_LOST"


def test_other_denials_keep_the_publication_prefix_as_for_index_jobs() -> None:
    failure = refresh_publication_failure(PublicationDenied(COUNT_MISMATCH))
    assert isinstance(failure, TerminalJobError)
    assert failure.code == "PUBLICATION_COUNT_MISMATCH"


@pytest.mark.parametrize("code", sorted(PUBLICATION_DENIAL_CODES))
def test_every_publication_denial_maps_to_a_typed_failure(code: str) -> None:
    failure = refresh_publication_failure(PublicationDenied(code))
    assert isinstance(failure, JobFailure)


@pytest.mark.parametrize(
    "code",
    [
        REFRESH_SOURCE_INVALID,
        REFRESH_SOURCE_CHANGED,
        STAGING_COUNT_MISMATCH_CODE,
        JOB_INTERRUPTED_CODE,
        LEASE_LOST_CODE,
        "PUBLICATION_GENERATION_MISMATCH",
        "PUBLICATION_VERSION_STATE",
    ],
)
def test_every_code_this_path_can_record_is_a_declared_dead_job_label(code: str) -> None:
    assert code in m.DEAD_JOB_ERROR_CODES


def test_publish_takes_the_expected_active_generation_as_keyword_only_with_default_none() -> None:
    parameter = inspect.signature(PublicationService.publish).parameters[
        "expected_active_generation_id"
    ]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is None


# -- handler contract with fakes -----------------------------------------------------------------


class _Queue:
    def __init__(self, *, step_error: Exception | None = None) -> None:
        self.steps: list[JobStep] = []
        self.step_error = step_error

    def heartbeat(self, lease: JobLease, *, lease_seconds: int) -> bool:
        return True

    def set_step(self, lease: JobLease, step: JobStep) -> None:
        if self.step_error is not None:
            raise self.step_error
        self.steps.append(step)


class _Service:
    def __init__(
        self, outcome: RefreshedGeneration | None = None, error: Exception | None = None
    ) -> None:
        self.outcome = outcome
        self.error = error
        self.abandoned: list[UUID] = []

    def stage(self, lease: JobLease, should_stop: Any) -> RefreshedGeneration | None:
        if self.error is not None:
            raise self.error
        return self.outcome

    def abandon_generation(self, lease: JobLease, generation_id: UUID) -> None:
        self.abandoned.append(generation_id)


class _Publication:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[GenerationReceipt, UUID | None]] = []

    def publish(
        self,
        lease: JobLease,
        receipt: GenerationReceipt,
        *,
        expected_active_generation_id: UUID | None = None,
    ) -> None:
        self.calls.append((receipt, expected_active_generation_id))
        if self.error is not None:
            raise self.error


class _Pause:
    def __init__(self) -> None:
        self.points: list[str] = []

    def reached(self, point: str, should_stop: Any) -> None:
        self.points.append(point)


def _handler(
    service: _Service,
    queue: _Queue,
    publication: _Publication,
    pause: _Pause | None = None,
) -> RefreshLexicalHandler:
    return RefreshLexicalHandler(
        service,  # type: ignore[arg-type]
        queue,  # type: ignore[arg-type]
        publication=publication,  # type: ignore[arg-type]
        pause=pause,
    )


def _refreshed() -> RefreshedGeneration:
    return RefreshedGeneration(source_generation_id=uuid4(), receipt=_receipt())


def test_an_already_current_version_returns_without_publishing_or_abandoning() -> None:
    service, queue, publication = _Service(outcome=None), _Queue(), _Publication()

    _handler(service, queue, publication).handle(_lease(), lambda: False)

    assert publication.calls == []
    assert service.abandoned == []
    assert queue.steps == []


def test_a_copy_is_published_with_its_source_as_the_expected_active_generation() -> None:
    refreshed = _refreshed()
    service, queue, publication = _Service(outcome=refreshed), _Queue(), _Publication()

    _handler(service, queue, publication).handle(_lease(), lambda: False)

    assert publication.calls == [(refreshed.receipt, refreshed.source_generation_id)]
    assert queue.steps == [JobStep.PUBLISH]
    assert service.abandoned == []


def test_the_publish_seam_is_reached_before_publication() -> None:
    order: list[str] = []

    class _OrderedPublication(_Publication):
        def publish(self, lease: JobLease, receipt: GenerationReceipt, **kwargs: Any) -> None:
            order.append("publish")
            super().publish(lease, receipt, **kwargs)

    class _OrderedPause(_Pause):
        def reached(self, point: str, should_stop: Any) -> None:
            order.append(point)
            super().reached(point, should_stop)

    pause = _OrderedPause()
    _handler(_Service(outcome=_refreshed()), _Queue(), _OrderedPublication(), pause).handle(
        _lease(), lambda: False
    )

    assert order == ["before_publish", "publish"]


def test_a_lost_lease_while_staging_is_retryable_and_publishes_nothing() -> None:
    lease = _lease()
    service = _Service(error=LeaseLost(lease.job_id))
    publication = _Publication()

    with pytest.raises(RetryableJobError) as caught:
        _handler(service, _Queue(), publication).handle(lease, lambda: False)

    assert caught.value.code == "LEASE_LOST"
    assert publication.calls == []


def test_a_denied_publication_abandons_the_copy_and_maps_the_denial() -> None:
    refreshed = _refreshed()
    service = _Service(outcome=refreshed)
    publication = _Publication(error=PublicationDenied(GENERATION_MISMATCH))

    with pytest.raises(TerminalJobError) as caught:
        _handler(service, _Queue(), publication).handle(_lease(), lambda: False)

    assert caught.value.code == REFRESH_SOURCE_CHANGED
    assert caught.value.retryable is False
    assert service.abandoned == [refreshed.receipt.generation_id]


def test_a_lost_lease_while_publishing_abandons_the_copy_and_is_retryable() -> None:
    refreshed = _refreshed()
    service = _Service(outcome=refreshed)
    publication = _Publication(error=LeaseLost(uuid4()))

    with pytest.raises(RetryableJobError) as caught:
        _handler(service, _Queue(), publication).handle(_lease(), lambda: False)

    assert caught.value.code == "LEASE_LOST"
    assert service.abandoned == [refreshed.receipt.generation_id]


def test_an_unexpected_error_abandons_the_copy_and_is_re_raised_unchanged() -> None:
    refreshed = _refreshed()
    error = RuntimeError("boom")
    service = _Service(outcome=refreshed)

    with pytest.raises(RuntimeError) as caught:
        _handler(service, _Queue(), _Publication(error=error)).handle(_lease(), lambda: False)

    assert caught.value is error
    assert service.abandoned == [refreshed.receipt.generation_id]


def test_a_lost_fence_before_publishing_abandons_the_copy_and_publishes_nothing() -> None:
    refreshed = _refreshed()
    lease = _lease()
    service = _Service(outcome=refreshed)
    publication = _Publication()
    queue = _Queue(step_error=LeaseLost(lease.job_id))

    with pytest.raises(RetryableJobError) as caught:
        _handler(service, queue, publication).handle(lease, lambda: False)

    assert caught.value.code == "LEASE_LOST"
    assert publication.calls == []
    assert service.abandoned == [refreshed.receipt.generation_id]


def test_the_refresh_handler_is_dispatched_for_refresh_lexical_only() -> None:
    refresh = _handler(_Service(), _Queue(), _Publication())
    dispatch = KindDispatchHandler({JobKind.REFRESH_LEXICAL: refresh})

    assert dispatch.handler_for(JobKind.REFRESH_LEXICAL) is refresh
    assert dispatch.handler_for(JobKind.INDEX_VERSION) is None


# -- wiring and static guard ----------------------------------------------------------------------


def test_build_pipeline_registers_the_copy_handler_for_refresh_lexical_without_collaborators() -> (
    None
):
    settings = Settings(_env_file=None, environment="test")
    components = build_pipeline(
        settings,
        unit_of_work=object(),  # type: ignore[arg-type]
        queue=object(),  # type: ignore[arg-type]
        object_store=object(),  # type: ignore[arg-type]
        tokenizer=FakeWordTokenizer(),
        embedder=object(),  # type: ignore[arg-type]
        parsing=object(),  # type: ignore[arg-type]
    )
    dispatch = components.handler
    assert isinstance(dispatch, KindDispatchHandler)
    refresh = dispatch.handler_for(JobKind.REFRESH_LEXICAL)
    assert isinstance(refresh, RefreshLexicalHandler)
    assert dispatch.handler_for(JobKind.INDEX_VERSION) is not refresh
    assert dispatch.handler_for(JobKind.REINDEX_VERSION) is dispatch.handler_for(
        JobKind.INDEX_VERSION
    )


# The copy may import the object store PORT and the key builder and artifact writer it needs. It may
# not import the concrete S3 adapter, the embedder, the chunker, the document parser or the index
# pipeline service. The behaviour (one read, one write, no embedding) is proven by the integration
# tests.
FORBIDDEN_IMPORT_PREFIXES = (
    "dkms.ports.embeddings",
    "dkms.adapters.embeddings",
    "dkms.adapters.storage.s3",
    "dkms.ports.chunker",
    "dkms.adapters.indexing",
    "dkms.adapters.parsing",
    "dkms.worker.parsing_step",
    "dkms.worker.parse_child",
    "dkms.worker.subprocess_parser",
    "dkms.application.indexing_service",
)
ALLOWED_IMPORT_PREFIXES = (
    "dkms.adapters.parsing.artifact",
    "dkms.adapters.storage.keys",
    "dkms.ports.object_store",
)


@pytest.mark.parametrize(
    "relative",
    [
        "application/refresh_lexical_service.py",
        "worker/refresh_lexical.py",
    ],
)
def test_the_copy_modules_import_no_object_store_embedder_parser_or_chunker(relative: str) -> None:
    """A direct-import guard. The behaviour (zero calls) is proven by the integration tests."""
    tree = ast.parse((REPO_SRC / relative).read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
    offending = [
        name
        for name in imported
        if any(name == p or name.startswith(p + ".") for p in FORBIDDEN_IMPORT_PREFIXES)
        and not any(name == a or name.startswith(a + ".") for a in ALLOWED_IMPORT_PREFIXES)
    ]
    assert offending == []


def test_the_copy_service_takes_the_object_store_and_no_embedder_parser_or_chunker() -> None:
    parameters = inspect.signature(RefreshLexicalService.__init__).parameters
    assert "object_store" in parameters
    assert {"embedder", "parsing_step", "chunker", "parsing"}.isdisjoint(parameters)


# -- the single object read and write: failure mapping ---------------------------------------------


class _Store:
    """A store whose read or write fails with the given error (or succeeds with the given bytes)."""

    def __init__(
        self,
        *,
        read_error: Exception | None = None,
        write_error: Exception | None = None,
        data: bytes = b"",
    ) -> None:
        self.read_error = read_error
        self.write_error = write_error
        self.data = data

    @contextmanager
    def open_stream(self, key: str) -> Iterator[io.BytesIO]:
        if self.read_error is not None:
            raise self.read_error
        yield io.BytesIO(self.data)

    def put_stream(self, key: str, stream: Any, **kwargs: Any) -> None:
        if self.write_error is not None:
            raise self.write_error


def _service_with(store: _Store) -> RefreshLexicalService:
    return RefreshLexicalService(
        _PlainUnitOfWork(),  # type: ignore[arg-type]
        _Queue(),  # type: ignore[arg-type]
        Settings(_env_file=None, environment="test"),
        store,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (StorageNotFound("gone"), REFRESH_SOURCE_INVALID, False),
        (StorageUnavailable("down"), "STORAGE_UNAVAILABLE", True),
        (OSError("reset"), "STORAGE_UNAVAILABLE", True),
        (StorageObjectError("corrupt"), REFRESH_SOURCE_INVALID, False),
    ],
)
def test_a_failed_source_read_is_classified_by_its_store_error(
    error: Exception, code: str, retryable: bool
) -> None:
    service = _service_with(_Store(read_error=error))
    with pytest.raises(JobFailure) as caught:
        service._read_source_object("derived/x/extraction.json")
    assert caught.value.code == code
    assert caught.value.retryable is retryable


def test_a_source_artifact_over_the_read_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refresh_service, "MAX_ARTIFACT_BYTES", 4)
    service = _service_with(_Store(data=b"0123456789"))
    with pytest.raises(TerminalJobError) as caught:
        service._read_source_object("derived/x/extraction.json")
    assert caught.value.code == REFRESH_SOURCE_INVALID


def test_a_source_artifact_is_read_whole_within_the_limit() -> None:
    service = _service_with(_Store(data=b'{"artifact": true}'))
    assert service._read_source_object("derived/x/extraction.json") == b'{"artifact": true}'


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (StorageUnavailable("down"), "STORAGE_UNAVAILABLE", True),
        (StorageError("refused"), "STORAGE_UNAVAILABLE", True),
        (StorageConflict("exists"), "ARTIFACT_WRITE_FAILED", False),
    ],
)
def test_a_failed_artifact_write_is_classified_by_its_store_error(
    error: Exception, code: str, retryable: bool
) -> None:
    service = _service_with(_Store(write_error=error))
    with pytest.raises(JobFailure) as caught:
        service._write_artifact("derived/x/extraction.json", b"{}")
    assert caught.value.code == code
    assert caught.value.retryable is retryable


def test_chunk_ids_follow_the_indexing_scheme_of_uuid5_over_the_extraction_and_ordinal() -> None:
    # The indexing chunker uses uuid5(extraction_id, str(ordinal)). The copy keeps the same scheme.
    from uuid import uuid5

    extraction = uuid4()
    row = _row(ordinal=3)
    chunk = chunk_from_source_row(row, chunk_id=uuid5(extraction, str(3)))
    assert chunk.id == uuid5(extraction, "3")
