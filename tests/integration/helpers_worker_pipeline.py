"""Shared WorkerRun of the worker pipeline tests (moved in S11-017b, unchanged)."""

from __future__ import annotations

import hashlib
import io
import threading
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine

import factories
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.storage.keys import original_object_key
from dkms.application.document_service import DocumentService
from dkms.application.job_queue import JobQueue
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain.documents import ValidatedUpload
from dkms.domain.embedding_spec import preprocessing_hash
from dkms.ports.object_store import ObjectStore
from dkms.worker.main import SelectedHandler
from dkms.worker.pipeline import publication_pending
from dkms.worker.scheduler import Scheduler
from dkms.worker.wiring import build_pipeline
from fixtures.tokenizers import WordTokenizer

UPLOAD_KEY = "upload-key-e2e-0001"


TXT_NAME = "guia-permiso.txt"


TXT = "".join(f"Art {i}.\n\n" for i in range(50_000)).encode("utf-8")


def _settings() -> Settings:
    return Settings(_env_file=None, environment="test", embedding_backend="fake")


class WorkerRun:
    """One tenant, one upload, and the real wiring against it."""

    def __init__(self, engine: Engine, store: ObjectStore, tmp_path: Path) -> None:
        self.engine = engine
        self.store = store
        self.tmp_path = tmp_path
        self.settings = _settings()
        self.tenant = f"tenant-{uuid4().hex[:12]}"
        self.identity = factories.make_identity(self.tenant, factories.USER_ALICE)
        self.uow = UnitOfWork(build_sessionmaker(engine))
        self.queue = JobQueue(self.uow)
        self.document_id: UUID | None = None
        self.version_id: UUID | None = None
        self.job_id: UUID | None = None

    # -- setup ----------------------------------------------------------------------

    def upload(self, payload: bytes = TXT, name: str = TXT_NAME) -> None:
        path = self.tmp_path / f"{uuid4().hex}.bin"
        path.write_bytes(payload)
        upload = ValidatedUpload(
            local_path=path,
            original_filename=name,
            mime_type="text/plain",
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
        service = DocumentService(build_sessionmaker(self.engine), self.store, self.settings)
        service.accept_initial_upload(
            self.identity,
            factories.make_create_document_command(collection_ids=(), language="es"),
            upload,
            UPLOAD_KEY,
        )
        self._locate()

    def seed_version(self, payload: bytes) -> None:
        """Insert a version whose original is written directly (for content the upload rejects)."""
        doc_id, ver_id, job_id = uuid4(), uuid4(), uuid4()
        key = original_object_key(self.tenant, doc_id, ver_id)
        self.store.put_stream(
            key,
            io.BytesIO(payload),
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
            content_type="text/plain",
        )
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, owner_user_id, title, language, "
                    "created_by) VALUES (:id, :t, 'user-alice', 'Guía', 'es', 'user-alice')"
                ),
                {"id": doc_id, "t": self.tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO document_versions (id, tenant_id, document_id, version_number, "
                    "object_key, sha256, size_bytes, mime_type, original_filename, index_status, "
                    "created_by) VALUES (:id, :t, :d, 1, :key, :sha, :size, 'text/plain', "
                    "'bad.txt', 'QUEUED', 'user-alice')"
                ),
                {
                    "id": ver_id,
                    "t": self.tenant,
                    "d": doc_id,
                    "key": key,
                    "sha": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                },
            )
            conn.execute(
                text(
                    "INSERT INTO processing_jobs (id, tenant_id, document_id, document_version_id, "
                    "kind, pipeline_fingerprint, run_key, status, attempts, max_attempts) "
                    "VALUES (:id, :t, :d, :v, 'INDEX_VERSION', :fp, :rk, 'PENDING', 0, 5)"
                ),
                {
                    "id": job_id,
                    "t": self.tenant,
                    "d": doc_id,
                    "v": ver_id,
                    "fp": "f" * 64,
                    "rk": uuid4(),
                },
            )
        self.document_id, self.version_id, self.job_id = doc_id, ver_id, job_id
        self.activate_profile()

    def _locate(self) -> None:
        row = self.rows(
            "SELECT d.id, v.id, j.id FROM documents d "
            "JOIN document_versions v ON v.tenant_id = d.tenant_id AND v.document_id = d.id "
            "JOIN processing_jobs j ON j.tenant_id = v.tenant_id AND j.document_version_id = v.id "
            "WHERE d.tenant_id = :t",
            {"t": self.tenant},
        )[0]
        self.document_id, self.version_id, self.job_id = row[0], row[1], row[2]
        self.activate_profile()

    def activate_profile(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                    "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                    "VALUES (:p, :t, :m, :r, 1024, true, 'cosine', :fp, true)"
                ),
                {
                    "p": uuid4(),
                    "t": self.tenant,
                    "m": EMBEDDING_MODEL_ID,
                    "r": EMBEDDING_MODEL_REVISION,
                    "fp": preprocessing_hash(),
                },
            )

    # -- the real worker --------------------------------------------------------------

    def handler(
        self, *, embedder: Any = None, parsing: Any = None, published: bool = False
    ) -> SelectedHandler:
        """Real wiring, with only the tokenizer (and optionally the embedder) substituted.

        Default: the not-published path (``publication_pending``), which stages privately and
        never marks the job SUCCEEDED. ``published=True`` runs the real fenced publication.
        """
        components = build_pipeline(
            self.settings,
            unit_of_work=self.uow,
            queue=self.queue,
            object_store=self.store,
            tokenizer=WordTokenizer(),  # type: ignore[arg-type]
            embedder=embedder,
            parsing=parsing,
            publish=None if published else publication_pending,
        )
        return SelectedHandler(handler=components.handler, model=None)

    def scheduler(self, handler: SelectedHandler) -> Scheduler:
        return Scheduler(
            self.queue,
            handler.handler,
            worker_id=f"worker-{uuid4().hex[:8]}",
            lease_seconds=300,
            heartbeat_seconds=30.0,
            stop=threading.Event(),
            poll_seconds=0.01,
            supervise_tick_seconds=0.01,
        )

    def run_once(self, handler: SelectedHandler | None = None) -> bool:
        return self.scheduler(handler or self.handler()).run_once()

    def make_due(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE processing_jobs SET next_attempt_at = clock_timestamp() - interval "
                    "'1 second' WHERE id = :id"
                ),
                {"id": self.job_id},
            )

    # -- observations -----------------------------------------------------------------

    def rows(self, statement: str, params: dict[str, Any] | None = None) -> list[Any]:
        with self.engine.connect() as conn:
            return list(conn.execute(text(statement), params or {}).all())

    def scalar(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        return self.rows(statement, params)[0][0]

    def job(self) -> tuple[str, str | None]:
        row = self.rows(
            "SELECT status, last_error_code FROM processing_jobs WHERE tenant_id = :t AND id = :j",
            {"t": self.tenant, "j": self.job_id},
        )[0]
        return row[0], row[1]

    def generations(self) -> list[tuple[UUID, int, str]]:
        return [
            (row[0], row[1], row[2])
            for row in self.rows(
                "SELECT id, claim_generation, status FROM index_generations "
                "WHERE tenant_id = :t ORDER BY claim_generation",
                {"t": self.tenant},
            )
        ]

    def version_pointers(self) -> tuple[str, Any, Any]:
        row = self.rows(
            "SELECT v.index_status, v.active_index_generation_id, d.search_version_id "
            "FROM document_versions v JOIN documents d ON d.tenant_id = v.tenant_id "
            "AND d.id = v.document_id WHERE v.tenant_id = :t AND v.id = :v",
            {"t": self.tenant, "v": self.version_id},
        )[0]
        return row[0], row[1], row[2]

    def read_object(self, key: str) -> bytes:
        parts: list[bytes] = []
        with self.store.open_stream(key) as stream:
            while True:
                block = stream.read(1 << 20)
                if not block:
                    break
                parts.append(block)
        return b"".join(parts)

    def original_key(self) -> str:
        return str(
            self.scalar(
                "SELECT object_key FROM document_versions WHERE tenant_id = :t AND id = :v",
                {"t": self.tenant, "v": self.version_id},
            )
        )
