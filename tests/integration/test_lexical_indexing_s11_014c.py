"""S11-014c: the lexical write path on real PostgreSQL as the dkms_runtime role (design 5.2, 7.6).

Each test indexes a small document through the real staging and publication helpers
(``tests/integration/helpers_indexing.py``). Checked here: the three tsvectors built with their
configurations, the identifier rows (PERMIT_CASE, BOE_ID, TITLE and DOCUMENT_REF on the ordinal-0
chunk only), the enabled-kinds setting, and the fence (a stale claim writes no identifier rows).

Fakes: the 1024-dim deterministic embedder and the word tokenizer, as in the other indexing tests.
They prove relational contracts only, not retrieval quality.
"""

from __future__ import annotations

import uuid
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

import dkms.application.indexing_service as indexing_service_module
import factories
from dkms.adapters.db.repositories.indexing import IndexingRepository
from dkms.application.job_queue import LeaseLost
from dkms.config import Settings
from dkms.domain.identifiers import EXTRACTION_KINDS
from dkms.ports.object_store import ObjectStore
from integration.helpers_indexing import Env, Staged, db_engine  # noqa: F401

pytestmark = pytest.mark.integration

PERMIT = "GP-2026-0142"
BOE = "BOE-A-2015-10565"
TITLE = "Permiso GP-2026-0142 de edificación"
REFS = ("GP-2026-0142", "EXP-77/2025")
BODY = (
    "# Permiso de edificación\n\n"
    f"El expediente {PERMIT} se rige por la norma {BOE}. "
    "La edificación en zona urbana requiere licencia municipal.\n\n"
    + "\n\n".join(
        f"## Sección {i}\n\n"
        + ("La edificación requiere licencia municipal y expediente vigente. " * 40)
        for i in range(1, 7)
    )
)
CHUNK_IDENTIFIER_COUNT_SQL = (
    "SELECT count(*) FROM chunk_identifiers i JOIN chunks c "
    "ON c.tenant_id = i.tenant_id AND c.id = i.chunk_id WHERE c.index_generation_id = :g"
)


@pytest.fixture
def env(db_engine: Engine, s3_store: ObjectStore) -> Env:  # noqa: F811
    return Env(db_engine, s3_store)


def _index_and_publish(env: Env) -> Staged:
    doc = env.new_document(title=TITLE)
    with env.engine.begin() as conn:
        for ref_id in REFS:
            conn.execute(
                text(
                    "INSERT INTO document_references (tenant_id, document_id, ref_type, ref_id) "
                    "VALUES (:t, :d, 'PERMIT_CASE', :r)"
                ),
                {"t": doc.tenant, "d": doc.document_id, "r": ref_id},
            )
    version = env.add_version(doc, data=BODY.encode("utf-8"))
    staged = env.stage_version(doc, version)
    env.publish(staged)
    return staged


def _gen(staged: Staged) -> uuid.UUID:
    return staged.receipt.generation_id


def _identifier_rows(env: Env, staged: Staged) -> list[tuple[Any, ...]]:
    return env.rows(
        "SELECT c.ordinal, i.identifier_kind, i.identifier_raw, i.identifier_norm "
        "FROM chunk_identifiers i JOIN chunks c "
        "  ON c.tenant_id = i.tenant_id AND c.id = i.chunk_id "
        "WHERE c.index_generation_id = :g ORDER BY c.ordinal, i.identifier_kind, i.identifier_norm",
        {"g": _gen(staged)},
    )


# -- the runtime role can use the dkms configurations -------------------------------------------


def test_runtime_role_builds_and_matches_with_every_dkms_configuration(env: Env) -> None:
    assert env.scalar("SELECT current_user") == "dkms_runtime"
    for config in ("dkms_es", "dkms_en", "dkms_simple"):
        matched = env.scalar(
            "SELECT to_tsquery(CAST(:c AS regconfig), 'edificacion') @@ "
            "to_tsvector(CAST(:c AS regconfig), 'edificación')",
            {"c": config},
        )
        assert matched is True, config


# -- the three vectors ------------------------------------------------------------------------


def test_every_chunk_gets_the_three_vectors_with_their_configurations(env: Env) -> None:
    staged = _index_and_publish(env)
    g = _gen(staged)
    total = env.scalar("SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": g})
    assert total >= 2
    assert (
        env.scalar(
            "SELECT count(*) FROM chunks WHERE index_generation_id = :g "
            "AND search_vector_simple IS NULL",
            {"g": g},
        )
        == 0
    )
    # search_vector is built with dkms_es for language es; the other two vectors are fixed.
    matching = env.scalar(
        "SELECT count(*) FROM chunks WHERE index_generation_id = :g "
        "AND language_config = 'spanish' "
        "AND search_vector = to_tsvector(CAST('dkms_es' AS regconfig), content) "
        "AND search_vector_simple = to_tsvector(CAST('dkms_simple' AS regconfig), content) "
        "AND identifier_vector = to_tsvector('simple', content)",
        {"g": g},
    )
    assert matching == total


