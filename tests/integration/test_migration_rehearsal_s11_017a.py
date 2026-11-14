"""S11-017a: migration rehearsal on a copy of a Stage 1 database (real PostgreSQL 16, pgvector).

Design v0.3.0 section 15.3.1, "Migration safety": upgrade a copy of the Stage 1 database, compare
searchable chunk sets and results, downgrade, identical results, reversible. ADR-014 decision 6
(0005 and later are reversible) and its addendum for 0008 (refused while a REFRESH_LEXICAL job
exists).

Method:
  * A template database is migrated to the Stage 1 head (0004_publication_lock) and populated by
    raw SQL in the Stage 1 row shapes (commit f05e781, the last commit before migration 0005).
    Chunk content is golden corpus text (eval/corpus/build.py, text kinds only). Embeddings are
    deterministic 1024-dim unit vectors built from the text. No model is called.
  * BEFORE is measured on each copy at 0004 with RAW SQL that repeats the Stage 1 predicates
    (f05e781 adapters/db/scope.py _constrain, postgres_search.py keyword_candidates_stmt,
    postgres_vector.py vector_candidates_stmt). No application code runs for BEFORE.
  * Copies are made with CREATE DATABASE ... TEMPLATE, not pg_dump and restore. The template is
    never migrated after seeding, so every copy starts from the same Stage 1 content. The
    structured artifacts of the READY generations are written to the real S3 emulator under the
    keys the extraction rows name (the refresh reads and rebinds them). Copies remove the objects
    they created.
  * AFTER is measured at head with the current application: SearchService.search_cited for the
    keyword, identifier and semantic paths, and resolve_scope + eligible_chunks_stmt for the
    searchable set. Legacy chunks (search_vector_simple IS NULL) must return exactly the BEFORE
    chunk ids, ranks and scores. Below head the application cannot run (its purge gate reads
    documents.purge_state, 0011), so the searchable set is then measured with the raw Stage 1
    scope SQL and the chunk-level rows are compared by digest.

Copy A (no REFRESH_LEXICAL job): upgrade, compare, add post-0004 data, downgrade all the way to
0004 (must succeed), compare again, upgrade again.

Copy B (REFRESH_LEXICAL on a subset): upgrade, compare, run the real backfill for two active
generations and the real handler (exactly two object calls per refresh: one read, one write),
check the keyed superset and that non-refreshed documents are unchanged, add post-0004 data, then:
a downgrade to 0004 that must be refused with nothing changed (the refusal is atomic across
0011..0008), a downgrade to 0008 that must succeed and lose the 0009..0011 values, a downgrade to
0007 that must be refused with nothing changed, and an upgrade to head.

Every data-loss fact is asserted from the database, not assumed. The unaccented query on the
refreshed accent document is the one expected gain; the Stage 1 spanish configuration already folds
accents for other forms through the Snowball stemmer, so those are not gains.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import random
import subprocess
import sys
import threading
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast

import psycopg
import pytest
from eval.corpus import build
from psycopg import sql
from psycopg.types.json import Jsonb
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from dkms.adapters.db.models import ChunkRow
from dkms.adapters.db.scope import eligible_chunks_stmt, resolve_scope, search_read_transaction
from dkms.adapters.db.session import build_sessionmaker
from dkms.adapters.parsing.artifact import serialize_artifact
from dkms.adapters.parsing.text import TextDocumentParser
from dkms.adapters.storage.keys import derived_artifact_key
from dkms.application.job_queue import JobQueue
from dkms.application.pipeline import compute_lexical_fingerprint
from dkms.application.publication_service import PublicationService
from dkms.application.refresh_lexical_backfill import RefreshBackfillService
from dkms.application.refresh_lexical_service import RefreshLexicalService
from dkms.application.search_service import CitedChunk, SearchService
from dkms.application.unit_of_work import UnitOfWork
from dkms.config import EMBEDDING_MODEL_ID, EMBEDDING_MODEL_REVISION, Settings
from dkms.domain import embedding_spec
from dkms.domain.identity import IdentityContext
from dkms.domain.jobs import JobKind
from dkms.domain.search import SearchCommand, SearchFilters
from dkms.ports.object_store import ObjectStore, StorageNotFound, StoredObject
from dkms.worker.dispatch import KindDispatchHandler
from dkms.worker.pause_seam import NoPause
from dkms.worker.refresh_lexical import RefreshLexicalHandler
from dkms.worker.scheduler import Scheduler

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
STAGE1_HEAD = "0004_publication_lock"
HEAD = "0011_purge_readiness"
REVISION_0008 = "0008_lexical_search"
REVISION_0007 = "0007_collection_visibility"
REFUSAL_TEXT = "cannot downgrade 0008 while REFRESH_LEXICAL jobs exist"
PURGE_COLUMNS = ("purge_state", "legal_hold", "valid_from", "valid_to")

TENANT_A = "tenant-rehearsal-a"
TENANT_B = "tenant-rehearsal-b"
ALICE = "alice"
BOB = "bob"
OPS = "ops-admin"
CAROL = "carol"
FINGERPRINT = "c" * 64  # pipeline fingerprint of every Stage 1 generation and job
TEXT_KINDS = frozenset({"txt", "md"})
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "dkms-s11-017a-rehearsal")
BASE_TIME = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
DIMENSIONS = 1024
TOP_K = 10
CANDIDATE_LIMIT = 50  # MAX_SEARCH_LIMIT: the Stage 1 keyword and vector candidate limit

# Stable identity of a chunk across a refresh: (document key, version number, ordinal).
Key = tuple[str, int, int]


# --------------------------------------------------------------------------------------------
# Synthetic Stage 1 content
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class JobSpec:
    kind: str
    status: str
    last_error: str | None = None
    attempts: int = 1
    deferred: bool = False  # next_attempt_at in the future, so the drive never claims it


@dataclass(frozen=True)
class VersionSpec:
    number: int
    corpus_id: str
    generation: str  # READY, FAILED or BUILDING
    index_status: str
    jobs: tuple[JobSpec, ...]  # jobs[0] created the generation
    gen_offset: int  # seconds after BASE_TIME: generation created_at (refresh order)
    published: bool = False


@dataclass(frozen=True)
class DocSpec:
    key: str
    tenant: str
    owner: str
    title: str
    language: str  # en or es (text search config: english or spanish)
    versions: tuple[VersionSpec, ...]
    lifecycle: str = "ACTIVE"
    visibility: str | None = None  # None: the column default (PRIVATE) is used
    collection: str | None = None
    references: tuple[tuple[str, str], ...] = ()


INDEX_OK = JobSpec("INDEX_VERSION", "SUCCEEDED")


def ready(
    number: int, corpus_id: str, offset: int, *extra: JobSpec, published: bool = True
) -> VersionSpec:
    return VersionSpec(number, corpus_id, "READY", "READY", (INDEX_OK, *extra), offset, published)


DOCS: tuple[DocSpec, ...] = (
    DocSpec(
        "fee",
        TENANT_A,
        ALICE,
        "Fee Schedule FEE-2026-0007",
        "en",
        collection="c_alice",
        references=(("FEE_SCHEDULE", "FEE-2026-0007"),),
        versions=(
            ready(1, "fee-schedule-en-md", 30, published=False),
            VersionSpec(
                2,
                "fee-schedule-en-md-v2",
                "READY",
                "READY",
                (JobSpec("REINDEX_VERSION", "SUCCEEDED"),),
                31,
                True,
            ),
        ),
    ),
    DocSpec(
        "zoning",
        TENANT_A,
        BOB,
        "Zonificación ZON-ES-2025-0310",
        "es",
        visibility="TENANT",
        collection="c_bob",
        versions=(ready(1, "zonificacion-es-txt", 12),),
    ),
    DocSpec(
        "plan",
        TENANT_A,
        ALICE,
        "Plan de revisión PR-ES-2026-0042",
        "es",
        collection="c_alice",
        references=(("LICENCIA", "PR-ES-2026-0042"),),
        versions=(ready(1, "plan-revision-es-md", 13),),
    ),
    DocSpec(
        "gp",
        TENANT_A,
        ALICE,
        "Expediente GP-2026-0142",
        "es",
        collection="c_alice",
        references=(("PERMIT", "GP-2026-0142"),),
        versions=(ready(1, "id-gp-canonical-es-md", 2),),
    ),
    DocSpec(
        "gp_table",
        TENANT_A,
        ALICE,
        "Permit register",
        "en",
        versions=(ready(1, "id-gp-table-en-md", 14),),
    ),
    DocSpec(
        "gp_decoy",
        TENANT_A,
        ALICE,
        "Expediente vecino GP-2026-0143",
        "es",
        versions=(ready(1, "id-gp-decoy-es-md", 15),),
    ),
    DocSpec(
        "boe",
        TENANT_A,
        ALICE,
        "Publicación en el BOE",
        "es",
        versions=(ready(1, "id-boe-es-md", 16),),
    ),
    DocSpec(
        "cadastre",
        TENANT_A,
        ALICE,
        "Referencia catastral 1234567VK3413E0001JH",
        "es",
        versions=(ready(1, "id-cad-es-txt", 17),),
    ),
    DocSpec(
        "accent",
        TENANT_A,
        ALICE,
        "Anexo de superficies",
        "es",
        versions=(ready(1, "acc-edificacion-es-md", 1),),
    ),
    DocSpec(
        "archived",
        TENANT_A,
        ALICE,
        "Registro de contratos",
        "es",
        lifecycle="ARCHIVED",
        versions=(ready(1, "acc-construccion-es-md", 18),),
    ),
    DocSpec(
        "failed",
        TENANT_A,
        ALICE,
        "Inspección final",
        "es",
        versions=(
            VersionSpec(
                1,
                "acc-inspeccion-es-md",
                "FAILED",
                "FAILED",
                (JobSpec("INDEX_VERSION", "DEAD", "WORKER_CRASH_LOOP", attempts=5),),
                19,
            ),
        ),
    ),
    DocSpec(
        "building",
        TENANT_A,
        ALICE,
        "Informe técnico",
        "es",
        versions=(
            VersionSpec(
                1,
                "acc-tecnico-es-txt",
                "BUILDING",
                "RETRY_WAIT",
                (JobSpec("INDEX_VERSION", "RETRY_WAIT", "TRANSIENT_STORAGE", deferred=True),),
                20,
            ),
        ),
    ),
    DocSpec(
        "reindex",
        TENANT_A,
        ALICE,
        "Appeals procedure",
        "en",
        versions=(
            ready(
                1,
                "en-appeals-md",
                21,
                JobSpec("REINDEX_VERSION", "RETRY_WAIT", "UPSTREAM_BUSY", deferred=True),
            ),
        ),
    ),
    DocSpec(
        "dead",
        TENANT_A,
        ALICE,
        "Permit guide draft",
        "en",
        versions=(
            ready(
                1,
                "en-permit-review-md",
                22,
                JobSpec("REINDEX_VERSION", "DEAD", "WORKER_CRASH_LOOP", attempts=5),
            ),
        ),
    ),
    DocSpec(
        "variance",
        TENANT_A,
        BOB,
        "Variance requests",
        "en",
        collection="c_bob",
        versions=(
            ready(1, "en-variance-txt", 23, JobSpec("REINDEX_VERSION", "PENDING", deferred=True)),
        ),
    ),
    DocSpec(
        "checklist",
        TENANT_A,
        ALICE,
        "Inspection checklist CHK-2025-00582",
        "en",
        collection="c_alice",
        versions=(ready(1, "inspection-checklist-en-txt", 24),),
    ),
    DocSpec(
        "carol_permit",
        TENANT_B,
        CAROL,
        "Expediente GP-2026-0142",
        "es",
        versions=(ready(1, "id-gp-canonical-es-md", 40),),
    ),
)

# The subset refreshed in copy B: the two earliest eligible active generations of tenant A
# (generation offsets 1 and 2). Every other eligible generation of tenant A is later.
REFRESH_SUBSET_KEYS = frozenset({"accent", "gp"})
# Unaccented "edificacion" misses the accented chunk under the Stage 1 spanish config;
# the refreshed dkms_es configuration (unaccent first) matches it. The other accented chunk
# ("superficie útil") already matched through Snowball folding, so it is not a gain.
GAIN_KEYS = [("accent", 1, 1)]
COLLECTIONS = (
    ("c_alice", TENANT_A, ALICE, "Alice permits"),
    ("c_bob", TENANT_A, BOB, "Bob files"),
)


@dataclass(frozen=True)
class Who:
    label: str
    tenant: str
    user: str
    admin: bool = False

    def identity(self) -> IdentityContext:
        roles = frozenset({"DKMS_ADMIN"}) if self.admin else frozenset()
        return IdentityContext(
            tenant_id=self.tenant,
            user_id=self.user,
            roles=roles,
            request_id=f"s11-017a-{self.label}",
        )


WHO: tuple[Who, ...] = (
    Who("alice", TENANT_A, ALICE),
    Who("bob", TENANT_A, BOB),
    Who("ops", TENANT_A, OPS, admin=True),
    Who("carol", TENANT_B, CAROL),
)


@dataclass(frozen=True)
class Query:
    qid: str
    category: str  # keyword, identifier or semantic: the path under test
    text: str
    mode: str  # keyword or semantic
    # Stage 1 is_identifier_like(text), evaluated by hand for these fixed queries (a digit, or
    # a connector between two alphanumerics). Used only by the BEFORE statement.
    identifier_like: bool = False
    collection: bool = False  # filter by alice's collection c_alice
    only: tuple[str, ...] = ()  # identity labels; empty means every identity


QUERIES: tuple[Query, ...] = (
    Query("kw-01", "keyword", "plan review fee", "keyword"),
    Query("kw-02", "keyword", "reinspection fee", "keyword"),
    Query("kw-03", "keyword", "public hearing", "keyword"),
    Query("kw-04", "keyword", "inspection", "keyword"),
    Query("kw-05", "keyword", "permit guide draft", "keyword"),  # title equality: anchor
    Query("kw-06", "keyword", "appeal board", "keyword"),
    Query("es-01", "keyword", "superficie útil", "keyword"),
    Query("es-02", "keyword", "superficie util", "keyword"),  # unaccented: refresh gain
    Query("es-03", "keyword", "edificación principal", "keyword"),
    Query("es-04", "keyword", "plan de revisión licencias", "keyword"),
    Query("es-05", "keyword", "audiencia pública", "keyword"),
    Query("es-06", "keyword", "expediente trámite municipal", "keyword"),
    Query("es-07", "keyword", "edificacion", "keyword"),  # unaccented: refresh gain (see test B)
    Query("id-01", "identifier", "GP-2026-0142", "keyword", identifier_like=True),
    Query("id-02", "identifier", "GP-2026-0143", "keyword", identifier_like=True),
    Query("id-03", "identifier", "FEE-2026-0007", "keyword", identifier_like=True),
    Query("id-04", "identifier", "BOE-A-2015-10565", "keyword", identifier_like=True),
    Query("id-05", "identifier", "1234567VK3413E0001JH", "keyword", identifier_like=True),
    Query("id-06", "identifier", "PR-ES-2026-0042", "keyword", identifier_like=True),
    Query("id-07", "identifier", "CHK-2025-00582", "keyword", identifier_like=True),
    Query("sem-01", "semantic", "how long does plan review take", "semantic"),
    Query("sem-02", "semantic", "public hearing before a decision", "semantic"),
    Query("col-01", "keyword", "plan review", "keyword", collection=True, only=(ALICE,)),
)


def entity(*parts: str) -> uuid.UUID:
    """Deterministic identifier: the same content in every copy, so ids compare exactly."""
    return uuid.uuid5(NAMESPACE, "|".join(parts))


DOC_KEY_BY_ID: dict[uuid.UUID, str] = {entity("doc", d.key): d.key for d in DOCS}


def object_key(doc: DocSpec, number: int) -> str:
    return f"originals/{doc.tenant}/{doc.key}/v{number}"


def unit_vector(text: str) -> list[float]:
    seed = int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")
    rng = random.Random(seed)
    raw = [rng.uniform(-1.0, 1.0) for _ in range(DIMENSIONS)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


def vector_literal(values: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in values) + "]"


class RehearsalEmbedder:
    """Deterministic fake with the production profile identity. Proves ordering, not quality."""

    model_id = EMBEDDING_MODEL_ID
    model_revision = EMBEDDING_MODEL_REVISION
    dimensions = DIMENSIONS
    preprocessing_hash = embedding_spec.preprocessing_hash()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [unit_vector(text) for text in texts]

    def embed_query(self, query: str) -> list[float]:
        return unit_vector(query)


class RecordingStore:
    """The real S3 store, with every call recorded. ADR-014 S11-014e3 allows exactly two object
    calls per refresh: one bounded read of the source artifact and one write of the rebound copy.
    Any other call is recorded and refused."""

    def __init__(self, inner: ObjectStore) -> None:
        self._inner = inner
        self.calls: list[str] = []

    def put_stream(
        self,
        key: str,
        stream: BinaryIO,
        *,
        size_bytes: int,
        sha256: str,
        content_type: str,
    ) -> StoredObject:
        self.calls.append("put_stream")
        return self._inner.put_stream(
            key, stream, size_bytes=size_bytes, sha256=sha256, content_type=content_type
        )

    def open_stream(self, key: str) -> AbstractContextManager[BinaryIO]:
        self.calls.append("open_stream")
        return self._inner.open_stream(key)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        def _refuse(*_args: object, **_kwargs: object) -> None:
            self.calls.append(name)
            raise AssertionError(f"unexpected object store call during REFRESH_LEXICAL: {name}")

        return _refuse


def corpus_by_id() -> dict[str, tuple[Any, bytes]]:
    return {spec.doc_id: (spec, data) for spec, data in build.render_corpus(TEXT_KINDS)}


def paragraphs(data: bytes) -> list[str]:
    return [p.strip() for p in data.decode("utf-8").split("\n\n") if p.strip()]


# --------------------------------------------------------------------------------------------
# Databases: template, copies and connections
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Db:
    name: str
    migrator_dsn: str  # libpq URI as the schema owner (dkms)
    runtime_dsn: str  # libpq URI as dkms_runtime (the application role)

    @property
    def migrator_url(self) -> str:
        return (
            make_url(self.migrator_dsn)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )

    @property
    def runtime_url(self) -> str:
        return (
            make_url(self.runtime_dsn)
            .set(drivername="postgresql+psycopg")
            .render_as_string(hide_password=False)
        )


def make_db(admin_dsn: str, runtime_base_dsn: str, name: str) -> Db:
    return Db(
        name=name,
        migrator_dsn=make_url(admin_dsn).set(database=name).render_as_string(hide_password=False),
        runtime_dsn=make_url(runtime_base_dsn)
        .set(database=name)
        .render_as_string(hide_password=False),
    )


def new_name() -> str:
    return f"dkms_t_{uuid.uuid4().hex[:16]}"


def drop_database(admin_dsn: str, name: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def run_alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """The real Alembic CLI against the given migrator URL, as the migrate service runs it."""
    env = {**os.environ, "DKMS_MIGRATION_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def upgrade(db: Db, revision: str) -> None:
    result = run_alembic(db.migrator_url, "upgrade", revision)
    assert result.returncode == 0, f"upgrade {revision} failed:\n{result.stderr[-3000:]}"


def downgrade(db: Db, revision: str) -> subprocess.CompletedProcess[str]:
    return run_alembic(db.migrator_url, "downgrade", revision)


@pytest.fixture(scope="module")
def stage1_template(
    admin_dsn: str,
    runtime_base_dsn: str,
    s3_store: ObjectStore,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Db]:
    """A Stage 1 database: migrated to 0004 and populated. Never migrated after seeding.

    Its structured artifacts are written to the real S3 emulator under the keys the extraction
    rows name. They are removed after the module, so a rerun starts clean.
    """
    db = make_db(admin_dsn, runtime_base_dsn, new_name())
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db.name)))
    try:
        upgrade(db, STAGE1_HEAD)
        seed_stage1(db, s3_store, tmp_path_factory.mktemp("stage1-source"))
        yield db
    finally:
        cleanup_objects(s3_store, object_keys(db.migrator_dsn))
        drop_database(admin_dsn, db.name)


@contextmanager
def copy_of(
    template: Db, admin_dsn: str, runtime_base_dsn: str, store: ObjectStore
) -> Iterator[Db]:
    """A copy of the Stage 1 database (CREATE DATABASE ... TEMPLATE), dropped afterwards.

    Objects the copy created (for example the rebound artifact of a refresh) are removed before
    the database is dropped. Objects shared with the template are never touched.
    """
    db = make_db(admin_dsn, runtime_base_dsn, new_name())
    shared = set(object_keys(template.migrator_dsn))
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=10) as conn:
        conn.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(db.name), sql.Identifier(template.name)
            )
        )
    try:
        yield db
    finally:
        cleanup_objects(store, [k for k in object_keys(db.migrator_dsn) if k not in shared])
        drop_database(admin_dsn, db.name)


def object_keys(dsn: str) -> list[str]:
    """Every structured artifact key the database names (extractions rows)."""
    return [row[0] for row in fetch(dsn, "SELECT structured_json_object_key FROM extractions")]


def ready_object_keys(dsn: str) -> list[str]:
    """Artifact keys of READY generations only: those are the ones written to the store."""
    rows = fetch(
        dsn,
        "SELECT e.structured_json_object_key FROM extractions e "
        "JOIN index_generations g ON g.id = e.index_generation_id "
        "WHERE g.status = 'READY'",
    )
    return [row[0] for row in rows]


def cleanup_objects(store: ObjectStore, keys: Sequence[str]) -> None:
    for key in keys:
        try:
            store.delete(key)
        except StorageNotFound:
            pass


@contextmanager
def connect(dsn: str) -> Iterator[psycopg.Connection[Any]]:
    conn: psycopg.Connection[Any] = psycopg.connect(dsn, connect_timeout=10)
    try:
        yield conn
    finally:
        conn.close()


def fetch(dsn: str, statement: str, params: Any = None) -> list[tuple[Any, ...]]:
    with connect(dsn) as conn:
        return [tuple(row) for row in conn.execute(statement, params).fetchall()]


def scalar(db: Db, statement: str, params: Any = None) -> Any:
    rows = fetch(db.migrator_dsn, statement, params)
    assert len(rows) == 1, rows
    return rows[0][0]


def has_column(db: Db, table: str, column: str) -> bool:
    return bool(
        scalar(
            db,
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
            (table, column),
        )
    )


def has_table(db: Db, table: str) -> bool:
    return bool(scalar(db, "SELECT to_regclass(%s) IS NOT NULL", (table,)))


def versions_of(db: Db) -> list[str]:
    return [row[0] for row in fetch(db.migrator_dsn, "SELECT version_num FROM alembic_version")]


# --------------------------------------------------------------------------------------------
# Seeding (migrator; Stage 1 row shapes from f05e781 repositories/indexing.py and the 0001-0003 DDL)
# --------------------------------------------------------------------------------------------

_CHUNK_INSERT = """
INSERT INTO chunks (
    id, tenant_id, document_id, document_version_id, index_generation_id, extraction_id,
    ordinal, content, content_hash, page_start, page_end, section_path, char_start, char_end,
    token_count, source_locator, language_config, search_vector, identifier_vector
) VALUES (
    %(id)s, %(tenant)s, %(doc)s, %(version)s, %(gen)s, %(ext)s, %(ordinal)s, %(content)s,
    %(hash)s, NULL, NULL, '[]'::jsonb, 0, %(char_end)s, %(tokens)s,
    '{"kind": "text"}'::jsonb, %(lang)s,
    to_tsvector(CAST(%(regcfg)s AS regconfig), %(content)s),
    to_tsvector('simple', %(content)s)
)
"""

_EMBEDDING_INSERT = """
INSERT INTO chunk_embeddings (tenant_id, chunk_id, embedding_profile_id, embedding, content_hash)
VALUES (%(tenant)s, %(chunk)s, %(profile)s, CAST(%(vector)s AS vector), %(hash)s)
"""


def insert_row(conn: psycopg.Connection[Any], table: str, values: dict[str, Any]) -> None:
    columns = sql.SQL(", ").join(sql.Identifier(name) for name in values)
    placeholders = sql.SQL(", ").join(sql.Placeholder(name) for name in values)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(table), columns, placeholders
    )
    conn.execute(statement, values)


def text_config(language: str) -> str:
    """Stage 1 language_config_for: en -> english, es -> spanish, und -> simple."""
    return {"en": "english", "es": "spanish"}[language]


def seed_stage1(db: Db, store: ObjectStore, workdir: Path) -> None:
    documents = corpus_by_id()
    cleanup_objects(store, planned_artifact_keys())
    with psycopg.connect(db.migrator_dsn, connect_timeout=10) as conn:
        for tenant in (TENANT_A, TENANT_B):
            insert_row(
                conn,
                "embedding_profiles",
                {
                    "id": entity("profile", tenant),
                    "tenant_id": tenant,
                    "model_id": EMBEDDING_MODEL_ID,
                    "model_revision": EMBEDDING_MODEL_REVISION,
                    "dimensions": DIMENSIONS,
                    "normalized": True,
                    "distance_metric": "cosine",
                    "preprocessing_hash": embedding_spec.preprocessing_hash(),
                    "active": True,
                },
            )
        for doc in DOCS:
            seed_document(conn, doc, documents, store, workdir)
        for key, tenant, owner, name in COLLECTIONS:
            insert_row(
                conn,
                "collections",
                {
                    "id": entity("col", key),
                    "tenant_id": tenant,
                    "owner_user_id": owner,
                    "name": name,
                    "created_by": owner,
                },
            )
        for doc in DOCS:
            if doc.collection is not None:
                insert_row(
                    conn,
                    "collection_documents",
                    {
                        "tenant_id": doc.tenant,
                        "collection_id": entity("col", doc.collection),
                        "document_id": entity("doc", doc.key),
                        "added_by": doc.owner,
                    },
                )
        seed_upload_operations(conn)
        seed_audit(conn)
        conn.commit()


def seed_document(
    conn: psycopg.Connection[Any],
    doc: DocSpec,
    documents: dict[str, tuple[Any, bytes]],
    store: ObjectStore,
    workdir: Path,
) -> None:
    doc_id = entity("doc", doc.key)
    values: dict[str, Any] = {
        "id": doc_id,
        "tenant_id": doc.tenant,
        "owner_user_id": doc.owner,
        "title": doc.title,
        "language": doc.language,
        "lifecycle_status": doc.lifecycle,
        "created_by": doc.owner,
    }
    if doc.visibility is not None:
        values["visibility"] = doc.visibility
    insert_row(conn, "documents", values)
    for ref_type, ref_id in doc.references:
        insert_row(
            conn,
            "document_references",
            {
                "tenant_id": doc.tenant,
                "document_id": doc_id,
                "ref_type": ref_type,
                "ref_id": ref_id,
            },
        )
    for version in doc.versions:
        seed_version(conn, doc, version, documents, store, workdir)
    latest = max(doc.versions, key=lambda v: v.number)
    published = [v for v in doc.versions if v.published]
    conn.execute(
        "UPDATE documents SET current_version_id = %(current)s, "
        "search_version_id = %(search)s WHERE id = %(id)s",
        {
            "current": entity("ver", doc.key, str(latest.number)),
            "search": entity("ver", doc.key, str(published[0].number)) if published else None,
            "id": doc_id,
        },
    )


def seed_version(
    conn: psycopg.Connection[Any],
    doc: DocSpec,
    version: VersionSpec,
    documents: dict[str, tuple[Any, bytes]],
    store: ObjectStore,
    workdir: Path,
) -> None:
    spec, data = documents[version.corpus_id]
    version_id = entity("ver", doc.key, str(version.number))
    gen_id = entity("gen", doc.key, str(version.number))
    extraction_id = entity("ext", doc.key, str(version.number))
    profile = entity("profile", doc.tenant)
    structured_key = artifact_key(doc, version)
    failed = version.generation == "FAILED"
    insert_row(
        conn,
        "document_versions",
        {
            "id": version_id,
            "tenant_id": doc.tenant,
            "document_id": entity("doc", doc.key),
            "version_number": version.number,
            "object_key": object_key(doc, version.number),
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "mime_type": spec.mime_type,
            "original_filename": spec.filename,
            "index_status": version.index_status,
            "error_code": "WORKER_CRASH_LOOP" if failed else None,
            "error_summary": "lease expired on every attempt" if failed else None,
            "created_by": doc.owner,
            "created_at": BASE_TIME + timedelta(seconds=version.gen_offset - 1),
        },
    )
    for index, job in enumerate(version.jobs):
        insert_row(
            conn,
            "processing_jobs",
            {
                "id": entity("job", doc.key, str(version.number), str(index)),
                "tenant_id": doc.tenant,
                "document_id": entity("doc", doc.key),
                "document_version_id": version_id,
                "kind": job.kind,
                "pipeline_fingerprint": FINGERPRINT,
                "run_key": entity("run", doc.key, str(version.number), str(index)),
                "status": job.status,
                "attempts": job.attempts,
                "max_attempts": 5,
                "claim_generation": job.attempts,
                "next_attempt_at": BASE_TIME + timedelta(days=365) if job.deferred else BASE_TIME,
                "last_error_code": job.last_error,
            },
        )
    insert_row(
        conn,
        "index_generations",
        {
            "id": gen_id,
            "tenant_id": doc.tenant,
            "document_id": entity("doc", doc.key),
            "document_version_id": version_id,
            "job_id": entity("job", doc.key, str(version.number), "0"),
            "claim_generation": 1,
            "pipeline_fingerprint": FINGERPRINT,
            "embedding_profile_id": profile,
            "status": "BUILDING",
            "created_at": BASE_TIME + timedelta(seconds=version.gen_offset),
        },
    )
    insert_row(
        conn,
        "extractions",
        {
            "id": extraction_id,
            "tenant_id": doc.tenant,
            "index_generation_id": gen_id,
            "document_id": entity("doc", doc.key),
            "document_version_id": version_id,
            "parser_id": "text_only",
            "parser_version": "1",
            "options_hash": "e" * 64,
            "structured_json_object_key": structured_key,
            "language_detected": doc.language,
            "status": "BUILDING",
        },
    )
    texts = paragraphs(data)
    chunk_ids = [entity("chunk", doc.key, str(version.number), str(n)) for n in range(len(texts))]
    for ordinal, (chunk_id, text_value) in enumerate(zip(chunk_ids, texts, strict=True)):
        conn.execute(
            _CHUNK_INSERT,
            {
                "id": chunk_id,
                "tenant": doc.tenant,
                "doc": entity("doc", doc.key),
                "version": version_id,
                "gen": gen_id,
                "ext": extraction_id,
                "ordinal": ordinal,
                "content": text_value,
                "hash": hashlib.sha256(text_value.encode("utf-8")).hexdigest(),
                "char_end": len(text_value),
                "tokens": len(text_value.split()),
                "lang": text_config(doc.language),
                "regcfg": text_config(doc.language),
            },
        )
    if not failed:  # a failed generation never embedded its chunks
        for chunk_id, text_value in zip(chunk_ids, texts, strict=True):
            conn.execute(
                _EMBEDDING_INSERT,
                {
                    "tenant": doc.tenant,
                    "chunk": chunk_id,
                    "profile": profile,
                    "vector": vector_literal(unit_vector(text_value)),
                    "hash": hashlib.sha256(text_value.encode("utf-8")).hexdigest(),
                },
            )
    if version.generation == "READY":
        write_artifact(store, workdir, spec, doc, version, data, structured_key)
        conn.execute(
            "UPDATE extractions SET status = 'READY', page_count = 1 WHERE id = %s",
            (extraction_id,),
        )
        conn.execute(
            "UPDATE index_generations SET status = 'READY', chunk_count = %s, ready_at = %s "
            "WHERE id = %s",
            (len(texts), BASE_TIME + timedelta(seconds=version.gen_offset + 1), gen_id),
        )
        conn.execute(
            "UPDATE document_versions SET active_index_generation_id = %s WHERE id = %s",
            (gen_id, version_id),
        )
    elif failed:
        conn.execute("UPDATE extractions SET status = 'FAILED' WHERE id = %s", (extraction_id,))
        conn.execute("UPDATE index_generations SET status = 'FAILED' WHERE id = %s", (gen_id,))


def artifact_key(doc: DocSpec, version: VersionSpec) -> str:
    """The structured artifact key of a generation: the same key scheme the indexing pipeline
    and the refresh copy use (adapters/storage/keys.py derived_artifact_key)."""
    return derived_artifact_key(
        doc.tenant,
        entity("doc", doc.key),
        entity("ver", doc.key, str(version.number)),
        entity("gen", doc.key, str(version.number)),
    )


def planned_artifact_keys() -> list[str]:
    return [
        artifact_key(doc, version)
        for doc in DOCS
        for version in doc.versions
        if version.generation == "READY"
    ]


def write_artifact(
    store: ObjectStore,
    workdir: Path,
    spec: Any,
    doc: DocSpec,
    version: VersionSpec,
    data: bytes,
    key: str,
) -> None:
    """The canonical structured artifact of one READY generation, written as the indexing
    pipeline writes it: the real text parser, then serialize_artifact. Chunks live in the
    database; the artifact is what the refresh reads and rebinds."""
    source = workdir / spec.filename
    source.write_bytes(data)
    parsed = TextDocumentParser().parse(
        source, spec.mime_type, language_hint=doc.language, timeout_seconds=60
    )
    body = serialize_artifact(
        parsed,
        version_id=entity("ver", doc.key, str(version.number)),
        source_sha256=hashlib.sha256(data).hexdigest(),
        generation_id=entity("gen", doc.key, str(version.number)),
        extraction_id=entity("ext", doc.key, str(version.number)),
    )
    store.put_stream(
        key,
        io.BytesIO(body),
        size_bytes=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        content_type="application/json",
    )


def seed_upload_operations(conn: psycopg.Connection[Any]) -> None:
    checklist = next(d for d in DOCS if d.key == "checklist")
    building = next(d for d in DOCS if d.key == "building")
    insert_row(
        conn,
        "upload_operations",
        {
            "id": entity("upload", "committed"),
            "tenant_id": TENANT_A,
            "actor_user_id": ALICE,
            "endpoint_scope": "documents.create",
            "idempotency_key": "rehearsal-upload-0001",
            "request_hash": "a" * 64,
            "status": "COMMITTED",
            "document_id": entity("doc", checklist.key),
            "version_id": entity("ver", checklist.key, "1"),
            "object_key": object_key(checklist, 1),
            "result_status": 201,
            "result_body": Jsonb({"document_id": str(entity("doc", checklist.key))}),
            "created_at": BASE_TIME + timedelta(seconds=25),
        },
    )
    insert_row(
        conn,
        "upload_operations",
        {
            "id": entity("upload", "in-progress"),
            "tenant_id": TENANT_A,
            "actor_user_id": ALICE,
            "endpoint_scope": "documents.create",
            "idempotency_key": "rehearsal-upload-0002",
            "request_hash": "b" * 64,
            "status": "IN_PROGRESS",
            "lease_until": BASE_TIME + timedelta(seconds=26),
            "document_id": entity("doc", building.key),
            "version_id": entity("ver", building.key, "1"),
            "object_key": f"uploads/{TENANT_A}/informe-tecnico-retry",
            "created_at": BASE_TIME + timedelta(seconds=26),
        },
    )


def seed_audit(conn: psycopg.Connection[Any]) -> None:
    rows = (
        ("fee", ALICE, "DOCUMENT_CREATED", "SUCCESS"),
        ("zoning", BOB, "DOCUMENT_VISIBILITY_CHANGED", "SUCCESS"),
        ("failed", ALICE, "JOB_DEAD", "FAILURE"),
        ("checklist", ALICE, "DOCUMENT_CREATED", "SUCCESS"),
    )
    for index, (key, actor, action, outcome) in enumerate(rows):
        insert_row(
            conn,
            "audit_events",
            {
                "id": entity("audit", str(index)),
                "tenant_id": TENANT_A,
                "document_id": entity("doc", key),
                "actor_user_id": actor,
                "request_id": f"rehearsal-req-{index:04d}",
                "action": action,
                "outcome": outcome,
                "occurred_at": BASE_TIME + timedelta(seconds=index),
            },
        )


def assert_post_stage1_values(db: Db) -> None:
    """The values that only the 0009..0011 columns and tables can hold are present, so that
    the data loss of a downgrade below them is a real loss, not an empty column."""
    assert scalar(db, "SELECT count(*) FROM documents WHERE purge_state = 'PURGE_REQUESTED'") == 1
    assert scalar(db, "SELECT count(*) FROM documents WHERE legal_hold") == 1
    assert (
        scalar(
            db,
            "SELECT count(*) FROM documents WHERE valid_from = %s AND valid_to = %s",
            (date(2026, 1, 1), date(2026, 12, 31)),
        )
        == 1
    )
    assert scalar(db, "SELECT count(*) FROM document_relations WHERE relation_type = 'AMENDS'") == 1


def set_post_stage1_data(db: Db) -> None:
    """Values only the 0009..0011 columns and tables can hold. None changes a searchable chunk.

    The purge request sits on the FAILED version's document, which search never returns, so the
    results must stay identical. The legal hold is stored only (no read effect, ADR-014 0011).
    """
    fee, plan, variance, failed = (entity("doc", k) for k in ("fee", "plan", "variance", "failed"))
    with psycopg.connect(db.migrator_dsn, connect_timeout=10) as conn:
        conn.execute(
            "UPDATE documents SET valid_from = %s, valid_to = %s WHERE id = %s",
            (date(2026, 1, 1), date(2026, 12, 31), fee),
        )
        conn.execute(
            "INSERT INTO document_relations (tenant_id, source_document_id, target_document_id, "
            "relation_type, effective_date, created_by) VALUES (%s, %s, %s, 'AMENDS', %s, %s)",
            (TENANT_A, plan, fee, date(2026, 3, 1), ALICE),
        )
        conn.execute("UPDATE documents SET legal_hold = true WHERE id = %s", (variance,))
        conn.execute(
            "UPDATE documents SET purge_state = 'PURGE_REQUESTED' WHERE id = %s", (failed,)
        )
        conn.commit()


# --------------------------------------------------------------------------------------------
# BEFORE: raw SQL that repeats the Stage 1 predicates (no application code)
# --------------------------------------------------------------------------------------------

# Stage 1 scope (scope.py _constrain at f05e781): published version scope, READY generation,
# ACTIVE document, owner or TENANT or same-tenant admin, optional ACTIVE collection that the
# identity owns or administers. The purge gate does not exist at 0004, so it is absent.
_ELIGIBLE = """
FROM chunks c
JOIN index_generations g
  ON g.tenant_id = c.tenant_id AND g.document_id = c.document_id
 AND g.document_version_id = c.document_version_id AND g.id = c.index_generation_id
