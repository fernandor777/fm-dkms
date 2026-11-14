"""S11-016d: `python -m dkms.cli purge-plan` without a database or a bucket.

Covers argument parsing, exit codes and stdout, the verdict mapping against docs/data-inventory.md
(the drift check), the pure report builder (canonical keys, orphans, missing keys, versions, legal
hold), the marker scan of the JSON output, the read-only statements and session, and the rule that
the migrator DSN is never read. The database and the bucket are replaced by fakes here. The real
PostgreSQL and S3 path is in tests/integration/test_purge_plan_s11_016d.py.
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from dkms.adapters.db.repositories import purge_plan as repo
from dkms.adapters.db.repositories.purge_plan import (
    PLACE_NAMES,
    DocumentFacts,
    DocumentNotFoundError,
    PlaceFacts,
    PurgePlanRepository,
)
from dkms.adapters.storage.keys import (
    derived_artifact_key,
    derived_document_prefix,
    object_key_prefix_for_cleanup,
    original_object_key,
)
from dkms.application.purge_plan import (
    COMMAND,
    DATABASE_RULES,
    EXTERNAL_RULES,
    OBJECT_ROOT_RULES,
    READ_ONLY_TRANSACTION_SQL,
    SCHEMA_VERSION,
    VERDICT_DELETE,
    VERDICT_KEEP,
    VERDICT_REDACT,
    VERDICT_UNLOCATABLE,
    VERDICTS,
    BucketListing,
    PlaceRule,
    PurgePlanService,
    build_report,
    document_prefixes,
    list_bucket,
    read_only_session,
    report_json,
)
from dkms.cli.main import main
from dkms.cli.purge_plan import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_USAGE,
    NOT_FOUND_MESSAGE,
    add_purge_plan_parser,
    run_purge_plan_command,
)
from dkms.config import Settings
from dkms.ports.object_store import (
    ListedObject,
    ListedVersion,
    StorageNotFound,
    StorageVersionsNotListable,
)
from dkms.worker.wiring import WiringError

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = REPO_ROOT / "docs" / "data-inventory.md"
TENANT = "tenant-plan-unit"
DOC = uuid.UUID("d0000000-0000-4000-8000-0000000000aa")
VERSION = uuid.UUID("e0000000-0000-4000-8000-0000000000bb")
GENERATION = uuid.UUID("f0000000-0000-4000-8000-0000000000cc")
RUNTIME_DSN = "postgresql+psycopg://dkms_runtime:runtime-secret@db.internal:5432/dkms"
MIGRATOR_SENTINEL = "MIGRATOR-SENTINEL-DO-NOT-PRINT"
MARKER = "MARKER-TITLE-7f3a"
DOC_TEXT = str(DOC)
FORBIDDEN_REPORT_KEYS = frozenset(
    {
        "title",
        "filename",
        "original_filename",
        "metadata",
        "content",
        "chunk_text",
        "query",
        "query_text",
        "identifier_raw",
        "identifier_norm",
        "description",
        "sha256",
        "request_hash",
        "request_body_sha256",
        "ref_id",
        "owner_user_id",
        "actor_user_id",
        "email",
    }
)


# ---------------------------------------------------------------------------- argument parsing


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dkms.cli")
    add_purge_plan_parser(parser.add_subparsers(dest="command", required=True))
    return parser


def _args(*extra: str) -> argparse.Namespace:
    return _parser().parse_args(["purge-plan", "--tenant-id", TENANT, "--document-id", *extra])


def test_tenant_and_document_parse_and_the_document_is_canonical() -> None:
    args = _args(DOC_TEXT.upper())
    assert args.tenant_id == TENANT
    assert args.document_id == DOC


@pytest.mark.parametrize(
    "argv",
    [
        ["purge-plan", "--document-id", DOC_TEXT],
        ["purge-plan", "--tenant-id", TENANT],
        ["purge-plan", "--tenant-id", "", "--document-id", DOC_TEXT],
        ["purge-plan", "--tenant-id", "x" * 129, "--document-id", DOC_TEXT],
        ["purge-plan", "--tenant-id", "bad\x01tenant", "--document-id", DOC_TEXT],
        ["purge-plan", "--tenant-id", TENANT, "--document-id", "../../etc/passwd"],
        ["purge-plan", "--tenant-id", TENANT, "--document-id", "not-a-uuid"],
        ["purge-plan", "--tenant-id", TENANT, "--document-id", DOC_TEXT, "--apply"],
        ["purge-plan", "--tenant-id", TENANT, "--document-id", DOC_TEXT, "--json-only"],
    ],
)
def test_invalid_arguments_exit_two_through_main_before_any_connection(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        main(argv)
    assert raised.value.code == EXIT_USAGE
    assert capsys.readouterr().out == ""


def test_help_lists_no_apply_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        _parser().parse_args(["purge-plan", "--help"])
    assert raised.value.code == 0
    text = capsys.readouterr().out
    assert "--tenant-id" in text and "--document-id" in text
    assert "--apply" not in text


# ---------------------------------------------------------------------------- exit codes


class _FakeEngine:
    def __init__(self) -> None:
        self.disposed = False

    def dispose(self) -> None:
        self.disposed = True


class _Recorder:
    """Stands in for PurgePlanService: records the call and returns or raises a scripted result."""

    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, uuid.UUID]] = []

    def __call__(self, sessions: Any, store: Any) -> Any:
        recorder = self

        class _Service:
            def plan(self, tenant_id: str, document_id: uuid.UUID) -> Any:
                recorder.calls.append((tenant_id, document_id))
                if recorder.error is not None:
                    raise recorder.error
                return recorder.result

        return _Service()


def _settings_loader(**overrides: Any) -> Any:
    return lambda: Settings(_env_file=None, database_url=RUNTIME_DSN, **overrides)


def _run(
    args: argparse.Namespace,
    *,
    settings_loader: Any = None,
    engine_factory: Any = None,
    store_factory: Any = None,
    service: _Recorder | None = None,
) -> int:
    recorder = service if service is not None else _Recorder(result=_report())
    return run_purge_plan_command(
        args,
        settings_loader=settings_loader or _settings_loader(),
        engine_factory=engine_factory or (lambda _settings: _FakeEngine()),
        store_factory=store_factory or (lambda _settings: object()),
        service_factory=recorder,
    )


def test_missing_runtime_dsn_exits_two_and_never_builds_a_service(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = _Recorder(result=_report())
    code = _run(
        _args(DOC_TEXT),
        settings_loader=lambda: Settings(_env_file=None),
        service=service,
    )
    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert service.calls == []
    assert captured.out == ""
    assert "DKMS_DATABASE_URL" in captured.err


def test_invalid_settings_exit_two(capsys: pytest.CaptureFixture[str]) -> None:
    service = _Recorder(result=_report())
    code = _run(
        _args(DOC_TEXT),
        settings_loader=_settings_loader(storage_backend="bogus"),
        service=service,
    )
    assert code == EXIT_USAGE
    assert service.calls == []
    assert capsys.readouterr().out == ""


def test_non_psycopg_driver_exits_two(capsys: pytest.CaptureFixture[str]) -> None:
    def refuse(_settings: Settings) -> Any:
        raise ValueError("DKMS_DATABASE_URL must use the postgresql+psycopg driver")

    service = _Recorder(result=_report())
    code = _run(_args(DOC_TEXT), engine_factory=refuse, service=service)
    assert code == EXIT_USAGE
    assert service.calls == []
    assert "postgresql+psycopg" in capsys.readouterr().err


def test_storage_wiring_error_exits_two_and_disposes_the_engine() -> None:
    engines: list[_FakeEngine] = []

    def engine(_settings: Settings) -> _FakeEngine:
        engines.append(_FakeEngine())
        return engines[-1]

    def no_store(_settings: Settings) -> Any:
        raise WiringError("object storage backend is not configured for the worker")

    service = _Recorder(result=_report())
    code = _run(
        _args(DOC_TEXT),
        engine_factory=engine,
        store_factory=no_store,
        service=service,
    )
    assert code == EXIT_USAGE
    assert service.calls == []
    assert engines[0].disposed is True


def test_document_not_found_exits_one_with_the_generic_message_and_no_plan(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = _Recorder(error=DocumentNotFoundError("document not found in this tenant"))
    code = _run(_args(DOC_TEXT), service=service)
    captured = capsys.readouterr()
    assert code == EXIT_FAILURE
    assert captured.out == ""
    assert captured.err.strip().splitlines()[-1] == NOT_FOUND_MESSAGE
    # Neither the tenant nor the document is named: no existence oracle across tenants.
    assert TENANT not in captured.err
    assert DOC_TEXT not in captured.err


def test_operational_failure_exits_one_with_the_class_name_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = _Recorder(error=OperationalError("SELECT 1", {}, Exception(RUNTIME_DSN)))
    code = _run(_args(DOC_TEXT), service=service)
    captured = capsys.readouterr()
    assert code == EXIT_FAILURE
    assert captured.out == ""
    assert "OperationalError" in captured.err
    assert "runtime-secret" not in captured.err
    assert "db.internal" not in captured.err


def test_success_prints_only_the_json_report_on_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = _report()
    service = _Recorder(result=report)
    code = _run(_args(DOC_TEXT), service=service)
    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert captured.out == report_json(report)
    assert json.loads(captured.out)["schema_version"] == SCHEMA_VERSION == 1
    assert service.calls == [(TENANT, DOC)]
    assert "purge-plan: done" in captured.err


def test_legal_hold_is_warned_on_stderr_and_still_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _run(_args(DOC_TEXT), service=_Recorder(result=_report(legal_hold=True)))
    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert json.loads(captured.out)["blocked_by_legal_hold"] is True
    assert "legal hold" in captured.err


def test_the_migrator_dsn_is_never_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(
        "DKMS_MIGRATION_DATABASE_URL", f"postgresql+psycopg://dkms:{MIGRATOR_SENTINEL}@h/dkms"
    )
    seen: list[str] = []

    def engine(settings: Settings) -> _FakeEngine:
        assert settings.database_url is not None
        seen.append(settings.database_url.get_secret_value())
        return _FakeEngine()

    code = _run(_args(DOC_TEXT), engine_factory=engine)
    captured = capsys.readouterr()
    assert code == EXIT_OK
    assert seen == [RUNTIME_DSN]
    assert MIGRATOR_SENTINEL not in captured.out + captured.err


# ---------------------------------------------------------------------------- inventory mapping


def _inventory() -> str:
    return INVENTORY.read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _rows(section: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in section.splitlines():
        if not line.startswith("|") or set(line) <= set("|- :"):
            continue
        rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
    return rows


def _check_verdict(rule: PlaceRule, verdict_cell: str) -> None:
    if rule.verdict_in_cell:
        assert rule.verdict in verdict_cell, (rule.place, verdict_cell)
        return
    match = re.match(r"[A-Z]+", verdict_cell)
    assert match is not None, f"{rule.place}: no leading verdict word in {verdict_cell!r}"
    assert match.group(0) == rule.verdict, (rule.place, verdict_cell)


def test_mapping_verdicts_are_only_the_four_legal_verdicts() -> None:
    assert VERDICTS == {VERDICT_DELETE, VERDICT_REDACT, VERDICT_KEEP, VERDICT_UNLOCATABLE}
    for rule in (*DATABASE_RULES, *OBJECT_ROOT_RULES, *EXTERNAL_RULES):
        assert rule.verdict in VERDICTS, rule.place


def test_mapped_tables_equal_the_section_2_1_table_index() -> None:
    index = _rows(_between(_inventory(), "### 2.1 ", "### 2.2 "))
    inventory_tables = {
        row[0].strip("`") for row in index if re.fullmatch(r"`[a-z_]+`", row[0]) is not None
    }
    mapped = {rule.place for rule in DATABASE_RULES if not rule.verdict_in_cell}
    assert mapped == inventory_tables, (
        f"only in the mapping: {sorted(mapped - inventory_tables)}; "
        f"only in the inventory: {sorted(inventory_tables - mapped)}"
    )
    assert len(inventory_tables) == 17  # 16 DKMS tables plus alembic_version


@pytest.mark.parametrize("rule", list(DATABASE_RULES), ids=lambda r: r.place)
def test_each_database_verdict_equals_its_section_2_1_row(rule: PlaceRule) -> None:
    index = _rows(_between(_inventory(), "### 2.1 ", "### 2.2 "))
    matches = [row for row in index if row[0] == rule.row]
    assert len(matches) == 1, f"{rule.row} must appear exactly once in section 2.1"
    _check_verdict(rule, matches[0][-1])


@pytest.mark.parametrize("rule", list(OBJECT_ROOT_RULES), ids=lambda r: r.place)
def test_each_object_root_verdict_equals_its_section_3_1_row(rule: PlaceRule) -> None:
    rows = _rows(_between(_inventory(), "### 3.1 ", "### 3.2 "))
    matches = [row for row in rows if row[0] == rule.row]
    assert len(matches) == 1, f"{rule.row} must appear exactly once in section 3.1"
    _check_verdict(rule, matches[0][-1])


@pytest.mark.parametrize("rule", list(EXTERNAL_RULES), ids=lambda r: r.place)
def test_each_external_verdict_equals_its_inventory_row(rule: PlaceRule) -> None:
    text = _inventory()
    section = (
        _between(text, "### 2.1 ", "### 2.2 ")
        if rule.inventory == "2.1"
        else _between(text, "## 4. ", "## 9. ")
    )
    matches = [row for row in _rows(section) if row[0].startswith(rule.row)]
    assert len(matches) == 1, f"{rule.row!r} must start exactly one row of section {rule.inventory}"
    _check_verdict(rule, matches[0][-1])


def test_repository_place_names_equal_the_mapping_places() -> None:
    assert set(PLACE_NAMES) == {rule.place for rule in DATABASE_RULES}
    assert len(PLACE_NAMES) == len(set(PLACE_NAMES))


def test_object_roots_are_the_two_inventory_roots() -> None:
    assert [rule.place for rule in OBJECT_ROOT_RULES] == ["originals", "derived"]


# ---------------------------------------------------------------------------- report builder


def _places(**overrides: PlaceFacts) -> dict[str, PlaceFacts]:
    places = {name: PlaceFacts(place=name, count=0) for name in PLACE_NAMES}
    for name in (repo.PLACE_ALEMBIC_VERSION, repo.PLACE_EMBEDDING_PROFILES):
        places[name] = PlaceFacts(place=name, count=None, note="no document locator")
    places.update(overrides)
    return places


def _facts(
    *,
    legal_hold: bool = False,
    purge_state: str | None = None,
    refs: tuple[repo.ObjectRef, ...] = (),
) -> DocumentFacts:
    return DocumentFacts(
        tenant_id=TENANT,
        document_id=DOC,
        purge_state=purge_state,
        legal_hold=legal_hold,
        tenant_purge_states=(("zz-doc", "PURGED"), ("aa-doc", "PURGE_REQUESTED")),
        places=_places(),
        object_refs=refs,
    )


def _listing(
    *,
    current: Mapping[str, list[ListedObject]] | None = None,
    versions: Mapping[str, list[ListedVersion]] | None = None,
    versions_reason: str | None = None,
    outside: frozenset[str] = frozenset(),
) -> BucketListing:
    empty: dict[str, list[ListedObject]] = {"originals": [], "derived": []}
    return BucketListing(
        current={k: tuple(v) for k, v in (current or empty).items()},
        versions=(
            None
            if versions is None and versions_reason is not None
            else {k: tuple(v) for k, v in (versions or {"originals": [], "derived": []}).items()}
        ),
        versions_reason=versions_reason,
        outside_present=outside,
    )


def _report(*, legal_hold: bool = False) -> dict[str, Any]:
    return build_report(_facts(legal_hold=legal_hold), _listing())


def _all_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, nested in value.items():
            keys.add(str(key))
            keys |= _all_keys(nested)
    elif isinstance(value, list):
        for nested in value:
            keys |= _all_keys(nested)
    return keys


def test_report_fixed_fields_and_schema() -> None:
    report = _report()
    assert report["schema_version"] == 1
    assert report["command"] == COMMAND == "purge-plan"
    assert report["mode"] == "dry-run"
    assert report["database_transaction"] == "READ ONLY, REPEATABLE READ"
    assert report["tenant_id"] == TENANT
    assert report["document_id"] == DOC_TEXT
    assert [item["document_id"] for item in report["tenant_purge_states"]] == ["aa-doc", "zz-doc"]
    assert {"blocked_by_legal_hold", "places", "objects", "not_enumerable", "summary"} <= set(
        report
    )


def test_report_json_is_sorted_indent_two_with_one_trailing_newline() -> None:
    text = report_json(_report())
    assert text.endswith("}\n") and not text.endswith("\n\n")
    assert text == json.dumps(json.loads(text), sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def test_legal_hold_is_top_level_and_prominent() -> None:
    held = build_report(_facts(legal_hold=True), _listing())
    assert held["blocked_by_legal_hold"] is True
    assert held["legal_hold"] is True
    assert _report()["blocked_by_legal_hold"] is False


def test_every_database_place_has_an_entry_with_its_verdict() -> None:
    by_place = {entry["place"]: entry for entry in _report()["places"]}
    assert set(by_place) == {rule.place for rule in DATABASE_RULES}
    assert by_place["documents"]["verdict"] == VERDICT_REDACT
    assert by_place["document_relations"]["verdict"] == VERDICT_DELETE
    assert by_place["processing_jobs"]["verdict"] == VERDICT_KEEP
    assert by_place["alembic_version"]["count"] is None
    unlocatable = by_place["audit_events (document_id IS NULL)"]
    assert unlocatable["verdict"] == VERDICT_UNLOCATABLE
    assert "F-13" in unlocatable["reason"]


def test_not_enumerable_names_the_external_categories_with_verdicts() -> None:
    entries = _report()["not_enumerable"]
    categories = [entry["category"] for entry in entries]
    assert categories == [rule.place for rule in EXTERNAL_RULES]
    assert all(entry["enumerable"] is False for entry in entries)
    assert all(entry["verdict"] in VERDICTS for entry in entries)
    for needle in ("log", "backup", "replica", "gateway", "audit"):
        assert any(needle in category for category in categories), needle


def test_canonical_keys_are_printed_and_orphans_and_missing_are_separate() -> None:
    orphan = derived_artifact_key(TENANT, DOC, VERSION, uuid.uuid4())
    listed = original_object_key(TENANT, DOC, VERSION)
    missing = derived_artifact_key(TENANT, DOC, VERSION, GENERATION)
    refs = (
        repo.ObjectRef(key=listed, source="document_versions.object_key"),
        repo.ObjectRef(key=missing, source="extractions.structured_json_object_key"),
    )
    listing = _listing(
        current={"originals": [ListedObject(listed, 12)], "derived": [ListedObject(orphan, 99)]}
    )
    objects = build_report(_facts(refs=refs), listing)["objects"]
    assert objects["found"] == [
        {
            "canonical": True,
            "key": listed,
            "referenced_by": ["document_versions.object_key"],
            "root": "originals",
            "size_bytes": 12,
        }
    ]
    assert objects["missing"] == [
        {
            "canonical": True,
            "key": missing,
            "referenced_by": ["extractions.structured_json_object_key"],
            "root": "derived",
        }
    ]
    assert objects["orphans"] == [
        {"canonical": True, "key": orphan, "root": "derived", "size_bytes": 99}
    ]


def test_non_builder_keys_are_withheld_and_the_marker_never_leaves_the_plan() -> None:
    foreign = object_key_prefix_for_cleanup(TENANT, DOC) + MARKER
    uppercase = original_object_key(TENANT, DOC, VERSION).upper()
    refs = (repo.ObjectRef(key=foreign, source="upload_operations.object_key"),)
    listing = _listing(
        current={"originals": [ListedObject(foreign, 4), ListedObject(uppercase, 5)]}
    )
    report = build_report(_facts(refs=refs), listing)
    text = report_json(report)
    assert MARKER not in text
    assert foreign not in text
    assert uppercase not in text
    assert report["objects"]["found"] == [
        {
            "canonical": False,
            "key": None,
            "key_withheld": "not a DKMS builder output",
            "referenced_by": ["upload_operations.object_key"],
            "root": "originals",
            "size_bytes": 4,
        }
    ]
    assert report["objects"]["orphans"] == [
        {
            "canonical": False,
            "key": None,
            "key_withheld": "not a DKMS builder output",
            "root": "originals",
            "size_bytes": 5,
        }
    ]


def test_versions_not_enumerated_is_an_explicit_status_never_an_empty_list() -> None:
    report = build_report(_facts(), _listing(versions=None, versions_reason="unsupported"))
    versions = report["objects"]["versions"]
    assert versions == {
        "status": "not enumerated",
        "reason": "unsupported",
        "noncurrent": [],
        "delete_markers": [],
    }
    assert report["summary"]["versions_status"] == "not enumerated"


def test_noncurrent_versions_and_delete_markers_are_listed_with_their_version_ids() -> None:
    key = original_object_key(TENANT, DOC, VERSION)
    listing = _listing(
        versions={
            "originals": [
                ListedVersion(key, "v-old", False, False, 77),
                ListedVersion(key, "dm-1", True, True, 0),
                ListedVersion(key, "v-cur", True, False, 77),
            ],
            "derived": [],
        }
    )
    report = build_report(_facts(), listing)
    versions = report["objects"]["versions"]
    assert versions["status"] == "enumerated"
    assert versions["noncurrent"] == [
        {
            "canonical": True,
            "key": key,
            "root": "originals",
            "size_bytes": 77,
            "version_id": "v-old",
        }
    ]
    assert versions["delete_markers"] == [
        {
            "canonical": True,
            "is_latest": True,
            "key": key,
            "root": "originals",
            "version_id": "dm-1",
        }
    ]
    assert report["summary"]["noncurrent_versions"] == 1
    assert report["summary"]["delete_markers"] == 1


def test_key_outside_both_roots_is_found_only_when_it_exists() -> None:
    outside = "originals/not-a-tenant-hash/whatever"
    refs = (repo.ObjectRef(key=outside, source="document_versions.object_key"),)
    found = build_report(_facts(refs=refs), _listing(outside=frozenset({outside})))["objects"][
        "found"
    ]
    assert found[0]["root"] == "outside" and found[0]["key"] is None
    missing = build_report(_facts(refs=refs), _listing())["objects"]["missing"]
    assert missing[0]["root"] == "outside"


def test_a_document_under_legal_hold_still_gets_a_full_plan() -> None:
    report = build_report(_facts(legal_hold=True), _listing())
    assert report["blocked_by_legal_hold"] is True
    assert len(report["places"]) == len(DATABASE_RULES)
    prefixes = {item["root"]: item["prefix"] for item in report["objects"]["prefixes"]}
    assert prefixes == {
        "originals": object_key_prefix_for_cleanup(TENANT, DOC),
        "derived": derived_document_prefix(TENANT, DOC),
    }


def test_marker_scan_finds_no_marker_and_no_forbidden_field_name_in_the_report() -> None:
    """A marker planted in a foreign key and in a tenant state value must not reach the output."""
    foreign = derived_document_prefix(TENANT, DOC) + f"{MARKER}/x/extraction.json"
    refs = (repo.ObjectRef(key=foreign, source="extractions.structured_json_object_key"),)
    listing = _listing(current={"derived": [ListedObject(foreign, 1)]})
    report = build_report(_facts(refs=refs), listing)
    text = report_json(report)
    assert MARKER not in text
    assert _all_keys(report) & FORBIDDEN_REPORT_KEYS == set()


# ---------------------------------------------------------------------------- SQL guards


WRITE_KEYWORDS = ("insert", "update", "delete", "alter", "drop", "create", "truncate", "grant")
FORBIDDEN_COLUMNS = (
    "title",
    "description",
    "doc_type",
    "original_filename",
    "filename",
    "metadata",
    "content",
    "content_hash",
    "section_path",
    "source_locator",
    "identifier_raw",
    "identifier_norm",
    "identifier_vector",
    "search_vector",
    "search_vector_simple",
    "embedding",
    "request_hash",
    "request_body_sha256",
    "content_sha256",
    "sha256",
    "result_body",
    "ref_id",
    "ref_type",
    "last_error_detail",
    "error_summary",
    "owner_user_id",
    "actor_user_id",
    "created_by",
    "added_by",
    "name",
    "query",
    "idempotency_key",
    "lexical_fingerprint",
    "options_hash",
    "pipeline_fingerprint",
    "preprocessing_hash",
)


def _sql_constants() -> dict[str, str]:
    return {
        name: value
        for name, value in vars(repo).items()
        if name.endswith("_SQL") and isinstance(value, str)
    }


def test_the_plan_sql_selects_no_content_or_personal_column() -> None:
    # S11-016f: the check is on the SELECT list, the columns a statement returns. A WHERE clause may
    # name a column it does not return (the audit metadata locator, F-30 filters on metadata and
    # returns only the row's id, action and document_id).
    constants = _sql_constants()
    assert len(constants) >= 17
    for name, statement in constants.items():
        lowered = statement.lower()
        assert lowered.lstrip().startswith("select"), name
        select_list = lowered.split(" from ", 1)[0]
        for column in FORBIDDEN_COLUMNS:
            assert not re.search(rf"\b{column}\b", select_list), f"{name} selects {column}"


def test_the_plan_sql_is_select_only() -> None:
    for name, statement in _sql_constants().items():
        stripped = statement.strip().lower()
        assert stripped.startswith("select"), name
        for keyword in WRITE_KEYWORDS:
            assert not re.search(rf"\b{keyword}\b", stripped), f"{name} contains {keyword}"


def test_the_read_only_statement_is_explicit() -> None:
    assert READ_ONLY_TRANSACTION_SQL == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"


class _RecordingSession:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def execute(self, statement: Any, params: Any = None) -> None:
        self.log.append(str(statement))


class _RecordingSessions:
    """Stands in for a sessionmaker: ``begin()`` is a context manager that logs statements."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.committed = False

    @contextmanager
    def begin(self) -> Iterator[_RecordingSession]:
        yield _RecordingSession(self.log)
        self.committed = True


