"""MVP-015 pure helpers: ETag formatting and parsing, merged context validation (no DB)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from dkms.api.errors import ErrorCode, ProblemError
from dkms.api.schemas.collections import CollectionListQuery, CollectionPatch
from dkms.api.v1.collections import format_etag, parse_if_match
from dkms.application.collection_service import merged_context
from dkms.domain import ValidationError
from dkms.domain.collections import PatchCollectionCommand


def test_format_etag_is_a_strong_quoted_revision() -> None:
    assert format_etag(1) == '"1"'
    assert format_etag(42) == '"42"'
    for bad in (0, -1, 2**63):
        with pytest.raises(ValueError):
            format_etag(bad)


@pytest.mark.parametrize(
    ("value", "expected"),
    [('"1"', 1), ('  "7"  ', 7), ('"9223372036854775807"', 2**63 - 1)],
)
def test_parse_if_match_accepts_one_strong_revision(value: str, expected: int) -> None:
    assert parse_if_match(value) == expected


def test_parse_if_match_missing_is_428() -> None:
    with pytest.raises(ProblemError) as info:
        parse_if_match(None)
    assert info.value.code is ErrorCode.PRECONDITION_REQUIRED
    assert info.value.status == 428


@pytest.mark.parametrize(
    "value",
    [
        'W/"1"',
        "*",
        "1",
        '"1',
        '1"',
        '"1", "2"',
        '""',
        '"0"',
        '"-1"',
        '"01x"',
        '"abc"',
        "",
        '"9223372036854775808"',
    ],
)
def test_parse_if_match_malformed_is_412(value: str) -> None:
    with pytest.raises(ProblemError) as info:
        parse_if_match(value)
    assert info.value.code is ErrorCode.PRECONDITION_FAILED
    assert info.value.status == 412


def _patch(**values: str | None) -> PatchCollectionCommand:
    return PatchCollectionCommand(changed_fields=frozenset(values), **values)  # type: ignore[arg-type]


def test_merged_context_keeps_stored_values_for_omitted_fields() -> None:
    current = ("PROCESS", "P1", "GEO")
    assert merged_context(current, _patch(name=None, description="d")) == current


def test_merged_context_accepts_a_complete_replacement() -> None:
    current = ("PROCESS", "P1", None)
    merged = merged_context(current, _patch(context_id="P2", context_system="GEO"))
    assert merged == ("PROCESS", "P2", "GEO")


def test_merged_context_rejects_type_cleared_while_id_stays() -> None:
    with pytest.raises(ValidationError):
        merged_context(("PROCESS", "P1", None), _patch(context_type=None))


def test_merged_context_rejects_id_without_stored_type() -> None:
    with pytest.raises(ValidationError):
        merged_context((None, None, None), _patch(context_id="P1"))


def test_merged_context_rejects_system_without_a_pair() -> None:
    with pytest.raises(ValidationError):
        merged_context((None, None, None), _patch(context_system="GEO"))


def test_merged_context_clearing_the_whole_triple_is_valid() -> None:
    merged = merged_context(
        ("PROCESS", "P1", "GEO"),
        _patch(context_type=None, context_id=None, context_system=None),
    )
    assert merged == (None, None, None)


def test_patch_model_tracks_explicit_null_versus_omitted() -> None:
    omitted = CollectionPatch.model_validate({"description": "x"}).to_domain()
    assert omitted.changed_fields == frozenset({"description"})
    cleared = CollectionPatch.model_validate({"description": None}).to_domain()
    assert cleared.changed_fields == frozenset({"description"})
    assert cleared.description is None


def test_patch_name_cannot_be_null() -> None:
    with pytest.raises(PydanticValidationError):
        CollectionPatch.model_validate({"name": None})


def test_list_query_context_system_requires_the_pair() -> None:
    CollectionListQuery.model_validate(
        {"context_type": "PROCESS", "context_id": "P1", "context_system": "GEO"}
    )
    with pytest.raises(PydanticValidationError):
        CollectionListQuery.model_validate({"context_system": "GEO"})
    with pytest.raises(PydanticValidationError):
        CollectionListQuery.model_validate({"context_type": "PROCESS"})


def test_create_maps_context_rule_violation_to_422_before_any_database_work() -> None:
    """Validation runs before a session is opened, so no database is needed here."""
    from typing import cast

    from sqlalchemy.orm import Session, sessionmaker

    from dkms.application.collection_service import CollectionError, CollectionService
    from dkms.domain.collections import CreateCollectionCommand
    from dkms.domain.identity import IdentityContext

    service = CollectionService(cast(sessionmaker[Session], None))
    identity = IdentityContext(
        tenant_id="tenant-a", user_id="user-alice", roles=frozenset(), request_id="req-1"
    )
    system_only = CreateCollectionCommand(
        name="Permits",
        description=None,
        context_type=None,
        context_id=None,
        context_system="GEO",
    )
    with pytest.raises(CollectionError) as info:
        service.create(identity, system_only)
    assert info.value.status == 422
    assert info.value.code == "VALIDATION_ERROR"
