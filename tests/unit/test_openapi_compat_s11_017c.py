"""Unit tests for scripts/openapi_compat.py (S11-017c). No network, Docker or PostgreSQL.

Synthetic documents exercise every rule in both directions (response and request). The real
Stage 1 baseline is tests/fixtures/openapi_stage1_f05e781.json, a verbatim copy of
docs/openapi.json at commit f05e781; it is compared with the current docs/openapi.json.

The script is loaded by path so this module collects even where scripts/ is not shipped.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
BASELINE = REPO / "tests" / "fixtures" / "openapi_stage1_f05e781.json"
CURRENT = REPO / "docs" / "openapi.json"
BASELINE_SHA256 = "37a65f1bdc8b9286a53c81eb53bf9b9b49512cb229255ca66b10d7641e747065"
BREAKING = "BREAKING"
ADDITIVE = "ADDITIVE"


def _load_script() -> ModuleType:
    path = REPO / "scripts" / "openapi_compat.py"
    spec = importlib.util.spec_from_file_location("openapi_compat", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered first: dataclasses look the module up in sys.modules while it executes.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


oc = _load_script()


def _ok(schema: Any) -> dict[str, Any]:
    return {"200": {"description": "OK", "content": {"application/json": {"schema": schema}}}}


def _doc(
    *,
    request: Any = None,
    body_required: bool = True,
    params: list[dict[str, Any]] | None = None,
    responses: dict[str, Any] | None = None,
    components: dict[str, Any] | None = None,
    method: str = "post",
    path: str = "/v1/items",
) -> dict[str, Any]:
    op: dict[str, Any] = {
        "operationId": "items_op",
        "responses": responses if responses is not None else _ok({"type": "object"}),
    }
    if request is not None:
        op["requestBody"] = {
            "required": body_required,
            "content": {"application/json": {"schema": request}},
        }
    if params is not None:
        op["parameters"] = params
    return {
        "openapi": "3.1.0",
        "info": {"title": "T", "version": "1"},
        "paths": {path: {method: op}},
        "components": {"schemas": dict(components or {})},
    }


def _resp_body(schema: Any) -> dict[str, Any]:
    """Response whose only property ``v`` is judged in the response direction."""
    return _ok({"type": "object", "properties": {"v": schema}, "required": ["v"]})


def _req_body(schema: Any) -> dict[str, Any]:
    """Request body whose only property ``v`` is judged in the request direction."""
    return {"type": "object", "properties": {"v": schema}, "required": ["v"]}


def _pairs(base: dict[str, Any], cur: dict[str, Any]) -> set[tuple[str, str]]:
    return {(ch.cls, ch.kind) for ch in oc.compare_documents(base, cur)}


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required}


STR = {"type": "string"}
INT = {"type": "integer"}
NULLABLE_STR = {"anyOf": [{"type": "string"}, {"type": "null"}]}

RESPONSE_SCHEMA_CASES = [
    pytest.param(STR, INT, BREAKING, "response-type-changed", id="type-changed"),
    pytest.param(INT, {"type": "number"}, BREAKING, "response-type-changed", id="type-widened"),
    pytest.param(STR, {**STR, "format": "date"}, BREAKING, "response-format-changed", id="fmt+"),
    pytest.param({**STR, "format": "uuid"}, STR, BREAKING, "response-format-changed", id="fmt-"),
    pytest.param(
        {"type": "string", "enum": ["A", "B"]},
        {"type": "string", "enum": ["A"]},
        BREAKING,
        "response-enum-value-removed",
        id="enum-value-removed",
    ),
    pytest.param(
        {"type": "string", "enum": ["A"]},
        {"type": "string", "enum": ["A", "B"]},
        ADDITIVE,
        "response-enum-value-added",
        id="enum-value-added",
    ),
    pytest.param(
        STR, {"type": "string", "enum": ["A"]}, BREAKING, "response-enum-introduced", id="enum+"
    ),
    pytest.param(
        {"type": "string", "enum": ["A"]}, STR, BREAKING, "response-enum-removed", id="enum-"
    ),
    pytest.param(STR, NULLABLE_STR, BREAKING, "response-nullable-added", id="nullable+"),
    pytest.param(NULLABLE_STR, STR, ADDITIVE, "response-nullable-removed", id="nullable-"),
    pytest.param(
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "boolean"}]},
        BREAKING,
        "response-union-variant-added",
        id="union-variant-added",
    ),
    pytest.param(
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        STR,
        BREAKING,
        "response-union-removed",
        id="union-removed",
    ),
    pytest.param(
        STR,
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        BREAKING,
        "response-union-introduced",
        id="union-introduced",
    ),
    pytest.param(
        {"type": "array"},
        {"type": "array", "items": STR},
        BREAKING,
        "response-items-introduced",
        id="items+",
    ),
    pytest.param(
        {"type": "array", "items": STR},
        {"type": "array"},
        BREAKING,
        "response-items-removed",
        id="items-",
    ),
    pytest.param(
        {**STR, "maxLength": 10},
        {**STR, "maxLength": 20},
        BREAKING,
        "response-constraint-loosened",
        id="maxlen-up-loosens",
    ),
    pytest.param(
        {**STR, "maxLength": 20},
        {**STR, "maxLength": 10},
        ADDITIVE,
        "response-constraint-tightened",
        id="maxlen-down-tightens",
    ),
    pytest.param(
        {"type": "integer", "minimum": 1},
        INT,
        BREAKING,
        "response-constraint-loosened",
        id="bound-removed",
    ),
    pytest.param(STR, {**STR, "pattern": "^a"}, ADDITIVE, "response-pattern-added", id="pat+"),
    pytest.param(
        {**STR, "pattern": "^a"}, STR, BREAKING, "response-pattern-removed", id="pattern-"
    ),
    pytest.param(
        {**STR, "pattern": "^a"},
        {**STR, "pattern": "^b"},
        BREAKING,
        "response-pattern-changed",
        id="pattern-changed",
    ),
    pytest.param(
        {"type": "array", "items": STR, "uniqueItems": True},
        {"type": "array", "items": STR},
        BREAKING,
        "response-unique-items-dropped",
        id="unique-dropped",
    ),
    pytest.param(
        {"type": "array", "items": STR},
        {"type": "array", "items": STR, "uniqueItems": True},
        ADDITIVE,
        "response-unique-items-guaranteed",
        id="unique-guaranteed",
    ),
    pytest.param(
        {**STR, "default": "a"},
        {**STR, "default": "b"},
        ADDITIVE,
        "response-default-changed",
        id="default-changed-no-wire-effect",
    ),
    pytest.param(
        INT, {**INT, "multipleOf": 2}, BREAKING, "schema-keyword-changed", id="unknown-keyword"
    ),
    pytest.param(
        {**STR, "title": "A"}, {**STR, "title": "B"}, ADDITIVE, "doc-text-changed", id="t"
    ),
    pytest.param(
        {"type": "object"},
        {"type": "object", "additionalProperties": False},
        ADDITIVE,
        "response-additional-properties-toggled",
        id="ap-closed",
    ),
    pytest.param(
        {"type": "object", "additionalProperties": STR},
        {"type": "object"},
        BREAKING,
        "response-additional-properties-value-removed",
        id="ap-value-removed",
    ),
    pytest.param(
        {"type": "object"},
        {"type": "object", "additionalProperties": STR},
        BREAKING,
        "response-additional-properties-constrained",
        id="ap-value-introduced",
    ),
    pytest.param(
        {"type": "object", "additionalProperties": STR},
        {"type": "object", "additionalProperties": INT},
        BREAKING,
        "response-type-changed",
        id="ap-value-type-changed",
    ),
]

REQUEST_SCHEMA_CASES = [
    pytest.param({"type": "number"}, INT, BREAKING, "request-type-changed", id="narrowed"),
    pytest.param(INT, {"type": "number"}, ADDITIVE, "request-type-widened", id="int-to-number"),
    pytest.param({}, STR, BREAKING, "request-type-constrained", id="type-constrained"),
    pytest.param(STR, {}, ADDITIVE, "request-type-widened", id="type-any"),
    pytest.param(STR, {**STR, "format": "date"}, BREAKING, "request-format-added", id="fmt+"),
    pytest.param({**STR, "format": "date"}, STR, ADDITIVE, "request-format-removed", id="fmt-"),
    pytest.param(
        {**STR, "format": "date"},
        {**STR, "format": "uuid"},
        BREAKING,
        "request-format-changed",
        id="fmt-changed",
    ),
    pytest.param(
        {"type": "string", "enum": ["A", "B"]},
        {"type": "string", "enum": ["A"]},
        BREAKING,
        "request-enum-value-removed",
        id="enum-value-removed",
    ),
    pytest.param(
        {"type": "string", "enum": ["A"]},
        {"type": "string", "enum": ["A", "B"]},
        ADDITIVE,
        "request-enum-value-added",
        id="enum-value-added",
    ),
    pytest.param(
        STR, {"type": "string", "enum": ["A"]}, BREAKING, "request-enum-introduced", id="enum+"
    ),
    pytest.param(
        {"type": "string", "enum": ["A"]}, STR, ADDITIVE, "request-enum-removed", id="enum-"
    ),
    pytest.param(NULLABLE_STR, STR, BREAKING, "request-nullable-removed", id="null-rejected"),
    pytest.param(STR, NULLABLE_STR, ADDITIVE, "request-nullable-added", id="null-accepted"),
    pytest.param(
        {**STR, "maxLength": 20},
        {**STR, "maxLength": 10},
        BREAKING,
        "request-constraint-tightened",
        id="maxlen-down-tightens",
    ),
    pytest.param(
        {**STR, "maxLength": 10},
        {**STR, "maxLength": 20},
        ADDITIVE,
        "request-constraint-relaxed",
        id="maxlen-up-relaxes",
    ),
    pytest.param(
        INT,
        {"type": "integer", "minimum": 1},
        BREAKING,
        "request-constraint-tightened",
        id="min+",
    ),
    pytest.param(
        {"type": "integer", "minimum": 1},
        INT,
        ADDITIVE,
        "request-constraint-relaxed",
        id="min-",
    ),
    pytest.param(STR, {**STR, "pattern": "^a"}, BREAKING, "request-pattern-added", id="pat+"),
    pytest.param({**STR, "pattern": "^a"}, STR, ADDITIVE, "request-pattern-removed", id="pat-"),
    pytest.param(
        {**STR, "pattern": "^a"},
        {**STR, "pattern": "^b"},
        BREAKING,
        "request-pattern-changed",
        id="pat-changed",
    ),
    pytest.param(
        {"type": "array", "items": STR},
        {"type": "array", "items": STR, "uniqueItems": True},
        BREAKING,
        "request-unique-items-required",
        id="unique+",
    ),
    pytest.param(
        {"type": "array", "items": STR, "uniqueItems": True},
        {"type": "array", "items": STR},
        ADDITIVE,
        "request-unique-items-relaxed",
        id="unique-",
    ),
    pytest.param(
        {**STR, "default": "a"},
        {**STR, "default": "b"},
        BREAKING,
        "request-default-changed",
        id="default-changed",
    ),
    pytest.param(STR, {**STR, "default": "a"}, BREAKING, "request-default-changed", id="def+"),
    pytest.param(
        {"type": "object"},
        {"type": "object", "additionalProperties": False},
        BREAKING,
        "request-additional-properties-closed",
        id="ap-closed",
    ),
    pytest.param(
        {"type": "object", "additionalProperties": False},
        {"type": "object"},
        ADDITIVE,
        "request-additional-properties-opened",
        id="ap-opened",
    ),
    pytest.param(
        {"type": "object"},
        {"type": "object", "additionalProperties": STR},
        BREAKING,
        "request-additional-properties-constrained",
        id="ap-typed",
    ),
    pytest.param(
        {"type": "object", "additionalProperties": STR},
        {"type": "object"},
        ADDITIVE,
        "request-additional-properties-unconstrained",
        id="ap-untyped",
    ),
    pytest.param(
        {"type": "array"},
        {"type": "array", "items": STR},
        BREAKING,
        "request-items-introduced",
        id="items+",
    ),
    pytest.param(
        {"type": "array", "items": STR},
        {"type": "array"},
        ADDITIVE,
        "request-items-removed",
        id="items-",
    ),
    pytest.param(
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        STR,
        BREAKING,
        "request-union-narrowed",
        id="union-narrowed",
    ),
    pytest.param(
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "boolean"}]},
        ADDITIVE,
        "request-union-variant-added",
        id="union-variant+",
    ),
    pytest.param(
        {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "boolean"}]},
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        BREAKING,
        "request-union-variant-removed",
        id="union-variant-",
    ),
    pytest.param(
        STR,
        {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        ADDITIVE,
        "request-union-widened",
        id="union-widened",
    ),
    pytest.param(
        INT,
        {"anyOf": [{"type": "string"}, {"type": "boolean"}]},
        BREAKING,
        "request-union-introduced",
        id="union-introduced",
    ),
    pytest.param(
        INT, {**INT, "multipleOf": 2}, BREAKING, "schema-keyword-changed", id="unknown-keyword"
    ),
    pytest.param(
        {**STR, "title": "A"}, {**STR, "title": "B"}, ADDITIVE, "doc-text-changed", id="t"
    ),
]


@pytest.mark.parametrize(("base", "cur", "cls", "kind"), RESPONSE_SCHEMA_CASES)
def test_response_schema_rules(base: Any, cur: Any, cls: str, kind: str) -> None:
    assert _pairs(_doc(responses=_resp_body(base)), _doc(responses=_resp_body(cur))) == {
        (cls, kind)
    }


@pytest.mark.parametrize(("base", "cur", "cls", "kind"), REQUEST_SCHEMA_CASES)
def test_request_schema_rules(base: Any, cur: Any, cls: str, kind: str) -> None:
    pairs = _pairs(_doc(request=_req_body(base)), _doc(request=_req_body(cur)))
    assert pairs == {(cls, kind)}


@pytest.mark.parametrize(
    ("base_props", "base_req", "cur_props", "cur_req", "cls", "kind"),
    [
        pytest.param(
            {"a": STR, "b": STR},
            ["a", "b"],
            {"a": STR},
            ["a"],
            BREAKING,
            "response-property-removed",
            id="resp-removed",
        ),
        pytest.param(
            {"a": STR},
            ["a"],
            {"a": STR, "b": STR},
            ["a"],
            ADDITIVE,
            "response-property-added",
            id="resp-added-required",
        ),
        pytest.param(
            {"a": STR},
            ["a"],
            {"a": STR, "b": STR},
            ["a"],
            ADDITIVE,
            "response-property-added",
            id="resp-added-optional",
        ),
        pytest.param(
            {"a": STR, "b": STR},
            ["a", "b"],
            {"a": STR, "b": STR},
            ["a"],
            BREAKING,
            "response-property-required-to-optional",
            id="resp-req-to-opt",
        ),
        pytest.param(
            {"a": STR, "b": STR},
            ["a"],
            {"a": STR, "b": STR},
            ["a", "b"],
            ADDITIVE,
            "response-property-optional-to-required",
            id="resp-opt-to-req",
        ),
    ],
)
def test_response_property_presence_rules(
    base_props: dict[str, Any],
    base_req: list[str],
    cur_props: dict[str, Any],
    cur_req: list[str],
    cls: str,
    kind: str,
) -> None:
    base = _doc(responses=_ok(_obj(base_props, base_req)))
    cur = _doc(responses=_ok(_obj(cur_props, cur_req)))
    assert _pairs(base, cur) == {(cls, kind)}


@pytest.mark.parametrize(
    ("base_props", "base_req", "cur_props", "cur_req", "cls", "kind"),
    [
        pytest.param(
            {"a": STR, "b": STR},
            ["a", "b"],
            {"a": STR},
            ["a"],
            BREAKING,
            "request-property-removed",
            id="req-removed",
        ),
        pytest.param(
            {"a": STR},
            ["a"],
            {"a": STR, "b": STR},
            ["a"],
            ADDITIVE,
            "request-property-added-optional",
            id="req-added-optional",
        ),
        pytest.param(
            {"a": STR},
            ["a"],
            {"a": STR, "b": STR},
            ["a", "b"],
            BREAKING,
            "request-property-added-required",
            id="req-added-required",
        ),
        pytest.param(
            {"a": STR, "b": STR},
            ["a"],
            {"a": STR, "b": STR},
            ["a", "b"],
            BREAKING,
            "request-property-optional-to-required",
            id="req-opt-to-req",
        ),
        pytest.param(
            {"a": STR, "b": STR},
            ["a", "b"],
            {"a": STR, "b": STR},
            ["a"],
            ADDITIVE,
            "request-property-required-to-optional",
            id="req-req-to-opt",
        ),
    ],
)
def test_request_property_presence_rules(
    base_props: dict[str, Any],
    base_req: list[str],
    cur_props: dict[str, Any],
    cur_req: list[str],
    cls: str,
    kind: str,
) -> None:
    base = _doc(request=_obj(base_props, base_req))
    cur = _doc(request=_obj(cur_props, cur_req))
    assert _pairs(base, cur) == {(cls, kind)}


def _q(name: str, required: bool = False, **schema: Any) -> dict[str, Any]:
    return {"in": "query", "name": name, "required": required, "schema": schema or STR}


@pytest.mark.parametrize(
    ("base_params", "cur_params", "cls", "kind"),
    [
        pytest.param([_q("q")], [], BREAKING, "request-parameter-removed", id="removed"),
        pytest.param(
            [], [_q("q", True)], BREAKING, "request-parameter-added-required", id="added-required"
        ),
        pytest.param(
            [], [_q("q")], ADDITIVE, "request-parameter-added-optional", id="added-optional"
        ),
        pytest.param(
            [_q("q")],
            [_q("q", True)],
            BREAKING,
            "request-parameter-optional-to-required",
            id="optional-to-required",
        ),
        pytest.param(
            [_q("q", True)],
            [_q("q")],
            ADDITIVE,
            "request-parameter-required-to-optional",
            id="required-to-optional",
        ),
        pytest.param(
            [_q("q")],
            [_q("q", enum=["A"], type="string")],
            BREAKING,
            "request-enum-introduced",
            id="schema-narrowed",
        ),
        pytest.param(
            [_q("q", enum=["A"], type="string")],
            [_q("q", enum=["A", "B"], type="string")],
            ADDITIVE,
            "request-enum-value-added",
            id="schema-widened",
        ),
        pytest.param(
            [_q("q")],
            [{**_q("q"), "style": "form"}],
            BREAKING,
            "parameter-keyword-changed",
            id="style-changed",
        ),
        pytest.param(
            [_q("q")],
            [{**_q("q"), "description": "x"}],
            ADDITIVE,
            "doc-text-changed",
            id="description",
        ),
    ],
)
def test_parameter_rules(
    base_params: list[dict[str, Any]],
    cur_params: list[dict[str, Any]],
    cls: str,
    kind: str,
) -> None:
    base = _doc(params=base_params)
    cur = _doc(params=cur_params)
    assert _pairs(base, cur) == {(cls, kind)}


def test_parameter_in_location_is_part_of_the_key() -> None:
    header = {"in": "header", "name": "q", "required": False, "schema": STR}
    pairs = _pairs(_doc(params=[_q("q")]), _doc(params=[header]))
    assert pairs == {
        (BREAKING, "request-parameter-removed"),
        (ADDITIVE, "request-parameter-added-optional"),
    }


def test_path_parameter_is_required_by_default() -> None:
    path_param = {"in": "path", "name": "id", "schema": STR}
    pairs = _pairs(_doc(params=[]), _doc(params=[path_param]))
    assert pairs == {(BREAKING, "request-parameter-added-required")}


@pytest.mark.parametrize(
    ("base_body", "cur_body", "required_base", "required_cur", "cls", "kind"),
    [
        pytest.param(
            None,
            _req_body(STR),
            True,
            True,
            BREAKING,
            "request-body-added-required",
            id="added-required",
        ),
        pytest.param(
            None,
            _req_body(STR),
            True,
            False,
            ADDITIVE,
            "request-body-added-optional",
            id="added-optional",
        ),
        pytest.param(
            _req_body(STR), None, True, True, BREAKING, "request-body-removed", id="removed"
        ),
        pytest.param(
            _req_body(STR),
            _req_body(STR),
            False,
            True,
            BREAKING,
            "request-body-optional-to-required",
            id="opt-to-req",
        ),
        pytest.param(
            _req_body(STR),
            _req_body(STR),
            True,
            False,
            ADDITIVE,
            "request-body-required-to-optional",
            id="req-to-opt",
        ),
    ],
)
def test_request_body_presence_rules(
    base_body: Any,
    cur_body: Any,
    required_base: bool,
    required_cur: bool,
    cls: str,
    kind: str,
) -> None:
    base = _doc(request=base_body, body_required=required_base)
    cur = _doc(request=cur_body, body_required=required_cur)
    assert _pairs(base, cur) == {(cls, kind)}


def test_request_media_type_rules() -> None:
    json_only = _doc(request=_req_body(STR))
    both = copy.deepcopy(json_only)
    both["paths"]["/v1/items"]["post"]["requestBody"]["content"]["application/xml"] = {
        "schema": _req_body(STR)
    }
    assert _pairs(both, json_only) == {(BREAKING, "request-media-type-removed")}
    assert _pairs(json_only, both) == {(ADDITIVE, "request-media-type-added")}


def test_response_status_media_and_header_rules() -> None:
    base_responses = {**_ok(STR), "404": {"description": "Not found"}}
    base = _doc(responses=base_responses)
    cur = _doc(responses=_ok(STR))
    assert _pairs(base, cur) == {(BREAKING, "response-status-removed")}
    assert _pairs(cur, base) == {(ADDITIVE, "response-status-added")}

    xml = copy.deepcopy(_ok(STR))
    xml["200"]["content"]["application/xml"] = {"schema": STR}
    assert _pairs(_doc(responses=xml), _doc(responses=_ok(STR))) == {
        (BREAKING, "response-media-type-removed")
    }
    assert _pairs(_doc(responses=_ok(STR)), _doc(responses=xml)) == {
        (ADDITIVE, "response-media-type-added")
    }

    with_header = copy.deepcopy(_ok(STR))
    with_header["200"]["headers"] = {"ETag": {"schema": STR}}
    assert _pairs(_doc(responses=with_header), _doc(responses=_ok(STR))) == {
        (BREAKING, "response-header-removed")
    }
    assert _pairs(_doc(responses=_ok(STR)), _doc(responses=with_header)) == {
        (ADDITIVE, "response-header-added")
    }

    req_header = copy.deepcopy(with_header)
    req_header["200"]["headers"]["ETag"]["required"] = True
    opt_header = copy.deepcopy(with_header)
    opt_header["200"]["headers"]["ETag"]["required"] = False
    req_doc, opt_doc = _doc(responses=req_header), _doc(responses=opt_header)
    assert _pairs(req_doc, opt_doc) == {(BREAKING, "response-header-required-to-optional")}
    assert _pairs(opt_doc, req_doc) == {(ADDITIVE, "response-header-optional-to-required")}


def _with_second_path(doc: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    out = copy.deepcopy(doc)
    out["paths"][path] = {method: copy.deepcopy(out["paths"]["/v1/items"]["post"])}
    return out


def test_path_and_method_rules() -> None:
    base = _doc()
    extra_path = _with_second_path(base, "/v1/other", "get")
    assert _pairs(extra_path, base) == {(BREAKING, "path-removed")}
    assert _pairs(base, extra_path) == {(ADDITIVE, "path-added")}

    two_methods = copy.deepcopy(base)
    two_methods["paths"]["/v1/items"]["get"] = {"responses": _ok(STR)}
    assert _pairs(two_methods, base) == {(BREAKING, "operation-removed")}
    assert _pairs(base, two_methods) == {(ADDITIVE, "operation-added")}


def test_operation_keyword_rules() -> None:
    base = _doc()
    renamed = copy.deepcopy(base)
    renamed["paths"]["/v1/items"]["post"]["operationId"] = "other"
    assert _pairs(base, renamed) == {(BREAKING, "operation-id-changed")}

    summary = copy.deepcopy(base)
    summary["paths"]["/v1/items"]["post"]["summary"] = "Create"
    assert _pairs(base, summary) == {(ADDITIVE, "doc-text-changed")}

    secured = copy.deepcopy(base)
    secured["paths"]["/v1/items"]["post"]["security"] = [{"bearer": []}]
    assert _pairs(base, secured) == {(BREAKING, "operation-keyword-changed")}


def test_component_rules_removed_added_and_unreached() -> None:
    base = _doc(components={"A": STR})
    removed = _doc()
    assert _pairs(base, removed) == {(BREAKING, "component-removed")}
    assert _pairs(removed, base) == {(ADDITIVE, "component-added")}
    changed = _doc(components={"A": INT})
    assert _pairs(base, changed) == {(ADDITIVE, "component-changed-unreached")}


def test_ref_rename_is_structural_and_component_change_reached_under_other_name_fails() -> None:
    comps = {"A": _obj({"x": STR}, ["x"]), "B": _obj({"x": STR}, ["x"])}
    base = _doc(components=comps, responses=_ok({"$ref": "#/components/schemas/A"}))
    renamed = _doc(components=comps, responses=_ok({"$ref": "#/components/schemas/B"}))
    assert _pairs(base, renamed) == {(ADDITIVE, "ref-renamed")}

    base_a = _doc(components={"A": STR}, responses=_ok({"$ref": "#/components/schemas/A"}))
    cur = _doc(
        components={"A": INT, "B": STR},
        responses=_ok({"$ref": "#/components/schemas/B"}),
    )
    assert _pairs(base_a, cur) == {
        (ADDITIVE, "ref-renamed"),
        (ADDITIVE, "component-added"),
        (BREAKING, "component-changed-unverified"),
    }


def test_referenced_structure_is_compared_through_the_reference() -> None:
    item = {"$ref": "#/components/schemas/Item"}
    base = _doc(
        components={"Item": _obj({"x": STR, "y": STR}, ["x", "y"])},
        responses=_resp_body(item),
    )
    cur = _doc(components={"Item": _obj({"x": STR}, ["x"])}, responses=_resp_body(item))
    assert _pairs(base, cur) == {(BREAKING, "response-property-removed")}


def test_document_level_rules() -> None:
    base = _doc()
    servers = copy.deepcopy(base)
    servers["servers"] = [{"url": "https://example.test"}]
    assert _pairs(base, servers) == {(BREAKING, "document-keyword-changed")}
    version = copy.deepcopy(base)
    version["info"]["version"] = "2"
    assert _pairs(base, version) == {(ADDITIVE, "document-metadata-changed")}


def test_identical_documents_have_no_differences() -> None:
    doc = _doc(params=[_q("q")], request=_req_body(STR), responses=_resp_body(NULLABLE_STR))
    assert oc.compare_documents(doc, copy.deepcopy(doc)) == []


def test_reversed_pair_turns_additions_into_breaking_changes() -> None:
    base = _doc(responses=_resp_body(STR))
    cur = _doc(responses=_resp_body(NULLABLE_STR))
    assert _pairs(base, cur) == {(BREAKING, "response-nullable-added")}
    assert _pairs(cur, base) == {(ADDITIVE, "response-nullable-removed")}


def test_comparison_is_deterministic() -> None:
    base = _doc(responses=_resp_body(STR), components={"A": STR})
    cur = _doc(responses=_resp_body(NULLABLE_STR), components={"B": INT})
    first = oc.compare_documents(base, cur)
    second = oc.compare_documents(copy.deepcopy(base), copy.deepcopy(cur))
    assert first == second
    ordered = sorted(
        first,
        key=lambda ch: (
            ch.cls != BREAKING,
            ch.ops[0] if ch.ops else "",
            ch.location,
            ch.kind,
            ch.direction,
            ch.detail,
        ),
    )
    assert first == ordered


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        pytest.param({"openapi": "3.1.0"}, "paths object", id="no-paths"),
        pytest.param(
            _doc(responses=_resp_body({"$ref": "#/components/schemas/Missing"})),
            "unresolvable",
            id="missing-component",
        ),
        pytest.param(
            _doc(responses=_resp_body({"$ref": "#/paths/x"})),
            "unsupported",
            id="ref-outside-schemas",
        ),
        pytest.param(
            _doc(
                components={"A": {"$ref": "#/components/schemas/A"}},
                responses=_resp_body({"$ref": "#/components/schemas/A"}),
            ),
            "cyclic",
            id="cyclic-ref",
        ),
    ],
)
def test_unresolvable_input_raises(bad: dict[str, Any], message: str) -> None:
    good = _doc()
    with pytest.raises(ValueError, match=message):
        oc.compare_documents(good, bad)


def test_main_exit_codes_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base_path = tmp_path / "base.json"
    cur_path = tmp_path / "cur.json"
    base_path.write_text(json.dumps(_doc(responses=_resp_body(STR))), encoding="utf-8")
    cur_path.write_text(json.dumps(_doc(responses=_resp_body(NULLABLE_STR))), encoding="utf-8")
    assert oc.main([str(base_path), str(cur_path)]) == 1
    capsys.readouterr()
    assert oc.main([str(cur_path), str(base_path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"] == {"ADDITIVE": 1, "BREAKING": 0}
    assert oc.main([str(base_path), str(base_path)]) == 0
    assert oc.main([str(tmp_path / "missing.json"), str(cur_path)]) == 2
    assert "error:" in capsys.readouterr().err


# ADR-018: the Stage 1 document left out things the server already required. These entries, and
# only these, are accepted. The runtime behaves as before.
ACCEPTED_BREAKING = [
    ("component-section-changed", "components.securitySchemes"),
    ("operation-keyword-changed", "DELETE /v1/collections/{collection_id}"),
    ("operation-keyword-changed", "DELETE /v1/collections/{collection_id}/documents/{document_id}"),
    ("operation-keyword-changed", "GET /v1/collections"),
    ("operation-keyword-changed", "GET /v1/collections/{collection_id}"),
    ("operation-keyword-changed", "GET /v1/collections/{collection_id}/documents"),
    ("operation-keyword-changed", "GET /v1/documents"),
    ("operation-keyword-changed", "GET /v1/documents/{document_id}"),
    ("operation-keyword-changed", "GET /v1/documents/{document_id}/processing"),
    ("operation-keyword-changed", "GET /v1/documents/{document_id}/versions"),
    ("operation-keyword-changed", "GET /v1/documents/{document_id}/versions/{version_id}/chunks"),
    ("operation-keyword-changed", "GET /v1/documents/{document_id}/versions/{version_id}/content"),
    (
        "operation-keyword-changed",
        "GET /v1/documents/{document_id}/versions/{version_id}/extraction",
    ),
    ("operation-keyword-changed", "PATCH /v1/collections/{collection_id}"),
    ("operation-keyword-changed", "POST /v1/collections"),
    ("operation-keyword-changed", "POST /v1/collections/{collection_id}/documents"),
    ("operation-keyword-changed", "POST /v1/documents"),
    ("operation-keyword-changed", "POST /v1/documents/{document_id}/versions"),
    ("operation-keyword-changed", "POST /v1/documents/{document_id}/versions/{version_id}/reindex"),
    ("operation-keyword-changed", "POST /v1/knowledge/search"),
    ("request-body-added-required", "POST /v1/documents requestBody"),
    ("request-body-added-required", "POST /v1/documents/{document_id}/versions requestBody"),
    (
        "request-parameter-optional-to-required",
        "DELETE /v1/collections/{collection_id} parameter header:If-Match",
    ),
    (
        "request-parameter-optional-to-required",
        "PATCH /v1/collections/{collection_id} parameter header:If-Match",
    ),
]


def test_stage1_baseline_fixture_is_the_verbatim_f05e781_document() -> None:
    assert hashlib.sha256(BASELINE.read_bytes()).hexdigest() == BASELINE_SHA256


def test_stage1_baseline_to_current_has_no_breaking_change() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    current = json.loads(CURRENT.read_text(encoding="utf-8"))
    changes = oc.compare_documents(baseline, current)
    counts = oc.summarize(changes)
    report = oc._render_text(BASELINE, CURRENT, changes)
    print(report)
    breaking = [ch for ch in changes if ch.cls == BREAKING]
    assert sorted((ch.kind, ch.location) for ch in breaking) == sorted(ACCEPTED_BREAKING), report
    additive_ops = {op for ch in changes if ch.cls == ADDITIVE for op in ch.ops}
    assert counts[ADDITIVE] > 0
    assert "PATCH /v1/documents/{document_id}" in additive_ops
    assert "POST /v1/knowledge/search" in additive_ops
    assert any(
        ch.kind == "ref-renamed" and ch.ops == ("GET /v1/documents/{document_id}",)
        for ch in changes
    )
    assert f"ADDITIVE: {counts[ADDITIVE]}" in report


def test_reversed_stage1_comparison_detects_removals() -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    current = json.loads(CURRENT.read_text(encoding="utf-8"))
    kinds = {ch.kind for ch in oc.compare_documents(current, baseline) if ch.cls == BREAKING}
    assert {
        "path-removed",
        "operation-removed",
        "component-removed",
        "response-status-removed",
    } <= kinds
    assert {"request-parameter-removed", "response-enum-value-removed"} <= kinds
