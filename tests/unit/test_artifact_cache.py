"""Bounded, process-local cache for validated extraction artifacts."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from datetime import datetime
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

import pytest

from dkms.adapters.db.repositories.processing import ActiveEvidence
from dkms.adapters.parsing import parse_text_bytes, serialize_artifact
from dkms.application import read_service
from dkms.application.read_service import (
    ARTIFACT_CACHE_MAX_BYTES,
    ARTIFACT_READ_CHUNK_BYTES,
    ReadError,
    ReadService,
    _ArtifactCache,
)
from dkms.domain.identity import IdentityContext


def test_cache_reuses_values_by_full_identity_and_evicts_oldest(monkeypatch: Any) -> None:
    cache = _ArtifactCache()
    monkeypatch.setattr(read_service, "ARTIFACT_CACHE_MAX_BYTES", 1024 * 1024)
    calls = 0

    def loader() -> object:
        nonlocal calls
        calls += 1
        return object()

    keys = [("tenant", uuid4(), uuid4(), uuid4()) for _ in range(5)]
    first = cache.get_or_load(keys[0], loader)
    assert cache.get_or_load(keys[0], loader) is first
    assert calls == 1
    for key in keys[1:]:
        cache.get_or_load(key, loader)
    cache.get_or_load(keys[0], loader)
    assert calls == 6  # fifth distinct entry evicted the least recently used entry


def test_cache_bypasses_oversized_values_but_coalesces_concurrent_load(monkeypatch: Any) -> None:
    cache = _ArtifactCache()
    monkeypatch.setattr(read_service, "ARTIFACT_CACHE_MAX_BYTES", 1)
    barrier = threading.Event()
    started = threading.Event()
    calls = 0
    values: list[object] = []

    def loader() -> object:
        nonlocal calls
        calls += 1
        started.set()
        barrier.wait(timeout=2)
        return object()

    key = ("tenant", uuid4(), uuid4(), uuid4())
    threads = [
        threading.Thread(target=lambda: values.append(cache.get_or_load(key, loader)))
        for _ in range(2)
    ]
    threads[0].start()
    assert started.wait(timeout=1)
    threads[1].start()
    time.sleep(0.02)
    barrier.set()
    for thread in threads:
        thread.join(timeout=2)
        assert not thread.is_alive()
    assert calls == 1
    assert values[0] is values[1]
    cache.get_or_load(key, loader)
    assert calls == 2  # larger than the limit: successful result was not retained


def test_loader_failures_are_not_cached() -> None:
    cache = _ArtifactCache()
    calls = 0

    def loader() -> object:
        nonlocal calls
        calls += 1
        raise ValueError("invalid artifact")

    key = ("tenant", uuid4(), uuid4(), uuid4())
    for _ in range(2):
        with pytest.raises(ValueError, match="invalid artifact"):
            cache.get_or_load(key, loader)
    assert calls == 2


def test_read_service_cache_key_includes_tenant_and_each_evidence_identity(
    monkeypatch: Any,
) -> None:
    service = ReadService(session_factory=object(), store=object(), settings=object())  # type: ignore[arg-type]
    calls = 0

    def load(evidence: ActiveEvidence) -> object:
        nonlocal calls
        calls += 1
        return object()

    monkeypatch.setattr(service, "_load_artifact_uncached", load)

    def evidence() -> ActiveEvidence:
        return ActiveEvidence(
            version_id=uuid4(),
            generation_id=uuid4(),
            extraction_id=uuid4(),
            parser_id="parser",
            parser_version="1",
            page_count=None,
            language_detected="en",
            created_at=datetime.now(),
            structured_json_object_key="private/key",
        )

    row = evidence()
    document = uuid4()
    first = service._load_artifact("tenant-a", document, row)
    assert service._load_artifact("tenant-a", document, row) is first
    assert service._load_artifact("tenant-b", document, row) is not first
    assert service._load_artifact("tenant-a", document, evidence()) is not first
    assert calls == 3


def _service_with_counting_loader(monkeypatch: Any) -> tuple[ReadService, list[UUID]]:
    service = ReadService(session_factory=object(), store=object(), settings=object())  # type: ignore[arg-type]
    loads: list[UUID] = []

    def load(evidence: ActiveEvidence) -> object:
        loads.append(evidence.version_id)
        return object()

    monkeypatch.setattr(service, "_load_artifact_uncached", load)
    return service, loads


def _row() -> ActiveEvidence:
    return ActiveEvidence(
        version_id=uuid4(),
        generation_id=uuid4(),
        extraction_id=uuid4(),
        parser_id="parser",
        parser_version="1",
        page_count=None,
        language_detected="en",
        created_at=datetime.now(),
        structured_json_object_key="private/key",
    )


def test_cache_key_includes_document_id(monkeypatch: Any) -> None:
    # S11-016c (F-12): the same version and generation under two documents are two entries.
    service, loads = _service_with_counting_loader(monkeypatch)
    row = _row()
    doc_a, doc_b = uuid4(), uuid4()
    service._load_artifact("tenant-a", doc_a, row)
    service._load_artifact("tenant-a", doc_b, row)
    assert len(loads) == 2
    keys = list(service._artifact_cache._entries)
    assert {key[1] for key in keys} == {doc_a, doc_b}
    assert all(key[0] == "tenant-a" for key in keys)


def test_invalidate_drops_only_the_named_document(monkeypatch: Any) -> None:
    service, loads = _service_with_counting_loader(monkeypatch)
    doc_a, doc_b = uuid4(), uuid4()
    a_first, a_second = _row(), _row()
    b_row = _row()
    for row in (a_first, a_second):
        service._load_artifact("tenant-a", doc_a, row)
    service._load_artifact("tenant-a", doc_b, b_row)
    assert len(loads) == 3

    assert service.invalidate_artifacts(doc_a) == 2
    assert service._artifact_cache._size > 0  # document B stays

    service._load_artifact("tenant-a", doc_b, b_row)
    assert len(loads) == 3  # still cached
    service._load_artifact("tenant-a", doc_a, a_first)
    assert len(loads) == 4  # reloaded after invalidation


def test_invalidate_of_an_unknown_document_removes_nothing(monkeypatch: Any) -> None:
    service, _loads = _service_with_counting_loader(monkeypatch)
    service._load_artifact("tenant-a", uuid4(), _row())
    size = service._artifact_cache._size
    assert service.invalidate_artifacts(uuid4()) == 0
    assert service._artifact_cache._size == size


def test_invalidate_releases_the_byte_accounting() -> None:
    cache = _ArtifactCache()
    document = uuid4()
    for _ in range(3):
        cache.get_or_load(("tenant", document, uuid4(), uuid4(), uuid4()), object)
    assert cache._size > 0
    assert cache.invalidate(document) == 3
    assert cache._size == 0
    assert not cache._entries


def test_load_in_flight_during_invalidation_is_returned_but_not_retained() -> None:
    # An invalidate() that lands during a load must not be undone by that load's insert.
    cache = _ArtifactCache()
    document = uuid4()
    key = ("tenant", document, uuid4(), uuid4(), uuid4())
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def loader() -> object:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=2)
        return object()

    results: list[object] = []
    worker = threading.Thread(target=lambda: results.append(cache.get_or_load(key, loader)))
    worker.start()
    assert started.wait(timeout=2)
    cache.invalidate(document)
    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert len(results) == 1
    assert key not in cache._entries
    cache.get_or_load(key, loader)
    assert calls == 2  # the in-flight result was not retained, so this reads again


class _ArtifactStore:
    def __init__(self, artifacts: dict[str, bytes]) -> None:
        self.artifacts = artifacts
        self.opens: dict[str, int] = {}

    @contextmanager
    def open_stream(self, key: str):
        self.opens[key] = self.opens.get(key, 0) + 1
        yield BytesIO(self.artifacts[key])


class _ExtractionService(ReadService):
    def __init__(self, store: _ArtifactStore, evidence: ActiveEvidence) -> None:
        super().__init__(session_factory=object(), store=store, settings=object())  # type: ignore[arg-type]
        self.evidence = evidence
        self.authorized = True
        self.resolutions = 0

    def _active_evidence(self, identity, document_id, version_id, *, action):
        self.resolutions += 1
        if not self.authorized:
            raise ReadError("DOCUMENT_NOT_FOUND", 404, "Document not found.")
        return self.evidence


def _evidence(version_id=None, generation_id=None, extraction_id=None, key="artifact-v1"):
    return ActiveEvidence(
        version_id=version_id or uuid4(),
        generation_id=generation_id or uuid4(),
        extraction_id=extraction_id or uuid4(),
        parser_id="text",
        parser_version="1",
        page_count=None,
        language_detected="en",
        created_at=datetime.now(),
        structured_json_object_key=key,
    )


def _artifact(evidence: ActiveEvidence) -> bytes:
    parsed = parse_text_bytes(
        b"First block.\n\nSecond block.\n\nThird block.",
        markdown=False,
        language_hint="en",
    )
    return serialize_artifact(
        parsed,
        version_id=evidence.version_id,
        source_sha256="a" * 64,
        generation_id=evidence.generation_id,
        extraction_id=evidence.extraction_id,
    )


def test_extraction_pages_reauthorize_and_reuse_cached_artifact() -> None:
    identity = IdentityContext(
        tenant_id="tenant-a", user_id="alice", roles=frozenset(), request_id="req-1"
    )
    evidence = _evidence()
    store = _ArtifactStore({evidence.structured_json_object_key: _artifact(evidence)})
    service = _ExtractionService(store, evidence)
    document_id = uuid4()

    first = service.extraction(identity, document_id, evidence.version_id, after=None, limit=1)
    second = service.extraction(
        identity,
        document_id,
        evidence.version_id,
        after=(evidence.generation_id, 0),
        limit=1,
    )
    assert [block.ordinal for block in first.blocks.items] == [0]
    assert [block.ordinal for block in second.blocks.items] == [1]
    assert service.resolutions == 2  # authorization and active evidence are resolved per page
    assert store.opens[evidence.structured_json_object_key] == 1

    service.authorized = False
    with pytest.raises(ReadError) as denied:
        service.extraction(
            identity,
            document_id,
            evidence.version_id,
            after=(evidence.generation_id, 1),
            limit=1,
        )
    assert denied.value.status == 404
    assert service.resolutions == 3
    assert store.opens[evidence.structured_json_object_key] == 1


def test_extraction_cursor_rejects_old_generation_and_new_generation_misses_cache() -> None:
    identity = IdentityContext(
        tenant_id="tenant-a", user_id="alice", roles=frozenset(), request_id="req-1"
    )
    old = _evidence()
    new = _evidence(
        version_id=old.version_id,
        key="artifact-v2",
    )
    store = _ArtifactStore(
        {
            old.structured_json_object_key: _artifact(old),
            new.structured_json_object_key: _artifact(new),
        }
    )
    service = _ExtractionService(store, old)
    document_id = uuid4()
    service.extraction(identity, document_id, old.version_id, after=None, limit=1)
    service.evidence = new

    with pytest.raises(ReadError) as stale:
        service.extraction(
            identity,
            document_id,
            old.version_id,
            after=(old.generation_id, 0),
            limit=1,
        )
    assert stale.value.code == "VALIDATION_ERROR"
    assert service.resolutions == 2

    result = service.extraction(identity, document_id, old.version_id, after=None, limit=1)
    assert result.generation_id == new.generation_id
    assert service.resolutions == 3
    assert store.opens[old.structured_json_object_key] == 1
    assert store.opens[new.structured_json_object_key] == 1


class _OversizedStream:
    def __init__(self) -> None:
        self.reads = 0
        self.closed = False

    def read(self, size: int) -> bytes:
        self.reads += 1
        return b"x" * size


class _Store:
    def __init__(self) -> None:
        self.stream = _OversizedStream()

    @contextmanager
    def open_stream(self, key: str):
        try:
            yield self.stream
        finally:
            self.stream.closed = True


def test_oversized_artifact_maps_to_safe_error_and_closes_stream(monkeypatch: Any) -> None:
    monkeypatch.setattr(read_service, "MAX_ARTIFACT_BYTES", ARTIFACT_READ_CHUNK_BYTES)
    store = _Store()
    service = ReadService(session_factory=object(), store=store, settings=object())  # type: ignore[arg-type]
    evidence = ActiveEvidence(
        version_id=uuid4(),
        generation_id=uuid4(),
        extraction_id=uuid4(),
        parser_id="parser",
        parser_version="1",
        page_count=None,
        language_detected="en",
        created_at=datetime.now(),
        structured_json_object_key="private/key",
    )
    with pytest.raises(ReadError) as exc:
        service._load_artifact_uncached(evidence)
    assert exc.value.code == "INTERNAL_ERROR"
    assert "private/key" not in exc.value.detail
    assert store.stream.closed
    assert store.stream.reads == 2


def test_artifact_cache_limits_are_four_entries_and_32_mib() -> None:
    assert read_service.ARTIFACT_CACHE_MAX_ENTRIES == 4
    assert ARTIFACT_CACHE_MAX_BYTES == 32 * 1024 * 1024
    assert ARTIFACT_READ_CHUNK_BYTES > 0
