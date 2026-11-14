"""MVP-021a pure rules of the staging repository: language map, vectors, batch caps (no DB).

The batch-cap and language checks run before any SQL, so the repository is built with no session
here: if validation touched the database it would fail loudly.
"""

from __future__ import annotations

import math
import uuid
from typing import Any

import pytest

import factories
from dkms.adapters.db.repositories.indexing import (
    MAX_BATCH_ROWS,
    IndexingRepository,
    language_config_for,
    validate_embedding_vector,
)
from dkms.domain.identifiers import EXTRACTION_KINDS

DIM = 1024


def _unit_vector(dim: int = DIM) -> list[float]:
    value = 1.0 / math.sqrt(dim)
    return [value] * dim


@pytest.mark.parametrize(
    ("language", "expected"),
    [("en", "english"), ("es", "spanish"), ("und", "simple")],
)
def test_language_config_allowlist(language: str, expected: str) -> None:
    assert language_config_for(language) == expected


@pytest.mark.parametrize(
    "bad",
    ["", "EN", "fr", "english", "es'); DROP TABLE chunks; --", None, 1, "en "],
)
def test_language_config_rejects_everything_else(bad: Any) -> None:
    with pytest.raises(ValueError):
        language_config_for(bad)


def test_valid_unit_vector_passes_and_returns_floats() -> None:
    values = validate_embedding_vector(_unit_vector())
    assert len(values) == DIM
    assert all(isinstance(x, float) for x in values)


def test_wrong_dimension_is_rejected() -> None:
    with pytest.raises(ValueError, match="dimensions"):
        validate_embedding_vector([1.0] * (DIM - 1))
    with pytest.raises(ValueError, match="dimensions"):
        validate_embedding_vector([1.0] * (DIM + 1))


def test_nan_and_infinity_are_rejected() -> None:
    nan_vector = _unit_vector()
    nan_vector[3] = math.nan
    with pytest.raises(ValueError, match="non-finite"):
        validate_embedding_vector(nan_vector)
    inf_vector = _unit_vector()
    inf_vector[0] = math.inf
    with pytest.raises(ValueError, match="non-finite"):
        validate_embedding_vector(inf_vector)


def test_zero_vector_is_rejected() -> None:
    with pytest.raises(ValueError, match="unit-normalized"):
        validate_embedding_vector([0.0] * DIM)


def test_non_unit_norm_is_rejected_outside_tolerance() -> None:
    doubled = [2.0 * x for x in _unit_vector()]
    with pytest.raises(ValueError, match="unit-normalized"):
        validate_embedding_vector(doubled)
    slightly_off = [x * 1.01 for x in _unit_vector()]
    with pytest.raises(ValueError, match="unit-normalized"):
        validate_embedding_vector(slightly_off)


def test_norm_within_tolerance_is_accepted() -> None:
    within = [x * (1.0 + 5e-4) for x in _unit_vector()]
    assert len(validate_embedding_vector(within)) == DIM


def test_boolean_entries_are_not_numbers() -> None:
    vector: list[Any] = _unit_vector()
    vector[0] = True
    with pytest.raises(ValueError, match="non-numeric"):
        validate_embedding_vector(vector)


def test_chunk_batch_over_the_cap_is_rejected_before_any_sql() -> None:
    repo = IndexingRepository(None)  # type: ignore[arg-type]
    chunks = [factories.make_indexed_chunk(ordinal=0, chunk_id=uuid.uuid4())] * (MAX_BATCH_ROWS + 1)
    with pytest.raises(ValueError, match="maximum"):
        repo.insert_chunks_batch(
            factories.make_job_lease(),
            generation_id=uuid.uuid4(),
            extraction_id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            version_id=uuid.uuid4(),
            language="en",
            chunks=chunks,
            identifier_kinds=EXTRACTION_KINDS,
            document_title="Permit",
            reference_ids=(),
        )


def test_embedding_batch_over_the_cap_is_rejected_before_any_sql() -> None:
    repo = IndexingRepository(None)  # type: ignore[arg-type]
    rows = [(uuid.uuid4(), _unit_vector(), "a" * 64) for _ in range(MAX_BATCH_ROWS + 1)]
    with pytest.raises(ValueError, match="maximum"):
        repo.insert_embeddings_batch(
            factories.make_job_lease(), embedding_profile_id=uuid.uuid4(), rows=rows
        )


def test_unknown_language_is_rejected_before_any_sql() -> None:
    repo = IndexingRepository(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="language"):
        repo.insert_chunks_batch(
            factories.make_job_lease(),
            generation_id=uuid.uuid4(),
            extraction_id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            version_id=uuid.uuid4(),
            language="fr",
            chunks=[factories.make_indexed_chunk()],
            identifier_kinds=EXTRACTION_KINDS,
            document_title="Permit",
            reference_ids=(),
        )


def test_invalid_embedding_is_rejected_before_any_sql() -> None:
    repo = IndexingRepository(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="dimensions"):
        repo.insert_embeddings_batch(
            factories.make_job_lease(),
            embedding_profile_id=uuid.uuid4(),
            rows=[(uuid.uuid4(), [0.1, 0.2], "a" * 64)],
        )
