"""S11-015e: validity_status, the request as_of, the tenant "today" and filters.valid_on.

No database. These are the pure rules, the config validation, the request DTO rules, the SQL
shape of the valid_on filter term and the HTTP wiring of as_of (through fakes). The integration
module ``tests/integration/test_validity_status_s11_015e.py`` proves the statuses, the filter in
all three branches and the routes on real PostgreSQL.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.dialects import postgresql

from dkms.adapters.db.scope import _RESOLVED as RESOLVED
from dkms.adapters.db.scope import SearchScope, eligible_chunks_stmt, valid_on_predicate
from dkms.api.schemas.search import SearchRequest
from dkms.api.services import ServiceContainer
from dkms.application.tenant_calendar import TenantCalendar
from dkms.config import Settings
from dkms.domain import ValidationError
from dkms.domain.currency import (
    ValidityStatus,
    check_as_of_pair,
    derive_currency,
    effective_as_of,
    parse_tenant_timezone,
    tenant_today,
    validity_status,
)
from dkms.domain.identity import IdentityContext
from dkms.domain.search import SearchCommand, SearchFilters, validate_search_command
from dkms.main import create_app

pytestmark = pytest.mark.security  # the SQL shape checks below belong to the authorization surface

IN_FORCE = ValidityStatus.IN_FORCE
NOT_YET = ValidityStatus.NOT_YET_IN_FORCE
EXPIRED = ValidityStatus.EXPIRED
UNKNOWN = ValidityStatus.UNKNOWN
D = date(2026, 6, 15)
ONE_DAY = timedelta(days=1)


# ---------------------------------------------------------------------------------------------
# validity_status: the matrix, the boundaries and a reference grid
# ---------------------------------------------------------------------------------------------


def test_the_status_vocabulary_is_exactly_the_four_design_values() -> None:
    assert {member.value for member in ValidityStatus} == {
        "IN_FORCE",
        "NOT_YET_IN_FORCE",
        "EXPIRED",
        "UNKNOWN",
    }


@pytest.mark.parametrize(
    ("as_of", "valid_from", "valid_to", "expected"),
    [
        # Both dates absent: UNKNOWN, whatever the day.
        (D, None, None, UNKNOWN),
        # valid_from only.
        (D - ONE_DAY, D, None, NOT_YET),
        (D, D, None, IN_FORCE),  # boundary: as_of == valid_from is in force
        (D + ONE_DAY, D, None, IN_FORCE),
        # valid_to only: inclusive end.
        (D, None, D, IN_FORCE),  # boundary: as_of == valid_to is in force
        (D - ONE_DAY, None, D, IN_FORCE),
        (D + ONE_DAY, None, D, EXPIRED),
        # Both dates.
        (D - ONE_DAY, D, D + ONE_DAY, NOT_YET),
        (D, D, D + ONE_DAY, IN_FORCE),
        (D + ONE_DAY, D, D + ONE_DAY, IN_FORCE),  # boundary: as_of == valid_to
        (D + 2 * ONE_DAY, D, D + ONE_DAY, EXPIRED),
        # A single-day instrument (valid_from == valid_to).
        (D - ONE_DAY, D, D, NOT_YET),
        (D, D, D, IN_FORCE),
        (D + ONE_DAY, D, D, EXPIRED),
    ],
)
def test_status_matrix_with_boundaries(
    as_of: date, valid_from: date | None, valid_to: date | None, expected: ValidityStatus
) -> None:
    assert validity_status(as_of, valid_from, valid_to) is expected


def test_the_status_matches_a_reference_model_over_a_date_grid() -> None:
    """A grid of (as_of, from, to) over 10 days, with each bound also absent (None).

    The reference is written as the design sentence, not as the implementation: both absent is
    UNKNOWN, before the start is NOT_YET, after the inclusive end is EXPIRED, else IN_FORCE.
    """
    start = date(2026, 1, 1)
    days = [start + timedelta(days=offset) for offset in range(10)]
    bounds: list[date | None] = [None, *days]
    checked = 0
    for as_of in days:
        for valid_from in bounds:
            for valid_to in bounds:
                if valid_from is None and valid_to is None:
                    want = UNKNOWN
                elif valid_from is not None and as_of < valid_from:
                    want = NOT_YET
                elif valid_to is not None and as_of > valid_to:
                    want = EXPIRED
                else:
                    want = IN_FORCE
                assert validity_status(as_of, valid_from, valid_to) is want, (
                    as_of,
                    valid_from,
                    valid_to,
                )
                checked += 1
    assert checked == 10 * 11 * 11


def test_derive_currency_judges_the_document_dates_on_as_of() -> None:
    version = uuid.UUID("11111111-1111-4111-8111-111111111111")
    block = derive_currency(
        version_id=version,
        current_version_id=version,
        current_version_number=1,
        current_index_status="READY",
        valid_from=date(2024, 3, 1),
        valid_to=date(2030, 12, 31),
        as_of=D,
    )
    assert block.validity_status is IN_FORCE
    later = derive_currency(
        version_id=version,
        current_version_id=version,
        current_version_number=1,
        current_index_status="READY",
        valid_from=date(2024, 3, 1),
        valid_to=date(2030, 12, 31),
        as_of=date(2031, 1, 1),
    )
    assert later.validity_status is EXPIRED


# ---------------------------------------------------------------------------------------------
# Tenant time zone: parsing, "today" and the injectable clock
# ---------------------------------------------------------------------------------------------


def test_utc_needs_no_tz_database_and_names_are_resolved() -> None:
    assert parse_tenant_timezone("UTC") is UTC
    assert parse_tenant_timezone("America/Mexico_City") == ZoneInfo("America/Mexico_City")
    assert parse_tenant_timezone("Europe/Madrid") == ZoneInfo("Europe/Madrid")


@pytest.mark.parametrize("name", ["Mars/Olympus", "", " UTC", "../etc/passwd", "/etc/localtime"])
def test_unknown_or_malformed_zone_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="IANA time zone"):
        parse_tenant_timezone(name)


def test_today_differs_between_utc_and_mexico_city_around_midnight() -> None:
    # 03:00 UTC on 14 Nov is 21:00 on 13 Nov in Mexico City (UTC-6, no DST since 2022).
    instant = datetime(2026, 11, 14, 3, 0, tzinfo=UTC)
    assert tenant_today(instant, UTC) == date(2026, 11, 14)
    assert tenant_today(instant, ZoneInfo("America/Mexico_City")) == date(2026, 11, 13)


def test_today_differs_between_utc_and_madrid_around_midnight() -> None:
    # 23:30 UTC on 14 Nov is 00:30 on 15 Nov in Madrid (UTC+1 in November).
    instant = datetime(2026, 11, 14, 23, 30, tzinfo=UTC)
    assert tenant_today(instant, UTC) == date(2026, 11, 14)
    assert tenant_today(instant, ZoneInfo("Europe/Madrid")) == date(2026, 11, 15)


def test_a_naive_instant_is_refused_for_today() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        tenant_today(datetime(2026, 11, 14, 3, 0), UTC)


def test_calendar_reads_today_from_the_injected_clock_in_its_zone() -> None:
    instant = datetime(2026, 6, 15, 2, 0, tzinfo=UTC)
    mexico = TenantCalendar(zone=ZoneInfo("America/Mexico_City"), clock=lambda: instant)
    assert mexico.today() == date(2026, 6, 14)
    assert TenantCalendar.utc(clock=lambda: instant).today() == date(2026, 6, 15)


def test_calendar_from_settings_uses_the_configured_zone() -> None:
    settings = _settings(tenant_timezone="Europe/Madrid")
    instant = datetime(2026, 11, 14, 23, 30, tzinfo=UTC)
    calendar = TenantCalendar.from_settings(settings, clock=lambda: instant)
    assert calendar.today() == date(2026, 11, 15)


# ---------------------------------------------------------------------------------------------
# Configuration: DKMS_TENANT_TIMEZONE is validated at startup
# ---------------------------------------------------------------------------------------------


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {"_env_file": None, "environment": "test"}
    base.update(overrides)
    return Settings(**base)


def test_the_default_tenant_timezone_is_utc() -> None:
    assert _settings().tenant_timezone == "UTC"


@pytest.mark.parametrize("name", ["America/Mexico_City", "Europe/Madrid", "UTC"])
def test_a_known_iana_zone_is_accepted(name: str) -> None:
    assert _settings(tenant_timezone=name).tenant_timezone == name


@pytest.mark.parametrize("name", ["Mars/Olympus", "", "Not A Zone", "../etc/passwd"])
def test_an_unknown_zone_fails_startup(name: str) -> None:
    with pytest.raises(PydanticValidationError, match="DKMS_TENANT_TIMEZONE"):
        _settings(tenant_timezone=name)


def test_the_zone_is_checked_in_production_too() -> None:
    with pytest.raises(PydanticValidationError, match="DKMS_TENANT_TIMEZONE"):
        Settings(
            _env_file=None,
            environment="production",
            tenant_timezone="Mars/Olympus",
            audit_hash_key=SecretStr("k" * 32),
        )


# ---------------------------------------------------------------------------------------------
# as_of resolution and the consistency rule
# ---------------------------------------------------------------------------------------------


def test_as_of_is_the_explicit_date_then_valid_on_then_today() -> None:
    today = date(2026, 6, 14)
    assert effective_as_of(D, None, today) == D
    assert effective_as_of(None, D, today) == D
    assert effective_as_of(None, None, today) == today
    assert effective_as_of(D, D, today) == D


def test_as_of_and_valid_on_that_differ_are_refused_with_field_as_of() -> None:
    with pytest.raises(ValidationError) as caught:
        effective_as_of(D, D + ONE_DAY, date(2026, 6, 14))
    assert caught.value.field == "as_of"
    with pytest.raises(ValidationError):
        check_as_of_pair(D, D + ONE_DAY)
    check_as_of_pair(D, None)
    check_as_of_pair(None, D)


def _command(**overrides: Any) -> SearchCommand:
    filters = SearchFilters(
        collection_ids=None,
        document_types=(),
        reference_type=None,
        reference_id=None,
        version_ids=(),
        valid_on=overrides.pop("valid_on", None),
    )
    values: dict[str, Any] = {
        "query": "requisitos",
        "mode": "keyword",
        "filters": filters,
        "version_scope": "published",
        "limit": 10,
    }
    values.update(overrides)
    return SearchCommand(**values)


def test_the_domain_command_refuses_differing_as_of_and_valid_on() -> None:
    validate_search_command(_command(as_of=D, valid_on=D))
    with pytest.raises(ValidationError) as caught:
        validate_search_command(_command(as_of=D, valid_on=D + ONE_DAY))
    assert caught.value.field == "as_of"


# ---------------------------------------------------------------------------------------------
# Request DTO: strict YYYY-MM-DD, both fields optional, consistency at the schema
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["2026-02-30", "2026-6-1", "20260601", "2026-06-15T00:00:00", 20260615, ""]
)
def test_as_of_and_valid_on_must_be_iso_calendar_dates(value: Any) -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": "q", "as_of": value})
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate({"query": "q", "filters": {"valid_on": value}})


def test_the_request_fields_are_optional_and_reach_the_domain() -> None:
    body = SearchRequest.model_validate({"query": "q"})
    assert body.as_of is None and body.filters.valid_on is None
    command = SearchRequest.model_validate(
        {"query": "q", "as_of": "2026-06-15", "filters": {"valid_on": "2026-06-15"}}
    ).to_domain()
    assert command.as_of == D
    assert command.filters.valid_on == D


def test_the_request_refuses_differing_dates_with_a_validation_error() -> None:
    with pytest.raises(PydanticValidationError):
        SearchRequest.model_validate(
            {"query": "q", "as_of": "2026-06-15", "filters": {"valid_on": "2026-06-16"}}
        )
    SearchRequest.model_validate(
        {"query": "q", "as_of": "2026-06-15", "filters": {"valid_on": "2026-06-15"}}
    )


# ---------------------------------------------------------------------------------------------
# SQL shape of the valid_on term (no database): a filter, never an authorization term
# ---------------------------------------------------------------------------------------------


def _identity() -> IdentityContext:
    return IdentityContext(
        tenant_id="tenant-one", user_id="alice", roles=frozenset(), request_id="r"
    )


def _scope(valid_on: date | None) -> SearchScope:
    return SearchScope(
        identity=_identity(),
        collection_ids=None,
        document_types=(),
        reference=None,
        version_scope="published",
        version_ids=(),
        valid_on=valid_on,
        _resolved=RESOLVED,
    )


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False}))


def test_the_valid_on_term_is_null_safe_and_inclusive() -> None:
    text_value = _sql(valid_on_predicate(D))
    assert "documents.valid_from IS NULL" in text_value
    assert "documents.valid_from <=" in text_value
    assert "documents.valid_to IS NULL" in text_value
    assert "documents.valid_to >=" in text_value


def test_the_valid_on_term_never_reads_an_authorization_column() -> None:
    text_value = _sql(valid_on_predicate(D))
    for column in ("owner_user_id", "visibility", "tenant_id", "lifecycle_status"):
        assert column not in text_value


def test_the_candidate_statement_gains_the_term_only_when_valid_on_is_given() -> None:
    without = _sql(eligible_chunks_stmt(_scope(None)))
    with_term = _sql(eligible_chunks_stmt(_scope(D)))
    assert "documents.valid_from" not in without
    assert "documents.valid_to" not in without
    assert "documents.valid_from" in with_term
    assert "documents.valid_to" in with_term
    # The authorization terms are the same statement either way.
    assert with_term.count("owner_user_id") == without.count("owner_user_id")
    assert with_term.count("visibility") == without.count("visibility")


# ---------------------------------------------------------------------------------------------
# HTTP wiring through fakes: the route resolves and echoes as_of; no database
# ---------------------------------------------------------------------------------------------

HEADERS = {"X-User-Id": "user-alice", "X-Tenant-Id": "tenant-a"}
FIXED_NOW = datetime(2026, 6, 15, 2, 0, tzinfo=UTC)  # 20:00 on 14 Jun in Mexico City


class _FakeSearcher:
    def __init__(self) -> None:
        self.commands: list[SearchCommand] = []

    def search_cited(self, identity: Any, command: SearchCommand) -> list[Any]:
        self.commands.append(command)
        return []

    def record_invalid_request(self, identity: Any, body: Any) -> None:
        return None


class _FakeReads:
    def __init__(self) -> None:
        self.as_of_values: list[Any] = []

    def get_document(self, identity: Any, document_id: uuid.UUID, *, as_of: Any = None) -> None:
        self.as_of_values.append(as_of)
        return None


@pytest.fixture
def mexico_client() -> Iterator[tuple[TestClient, _FakeSearcher, _FakeReads]]:
    searcher = _FakeSearcher()
    reads = _FakeReads()
    settings = _settings(tenant_timezone="America/Mexico_City")
    calendar = TenantCalendar.from_settings(settings, clock=lambda: FIXED_NOW)
    services = ServiceContainer(
        settings,
        search_service=searcher,  # type: ignore[arg-type]
        read_service=reads,  # type: ignore[arg-type]
        tenant_calendar=calendar,
    )
    client = TestClient(create_app(settings, services=services), raise_server_exceptions=False)
    yield client, searcher, reads


def _post(client: TestClient, body: dict[str, Any]) -> Any:
    return client.post("/v1/knowledge/search", json=body, headers=HEADERS)


def test_search_defaults_as_of_to_today_in_the_tenant_zone(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, searcher, _ = mexico_client
    response = _post(client, {"query": "requisitos"})
    assert response.status_code == 200, response.text
    assert response.json()["as_of"] == "2026-06-14"  # not 06-15: the zone is Mexico City
    assert searcher.commands[-1].as_of == date(2026, 6, 14)


def test_an_explicit_as_of_wins_and_is_echoed(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, searcher, _ = mexico_client
    response = _post(client, {"query": "q", "as_of": "2025-01-01"})
    assert response.json()["as_of"] == "2025-01-01"
    assert searcher.commands[-1].as_of == date(2025, 1, 1)


def test_valid_on_alone_sets_the_as_of_and_reaches_the_service(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, searcher, _ = mexico_client
    response = _post(client, {"query": "q", "filters": {"valid_on": "2027-03-01"}})
    assert response.json()["as_of"] == "2027-03-01"
    assert searcher.commands[-1].filters.valid_on == date(2027, 3, 1)
    assert searcher.commands[-1].as_of == date(2027, 3, 1)


def test_differing_as_of_and_valid_on_is_a_422_and_the_service_is_not_called(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, searcher, _ = mexico_client
    response = _post(
        client, {"query": "q", "as_of": "2026-06-15", "filters": {"valid_on": "2026-06-16"}}
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert searcher.commands == []


def test_an_impossible_as_of_date_is_a_422(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, searcher, _ = mexico_client
    response = _post(client, {"query": "q", "as_of": "2026-02-30"})
    assert response.status_code == 422
    assert searcher.commands == []


def test_get_document_validates_as_of_and_passes_it_to_the_service(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, _, reads = mexico_client
    document_id = uuid.uuid4()
    bad = client.get(f"/v1/documents/{document_id}?as_of=2026-02-30", headers=HEADERS)
    assert bad.status_code == 422
    assert reads.as_of_values == []
    client.get(f"/v1/documents/{document_id}?as_of=2025-06-01", headers=HEADERS)
    client.get(f"/v1/documents/{document_id}", headers=HEADERS)
    assert reads.as_of_values == [date(2025, 6, 1), None]


def test_the_list_rejects_an_impossible_valid_on(
    mexico_client: tuple[TestClient, _FakeSearcher, _FakeReads],
) -> None:
    client, _, _ = mexico_client
    response = client.get("/v1/documents?valid_on=2026-02-30", headers=HEADERS)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
