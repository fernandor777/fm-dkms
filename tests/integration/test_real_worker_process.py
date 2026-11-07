"""Opt-in real worker container smoke with pinned parser and BGE-M3 through publication.

The runner queues work into disposable PostgreSQL/S3 while a separate ``dkms/worker:dev``
container runs continuously. Both mount pinned models read-only; Compose has no external route.
"""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.session import build_sessionmaker
from dkms.application.reindex_service import ReindexService
from dkms.config import Settings
from integration.test_worker_pipeline_e2e import WorkerRun  # noqa: F401

pytestmark = pytest.mark.ml

PAYLOAD = (
    "La solicitud de permiso de construcción debe incluir los planos aprobados, "
    "la identificación del propietario y el informe técnico del predio. "
) * 90


class RealWorkerRun(WorkerRun):
    """Reuse deterministic upload/fixture helpers while replacing no worker collaborators."""

    def __init__(self, engine: Engine, store: Any, tmp_path: Any) -> None:
        super().__init__(engine, store, tmp_path)
        self.settings = Settings(_env_file=None, environment="test", embedding_backend="bge_m3")

    def wait_for_success(self, timeout_seconds: float = 600.0) -> None:
        """Wait for the separately running dkms/worker container to finish this job."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            status, error = self.job()
            if status == "SUCCEEDED":
                return
            if status == "DEAD":
                pytest.fail(f"real worker marked job DEAD ({error})")
            time.sleep(1.0)
        pytest.fail(f"real worker did not finish job before timeout; status={self.job()}")

    def active_vector_count(self) -> int:
        return int(
            self.scalar(
                "SELECT count(*) FROM chunks c "
                "JOIN document_versions v ON v.tenant_id = c.tenant_id "
                "AND v.id = c.document_version_id "
                "JOIN chunk_embeddings e ON e.tenant_id = c.tenant_id AND e.chunk_id = c.id "
                "WHERE c.tenant_id = :t AND c.index_generation_id = v.active_index_generation_id "
                "AND e.embedding_profile_id = (SELECT id FROM embedding_profiles "
                "WHERE tenant_id = :t AND active)",
                {"t": self.tenant},
            )
        )

    def assert_generation_vectors(self, generation_id: UUID) -> int:
        chunk_count = int(
            self.scalar(
                "SELECT count(*) FROM chunks WHERE tenant_id = :t AND index_generation_id = :g",
                {"t": self.tenant, "g": generation_id},
            )
        )
        embedding_count = int(
            self.scalar(
                "SELECT count(*) FROM chunks c JOIN chunk_embeddings e "
                "ON e.tenant_id = c.tenant_id AND e.chunk_id = c.id "
                "WHERE c.tenant_id = :t AND c.index_generation_id = :g "
                "AND vector_dims(e.embedding) = 1024",
                {"t": self.tenant, "g": generation_id},
            )
        )
        assert chunk_count == embedding_count > 0
        retrieved = self.scalar(
            "SELECT c.id FROM chunks c JOIN chunk_embeddings e "
            "ON e.tenant_id = c.tenant_id AND e.chunk_id = c.id "
            "WHERE c.tenant_id = :t AND c.index_generation_id = :g "
            "ORDER BY e.embedding <=> (SELECT e2.embedding FROM chunk_embeddings e2 "
            "JOIN chunks c2 ON c2.tenant_id = e2.tenant_id AND c2.id = e2.chunk_id "
            "WHERE c2.tenant_id = :t AND c2.index_generation_id = :g LIMIT 1) LIMIT 1",
            {"t": self.tenant, "g": generation_id},
        )
        assert retrieved is not None
        return chunk_count


@pytest.fixture
def real_run(runtime_base_dsn: str, s3_store: Any, tmp_path: Any) -> Any:
    """Use the disposable Compose database directly so the worker container shares its queue."""
    engine = create_engine(make_url(runtime_base_dsn).set(drivername="postgresql+psycopg"))
    try:
        yield RealWorkerRun(engine, s3_store, tmp_path)
    finally:
        engine.dispose()


def test_real_worker_process_indexes_and_reindexes_through_publication(
    real_run: RealWorkerRun,
) -> None:
    real_run.upload(PAYLOAD.encode("utf-8"), "permiso.txt")

    real_run.wait_for_success()
    assert real_run.job() == ("SUCCEEDED", None)
    index_status, initial_generation, search_version = real_run.version_pointers()
    assert index_status == "READY"
    assert initial_generation is not None
    assert search_version == real_run.version_id
    initial_count = real_run.active_vector_count()
    assert initial_count > 0
    assert real_run.assert_generation_vectors(initial_generation) == initial_count

    # Reindex is queued without disturbing the currently searchable generation.
    reindex = ReindexService(
        build_sessionmaker(real_run.engine), real_run.settings
    ).request_reindex(real_run.identity, real_run.document_id, real_run.version_id)
    real_run.job_id = reindex.job_id
    assert real_run.version_pointers() == ("READY", initial_generation, real_run.version_id)
    assert real_run.active_vector_count() == initial_count

    real_run.wait_for_success()
    assert real_run.job() == ("SUCCEEDED", None)
    index_status, reindexed_generation, search_version = real_run.version_pointers()
    assert index_status == "READY"
    assert reindexed_generation is not None and reindexed_generation != initial_generation
    assert search_version == real_run.version_id
    reindexed_count = real_run.active_vector_count()
    assert reindexed_count > 0
    assert real_run.assert_generation_vectors(reindexed_generation) == reindexed_count

    generations = real_run.rows(
        "SELECT id, status FROM index_generations WHERE tenant_id = :t AND document_id = :d",
        {"t": real_run.tenant, "d": real_run.document_id},
    )
    by_id = {UUID(str(row[0])): row[1] for row in generations}
    assert by_id[initial_generation] == "READY"
    assert by_id[reindexed_generation] == "READY"
    assert len(by_id) == 2