JOIN document_versions v
  ON v.tenant_id = c.tenant_id AND v.document_id = c.document_id
 AND v.id = c.document_version_id AND v.active_index_generation_id = c.index_generation_id
JOIN documents d ON d.tenant_id = c.tenant_id AND d.id = c.document_id
WHERE c.tenant_id = %(tenant)s
  AND (d.owner_user_id = %(user)s OR d.visibility = 'TENANT' OR %(admin)s)
  AND d.lifecycle_status = 'ACTIVE'
  AND g.status = 'READY'
  AND d.search_version_id = v.id
  AND (NOT %(use_collections)s OR EXISTS (
        SELECT 1
        FROM collection_documents cd
        JOIN collections col ON col.tenant_id = cd.tenant_id AND col.id = cd.collection_id
        WHERE cd.tenant_id = d.tenant_id AND cd.document_id = d.id
          AND cd.collection_id = ANY(%(collections)s::uuid[])
          AND col.lifecycle_status = 'ACTIVE'
          AND (col.owner_user_id = %(user)s OR %(admin)s)))
"""

_ELIGIBLE_CTE = (
    "WITH eligible AS (SELECT c.id AS chunk_id, c.tenant_id, c.document_id, "
    "c.index_generation_id AS gen_id, c.ordinal, c.language_config, c.search_vector, "
    "c.identifier_vector, d.title, v.original_filename, g.embedding_profile_id " + _ELIGIBLE + ")"
)

# Stage 1 keyword_candidates_stmt: the lexical branch (own-config FTS or identifier_vector), the
# exact flag (document title, filename or reference equal to the normalized query, or identifier
# phrase), the ts_rank_cd score, and the anchor branch (first chunk of a generation that has no
# lexical hit). Ordered exact DESC, score DESC, chunk_id ASC, LIMIT after the scope.
_LEXICAL_MATCH = """(
  ({a}.language_config = 'english'
   AND {a}.search_vector @@ websearch_to_tsquery('english', %(q)s))
  OR ({a}.language_config = 'spanish'
   AND {a}.search_vector @@ websearch_to_tsquery('spanish', %(q)s))
  OR ({a}.language_config = 'simple'
   AND {a}.search_vector @@ websearch_to_tsquery('simple', %(q)s))
  OR {a}.identifier_vector @@ websearch_to_tsquery('simple', %(q)s))"""

_DOC_EXACT = """(lower(btrim(e.title)) = %(term)s
  OR lower(btrim(e.original_filename)) = %(term)s
  OR EXISTS (SELECT 1 FROM document_references r
             WHERE r.tenant_id = e.tenant_id AND r.document_id = e.document_id
               AND lower(btrim(r.ref_id)) = %(term)s))"""

_KEYWORD_SQL = (
    _ELIGIBLE_CTE
    + """,
