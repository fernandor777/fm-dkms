#!/usr/bin/env python3
"""OpenAPI backward-compatibility diff for Stage 1 clients (S11-017c). Stdlib only.

Usage:
  python scripts/openapi_compat.py BASELINE CURRENT [--format text|json]

Exit codes: 0 no BREAKING change; 1 at least one BREAKING change; 2 unreadable or unsupported
input. No network, no database, the application is never imported. Output is sorted and
deterministic.

Every difference is reported (deduplicated by location), each as ADDITIVE or BREAKING. A schema
is judged in one of two directions:
  response  what the server sends (response bodies and response headers)
  request   what the server accepts (parameters and request bodies)
BREAKING means a client that follows the baseline contract can fail. Rules, by location:

Document and paths
  BREAKING path removed; method removed; any top-level keyword other than the metadata keys
           (openapi, info, tags, externalDocs, x-*) changed, e.g. servers or security (fail
           closed); path-level keyword other than parameters, summary and description changed.
  ADDITIVE path or method added; metadata changed (document-metadata-changed).

Operations and bodies
  BREAKING response status removed; response media type removed; response header removed;
           response header made required-to-optional; request body removed; request body added
           as required; request body made required; request media type removed; operationId
           changed; any other operation keyword changed (security, callbacks, ...).
  ADDITIVE response status, media type or header added; response header made required; optional
           request body added; request body made optional; request media type added; operation
           summary, description, tags, deprecated, externalDocs or x-* changed (doc-text).

Parameters (key = name and location)
  BREAKING parameter removed (a client may still send it); new required parameter; optional
           parameter made required.
  ADDITIVE new optional parameter; required parameter made optional. The parameter schema is
           judged in the request direction.

Components
  BREAKING named schema removed (generated clients use the name); a non-schema component section
           changed (fail closed).
  ADDITIVE named schema added; named schema changed but never compared through a baseline
           operation (component-changed-unreached); reference renamed with the structure
           compared (ref-renamed).
  BREAKING named schema changed, reached by a baseline operation, and never compared under its own
           name (component-changed-unverified; fail closed).

Schemas, response direction
  BREAKING property removed; required made optional; nullable added; type changed; format
           changed, added or removed; enum value removed; enum introduced or removed as a
           whole; union variant removed or added; items introduced or removed; constraint
           loosened (maxLength up, minimum down, bound removed); pattern removed or changed;
           uniqueItems dropped; additionalProperties schema introduced or removed; response
           keyword not listed here changed (fail closed).
  ADDITIVE property added (required or optional: new response properties); optional made
           required (server guarantee strengthened); nullable removed; enum value added (the
           explicit exception for responses); constraint tightened; pattern added; uniqueItems
           guaranteed; additionalProperties toggled between open and closed; default changed
           (no wire effect).

Schemas, request direction
  BREAKING property removed (a client could still send it); optional made required (or a new
           required property); nullable removed (null no longer accepted); type narrowed or
           constrained; format added or changed; enum value removed or enum introduced; constraint
           tightened (maxLength down, minimum up, bound added); pattern added or changed;
           uniqueItems required; default changed (an omitted value changes meaning);
           additionalProperties closed or constrained; items introduced; union variant removed
           or union narrowed; keyword not listed here changed (fail closed).
  ADDITIVE new optional property; required made optional; nullable added (null accepted); type
           widened (integer to number, any); format removed; enum value added; enum removed;
           constraint relaxed; pattern removed; uniqueItems relaxed; additionalProperties opened
           or typed; items removed; union variant added.

Documentation text (title, description, example, examples, deprecated, externalDocs, x-*) is
ADDITIVE with kind doc-text-changed: documentation cannot break a client.

Fail closed: a schema keyword outside these rules whose value differs is BREAKING
(schema-keyword-changed). So is any other keyword of a parameter, request body, response, media
type or header that differs (parameter-keyword-changed, request-body-keyword-changed, and so on).
Every local $ref in either document must resolve to a component under schemas, parameters,
responses, requestBodies or headers; any other or unresolved $ref exits 2 (nothing is judged
compatible without a resolved schema).

The classification is rule-based. No change is special-cased by name, so a deliberate relaxation
or a reference switch is judged by the same rules as any other change.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

ADDITIVE: Final = "ADDITIVE"
BREAKING: Final = "BREAKING"
REQUEST: Final = "request"
RESPONSE: Final = "response"
NO_DIRECTION: Final = "-"
HTTP_METHODS: Final = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
SCHEMA_REF_PREFIX: Final = "#/components/schemas/"
REF_SECTIONS: Final = frozenset({"schemas", "parameters", "responses", "requestBodies", "headers"})
MISSING: Final = object()  # sentinel for an absent key (JSON null is a value, not absent)

DOC_KEYS: Final = frozenset(
    {"title", "description", "examples", "example", "deprecated", "externalDocs"}
)
BOUND_LOWER: Final = frozenset(
    {"minLength", "minItems", "minProperties", "minimum", "exclusiveMinimum"}
)
BOUND_UPPER: Final = frozenset(
    {"maxLength", "maxItems", "maxProperties", "maximum", "exclusiveMaximum"}
)
HANDLED_SCHEMA_KEYS: Final = (
    frozenset(
        {
            "type",
            "format",
            "enum",
            "const",
            "pattern",
            "uniqueItems",
            "default",
            "properties",
            "required",
            "additionalProperties",
            "items",
        }
    )
    | BOUND_LOWER
    | BOUND_UPPER
)
PARAM_DOC_KEYS: Final = frozenset({"description", "deprecated", "example", "examples"})
PARAM_HANDLED_KEYS: Final = frozenset({"name", "in", "required", "schema"}) | PARAM_DOC_KEYS
OP_DOC_KEYS: Final = frozenset({"summary", "description", "tags", "deprecated", "externalDocs"})
DOCUMENT_METADATA_KEYS: Final = frozenset({"openapi", "info", "tags", "externalDocs"})


@dataclass(frozen=True)
class Change:
    """One classified difference. ``ops`` lists every operation whose contract reaches it."""

    cls: str
    kind: str
    direction: str
    location: str
    detail: str
    ops: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "class": self.cls,
            "kind": self.kind,
            "direction": self.direction,
            "location": self.location,
            "detail": self.detail,
            "operations": list(self.ops),
        }


class _Report:
    def __init__(self) -> None:
        self._seen: dict[tuple[str, str, str, str, str], set[str]] = {}

    def add(
        self, cls: str, kind: str, direction: str, loc: str, detail: str = "", op: str = ""
    ) -> None:
        ops = self._seen.setdefault((cls, kind, direction, loc, detail), set())
        if op:
            ops.add(op)

    def changes(self) -> list[Change]:
        items = [
            Change(cls, kind, direction, loc, detail, tuple(sorted(ops)))
            for (cls, kind, direction, loc, detail), ops in self._seen.items()
        ]
        items.sort(
            key=lambda ch: (
                ch.cls != BREAKING,
                ch.ops[0] if ch.ops else "",
                ch.location,
                ch.kind,
                ch.direction,
                ch.detail,
            )
        )
        return items


def _canon(value: Any) -> str:
    return json.dumps(_numbers(value), sort_keys=True, separators=(",", ":"))


def _numbers(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, Mapping):
        return {str(k): _numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_numbers(v) for v in value]
    return value


def _same(left: Any, right: Any) -> bool:
    if left is MISSING or right is MISSING:
        return left is right
    return _canon(left) == _canon(right)


def _show(value: Any) -> str:
    if value is MISSING:
        return "<absent>"
    text = _canon(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{where} must be an object")
    return value


def _types(schema: Mapping[str, Any]) -> frozenset[str]:
    raw = schema.get("type", MISSING)
    if raw is MISSING:
        return frozenset()
    if isinstance(raw, str):
        return frozenset({raw})
    return frozenset(str(item) for item in raw)


def _accepts(types: frozenset[str], wanted: str) -> bool:
    return not types or wanted in types or (wanted == "integer" and "number" in types)


def _enum_map(schema: Mapping[str, Any]) -> dict[str, Any] | None:
    if "enum" in schema:
        return {_canon(v): v for v in schema["enum"]}
    if "const" in schema:
        return {_canon(schema["const"]): schema["const"]}
    return None


def _ap_kind(schema: Mapping[str, Any]) -> tuple[str, Any]:
    value = schema.get("additionalProperties", MISSING)
    if value is MISSING or value is True:
        return "open", None
    if value is False:
        return "closed", None
    return "schema", value


class _Side:
    """One document: its component schemas and the names it resolved during a walk."""

    def __init__(self, doc: Mapping[str, Any]) -> None:
        self.doc = doc
        components = _mapping(doc.get("components"), "components")
        self.components = components
        self.schemas = _mapping(components.get("schemas"), "components.schemas")
        self.touched: set[str] = set()


@dataclass(frozen=True)
class _Node:
    """A schema after $ref, single allOf and nullable/anyOf unwrapping."""

    schema: Mapping[str, Any]
    name: str | None
    nullable: bool
    variants: tuple[_Node, ...] | None = None

    def identity(self) -> str:
        if self.name is not None:
            return f"ref:{self.name}"
        return "inline:" + _canon({k: v for k, v in self.schema.items() if k not in DOC_KEYS})


def _ref_name(ref: str) -> str:
    if not ref.startswith(SCHEMA_REF_PREFIX):
        raise ValueError(f"unsupported $ref {ref!r}: only {SCHEMA_REF_PREFIX}* is resolved")
    return ref[len(SCHEMA_REF_PREFIX) :]


def _norm(side: _Side, raw: Any, seen: tuple[str, ...] = ()) -> _Node:
    if raw is True:
        raw = {}
    elif raw is False:
        raw = {"not": {}}  # a false schema accepts nothing; the unknown key fails closed
    node: dict[str, Any] = dict(_mapping(raw, "schema"))
    name: str | None = None
    while "$ref" in node:
        name = _ref_name(str(node.pop("$ref")))
        if name in seen:
            raise ValueError(f"cyclic $ref chain through {name}")
        if name not in side.schemas:
            raise ValueError(f"unresolvable $ref to components.schemas.{name}")
        side.touched.add(name)
        target = _mapping(side.schemas[name], f"components.schemas.{name}")
        node = {**dict(target), **node}  # sibling keywords of the $ref win
        seen = (*seen, name)
    nullable = bool(node.pop("nullable", False))
    if isinstance(node.get("type"), list):
        kinds = [t for t in node["type"] if t != "null"]
        nullable = nullable or len(kinds) != len(node["type"])
        node["type"] = kinds[0] if len(kinds) == 1 else (kinds or "null")
    all_of = node.get("allOf")
    if isinstance(all_of, list) and len(all_of) == 1:
        inner = _norm(side, node.pop("allOf")[0], seen)
        return _Node(
            {**inner.schema, **node},
            inner.name or name,
            nullable or inner.nullable,
            inner.variants,
        )
    for keyword in ("anyOf", "oneOf"):
        members = node.get(keyword)
        if not isinstance(members, list):
            continue
        del node[keyword]
        kept: list[Any] = []
        for member in members:
            if (
                isinstance(member, Mapping)
                and member.get("type") == "null"
                and "$ref" not in member
            ):
                nullable = True
            else:
                kept.append(member)
        if len(kept) == 1:
            inner = _norm(side, kept[0], seen)
            return _Node(
                {**inner.schema, **node},
                inner.name or name,
                nullable or inner.nullable,
                inner.variants,
            )
        if len(kept) > 1:
            variants = tuple(_norm(side, member, seen) for member in kept)
            return _Node(node, name, nullable, variants)
        return _Node(node, name, True)
    return _Node(node, name, nullable)


def _deref(side: _Side, obj: Any, section: str, depth: int = 0) -> Any:
    """Resolve a non-schema $ref (parameters, responses, requestBodies, headers)."""
    if isinstance(obj, Mapping) and "$ref" in obj:
        ref = str(obj["$ref"])
        prefix = f"#/components/{section}/"
        if not ref.startswith(prefix):
            raise ValueError(f"unsupported $ref {ref!r}: only {prefix}* is resolved")
        target = _mapping(side.components.get(section), f"components.{section}")
        name = ref[len(prefix) :]
        if name not in target or depth > 8:
            raise ValueError(f"unresolvable $ref {ref!r}")
        return _deref(side, target[name], section, depth + 1)
    return obj


class _Walker:
    def __init__(self, baseline: Mapping[str, Any], current: Mapping[str, Any]) -> None:
        self.b = _Side(baseline)
        self.c = _Side(current)
        self.report = _Report()
        self.same_name: set[str] = set()
        self._stack: list[tuple[str, str]] = []

    def run(self) -> list[Change]:
        base, cur = self.b.doc, self.c.doc
        for key in sorted(set(base) | set(cur)):
            if key in ("paths", "components"):
                continue
            if _same(base.get(key, MISSING), cur.get(key, MISSING)):
                continue
            if key in DOCUMENT_METADATA_KEYS or key.startswith("x-"):
                self.report.add(ADDITIVE, "document-metadata-changed", NO_DIRECTION, key, key)
            else:
                self.report.add(BREAKING, "document-keyword-changed", NO_DIRECTION, key, key)
        self._paths()
        self._components()
        return self.report.changes()

    # ----------------------------------------------------------------- paths and operations

    def _paths(self) -> None:
        bpaths = _mapping(self.b.doc.get("paths"), "paths")
        cpaths = _mapping(self.c.doc.get("paths"), "paths")
        for path in sorted(set(bpaths) - set(cpaths)):
            for method in _methods(bpaths[path]):
                op = f"{method.upper()} {path}"
                self.report.add(BREAKING, "path-removed", NO_DIRECTION, path, "", op)
        for path in sorted(set(cpaths) - set(bpaths)):
            for method in _methods(cpaths[path]):
                op = f"{method.upper()} {path}"
                self.report.add(ADDITIVE, "path-added", NO_DIRECTION, path, "", op)
        for path in sorted(set(bpaths) & set(cpaths)):
            bitem, citem = _mapping(bpaths[path], path), _mapping(cpaths[path], path)
            if "$ref" in bitem or "$ref" in citem:
                raise ValueError(f"path item $ref is not supported ({path})")
            bm, cm = set(_methods(bitem)), set(_methods(citem))
            for method in sorted(bm - cm):
                self.report.add(
                    BREAKING,
                    "operation-removed",
                    NO_DIRECTION,
                    path,
                    "",
                    f"{method.upper()} {path}",
                )
            for method in sorted(cm - bm):
                self.report.add(
                    ADDITIVE,
                    "operation-added",
                    NO_DIRECTION,
                    path,
                    "",
                    f"{method.upper()} {path}",
                )
            for key in sorted(set(bitem) | set(citem)):
                if key in HTTP_METHODS or key == "parameters":
                    continue
                if _same(bitem.get(key, MISSING), citem.get(key, MISSING)):
                    continue
                if key in ("summary", "description") or key.startswith("x-"):
                    self.report.add(ADDITIVE, "doc-text-changed", NO_DIRECTION, path, key)
                else:
                    self.report.add(BREAKING, "path-keyword-changed", NO_DIRECTION, path, key)
            for method in sorted(bm & cm):
                self._operation(
                    method,
                    path,
                    _mapping(bitem[method], path),
                    _mapping(citem[method], path),
                    bitem,
                    citem,
                )

    def _operation(
        self,
        method: str,
        path: str,
        bop: Mapping[str, Any],
        cop: Mapping[str, Any],
        bpath: Mapping[str, Any],
        cpath: Mapping[str, Any],
    ) -> None:
        op = f"{method.upper()} {path}"
        for key in sorted(set(bop) | set(cop)):
            if key in ("parameters", "requestBody", "responses"):
                continue
            if _same(bop.get(key, MISSING), cop.get(key, MISSING)):
                continue
            if key == "operationId":
                self.report.add(BREAKING, "operation-id-changed", NO_DIRECTION, op, "", op)
            elif key in OP_DOC_KEYS or key.startswith("x-"):
                self.report.add(ADDITIVE, "doc-text-changed", NO_DIRECTION, op, key, op)
            else:
                self.report.add(BREAKING, "operation-keyword-changed", NO_DIRECTION, op, key, op)
        self._parameters(op, path, bop, cop, bpath, cpath)
        self._request_body(op, bop, cop)
        self._responses(op, bop, cop)

    def _parameters(
        self,
        op: str,
        path: str,
        bop: Mapping[str, Any],
        cop: Mapping[str, Any],
        bpath: Mapping[str, Any],
        cpath: Mapping[str, Any],
    ) -> None:
        bparams = _param_index(self.b, bpath, bop)
        cparams = _param_index(self.c, cpath, cop)
        for key in sorted(set(bparams) - set(cparams)):
            self.report.add(BREAKING, "request-parameter-removed", REQUEST, _ploc(op, key), "", op)
        for key in sorted(set(cparams) - set(bparams)):
            required = _required(cparams[key], key)
            kind = (
                "request-parameter-added-required"
                if required
                else "request-parameter-added-optional"
            )
            self.report.add(
                BREAKING if required else ADDITIVE, kind, REQUEST, _ploc(op, key), "", op
            )
        for key in sorted(set(bparams) & set(cparams)):
            bp, cp = bparams[key], cparams[key]
            ploc = _ploc(op, key)
            breq, creq = _required(bp, key), _required(cp, key)
            if not breq and creq:
                self.report.add(
                    BREAKING, "request-parameter-optional-to-required", REQUEST, ploc, "", op
                )
            elif breq and not creq:
                self.report.add(
                    ADDITIVE, "request-parameter-required-to-optional", REQUEST, ploc, "", op
                )
            for name in sorted((set(bp) | set(cp)) - PARAM_HANDLED_KEYS):
                if _same(bp.get(name, MISSING), cp.get(name, MISSING)):
                    continue
                self.report.add(BREAKING, "parameter-keyword-changed", REQUEST, ploc, name, op)
            for name in sorted(PARAM_DOC_KEYS):
                if not _same(bp.get(name, MISSING), cp.get(name, MISSING)):
                    self.report.add(ADDITIVE, "doc-text-changed", REQUEST, ploc, name, op)
            bschema, cschema = bp.get("schema", MISSING), cp.get("schema", MISSING)
            if bschema is MISSING or cschema is MISSING:
                if not _same(bschema, cschema):
                    self.report.add(BREAKING, "parameter-schema-changed", REQUEST, ploc, "", op)
            else:
                self._cmp(REQUEST, _norm(self.b, bschema), _norm(self.c, cschema), ploc, op)

    def _request_body(self, op: str, bop: Mapping[str, Any], cop: Mapping[str, Any]) -> None:
        bbody = _deref(self.b, bop.get("requestBody", MISSING), "requestBodies")
        cbody = _deref(self.c, cop.get("requestBody", MISSING), "requestBodies")
        loc = f"{op} requestBody"
        if bbody is MISSING and cbody is MISSING:
            return
        if bbody is MISSING:
            required = bool(_mapping(cbody, loc).get("required", False))
            if required:
                self.report.add(BREAKING, "request-body-added-required", REQUEST, loc, "", op)
            else:
                self.report.add(ADDITIVE, "request-body-added-optional", REQUEST, loc, "", op)
            return
        if cbody is MISSING:
            self.report.add(BREAKING, "request-body-removed", REQUEST, loc, "", op)
            return
        bb, cb = _mapping(bbody, loc), _mapping(cbody, loc)
        breq, creq = bool(bb.get("required", False)), bool(cb.get("required", False))
        if not breq and creq:
            self.report.add(BREAKING, "request-body-optional-to-required", REQUEST, loc, "", op)
        elif breq and not creq:
            self.report.add(ADDITIVE, "request-body-required-to-optional", REQUEST, loc, "", op)
        self._media(REQUEST, op, loc, bb, cb, "request-media-type", BREAKING)
        for key in sorted((set(bb) | set(cb)) - {"content", "required"}):
            if _same(bb.get(key, MISSING), cb.get(key, MISSING)):
                continue
            if key == "description":
                self.report.add(ADDITIVE, "doc-text-changed", REQUEST, loc, key, op)
            else:
                self.report.add(BREAKING, "request-body-keyword-changed", REQUEST, loc, key, op)

    def _responses(self, op: str, bop: Mapping[str, Any], cop: Mapping[str, Any]) -> None:
        bres = _mapping(bop.get("responses"), f"{op} responses")
        cres = _mapping(cop.get("responses"), f"{op} responses")
        for code in sorted(set(bres) - set(cres)):
            self.report.add(BREAKING, "response-status-removed", RESPONSE, f"{op} {code}", "", op)
        for code in sorted(set(cres) - set(bres)):
            self.report.add(ADDITIVE, "response-status-added", RESPONSE, f"{op} {code}", "", op)
        for code in sorted(set(bres) & set(cres)):
            self._response(op, code, bres[code], cres[code])

    def _response(self, op: str, code: str, braw: Any, craw: Any) -> None:
        loc = f"{op} {code}"
        bresp = _mapping(_deref(self.b, braw, "responses"), loc)
        cresp = _mapping(_deref(self.c, craw, "responses"), loc)
        bh = _mapping(bresp.get("headers"), f"{loc} headers")
        ch = _mapping(cresp.get("headers"), f"{loc} headers")
        for name in sorted(set(bh) - set(ch)):
            self.report.add(BREAKING, "response-header-removed", RESPONSE, loc, name, op)
        for name in sorted(set(ch) - set(bh)):
            self.report.add(ADDITIVE, "response-header-added", RESPONSE, loc, name, op)
        for name in sorted(set(bh) & set(ch)):
            hloc = f"{loc} header {name}"
            bhead, chead = _mapping(bh[name], hloc), _mapping(ch[name], hloc)
            if bool(bhead.get("required", False)) and not bool(chead.get("required", False)):
                self.report.add(
                    BREAKING, "response-header-required-to-optional", RESPONSE, hloc, "", op
                )
            elif not bhead.get("required", False) and chead.get("required", False):
                self.report.add(
                    ADDITIVE, "response-header-optional-to-required", RESPONSE, hloc, "", op
                )
            if "schema" in bhead and "schema" in chead:
                self._cmp(
                    RESPONSE,
                    _norm(self.b, bhead["schema"]),
                    _norm(self.c, chead["schema"]),
                    hloc,
                    op,
                )
            elif not _same(bhead.get("schema", MISSING), chead.get("schema", MISSING)):
                self.report.add(BREAKING, "response-header-schema-changed", RESPONSE, hloc, "", op)
        self._media(RESPONSE, op, loc, bresp, cresp, "response-media-type", BREAKING)
        for key in sorted((set(bresp) | set(cresp)) - {"content", "headers"}):
            if _same(bresp.get(key, MISSING), cresp.get(key, MISSING)):
                continue
            if key == "description":
                self.report.add(ADDITIVE, "doc-text-changed", RESPONSE, loc, key, op)
            else:
                self.report.add(BREAKING, "response-keyword-changed", RESPONSE, loc, key, op)

    def _media(
        self,
        direction: str,
        op: str,
        loc: str,
        bobj: Mapping[str, Any],
        cobj: Mapping[str, Any],
        prefix: str,
        removed_cls: str,
    ) -> None:
        bcontent = _mapping(bobj.get("content"), f"{loc} content")
        ccontent = _mapping(cobj.get("content"), f"{loc} content")
        for media in sorted(set(bcontent) - set(ccontent)):
            self.report.add(removed_cls, f"{prefix}-removed", direction, f"{loc} {media}", "", op)
        for media in sorted(set(ccontent) - set(bcontent)):
            self.report.add(ADDITIVE, f"{prefix}-added", direction, f"{loc} {media}", "", op)
        for media in sorted(set(bcontent) & set(ccontent)):
            mloc = f"{loc} {media}"
            bmedia = _mapping(bcontent[media], mloc)
            cmedia = _mapping(ccontent[media], mloc)
            for key in sorted((set(bmedia) | set(cmedia)) - {"schema", "example", "examples"}):
                if not _same(bmedia.get(key, MISSING), cmedia.get(key, MISSING)):
                    self.report.add(BREAKING, "media-keyword-changed", direction, mloc, key, op)
            if "example" in bmedia or "example" in cmedia or "examples" in bmedia:
                if not _same(bmedia.get("examples"), cmedia.get("examples")):
                    self.report.add(ADDITIVE, "doc-text-changed", direction, mloc, "examples", op)
            if "schema" in bmedia and "schema" in cmedia:
                self._cmp(
                    direction,
                    _norm(self.b, bmedia["schema"]),
                    _norm(self.c, cmedia["schema"]),
                    mloc,
                    op,
                )
            elif not _same(bmedia.get("schema", MISSING), cmedia.get("schema", MISSING)):
                self.report.add(BREAKING, "media-schema-changed", direction, mloc, "", op)

    # ----------------------------------------------------------------- components

    def _components(self) -> None:
        bcomp, ccomp = self.b.components, self.c.components
        for section in sorted((set(bcomp) | set(ccomp)) - {"schemas"}):
            if not _same(bcomp.get(section, MISSING), ccomp.get(section, MISSING)):
                loc = f"components.{section}"
                self.report.add(BREAKING, "component-section-changed", NO_DIRECTION, loc, section)
        bs, cs = self.b.schemas, self.c.schemas
        for name in sorted(set(bs) - set(cs)):
            loc = f"components.schemas.{name}"
            self.report.add(BREAKING, "component-removed", NO_DIRECTION, loc, name)
        for name in sorted(set(cs) - set(bs)):
            loc = f"components.schemas.{name}"
            self.report.add(ADDITIVE, "component-added", NO_DIRECTION, loc, name)
        for name in sorted(set(bs) & set(cs)):
            if _same(bs[name], cs[name]) or name in self.same_name:
                continue
            loc = f"components.schemas.{name}"
            if name in self.b.touched:
                self.report.add(BREAKING, "component-changed-unverified", NO_DIRECTION, loc, name)
            else:
                self.report.add(ADDITIVE, "component-changed-unreached", NO_DIRECTION, loc, name)

    # ----------------------------------------------------------------- schemas

    def _cmp(self, direction: str, b: _Node, c: _Node, loc: str, op: str) -> None:
        if b.name and c.name and b.name != c.name:
            self.report.add(ADDITIVE, "ref-renamed", direction, loc, f"{b.name} -> {c.name}", op)
        if b.name is not None and b.name == c.name:
            self.same_name.add(b.name)
        if b.name or c.name:
            loc = f"components.schemas.{c.name or b.name}"
        key = (b.identity(), c.identity())
        if key in self._stack:
            return
        self._stack.append(key)
        try:
            self._nullable(direction, b, c, loc, op)
            if b.variants is not None or c.variants is not None:
                self._unions(direction, b, c, loc, op)
                if b.variants is None or c.variants is None:
                    return
            self._schema(direction, b, c, loc, op)
        finally:
            self._stack.pop()

    def _nullable(self, d: str, b: _Node, c: _Node, loc: str, op: str) -> None:
        if b.nullable == c.nullable:
            return
        if d == RESPONSE:
            if c.nullable:
                self.report.add(BREAKING, "response-nullable-added", d, loc, "", op)
            else:
                self.report.add(ADDITIVE, "response-nullable-removed", d, loc, "", op)
        elif c.nullable:
            self.report.add(ADDITIVE, "request-nullable-added", d, loc, "", op)
        else:
            self.report.add(BREAKING, "request-nullable-removed", d, loc, "", op)

    def _unions(self, d: str, b: _Node, c: _Node, loc: str, op: str) -> None:
        if b.variants is not None and c.variants is not None:
            bmap = {v.identity(): v for v in b.variants}
            cmap = {v.identity(): v for v in c.variants}
            for key in sorted(set(bmap) - set(cmap)):
                self.report.add(BREAKING, f"{d}-union-variant-removed", d, loc, key[:120], op)
            for key in sorted(set(cmap) - set(bmap)):
                cls = BREAKING if d == RESPONSE else ADDITIVE
                self.report.add(cls, f"{d}-union-variant-added", d, loc, key[:120], op)
            for key in sorted(set(bmap) & set(cmap)):
                self._cmp(d, bmap[key], cmap[key], loc, op)
            return
        if b.variants is not None:
            kind = "response-union-removed" if d == RESPONSE else "request-union-narrowed"
            self.report.add(BREAKING, kind, d, loc, "", op)
            return
        assert c.variants is not None
        if d == RESPONSE:
            self.report.add(BREAKING, "response-union-introduced", d, loc, "", op)
        elif b.identity() in {v.identity() for v in c.variants}:
            self.report.add(ADDITIVE, "request-union-widened", d, loc, "", op)
        else:
            self.report.add(BREAKING, "request-union-introduced", d, loc, "", op)

    def _schema(self, d: str, b: _Node, c: _Node, loc: str, op: str) -> None:
        bs, cs = b.schema, c.schema
        self._type(d, bs, cs, loc, op)
        self._format(d, bs, cs, loc, op)
        self._enum(d, bs, cs, loc, op)
        self._pattern(d, bs, cs, loc, op)
        self._unique(d, bs, cs, loc, op)
        self._default(d, bs, cs, loc, op)
        self._bounds(d, bs, cs, loc, op)
        self._object(d, b, c, loc, op)
        self._items(d, b, c, loc, op)
        for key in sorted(set(bs) | set(cs)):
            if key in HANDLED_SCHEMA_KEYS or key in ("required", "properties"):
                continue
            if _same(bs.get(key, MISSING), cs.get(key, MISSING)):
                continue
            if key in DOC_KEYS or key.startswith("x-"):
                self.report.add(ADDITIVE, "doc-text-changed", d, loc, key, op)
            else:
                self.report.add(BREAKING, "schema-keyword-changed", d, loc, key, op)

    def _type(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        bt, ct = _types(bs), _types(cs)
        if bt == ct:
            return
        detail = f"{sorted(bt)} -> {sorted(ct)}"
        if d == RESPONSE:
            self.report.add(BREAKING, "response-type-changed", d, loc, detail, op)
        elif not bt:
            self.report.add(BREAKING, "request-type-constrained", d, loc, detail, op)
        elif all(_accepts(ct, t) for t in bt):
            self.report.add(ADDITIVE, "request-type-widened", d, loc, detail, op)
        else:
            self.report.add(BREAKING, "request-type-changed", d, loc, detail, op)

    def _format(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        bf, cf = bs.get("format", MISSING), cs.get("format", MISSING)
        if _same(bf, cf):
            return
        detail = f"{_show(bf)} -> {_show(cf)}"
        if d == RESPONSE:
            self.report.add(BREAKING, "response-format-changed", d, loc, detail, op)
        elif cf is MISSING:
            self.report.add(ADDITIVE, "request-format-removed", d, loc, detail, op)
        elif bf is MISSING:
            self.report.add(BREAKING, "request-format-added", d, loc, detail, op)
        else:
            self.report.add(BREAKING, "request-format-changed", d, loc, detail, op)

    def _enum(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        be, ce = _enum_map(bs), _enum_map(cs)
        if be is None and ce is None:
            return
        if be is None or ce is None:
            if be is None:
                assert ce is not None
                self.report.add(
                    BREAKING, f"{d}-enum-introduced", d, loc, _show(list(ce.values())), op
                )
            elif d == RESPONSE:
                self.report.add(
                    BREAKING, "response-enum-removed", d, loc, _show(list(be.values())), op
                )
            else:
                self.report.add(
                    ADDITIVE, "request-enum-removed", d, loc, _show(list(be.values())), op
                )
            return
        for key in sorted(set(be) - set(ce)):
            self.report.add(BREAKING, f"{d}-enum-value-removed", d, loc, key, op)
        for key in sorted(set(ce) - set(be)):
            self.report.add(ADDITIVE, f"{d}-enum-value-added", d, loc, key, op)

    def _pattern(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        bp, cp = bs.get("pattern", MISSING), cs.get("pattern", MISSING)
        if _same(bp, cp):
            return
        detail = f"{_show(bp)} -> {_show(cp)}"
        if bp is MISSING:
            cls = ADDITIVE if d == RESPONSE else BREAKING
            self.report.add(cls, f"{d}-pattern-added", d, loc, detail, op)
        elif cp is MISSING:
            cls = BREAKING if d == RESPONSE else ADDITIVE
            self.report.add(cls, f"{d}-pattern-removed", d, loc, detail, op)
        else:
            self.report.add(BREAKING, f"{d}-pattern-changed", d, loc, detail, op)

    def _unique(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        bu, cu = bool(bs.get("uniqueItems", False)), bool(cs.get("uniqueItems", False))
        if bu == cu:
            return
        if d == REQUEST:
            if cu:
                self.report.add(BREAKING, "request-unique-items-required", d, loc, "", op)
            else:
                self.report.add(ADDITIVE, "request-unique-items-relaxed", d, loc, "", op)
        elif cu:
            self.report.add(ADDITIVE, "response-unique-items-guaranteed", d, loc, "", op)
        else:
            self.report.add(BREAKING, "response-unique-items-dropped", d, loc, "", op)

    def _default(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        bd, cd = bs.get("default", MISSING), cs.get("default", MISSING)
        if _same(bd, cd):
            return
        detail = f"{_show(bd)} -> {_show(cd)}"
        if d == REQUEST:
            self.report.add(BREAKING, "request-default-changed", d, loc, detail, op)
        else:
            self.report.add(ADDITIVE, "response-default-changed", d, loc, detail, op)

    def _bounds(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        for key in sorted(BOUND_LOWER | BOUND_UPPER):
            bv, cv = bs.get(key, MISSING), cs.get(key, MISSING)
            if _same(bv, cv):
                continue
            detail = f"{key}: {_show(bv)} -> {_show(cv)}"
            if bv is not MISSING and cv is not MISSING and not _is_number(bv, cv):
                self.report.add(BREAKING, f"{d}-constraint-changed", d, loc, detail, op)
                continue
            if bv is MISSING:
                tighter = True
            elif cv is MISSING:
                tighter = False
            elif key in BOUND_LOWER:
                tighter = cv > bv
            else:
                tighter = cv < bv
            if d == REQUEST:
                if tighter:
                    self.report.add(BREAKING, "request-constraint-tightened", d, loc, detail, op)
                else:
                    self.report.add(ADDITIVE, "request-constraint-relaxed", d, loc, detail, op)
            elif tighter:
                self.report.add(ADDITIVE, "response-constraint-tightened", d, loc, detail, op)
            else:
                self.report.add(BREAKING, "response-constraint-loosened", d, loc, detail, op)

    def _object(self, d: str, b: _Node, c: _Node, loc: str, op: str) -> None:
        bs, cs = b.schema, c.schema
        bprops = _mapping(bs.get("properties"), f"{loc}.properties")
        cprops = _mapping(cs.get("properties"), f"{loc}.properties")
        breq = set(bs.get("required") or [])
        creq = set(cs.get("required") or [])
        for name in sorted(bprops):
            ploc = f"{loc}.properties.{name}"
            if name not in cprops:
                kind = "response-property-removed" if d == RESPONSE else "request-property-removed"
                self.report.add(BREAKING, kind, d, ploc, "", op)
                continue
            self._cmp(d, _norm(self.b, bprops[name]), _norm(self.c, cprops[name]), ploc, op)
            if d == RESPONSE:
                if name in breq and name not in creq:
                    self.report.add(
                        BREAKING, "response-property-required-to-optional", d, ploc, "", op
                    )
                elif name not in breq and name in creq:
                    self.report.add(
                        ADDITIVE, "response-property-optional-to-required", d, ploc, "", op
                    )
            elif name not in breq and name in creq:
                self.report.add(BREAKING, "request-property-optional-to-required", d, ploc, "", op)
            elif name in breq and name not in creq:
                self.report.add(ADDITIVE, "request-property-required-to-optional", d, ploc, "", op)
        for name in sorted(set(cprops) - set(bprops)):
            ploc = f"{loc}.properties.{name}"
            required = name in creq
            if d == RESPONSE:
                detail = "required" if required else "optional"
                self.report.add(ADDITIVE, "response-property-added", d, ploc, detail, op)
            elif required:
                self.report.add(BREAKING, "request-property-added-required", d, ploc, "", op)
            else:
                self.report.add(ADDITIVE, "request-property-added-optional", d, ploc, "", op)
        self._additional(d, bs, cs, loc, op)

    def _additional(
        self, d: str, bs: Mapping[str, Any], cs: Mapping[str, Any], loc: str, op: str
    ) -> None:
        bk, bv = _ap_kind(bs)
        ck, cv = _ap_kind(cs)
        aloc = f"{loc}.additionalProperties"
        if bk == "schema" and ck == "schema":
            self._cmp(d, _norm(self.b, bv), _norm(self.c, cv), aloc, op)
            return
        if bk == ck:
            return
        if bk != "schema" and ck != "schema":
            if d == RESPONSE:
                self.report.add(
                    ADDITIVE, "response-additional-properties-toggled", d, aloc, f"{bk} -> {ck}", op
                )
            elif ck == "closed":
                self.report.add(BREAKING, "request-additional-properties-closed", d, aloc, "", op)
            else:
                self.report.add(ADDITIVE, "request-additional-properties-opened", d, aloc, "", op)
            return
        if ck == "schema":
            if d == RESPONSE or bk == "open":
                kind = f"{d}-additional-properties-constrained"
                self.report.add(BREAKING, kind, d, aloc, "", op)
            else:
                self.report.add(ADDITIVE, "request-additional-properties-typed", d, aloc, "", op)
            return
        if d == RESPONSE:
            self.report.add(
                BREAKING, "response-additional-properties-value-removed", d, aloc, "", op
            )
        elif ck == "closed":
            self.report.add(BREAKING, "request-additional-properties-closed", d, aloc, "", op)
        else:
            self.report.add(
                ADDITIVE, "request-additional-properties-unconstrained", d, aloc, "", op
            )

    def _items(self, d: str, b: _Node, c: _Node, loc: str, op: str) -> None:
        bi, ci = b.schema.get("items", MISSING), c.schema.get("items", MISSING)
        if bi is MISSING and ci is MISSING:
            return
        iloc = f"{loc}.items"
        if bi is MISSING:
            self.report.add(BREAKING, f"{d}-items-introduced", d, iloc, "", op)
        elif ci is MISSING:
            if d == RESPONSE:
                self.report.add(BREAKING, "response-items-removed", d, iloc, "", op)
            else:
                self.report.add(ADDITIVE, "request-items-removed", d, iloc, "", op)
        elif isinstance(bi, Mapping | bool) and isinstance(ci, Mapping | bool):
            self._cmp(d, _norm(self.b, bi), _norm(self.c, ci), iloc, op)
        elif not _same(bi, ci):
            self.report.add(BREAKING, "items-changed", d, iloc, "", op)


def _is_number(*values: Any) -> bool:
    return all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)


def _methods(item: Any) -> list[str]:
    if not isinstance(item, Mapping):
        raise ValueError("path item must be an object")
    return [m for m in HTTP_METHODS if m in item]


def _param_index(
    side: _Side, path_item: Mapping[str, Any], op: Mapping[str, Any]
) -> dict[tuple[str, str], Mapping[str, Any]]:
    index: dict[tuple[str, str], Mapping[str, Any]] = {}
    for raw in [*(path_item.get("parameters") or []), *(op.get("parameters") or [])]:
        param = _mapping(_deref(side, raw, "parameters"), "parameter")
        index[(str(param["name"]), str(param["in"]))] = param
    return index


def _required(param: Mapping[str, Any], key: tuple[str, str]) -> bool:
    return bool(param.get("required", key[1] == "path"))


def _ploc(op: str, key: tuple[str, str]) -> str:
    return f"{op} parameter {key[1]}:{key[0]}"


def _check_refs(node: Any, components: Mapping[str, Any], label: str) -> None:
    """Every ``$ref`` in the document, including new operations, must resolve locally."""
    if isinstance(node, Mapping):
        ref = node.get("$ref")
        if isinstance(ref, str):
            parts = ref.split("/")
            if len(parts) != 4 or parts[:2] != ["#", "components"] or parts[2] not in REF_SECTIONS:
                raise ValueError(f"{label}: unsupported $ref {ref!r}")
            section = _mapping(components.get(parts[2]), f"{label} components.{parts[2]}")
            if parts[3] not in section:
                raise ValueError(f"{label}: unresolvable $ref {ref!r}")
        for value in node.values():
            _check_refs(value, components, label)
    elif isinstance(node, list):
        for value in node:
            _check_refs(value, components, label)


def _check_ref_chains(schemas: Mapping[str, Any], label: str) -> None:
    """A component that is only a $ref chain must not loop back on itself."""
    for name in sorted(schemas):
        current, visited = name, {name}
        while isinstance(schemas[current], Mapping) and isinstance(
            schemas[current].get("$ref"), str
        ):
            nxt = _ref_name(schemas[current]["$ref"])
            if nxt in visited:
                raise ValueError(f"{label}: cyclic $ref chain through {nxt}")
            visited.add(nxt)
            current = nxt


def compare_documents(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> list[Change]:
    """Classify every difference between two OpenAPI documents (sorted, deduplicated)."""
    for label, doc in (("baseline", baseline), ("current", current)):
        if not isinstance(doc, Mapping) or not isinstance(doc.get("paths"), Mapping):
            raise ValueError(f"{label} is not an OpenAPI document with a paths object")
        components = _mapping(doc.get("components"), f"{label} components")
        _check_refs(doc, components, label)
        _check_ref_chains(_mapping(components.get("schemas"), f"{label} schemas"), label)
    return _Walker(baseline, current).run()


def summarize(changes: list[Change]) -> dict[str, int]:
    return {
        ADDITIVE: sum(1 for ch in changes if ch.cls == ADDITIVE),
        BREAKING: sum(1 for ch in changes if ch.cls == BREAKING),
    }


def _load(path: Path) -> Mapping[str, Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, Mapping):
        raise ValueError(f"{path}: top-level JSON value must be an object")
    return loaded


def _render_text(baseline: Path, current: Path, changes: list[Change]) -> str:
    counts = summarize(changes)
    lines = [
        "OpenAPI backward compatibility (scripts/openapi_compat.py)",
        f"baseline: {baseline}",
        f"current:  {current}",
        f"BREAKING: {counts[BREAKING]}",
        f"ADDITIVE: {counts[ADDITIVE]}",
    ]
    for ch in changes:
        parts = [f"{ch.cls:<8}", f"{ch.kind}", ch.direction, ch.location]
        line = " ".join(parts)
        if ch.detail:
            line += f" | {ch.detail}"
        if ch.ops:
            line += f" | ops: {'; '.join(ch.ops)}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenAPI backward-compatibility diff (S11-017c).")
    parser.add_argument("baseline", type=Path, help="baseline OpenAPI JSON (Stage 1)")
    parser.add_argument("current", type=Path, help="current OpenAPI JSON")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        changes = compare_documents(_load(args.baseline), _load(args.current))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        payload = {
            "baseline": str(args.baseline),
            "current": str(args.current),
            "summary": summarize(changes),
            "changes": [ch.as_dict() for ch in changes],
        }
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(_render_text(args.baseline, args.current, changes))
    return 1 if summarize(changes)[BREAKING] else 0


if __name__ == "__main__":
    sys.exit(main())
