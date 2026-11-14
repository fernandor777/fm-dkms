"""Shared job queue harness: Harness, Seed, threads and the h fixture (moved in S11-017b)."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from dkms.adapters.db.session import build_sessionmaker
from dkms.application.job_queue import JobQueue
from dkms.application.unit_of_work import UnitOfWork

FINGERPRINT = "c" * 64


def _driver(dsn: str) -> str:
    return make_url(dsn).set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


@dataclass(frozen=True)
class Seed:
    tenant: str
    document_id: UUID
    version_id: UUID
    job_id: UUID


class Harness:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.uow = UnitOfWork(build_sessionmaker(engine))

    def queue(self, uniform: Callable[[float, float], float] | None = None) -> JobQueue:
        if uniform is None:
            return JobQueue(self.uow)
        return JobQueue(self.uow, uniform=uniform)

    # -- seeding (dkms_runtime holds INSERT on these tables) ----------------------

    def seed(
        self,
        tenant: str | None = None,
        *,
        attempts: int = 0,
        max_attempts: int = 3,
        version_status: str = "QUEUED",
    ) -> Seed:
        tenant = tenant or f"tenant-{uuid4().hex[:12]}"
        doc_id, ver_id = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, 'alice', 'Permit', 'en', 'alice')"
                ),
                {"id": doc_id, "t": tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                    "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                    "created_by) VALUES (:id, :t, :d, 1, :key, :sha, 1024, 'text/plain', "
                    "'guide.txt', :status, 'alice')"
                ),
                {
                    "id": ver_id,
                    "t": tenant,
                    "d": doc_id,
                    "key": f"originals/{uuid4()}",
                    "sha": "0" * 64,
                    "status": version_status,
                },
            )
        job_id = self.add_job(tenant, doc_id, ver_id, attempts=attempts, max_attempts=max_attempts)
        return Seed(tenant, doc_id, ver_id, job_id)

    def add_job(
        self,
        tenant: str,
        doc_id: UUID,
        ver_id: UUID,
        *,
        kind: str = "INDEX_VERSION",
        status: str = "PENDING",
        attempts: int = 0,
        max_attempts: int = 3,
    ) -> UUID:
        job_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, "
                    "document_version_id, kind, pipeline_fingerprint, run_key, status, attempts, "
                    "max_attempts) VALUES (:id, :t, :d, :v, :kind, :fp, :rk, :status, :a, :m)"
                ),
                {
                    "id": job_id,
                    "t": tenant,
                    "d": doc_id,
                    "v": ver_id,
                    "kind": kind,
                    "fp": FINGERPRINT,
                    "rk": uuid4(),
                    "status": status,
                    "a": attempts,
                    "m": max_attempts,
                },
            )
        return job_id

    def seed_ready_generation(self, seed: Seed) -> None:
        """Make the version serve a READY active generation (same chain as migration tests)."""
        profile_id, gen_id = uuid4(), uuid4()
        params = {
            "t": seed.tenant,
            "d": seed.document_id,
            "v": seed.version_id,
            "profile": profile_id,
            "job": seed.job_id,
            "gen": gen_id,
            "fp": FINGERPRINT,
        }
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:profile, :t, 'BAAI/bge-m3', 'rev-0001', 1024, true, 'cosine', "
                    ":fp, true)"
                ),
                params,
            )
            # The version's initial job produced this generation, so it is SUCCEEDED (a version
            # has at most one non-terminal job, plan 5.1).
            conn.execute(
                text("UPDATE processing_jobs SET status = 'SUCCEEDED' WHERE id = :job"),
                params,
            )
            conn.execute(
                text(
                    "INSERT INTO index_generations (id, tenant_id, document_id, "
                    "document_version_id, job_id, claim_generation, pipeline_fingerprint, "
                    "embedding_profile_id, status) VALUES (:gen, :t, :d, :v, :job, 1, :fp, "
                    ":profile, 'BUILDING')"
                ),
                params,
            )
            conn.execute(
                text(
                    "UPDATE index_generations SET status = 'READY', chunk_count = 0, "
                    "ready_at = now() WHERE id = :gen"
                ),
                params,
            )
            conn.execute(
                text(
                    "UPDATE document_versions SET active_index_generation_id = :gen, "
                    "index_status = 'READY' WHERE tenant_id = :t AND id = :v"
                ),
                params,
            )

    # -- observation and clock moves ---------------------------------------------

    def db_now(self) -> datetime:
        with self.engine.connect() as conn:
            value: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
            return value

    def job(self, job_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT status, step, attempts, max_attempts, next_attempt_at, lease_owner, "
                    "lease_until, claim_generation, last_error_code, last_error_detail, "
                    "updated_at FROM processing_jobs WHERE id = :id"
                ),
                {"id": job_id},
            ).one()
            return dict(row._mapping)

    def version(self, version_id: UUID) -> dict[str, Any]:
        with self.engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT index_status, active_index_generation_id, error_code, error_summary "
                    "FROM document_versions WHERE id = :id"
                ),
                {"id": version_id},
            ).one()
            return dict(row._mapping)

    def add_building_generation(self, seed: Seed, job_id: UUID, claim_generation: int) -> UUID:
        """A BUILDING generation for ``job_id`` (inactive profile; dkms_runtime may insert both)."""
        profile_id, gen_id = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:profile, :t, 'BAAI/bge-m3', 'rev-building', 1024, true, 'cosine', "
                    ":fp, false)"
                ),
                {"profile": profile_id, "t": seed.tenant, "fp": FINGERPRINT},
            )
            conn.execute(
                text(
                    "INSERT INTO index_generations (id, tenant_id, document_id, "
                    "document_version_id, job_id, claim_generation, pipeline_fingerprint, "
                    "embedding_profile_id, status) VALUES (:gen, :t, :d, :v, :job, :cg, :fp, "
                    ":profile, 'BUILDING')"
                ),
                {
                    "gen": gen_id,
                    "t": seed.tenant,
                    "d": seed.document_id,
                    "v": seed.version_id,
                    "job": job_id,
                    "cg": claim_generation,
                    "fp": FINGERPRINT,
                    "profile": profile_id,
                },
            )
        return gen_id

    def add_building_extraction(self, seed: Seed, gen_id: UUID) -> UUID:
        ext_id = uuid4()
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO extractions (id, tenant_id, index_generation_id, document_id, "
                    "document_version_id, parser_id, parser_version, options_hash, "
                    "structured_json_object_key, language_detected, status) VALUES (:id, :t, "
                    ":gen, :d, :v, 'text', '1', :oh, :key, 'en', 'BUILDING')"
                ),
                {
                    "id": ext_id,
                    "t": seed.tenant,
                    "gen": gen_id,
                    "d": seed.document_id,
                    "v": seed.version_id,
                    "oh": FINGERPRINT,
                    "key": f"structured/{uuid4()}.json",
                },
            )
        return ext_id

    def generation_status(self, gen_id: UUID) -> str:
        with self.engine.connect() as conn:
            value: str = conn.execute(
                text("SELECT status FROM index_generations WHERE id = :id"), {"id": gen_id}
            ).scalar_one()
            return value

    def extraction_status(self, ext_id: UUID) -> str:
        with self.engine.connect() as conn:
            value: str = conn.execute(
                text("SELECT status FROM extractions WHERE id = :id"), {"id": ext_id}
            ).scalar_one()
            return value

    def active_generation(self, version_id: UUID) -> UUID | None:
        with self.engine.connect() as conn:
            value: UUID | None = conn.execute(
                text("SELECT active_index_generation_id FROM document_versions WHERE id = :id"),
                {"id": version_id},
            ).scalar_one()
            return value

    def expire_lease(self, job_id: UUID) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": job_id},
            )

    def move_next_attempt(self, job_id: UUID, seconds: float) -> None:
        """Set next_attempt_at to DB now + seconds (negative moves it into the past)."""
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() + "
                    "make_interval(secs => :s) WHERE id = :id"
                ),
                {"id": job_id, "s": seconds},
            )

    def set_lease_until(self, job_id: UUID, seconds: float) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET lease_until = clock_timestamp() + "
                    "make_interval(secs => :s) WHERE id = :id"
                ),
                {"id": job_id, "s": seconds},
            )


def _run_threads(fns: list[Callable[[], None]]) -> None:
    errors: list[BaseException] = []

    def wrap(fn: Callable[[], None]) -> Callable[[], None]:
        def target() -> None:
            try:
                fn()
            except BaseException as exc:  # re-raised by the asserting thread
                errors.append(exc)

        return target

    threads = [threading.Thread(target=wrap(fn), daemon=True) for fn in fns]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
        assert not thread.is_alive(), "queue thread did not finish"
    if errors:
        raise errors[0]


@pytest.fixture
def h(admin_dsn: str, runtime_base_dsn: str, migrated_db: Any) -> Iterator[Harness]:
    """Fresh database cloned from the migrated template (no shared due jobs between tests)."""
    name = f"dkms_t_{uuid4().hex[:16]}"
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(migrated_db.name)
            )
        )
    runtime_dsn = (
        make_url(runtime_base_dsn).set(database=name).render_as_string(hide_password=False)
    )
    engine = create_engine(_driver(runtime_dsn))
    try:
        yield Harness(engine)
    finally:
        engine.dispose()
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