lexical AS (
  SELECT e.chunk_id,
         CASE WHEN ((%(term)s <> '' AND """
    + _DOC_EXACT
    + """) OR (%(id_like)s AND e.identifier_vector @@ phraseto_tsquery('simple', %(q)s)))
              THEN 1 ELSE 0 END AS exact,
         GREATEST(
           CAST(CASE e.language_config
             WHEN 'english' THEN ts_rank_cd(e.search_vector, websearch_to_tsquery('english', %(q)s))
             WHEN 'spanish' THEN ts_rank_cd(e.search_vector, websearch_to_tsquery('spanish', %(q)s))
             WHEN 'simple' THEN ts_rank_cd(e.search_vector, websearch_to_tsquery('simple', %(q)s))
             ELSE 0.0 END AS float8),
           CAST(ts_rank_cd(e.identifier_vector, websearch_to_tsquery('simple', %(q)s)) AS float8)
         ) AS score
  FROM eligible e
  WHERE """
    + _LEXICAL_MATCH.format(a="e")
    + """
),
anchor AS (
  SELECT e.chunk_id, 1 AS exact, CAST(0.0 AS float8) AS score
  FROM eligible e
  WHERE %(term)s <> '' AND """
    + _DOC_EXACT
    + """
    AND e.ordinal = (SELECT min(p.ordinal) FROM chunks p
                     WHERE p.tenant_id = e.tenant_id AND p.index_generation_id = e.gen_id)
    AND NOT EXISTS (SELECT 1 FROM chunks lp
                    WHERE lp.tenant_id = e.tenant_id AND lp.index_generation_id = e.gen_id
                      AND """
    + _LEXICAL_MATCH.format(a="lp")
    + """)
)
SELECT chunk_id, exact, score
FROM (SELECT chunk_id, exact, score FROM lexical
      UNION ALL SELECT chunk_id, exact, score FROM anchor) candidates
