"""S11-015b: currency derivation (pure), the wire DTO and the SQL shape of the currency join.

No database. The integration module ``tests/integration/test_currency_s11_015b.py`` proves the same
states on real PostgreSQL. This module pins the pure mapping for every index status, the omission
rules, the DTO shape, and that the join adds no predicate to the authorized scope.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from dkms.adapters.db.currency import (
    LABEL_CURRENT_INDEX_STATUS,
    LABEL_CURRENT_VERSION_ID,
    LABEL_CURRENT_VERSION_NUMBER,
    LABEL_LEGALLY_SUPERSEDED,
    LABEL_VALID_FROM,
    LABEL_VALID_TO,
    add_currency,
    currency_from_mapping,
    join_current_version,
    legally_superseded_exists,
)
from dkms.adapters.db.models import DocumentRow
from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope, hydrate_chunks_stmt
from dkms.api.schemas.currency import CurrencyView
from dkms.domain.currency import (
    CurrencyBlock,
    NewerVersionStatus,
    ValidityStatus,
    count_stale,
    derive_currency,
    document_currency,
    newer_version_status,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.indexing import VersionIndexStatus

pytestmark = pytest.mark.security  # the SQL checks below are part of the authorization surface

TENANT = "tenant-one"
V1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
V2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
# S11-015e: the as_of every block below is judged on (inside the 2024-03-01..2030-12-31 window).
AS_OF = date(2026, 6, 15)
UNKNOWN = ValidityStatus.UNKNOWN
IN_FORCE = ValidityStatus.IN_FORCE

# Every VersionIndexStatus member has an explicit expectation. A new member fails the first test
# below until someone decides how it reads to a client.
EXPECTED_NEWER: dict[VersionIndexStatus, NewerVersionStatus | None] = {
    VersionIndexStatus.STORED: NewerVersionStatus.QUEUED,
    VersionIndexStatus.QUEUED: NewerVersionStatus.QUEUED,
    VersionIndexStatus.PROCESSING: NewerVersionStatus.PROCESSING,
    VersionIndexStatus.READY: None,
    VersionIndexStatus.RETRY_WAIT: NewerVersionStatus.RETRY_WAIT,
    VersionIndexStatus.FAILED: NewerVersionStatus.FAILED,
    VersionIndexStatus.SUPERSEDED: None,
}


def test_every_index_status_has_an_explicit_expectation() -> None:
    assert set(EXPECTED_NEWER) == set(VersionIndexStatus)


@pytest.mark.parametrize("status", list(VersionIndexStatus))
def test_newer_version_status_maps_every_index_status(status: VersionIndexStatus) -> None:
    assert newer_version_status(status.value) is EXPECTED_NEWER[status]


@pytest.mark.parametrize("raw", [None, "", "ready", "UNKNOWN", "DONE"])
def test_missing_or_unknown_status_maps_to_nothing(raw: str | None) -> None:
    assert newer_version_status(raw) is None


def test_newer_status_values_are_exactly_the_four_design_states() -> None:
    assert {member.value for member in NewerVersionStatus} == {
        "QUEUED",
        "PROCESSING",
        "RETRY_WAIT",
        "FAILED",
    }


def test_an_unmapped_status_is_omitted_and_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        block = derive_currency(
            version_id=V1,
            current_version_id=V2,
            current_version_number=2,
            current_index_status="SUPERSEDED",
            valid_from=None,
            valid_to=None,
            as_of=AS_OF,
        )
    assert block.newer_version_status is None
    assert caplog.records == []


# ---------------------------------------------------------------------------------------------
# derive_currency and document_currency
# ---------------------------------------------------------------------------------------------


def test_the_current_version_is_latest_and_never_reports_a_newer_status() -> None:
    block = derive_currency(
        version_id=V2,
        current_version_id=V2,
        current_version_number=2,
        current_index_status="FAILED",
        valid_from=None,
        valid_to=None,
        as_of=AS_OF,
    )
    assert block == CurrencyBlock(
        is_latest_version=True,
        current_version_number=2,
        newer_version_status=None,
        valid_from=None,
        valid_to=None,
        validity_status=UNKNOWN,
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("STORED", NewerVersionStatus.QUEUED),
        ("QUEUED", NewerVersionStatus.QUEUED),
        ("PROCESSING", NewerVersionStatus.PROCESSING),
        ("READY", None),
        ("RETRY_WAIT", NewerVersionStatus.RETRY_WAIT),
        ("FAILED", NewerVersionStatus.FAILED),
    ],
)
def test_an_older_version_reports_the_state_of_the_current_revision(
    status: str, expected: NewerVersionStatus
) -> None:
    block = derive_currency(
        version_id=V1,
        current_version_id=V2,
        current_version_number=2,
        current_index_status=status,
        valid_from=date(2024, 3, 1),
        valid_to=date(2030, 12, 31),
        as_of=AS_OF,
    )
    assert block == CurrencyBlock(
        is_latest_version=False,
        current_version_number=2,
        newer_version_status=expected,
        valid_from=date(2024, 3, 1),
        valid_to=date(2030, 12, 31),
        validity_status=IN_FORCE,
    )


def test_no_current_pointer_means_no_latest_version_and_no_newer_status() -> None:
    block = derive_currency(
        version_id=V1,
        current_version_id=None,
        current_version_number=None,
        current_index_status=None,
        valid_from=None,
        valid_to=None,
        as_of=AS_OF,
    )
    assert block == CurrencyBlock(False, None, None, None, None, UNKNOWN)


def test_an_older_version_without_a_current_status_has_no_newer_status() -> None:
    block = derive_currency(
        version_id=V1,
        current_version_id=V2,
        current_version_number=2,
        current_index_status=None,
        valid_from=None,
        valid_to=None,
        as_of=AS_OF,
    )
    assert block.is_latest_version is False
    assert block.newer_version_status is None


def test_document_currency_describes_the_current_version() -> None:
    assert document_currency(
        current_version_id=V2,
        current_version_number=2,
        valid_from=date(2024, 3, 1),
        valid_to=None,
        as_of=AS_OF,
    ) == CurrencyBlock(True, 2, None, date(2024, 3, 1), None, IN_FORCE)
    assert document_currency(
        current_version_id=None,
        current_version_number=None,
        valid_from=None,
        valid_to=None,
        as_of=AS_OF,
    ) == CurrencyBlock(False, None, None, None, None, UNKNOWN)


def test_stale_count_counts_non_latest_blocks_only() -> None:
    latest = CurrencyBlock(True, 2, None, None, None, UNKNOWN)
    stale = CurrencyBlock(False, 2, NewerVersionStatus.QUEUED, None, None, UNKNOWN)
    assert count_stale([latest, stale, stale]) == 2
    assert count_stale([latest]) == 0
    assert count_stale([]) == 0


def test_stale_count_adds_legally_superseded_results_and_counts_each_once() -> None:
    latest = CurrencyBlock(True, 2, None, None, None, UNKNOWN)
    superseded_latest = CurrencyBlock(True, 2, None, None, None, UNKNOWN, legally_superseded=True)
    stale = CurrencyBlock(False, 2, NewerVersionStatus.QUEUED, None, None, UNKNOWN)
    stale_and_superseded = CurrencyBlock(
        False, 1, None, None, None, UNKNOWN, legally_superseded=True
    )
    assert count_stale([latest, superseded_latest]) == 1
    assert count_stale([stale, stale_and_superseded]) == 2
    assert count_stale([latest, superseded_latest, stale, stale_and_superseded]) == 3


# ---------------------------------------------------------------------------------------------
# Row mapping (labels defined in adapters/db/currency.py)
# ---------------------------------------------------------------------------------------------


def test_currency_from_mapping_reads_the_labelled_columns() -> None:
    row: dict[str, Any] = {
        LABEL_CURRENT_VERSION_ID: V2,
        LABEL_CURRENT_VERSION_NUMBER: 2,
        LABEL_CURRENT_INDEX_STATUS: "PROCESSING",
        LABEL_VALID_FROM: date(2024, 3, 1),
        LABEL_VALID_TO: None,
        LABEL_LEGALLY_SUPERSEDED: True,
    }
    assert currency_from_mapping(V1, row, as_of=AS_OF) == CurrencyBlock(  # type: ignore[arg-type]
        is_latest_version=False,
        current_version_number=2,
        newer_version_status=NewerVersionStatus.PROCESSING,
        valid_from=date(2024, 3, 1),
        valid_to=None,
        validity_status=IN_FORCE,
        legally_superseded=True,
    )


# ---------------------------------------------------------------------------------------------
# Wire DTO
# ---------------------------------------------------------------------------------------------


def test_latest_block_serializes_without_a_newer_status_key() -> None:
    view = CurrencyView.from_domain(CurrencyBlock(True, 2, None, None, None, UNKNOWN))
    assert view.model_dump(mode="json") == {
        "is_latest_version": True,
        "current_version_number": 2,
        "valid_from": None,
        "valid_to": None,
        "validity_status": "UNKNOWN",
    }


def test_non_latest_block_names_the_status_and_dates_are_iso_strings() -> None:
    view = CurrencyView.from_domain(
        CurrencyBlock(
            False, 3, NewerVersionStatus.RETRY_WAIT, date(2024, 3, 1), date(2030, 12, 31), IN_FORCE
        )
    )
    assert view.model_dump(mode="json") == {
        "is_latest_version": False,
        "current_version_number": 3,
        "newer_version_status": "RETRY_WAIT",
        "valid_from": "2024-03-01",
        "valid_to": "2030-12-31",
        "validity_status": "IN_FORCE",
    }


def test_legally_superseded_is_omitted_when_false_and_present_when_true() -> None:
    """S11-015d: false is never sent (a hidden superseder looks like none); true is sent."""
    latest = CurrencyView.from_domain(CurrencyBlock(True, 1, None, None, None, UNKNOWN))
    assert "legally_superseded" not in latest.model_dump(mode="json")
    superseded = CurrencyView.from_domain(
        CurrencyBlock(True, 1, None, None, None, UNKNOWN, legally_superseded=True)
    )
    assert superseded.model_dump(mode="json") == {
        "is_latest_version": True,
        "current_version_number": 1,
        "valid_from": None,
        "valid_to": None,
        "validity_status": "UNKNOWN",
        "legally_superseded": True,
    }


def test_validity_status_is_required_and_must_be_one_of_the_four_values() -> None:
    """S11-015e: validity_status is always on the wire: required, never null, one of four values."""
    base: dict[str, Any] = {
        "is_latest_version": True,
        "current_version_number": 1,
        "valid_from": None,
        "valid_to": None,
    }
    with pytest.raises(PydanticValidationError):
        CurrencyView.model_validate(base)
    assert {member.value for member in ValidityStatus} == {
        "IN_FORCE",
        "NOT_YET_IN_FORCE",
        "EXPIRED",
        "UNKNOWN",
    }
    for member in ValidityStatus:
        view = CurrencyView.model_validate({**base, "validity_status": member.value})
        assert view.model_dump(mode="json")["validity_status"] == member.value
    with pytest.raises(PydanticValidationError):
        CurrencyView.model_validate({**base, "validity_status": "MAYBE"})
    with pytest.raises(PydanticValidationError):
        CurrencyView.model_validate({**base, "validity_status": None})


# ---------------------------------------------------------------------------------------------
# SQL shape (no database): the join is outer, keyed on the composite pointer, and adds no predicate
# ---------------------------------------------------------------------------------------------


def _identity() -> IdentityContext:
    return IdentityContext(tenant_id=TENANT, user_id="alice", roles=frozenset(), request_id="r-1")


def _scope() -> SearchScope:
    return SearchScope(
        identity=_identity(),
        collection_ids=None,
        document_types=(),
        reference=None,
        version_scope="published",
        version_ids=(),
        _resolved=RESOLVED,
    )


def _compile(stmt: Any) -> str:
    compiled = stmt.compile(
        dialect=postgresql.psycopg.dialect(), compile_kwargs={"literal_binds": False}
    )
    return str(compiled)


def test_the_search_join_is_a_left_outer_join_on_the_composite_pointer() -> None:
    sql = _compile(add_currency(hydrate_chunks_stmt(_scope(), [uuid.uuid4()]), _identity()))
    assert (
        "LEFT OUTER JOIN document_versions AS current_version ON "
        "current_version.tenant_id = documents.tenant_id AND "
        "current_version.document_id = documents.id AND "
        "current_version.id = documents.current_version_id"
    ) in sql
    assert "current_version.version_number AS currency_current_version_number" in sql
    assert "current_version.index_status AS currency_current_index_status" in sql


def test_the_currency_join_adds_no_predicate_to_the_authorized_where_clause() -> None:
    """The WHERE clause object is the same; the EXISTS lives in the SELECT list only (S11-015d).

    The compiled text is not split on the first WHERE: the legally_superseded subquery in the
    SELECT list has its own WHERE, which comes before the outer one.
    """
    ids = [uuid.uuid4()]
    identity = _identity()
    base = hydrate_chunks_stmt(_scope(), ids)
    joined = add_currency(hydrate_chunks_stmt(_scope(), ids), identity)
    assert base.whereclause is not None and joined.whereclause is not None
    assert _compile(base.whereclause) == _compile(joined.whereclause)
    assert "EXISTS" not in _compile(joined.whereclause)
    assert "EXISTS (SELECT document_relations.target_document_id" in _compile(joined)


def test_the_document_read_join_is_outer_and_keyed_on_the_composite_pointer() -> None:
    sql = _compile(join_current_version(select(DocumentRow)))
    assert "LEFT OUTER JOIN document_versions AS current_version ON" in sql
    assert "current_version.id = documents.current_version_id" in sql


def _literal(clause: Any) -> str:
    return str(
        clause.compile(dialect=postgresql.psycopg.dialect(), compile_kwargs={"literal_binds": True})
    )


def test_legally_superseded_exists_is_correlated_and_uses_the_read_predicate() -> None:
    """S11-015d: one correlated EXISTS. The source is the alias, read by the predicate."""
    sql = _literal(select(DocumentRow.id, legally_superseded_exists(_identity())))
    assert (
        "JOIN documents AS superseding_document ON "
        "superseding_document.tenant_id = document_relations.tenant_id AND "
        "superseding_document.id = document_relations.source_document_id"
    ) in sql
    # Correlated to the enclosing documents row by (tenant_id, id); no second documents FROM.
    assert (
        "document_relations.tenant_id = documents.tenant_id AND "
        "document_relations.target_document_id = documents.id"
    ) in sql
    assert "FROM documents AS" not in sql
    # Only the two superseding types: AMENDS and RELATED never set the flag.
    assert "document_relations.relation_type IN ('SUPERSEDES', 'REPEALS')" in sql
    assert "AMENDS" not in sql and "RELATED" not in sql
    # The source is readable exactly as a document is: the same predicate, on the alias. S11-016b:
    # the purge gate is part of it, so a purged source never supersedes its target.
    assert (
        "superseding_document.tenant_id = 'tenant-one' AND "
        "superseding_document.purge_state IS NULL AND "
        "(superseding_document.owner_user_id = 'alice' OR "
        "superseding_document.visibility = 'TENANT')"
    ) in sql