def test_unaccented_query_matches_accented_text_through_dkms_es_in_sql(env: Env) -> None:
    staged = _index_and_publish(env)
    g = _gen(staged)
    hits = env.scalar(
        "SELECT count(*) FROM chunks WHERE index_generation_id = :g "
        "AND search_vector @@ to_tsquery(CAST('dkms_es' AS regconfig), 'edificacion')",
        {"g": g},
    )
    assert hits >= 2  # every section repeats the word
    simple_hits = env.scalar(
        "SELECT count(*) FROM chunks WHERE index_generation_id = :g "
        "AND search_vector_simple @@ to_tsquery(CAST('dkms_simple' AS regconfig), 'edificacion')",
        {"g": g},
    )
    assert simple_hits == hits


def test_language_config_column_keeps_its_check_values(env: Env) -> None:
    staged = _index_and_publish(env)
    values = env.rows(
        "SELECT DISTINCT language_config FROM chunks WHERE index_generation_id = :g",
        {"g": _gen(staged)},
    )
    assert values == [("spanish",)]


def test_identifier_vector_still_indexes_the_raw_text_unchanged(env: Env) -> None:
    staged = _index_and_publish(env)
    assert (
        env.scalar(
            "SELECT count(*) FROM chunks WHERE index_generation_id = :g "
            "AND identifier_vector @@ to_tsquery('simple', 'gp')",
            {"g": _gen(staged)},
        )
        >= 1
    )


# -- identifier rows ------------------------------------------------------------------------------


def test_permit_and_boe_identifiers_carry_the_shared_norms(env: Env) -> None:
    staged = _index_and_publish(env)
    rows = _identifier_rows(env, staged)
    permit = [row for row in rows if row[1] == "PERMIT_CASE"]
    assert [(row[2], row[3]) for row in permit] == [(PERMIT, "GP20260142")]
    boe = [row for row in rows if row[1] == "BOE_ID"]
    assert [(row[2], row[3]) for row in boe] == [(BOE, "BOEA201510565")]
    # Both come from the first paragraph, which is the ordinal-0 chunk.
    assert permit[0][0] == 0
    assert boe[0][0] == 0


def test_title_and_references_are_attached_once_to_the_ordinal_zero_chunk(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One staging batch per chunk: the ordinal-0 chunk is then alone in the first batch, and every
    # later batch must add no title or reference rows.
    monkeypatch.setattr(indexing_service_module, "STAGE_BATCH_SIZE", 1)
    staged = _index_and_publish(env)
    chunk_count = env.scalar(
        "SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": _gen(staged)}
    )
    assert chunk_count >= 3  # the fixture body spans several batches
    rows = _identifier_rows(env, staged)
    title = [row for row in rows if row[1] == "TITLE"]
    assert [(row[0], row[3]) for row in title] == [(0, "PERMISOGP20260142DEEDIFICACION")]
    refs = sorted(row for row in rows if row[1] == "DOCUMENT_REF")
    assert [(row[0], row[2], row[3]) for row in refs] == [
        (0, "EXP-77/2025", "EXP772025"),
        (0, "GP-2026-0142", "GP20260142"),
    ]
    assert all(row[0] == 0 for row in rows if row[1] in ("TITLE", "DOCUMENT_REF"))


def test_enabled_kinds_setting_limits_pattern_rows_but_not_title_and_refs(env: Env) -> None:
    env.settings = Settings(_env_file=None, environment="test", identifier_patterns="BOE_ID")
    staged = _index_and_publish(env)
    kinds = {row[1] for row in _identifier_rows(env, staged)}
    assert kinds == {"BOE_ID", "TITLE", "DOCUMENT_REF"}


# -- fence: a stale claim writes no identifier rows ------------------------------------------------


@pytest.mark.parametrize("mode", ["expired", "reclaimed"])
def test_a_stale_claim_cannot_insert_identifier_rows(env: Env, mode: str) -> None:
    doc = env.new_document(title=TITLE)
    version = env.add_version(doc, data=BODY.encode("utf-8"))
    staged = env.stage_version(doc, version)
    g = _gen(staged)
    before_chunks = env.scalar(
        "SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": g}
    )
    before_ids = env.scalar(CHUNK_IDENTIFIER_COUNT_SQL, {"g": g})
    assert before_ids > 0

    env.expire_lease(staged.job_id)
    if mode == "reclaimed":
        fresh = env.queue.claim("w-2", lease_seconds=300)
        assert fresh is not None and fresh.job_id == staged.job_id
        assert fresh.claim_generation == staged.lease.claim_generation + 1

    stale_chunk = factories.make_indexed_chunk(
        "Texto nuevo con GP-2026-9999 y BOE-A-2015-10565.", ordinal=500, chunk_id=uuid4()
    )
    with pytest.raises(LeaseLost):
        with env.uow.transaction() as session:
            IndexingRepository(session).insert_chunks_batch(
                staged.lease,
                generation_id=g,
                extraction_id=staged.receipt.extraction_id,
                document_id=doc.document_id,
                version_id=version,
                language="es",
                chunks=[stale_chunk],
                identifier_kinds=EXTRACTION_KINDS,
                document_title="Permiso",
                reference_ids=("NUEVA-1",),
            )

    assert (
        env.scalar("SELECT count(*) FROM chunks WHERE index_generation_id = :g", {"g": g})
        == before_chunks
    )
    assert env.scalar(CHUNK_IDENTIFIER_COUNT_SQL, {"g": g}) == before_ids
    assert (
        env.scalar(
            "SELECT count(*) FROM chunk_identifiers WHERE tenant_id = :t "
            "AND identifier_norm IN ('GP20269999', 'NUEVA1')",
            {"t": doc.tenant},
        )
        == 0
    )