ORDER BY exact DESC, score DESC, chunk_id ASC
LIMIT %(limit)s
"""
)

# Stage 1 vector_candidates_stmt: exact cosine distance under the tenant's active profile, for
# generations built under that profile; ordered distance ASC, chunk_id ASC; LIMIT after the scope.
_SEMANTIC_SQL = (
    _ELIGIBLE_CTE
    + """
SELECT e.chunk_id, CAST(ce.embedding <=> CAST(%(qvec)s AS vector) AS float8) AS distance
FROM eligible e
JOIN chunk_embeddings ce
  ON ce.tenant_id = e.tenant_id AND ce.chunk_id = e.chunk_id
 AND ce.embedding_profile_id = %(profile)s
WHERE e.embedding_profile_id = %(profile)s
ORDER BY distance ASC, e.chunk_id ASC
LIMIT %(limit)s
"""
)

_SEARCHABLE_SQL = _ELIGIBLE_CTE + "SELECT chunk_id FROM eligible ORDER BY chunk_id"


def _params(who: Who, query: Query | None = None) -> dict[str, Any]:
    use_collections = bool(query is not None and query.collection)
    params: dict[str, Any] = {
        "tenant": who.tenant,
        "user": who.user,
        "admin": who.admin,
        "use_collections": use_collections,
        "collections": [entity("col", "c_alice")] if use_collections else [],
    }
    if query is not None:
        params.update(
            {
                "q": query.text,
                "term": " ".join(unicodedata.normalize("NFC", query.text).split()).lower(),
                "id_like": query.identifier_like,
                "limit": CANDIDATE_LIMIT,
            }
        )
    return params


def stage1_searchable(conn: psycopg.Connection[Any], who: Who) -> list[uuid.UUID]:
    return [row[0] for row in conn.execute(_SEARCHABLE_SQL, _params(who)).fetchall()]


def stage1_results(
    conn: psycopg.Connection[Any], who: Who, query: Query
) -> list[tuple[uuid.UUID, float]]:
    if query.mode == "keyword":
        rows = conn.execute(_KEYWORD_SQL, _params(who, query)).fetchall()
        return [(row[0], float(row[2])) for row in rows]
    profile = conn.execute(
        "SELECT id FROM embedding_profiles WHERE tenant_id = %s AND active", (who.tenant,)
    ).fetchone()
    assert profile is not None, f"tenant {who.tenant} has no active profile"
    params = _params(who, query)
    params.update({"profile": profile[0], "qvec": vector_literal(unit_vector(query.text))})
    rows = conn.execute(_SEMANTIC_SQL, params).fetchall()
    return [(row[0], 1.0 - float(row[1])) for row in rows]


@dataclass
class Measure:
    """Searchable chunk ids and ranked candidates per identity and query, plus AFTER checks."""

    searchable: dict[str, list[uuid.UUID]]
    results: dict[tuple[str, str], list[tuple[uuid.UUID, float]]]
    currency_problems: list[str]


def measure_before(db: Db) -> Measure:
    searchable: dict[str, list[uuid.UUID]] = {}
    results: dict[tuple[str, str], list[tuple[uuid.UUID, float]]] = {}
    with connect(db.runtime_dsn) as conn:
        for who in WHO:
            searchable[who.label] = sorted(stage1_searchable(conn, who))
            for query in QUERIES:
                if query.only and who.label not in query.only:
                    continue
                results[(who.label, query.qid)] = stage1_results(conn, who, query)
    return Measure(searchable, results, [])


# --------------------------------------------------------------------------------------------
# AFTER: the current application (SearchService, scope, currency block)
# --------------------------------------------------------------------------------------------


def app_command(who: Who, query: Query | None = None) -> SearchCommand:
    collection_ids = (entity("col", "c_alice"),) if query is not None and query.collection else None
    if query is None:
        mode, text = "keyword", "rehearsal"
    else:
        mode, text = query.mode, query.text
    return SearchCommand(
        query=text,
        mode=mode,  # type: ignore[arg-type]
        filters=SearchFilters(
            collection_ids=collection_ids,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=(),
        ),
        version_scope="published",
        limit=CANDIDATE_LIMIT,
    )


def currency_problems(who: Who, query: Query, cited: list[CitedChunk]) -> list[str]:
    """Every hit carries a currency block for its published version; ranks are contiguous."""
    found: list[str] = []
    for hit in cited:
        if hit.currency is None:
            found.append(f"{who.label}/{query.qid}: {hit.chunk_id} has no currency block")
        elif not hit.currency.is_latest_version or (
            hit.currency.current_version_number != hit.version_number
        ):
            found.append(f"{who.label}/{query.qid}: {hit.chunk_id} is not the latest version")
    if [hit.rank for hit in cited] != list(range(1, len(cited) + 1)):
        found.append(f"{who.label}/{query.qid}: ranks are not contiguous")
    return found


def measure_after(db: Db) -> Measure:
    engine = create_engine(db.runtime_url)
    try:
        sessions = build_sessionmaker(engine)
        service = SearchService(sessions, embedder=RehearsalEmbedder(), audit_hash_key=None)
        searchable: dict[str, list[uuid.UUID]] = {}
        results: dict[tuple[str, str], list[tuple[uuid.UUID, float]]] = {}
        problems: list[str] = []
        for who in WHO:
            identity = who.identity()
            with search_read_transaction(sessions) as session:
                scope = resolve_scope(session, identity, app_command(who), "published")
                ids = session.scalars(eligible_chunks_stmt(scope).with_only_columns(ChunkRow.id))
                searchable[who.label] = sorted(ids.all())
            for query in QUERIES:
                if query.only and who.label not in query.only:
                    continue
                cited = service.search_cited(identity, app_command(who, query))
                results[(who.label, query.qid)] = [(c.chunk_id, c.score) for c in cited]
                problems.extend(currency_problems(who, query, cited))
        return Measure(searchable, results, problems)
    finally:
        engine.dispose()


# --------------------------------------------------------------------------------------------
# Structural digests (row content and schema)
# --------------------------------------------------------------------------------------------


def table_names(dsn: str) -> list[str]:
    rows = fetch(
        dsn,
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
        "AND table_name <> 'alembic_version' ORDER BY table_name",
    )
    return [row[0] for row in rows]


def stage1_columns(dsn: str) -> dict[str, list[str]]:
    """Every table with the columns it has at 0004, in ordinal order."""
    result: dict[str, list[str]] = {}
    for table in table_names(dsn):
        rows = fetch(
            dsn,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
            (table,),
        )
        result[table] = [row[0] for row in rows]
    return result


def digest(
    conn: psycopg.Connection[Any],
    table: str,
    columns: Sequence[str] | None = None,
    where: sql.Composable | None = None,
) -> tuple[int, str]:
    """(row count, SHA-256 of the sorted JSON rows) over the given columns, all when None."""
    selected = (
        sql.SQL(", ").join(sql.Identifier(name) for name in columns)
        if columns is not None
        else sql.SQL("*")
    )
    statement = sql.SQL(
        "SELECT count(*), coalesce(encode(sha256(convert_to(string_agg(j, chr(10) ORDER BY j), "
        "'UTF8')), 'hex'), '') FROM (SELECT row_to_json(x)::text AS j "
        "FROM (SELECT {cols} FROM {tbl} {where}) x) s"
    ).format(
        cols=selected,
        tbl=sql.Identifier(table),
        where=where if where is not None else sql.SQL(""),
    )
    row = conn.execute(statement).fetchone()
    assert row is not None
    return int(row[0]), str(row[1])


# Search writes SEARCH_EXECUTED audit rows. They are excluded so that a comparison made after a
# search still describes the rows the migration could have touched.
SEARCH_AUDIT_EXCLUDED = sql.SQL("WHERE action <> 'SEARCH_EXECUTED'")


def stage1_digests(dsn: str, columns: dict[str, list[str]]) -> dict[str, tuple[int, str]]:
    with connect(dsn) as conn:
        return {
            table: digest(
                conn,
                table,
                cols,
                SEARCH_AUDIT_EXCLUDED if table == "audit_events" else None,
            )
            for table, cols in columns.items()
        }


def state_of(dsn: str) -> dict[str, Any]:
    """Everything a refused migration must leave alone: version, schema, constraints, triggers,
    extensions, text search configurations and the full content of every table."""
    with connect(dsn) as conn:
        return {
            "versions": [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")],
            "columns": conn.execute(
                "SELECT table_name, column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_schema = 'public' "
                "ORDER BY table_name, column_name"
            ).fetchall(),
            "constraints": conn.execute(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE connamespace = 'public'::regnamespace ORDER BY conname"
            ).fetchall(),
            "triggers": conn.execute(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal ORDER BY tgname"
            ).fetchall(),
            "configs": conn.execute(
                "SELECT cfgname FROM pg_ts_config WHERE cfgname LIKE 'dkms%' ORDER BY cfgname"
            ).fetchall(),
            "extensions": conn.execute(
                "SELECT extname FROM pg_extension ORDER BY extname"
            ).fetchall(),
            "tables": {name: digest(conn, name) for name in table_names(dsn)},
        }


def key_map(dsn: str) -> dict[uuid.UUID, Key]:
    """Chunk id -> (document key, version number, ordinal) for every chunk in the database."""
    rows = fetch(
        dsn,
        "SELECT c.id, c.document_id, v.version_number, c.ordinal "
        "FROM chunks c JOIN document_versions v ON v.id = c.document_version_id",
    )
    return {row[0]: (DOC_KEY_BY_ID[row[1]], int(row[2]), int(row[3])) for row in rows}


def keyed(
    ranked: list[tuple[uuid.UUID, float]], keys: dict[uuid.UUID, Key]
) -> list[tuple[Key, float]]:
    return [(keys[chunk_id], score) for chunk_id, score in ranked]


def non_refreshed_chunk_rows(dsn: str) -> list[str]:
    """Full chunk rows of every document outside the refresh subset, as JSON, in id order."""
    subset = [entity("doc", key) for key in sorted(REFRESH_SUBSET_KEYS)]
    rows = fetch(
        dsn,
        "SELECT to_jsonb(c)::text FROM chunks c WHERE c.document_id <> ALL(%s) ORDER BY c.id",
        (subset,),
    )
    return [row[0] for row in rows]


# --------------------------------------------------------------------------------------------
# Comparison helpers
# --------------------------------------------------------------------------------------------


def assert_same(expected: Measure, actual: Measure, label: str) -> None:
    assert actual.currency_problems == [], f"{label}: currency block: {actual.currency_problems}"
    assert actual.searchable == expected.searchable, f"{label}: searchable chunk sets differ"
    assert set(actual.results) == set(expected.results), f"{label}: query set differs"
    for case, ranked in expected.results.items():
        assert actual.results[case] == ranked, f"{label}: results differ for {case}"


def evidence(measure: Measure, keys: dict[uuid.UUID, Key], prefix: str) -> None:
    """Printed counts and top-k keys for the evidence record (run with -s)."""
    for who, ids in measure.searchable.items():
        print(f"{prefix} searchable {who}: {len(ids)} chunks")
    for (who, qid), ranked in sorted(measure.results.items()):
        if who != ALICE:
            continue
        top = [f"{k[0]} v{k[1]}#{k[2]}" for k, _ in keyed(ranked[:TOP_K], keys)]
        print(f"{prefix} {qid} alice total={len(ranked)} top{TOP_K}={top}")


# --------------------------------------------------------------------------------------------
# REFRESH_LEXICAL on a subset (real backfill service, real claim, real handler)
# --------------------------------------------------------------------------------------------


def run_refresh_subset(db: Db, s3: ObjectStore) -> dict[str, Any]:
    settings = Settings(_env_file=None, environment="test")
    engine = create_engine(db.runtime_url)
    try:
        sessions = build_sessionmaker(engine)
        uow = UnitOfWork(sessions)
        queue = JobQueue(uow)
        store = RecordingStore(s3)
        handler = RefreshLexicalHandler(
            RefreshLexicalService(uow, queue, settings, cast(Any, store)),
            queue,
            publication=PublicationService(uow),
            pause=NoPause(),
        )
        report = RefreshBackfillService(sessions, settings, limit=2, tenant_id=TENANT_A).enqueue(
            apply=True
        )
        runs = 0
        for _ in range(10):
            scheduler = Scheduler(
                queue,
                KindDispatchHandler({JobKind.REFRESH_LEXICAL: handler}),
                worker_id="w-s11-017a",
                lease_seconds=300,
                heartbeat_seconds=60.0,
                stop=threading.Event(),
                poll_seconds=0.01,
                supervise_tick_seconds=0.01,
            )
            if not scheduler.run_once():
                break
            runs += 1
        return {
            "report": report,
            "store_calls": list(store.calls),
            "runs": runs,
            "settings": settings,
        }
    finally:
        engine.dispose()


def compare_after_refresh(
    before: Measure,
    after: Measure,
    keys_before: dict[uuid.UUID, Key],
    keys_after: dict[uuid.UUID, Key],
) -> dict[tuple[str, str], list[Key]]:
    """Keyed comparison after REFRESH_LEXICAL. Refreshed chunks have new ids and the same keys.

    Asserts: the searchable keys are unchanged; semantic results keep their key order and score;
    every keyword and identifier hit of the BEFORE run is still returned (superset); the hits of
    non-refreshed documents keep their order and score. Returns the keys each query gained.
    """
    for who, ids in before.searchable.items():
        before_keys = sorted(keys_before[c] for c in ids)
        after_keys = sorted(keys_after[c] for c in after.searchable[who])
        assert after_keys == before_keys, f"{who}: searchable keys differ after refresh"
    gains: dict[tuple[str, str], list[Key]] = {}
    for case, ranked in before.results.items():
        expected = keyed(ranked, keys_before)
        actual = keyed(after.results[case], keys_after)
        if case[1].startswith("sem"):
            assert actual == expected, f"semantic order or score changed for {case}"
            continue
        missing = {k for k, _ in expected} - {k for k, _ in actual}
        assert not missing, f"keyword superset violated for {case}: {sorted(missing)}"
        assert [h for h in actual if h[0][0] not in REFRESH_SUBSET_KEYS] == [
            h for h in expected if h[0][0] not in REFRESH_SUBSET_KEYS
        ], f"non-refreshed hits changed for {case}"
        gained = {k for k, _ in actual} - {k for k, _ in expected}
        if gained:
            gains[case] = sorted(gained)
    return gains


# --------------------------------------------------------------------------------------------
# The rehearsal
# --------------------------------------------------------------------------------------------


def test_copy_without_refresh_round_trip_to_stage1_and_back(
    stage1_template: Db, admin_dsn: str, runtime_base_dsn: str, s3_store: ObjectStore
) -> None:
    """Copy A (no REFRESH_LEXICAL job): upgrade, compare, downgrade to 0004, compare, upgrade."""
    with copy_of(stage1_template, admin_dsn, runtime_base_dsn, s3_store) as db:
        columns = stage1_columns(db.migrator_dsn)
        digests_before = stage1_digests(db.migrator_dsn, columns)
        before = measure_before(db)
        evidence(before, key_map(db.migrator_dsn), "BEFORE copy-A")

        upgrade(db, HEAD)
        assert versions_of(db) == [HEAD]
        assert stage1_digests(db.migrator_dsn, columns) == digests_before, (
            "upgrade to head changed a row value that existed at 0004"
        )
        assert scalar(db, "SELECT count(*) FROM documents WHERE visibility = 'TENANT'") == 1
        assert (
            scalar(db, "SELECT count(*) FROM documents WHERE visibility = 'PRIVATE'")
            == len(DOCS) - 1
        )
        assert scalar(db, "SELECT count(*) FROM documents WHERE purge_state IS NOT NULL") == 0
        assert scalar(db, "SELECT count(*) FROM documents WHERE valid_from IS NOT NULL") == 0
        assert scalar(db, "SELECT count(*) FROM documents WHERE legal_hold") == 0
        assert scalar(
            db, "SELECT count(*) FROM generation_embedding_status WHERE state = 'COMPLETE'"
        ) == scalar(db, "SELECT count(*) FROM index_generations WHERE status = 'READY'")
        assert (
            scalar(
                db,
                "SELECT count(*) FROM upload_operations "
                "WHERE expires_at = created_at + interval '48 hours'",
            )
            == 2
        )
        after = measure_after(db)
        assert_same(before, after, "copy A after upgrade")
        print("AFTER copy-A upgrade: searchable sets and every ranked list identical to BEFORE")

        set_post_stage1_data(db)
        assert_post_stage1_values(db)
        assert_same(before, measure_after(db), "copy A after post-0004 data")
        print("POST-0004 DATA set (validity, relation, legal hold, purge on a non-searchable doc)")

        result = downgrade(db, STAGE1_HEAD)
        assert result.returncode == 0, result.stderr[-3000:]
        assert versions_of(db) == [STAGE1_HEAD]
        assert stage1_digests(db.migrator_dsn, columns) == digests_before, (
            "downgrade to 0004 changed a row value that existed at 0004"
        )
        for column in PURGE_COLUMNS:
            assert not has_column(db, "documents", column), column
        assert not has_column(db, "index_generations", "lexical_fingerprint")
        assert not has_table(db, "document_relations")
        assert not has_table(db, "generation_embedding_status")
        assert not has_table(db, "chunk_identifiers")
        assert not has_column(db, "chunks", "search_vector_simple")
        assert not has_column(db, "upload_operations", "key_epoch")
        assert not has_column(db, "upload_operations", "expires_at")
        check_constraint = scalar(
            db,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
            ("ck_processing_jobs_kind",),
        )
        assert "REFRESH_LEXICAL" not in check_constraint
        visibility_check = scalar(
            db,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
            ("ck_collections_visibility",),
        )
        assert visibility_check == "CHECK ((visibility = 'PRIVATE'::text))"
        extensions = {row[0] for row in fetch(db.migrator_dsn, "SELECT extname FROM pg_extension")}
        assert {"unaccent", "pg_trgm"} <= extensions
        print("DOWNGRADE copy-A to 0004: exit 0; 0005-0011 columns, tables and checks removed")
        print("DOWNGRADE copy-A to 0004: stage-1 row digests unchanged; extensions kept")

        assert_same(before, measure_before(db), "copy A at 0004 (raw Stage 1 SQL)")
        print("BEFORE again at 0004 (raw Stage 1 SQL): identical to the first BEFORE")

        upgrade(db, HEAD)
        assert_same(before, measure_after(db), "copy A after re-upgrade")
        assert scalar(db, "SELECT count(*) FROM document_relations") == 0
        assert scalar(db, "SELECT count(*) FROM documents WHERE valid_from IS NOT NULL") == 0
        print("UPGRADE copy-A again: identical; relations and validity start empty")


def test_copy_with_refresh_refusals_and_partial_downgrade(
    stage1_template: Db, admin_dsn: str, runtime_base_dsn: str, s3_store: ObjectStore
) -> None:
    """Copy B (REFRESH_LEXICAL subset): 0008 cannot be downgraded while a refresh job exists."""
    with copy_of(stage1_template, admin_dsn, runtime_base_dsn, s3_store) as db:
        before = measure_before(db)
        upgrade(db, HEAD)
        assert_same(before, measure_after(db), "copy B after upgrade")
        keys_before = key_map(db.migrator_dsn)
        rows_before = non_refreshed_chunk_rows(db.migrator_dsn)

        for key in ready_object_keys(db.migrator_dsn):
            s3_store.stat(key)  # every extraction artifact is present before the refresh
        refreshed = run_refresh_subset(db, s3_store)
        report = refreshed["report"]
        assert report.enqueued == 2, report
        assert Counter(refreshed["store_calls"]) == Counter({"open_stream": 2, "put_stream": 2}), (
            refreshed["store_calls"]
        )
        jobs = fetch(
            db.migrator_dsn,
            "SELECT d.title, j.status, j.last_error_code, j.last_error_detail "
            "FROM processing_jobs j JOIN documents d ON d.id = j.document_id "
            "WHERE j.kind = 'REFRESH_LEXICAL' ORDER BY d.title",
        )
        assert [row[1] for row in jobs] == ["SUCCEEDED", "SUCCEEDED"], jobs
        refreshed_keys = {
            DOC_KEY_BY_ID[row[0]]
            for row in fetch(
                db.migrator_dsn,
                "SELECT document_id FROM processing_jobs WHERE kind = 'REFRESH_LEXICAL'",
            )
        }
        assert refreshed_keys == REFRESH_SUBSET_KEYS
        fingerprint = compute_lexical_fingerprint(refreshed["settings"])
        new_generations = fetch(
            db.migrator_dsn,
            "SELECT count(*) FROM index_generations g JOIN document_versions v "
            "ON v.active_index_generation_id = g.id WHERE g.status = 'READY' "
            "AND g.lexical_fingerprint = %s AND g.document_id = ANY(%s)",
            (fingerprint, [entity("doc", k) for k in sorted(REFRESH_SUBSET_KEYS)]),
        )
        assert new_generations == [(2,)], new_generations
        identifier_rows = scalar(
            db,
            "SELECT count(*) FROM chunk_identifiers ci JOIN chunks c ON c.id = ci.chunk_id "
            "JOIN index_generations g ON g.id = c.index_generation_id "
            "WHERE g.lexical_fingerprint = %s",
            (fingerprint,),
        )
        assert identifier_rows > 0, "the refreshed generations have no chunk_identifiers rows"
        print(
            f"REFRESH subset: {report.enqueued} jobs enqueued, {refreshed['runs']} runs, "
            f"object store calls {len(refreshed['store_calls'])}, "
            f"chunk_identifiers rows for the new generations {identifier_rows}"
        )

        after_refresh = measure_after(db)
        gains = compare_after_refresh(before, after_refresh, keys_before, key_map(db.migrator_dsn))
        expected_gains = {
            ("alice", "es-07"): GAIN_KEYS,
            ("ops", "es-07"): GAIN_KEYS,
        }
        assert gains == expected_gains, gains
        for case, gained in sorted(gains.items()):
            print(f"GAIN after refresh {case}: {gained}")
        assert non_refreshed_chunk_rows(db.migrator_dsn) == rows_before
        print("NON-REFRESHED documents: chunk rows identical to before the refresh")

        set_post_stage1_data(db)
        assert_post_stage1_values(db)
        assert (
            scalar(
                db, "SELECT count(*) FROM index_generations WHERE lexical_fingerprint IS NOT NULL"
            )
            == 2
        )
        state_before_refusal = state_of(db.migrator_dsn)
        refused = downgrade(db, STAGE1_HEAD)
        assert refused.returncode != 0, "downgrade to 0004 must be refused"
        assert REFUSAL_TEXT in refused.stderr, refused.stderr[-3000:]
        assert state_of(db.migrator_dsn) == state_before_refusal, (
            "refused downgrade to 0004 changed the database"
        )
        print("REFUSED downgrade to 0004: message found; nothing changed (refusal is atomic)")

        content_before = content_digests(db.migrator_dsn, CONTENT_TABLES_BELOW_0009)
        partial = downgrade(db, REVISION_0008)
        assert partial.returncode == 0, partial.stderr[-3000:]
        assert versions_of(db) == [REVISION_0008]
        for column in PURGE_COLUMNS:
            assert not has_column(db, "documents", column), column
        assert not has_column(db, "index_generations", "lexical_fingerprint")
        assert not has_table(db, "document_relations")
        assert has_table(db, "chunk_identifiers")
        print("DOWNGRADE to 0008: exit 0; purge, validity, relations, fingerprints removed")
        assert content_digests(db.migrator_dsn, CONTENT_TABLES_BELOW_0009) == content_before, (
            "the 0011..0009 downgrade changed chunk-level rows"
        )
        # The application needs the 0011 columns (purge gate). Below 0011 it fails; the
        # operator must stop the API and worker first (runbook). The schema-level result is
        # checked with the raw Stage 1 scope SQL instead.
        with pytest.raises(ProgrammingError):
            measure_after(db)
        print("APPLICATION at 0008: fails with UndefinedColumn (needs 0011); not run")
        assert measure_raw_searchable(db) == after_refresh.searchable, (
            "searchable sets changed by the downgrade to 0008"
        )
        print("AT 0008: searchable sets by raw Stage 1 scope SQL identical to after the refresh")

        state_at_0008 = state_of(db.migrator_dsn)
        refused_again = downgrade(db, REVISION_0007)
        assert refused_again.returncode != 0
        assert REFUSAL_TEXT in refused_again.stderr, refused_again.stderr[-3000:]
        assert state_of(db.migrator_dsn) == state_at_0008, "refused 0008 downgrade changed data"
        print("REFUSED downgrade 0008 to 0007: message found; nothing changed")

        upgrade(db, HEAD)
        assert_same_after_refresh(db, after_refresh)
        assert (
            scalar(
                db, "SELECT count(*) FROM index_generations WHERE lexical_fingerprint IS NOT NULL"
            )
            == 0
        )
        assert scalar(db, "SELECT count(*) FROM document_relations") == 0
        assert scalar(db, "SELECT count(*) FROM documents WHERE valid_from IS NOT NULL") == 0
        assert scalar(db, "SELECT count(*) FROM documents WHERE legal_hold") == 0
        print("UPGRADE copy-B again: fingerprints NULL; relations and validity empty")


CONTENT_TABLES_BELOW_0009 = ("chunks", "chunk_embeddings", "chunk_identifiers", "extractions")


def content_digests(dsn: str, tables: Sequence[str]) -> dict[str, tuple[int, str]]:
    """Full-row digests of tables that the 0011..0009 downgrade must not touch."""
    with connect(dsn) as conn:
        return {table: digest(conn, table) for table in tables}


def measure_raw_searchable(db: Db) -> dict[str, list[uuid.UUID]]:
    """Searchable chunk ids per identity by the raw Stage 1 scope SQL (no application code)."""
    with connect(db.runtime_dsn) as conn:
        return {who.label: sorted(stage1_searchable(conn, who)) for who in WHO}


def assert_same_after_refresh(db: Db, after_refresh: Measure) -> None:
    """The results after the refresh stay identical through a downgrade to 0008 and back."""
    measured = measure_after(db)
    assert measured.searchable == after_refresh.searchable
    assert measured.results == after_refresh.results
    assert measured.currency_problems == []