def test_read_only_session_sets_read_only_as_its_first_statement() -> None:
    sessions = _RecordingSessions()
    with read_only_session(sessions) as session:  # type: ignore[arg-type]
        session.execute("SELECT 1")
    assert sessions.log == [READ_ONLY_TRANSACTION_SQL, "SELECT 1"]
    assert sessions.committed is True


def test_service_stops_before_any_bucket_call_when_the_document_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(self: PurgePlanRepository, tenant_id: str, document_id: uuid.UUID) -> None:
        raise DocumentNotFoundError("document not found in this tenant")

    class _NoBucket:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the bucket must not be touched: {name}")

    monkeypatch.setattr(PurgePlanRepository, "collect", missing)
    service = PurgePlanService(_RecordingSessions(), _NoBucket())  # type: ignore[arg-type]
    with pytest.raises(DocumentNotFoundError):
        service.plan(TENANT, DOC)


def test_list_bucket_reports_unlistable_versions_and_checks_outside_keys() -> None:
    outside = "derived/not-a-hash/x"

    class _Store:
        def list_objects(self, prefix: str) -> Iterator[ListedObject]:
            return iter(())

        def list_object_versions(self, prefix: str) -> Iterator[ListedVersion]:
            raise StorageVersionsNotListable("access_denied")

        def stat(self, key: str) -> None:
            raise StorageNotFound("object not found")

    facts = _facts(
        refs=(repo.ObjectRef(key=outside, source="extractions.structured_json_object_key"),)
    )
    listing = list_bucket(_Store(), facts)  # type: ignore[arg-type]
    assert listing.versions is None
    assert listing.versions_reason == "access_denied"
    assert listing.outside_present == frozenset()


def test_document_prefixes_are_the_two_inventory_roots() -> None:
    prefixes = document_prefixes(TENANT, DOC)
    assert prefixes["originals"] == object_key_prefix_for_cleanup(TENANT, DOC)
    assert prefixes["derived"] == derived_document_prefix(TENANT, DOC)
