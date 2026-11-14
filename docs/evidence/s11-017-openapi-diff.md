# S11-017c evidence: OpenAPI backward compatibility, Stage 1 to Stage 1.1

Ticket: S11-017c (design v0.3.0 DKMS-017 and the section 15.3.1 row "Backward compatibility: Stage 1
client test suite and OpenAPI diff -> No breaking change"). This file is evidence. It does not accept
the ticket; the driver decides. No production code, migration or API changed in this ticket.

Result: **0 BREAKING, 36 ADDITIVE** (schema level). Behavioural compatibility is a separate check and is
reported in `docs/evidence/s11-017-stage1-client.md`.

## 1. Method

| Item | Value |
|---|---|
| Baseline | `git show f05e781:docs/openapi.json`, the last commit at migration head 0004 (before Stage 1.1). Copied verbatim to `tests/fixtures/openapi_stage1_f05e781.json`; sha256 `37a65f1bdc8b9286a53c81eb53bf9b9b49512cb229255ca66b10d7641e747065` (checked by a unit test) |
| Current | `docs/openapi.json` at the working tree of this ticket (sha256 `6226d62f7da0dd56b03ee9d2f16a5cb7dde86f9bd4667b7d55a1117bdd1c3d3d`). `make repo-checks` confirms it equals the document generated from the application |
| Tool | `scripts/openapi_compat.py`: Python standard library only; no network, no database, the application is not imported. The rules are in its module docstring |
| Direction | Every schema is judged as **response** (what the server sends: response bodies and headers) or **request** (what the server accepts: parameters and request bodies). The same schema change can be ADDITIVE in one direction and BREAKING in the other |
| Coverage | Every difference is reported once (deduplicated by location), and every difference is ADDITIVE or BREAKING. A keyword the rules do not cover is BREAKING (fail closed). A `$ref` that does not resolve, or a `$ref` cycle, exits 2 |
| Exit codes | 0 no BREAKING; 1 at least one BREAKING; 2 unreadable or unsupported input |

Commands and results (run in this ticket, from the repository root):

| Command | Exit | Result |
|---|---|---|
| `python -I scripts/openapi_compat.py tests/fixtures/openapi_stage1_f05e781.json docs/openapi.json` | 0 | `BREAKING: 0`, `ADDITIVE: 36` |
| `python -I scripts/openapi_compat.py docs/openapi.json docs/openapi.json` | 0 | `BREAKING: 0`, `ADDITIVE: 0` (identity) |
| `python -I scripts/openapi_compat.py docs/openapi.json tests/fixtures/openapi_stage1_f05e781.json` | 1 | `BREAKING: 31`, `ADDITIVE: 3` (sensitivity: the removals are detected) |
| `uv run --frozen pytest tests/unit/test_openapi_compat_s11_017c.py` | see section 6 | 112 tests: each rule in both directions, input errors, determinism, the real baseline |

A cross-check was made against the raw recursive JSON diff of the two documents: 34 raw differences
(one list counts as a single difference when its length changes). The 36 classified entries reconcile
with them: the 11 new component schemas, the new operation and paths, the 3 new 403 responses, and the
properties and parameters added to existing schemas.

## 2. Counts per class

| Class | Kind | Count |
|---|---|---|
| BREAKING | (none) | 0 |
| ADDITIVE | `component-added` (new named schema) | 11 |
| ADDITIVE | `response-property-added` (required or optional; includes required arrays gaining properties) | 8 |
| ADDITIVE | `request-property-added-optional` | 4 |
| ADDITIVE | `request-parameter-added-optional` | 3 |
| ADDITIVE | `response-status-added` (403) | 3 |
| ADDITIVE | `response-enum-value-added` (`CollectionVisibility` TENANT, `JobKind` REFRESH_LEXICAL) | 2 |
| ADDITIVE | `doc-text-changed` (model title and description, from the response model switch) | 2 |
| ADDITIVE | `path-added` (`/v1/documents/{document_id}/relations`, 3 methods) | 1 |
| ADDITIVE | `operation-added` (`PATCH /v1/documents/{document_id}`) | 1 |
| ADDITIVE | `ref-renamed` (`GET /v1/documents/{document_id}` 200: `DocumentDetailView` to `DocumentCurrencyDetailView`, structure compared) | 1 |
| | **Total** | **36** |

Stage 1.1 package mapping of the 36 entries: DKMS-011 (visibility) 10, DKMS-014 (lexical) 1,
DKMS-015 (currency, validity, relations) 25. DKMS-012, DKMS-013 and DKMS-016 add no schema element:
their surfaces are error-code strings, headers read outside the schema, and a CLI.

## 3. Additive changes grouped by endpoint

An entry that several operations reach is listed under each of them. The entry itself is counted once
in section 2. Entries are the tool's output, grouped by hand; `location` names the schema in
`components.schemas` or the path and status code.

### Shared components and document (no operation of their own)

New named schemas (`component-added`, package in brackets):

- `CollectionListScope` [011], `DocumentVisibilityPatch` [011, 015] (the PATCH body)
- `CurrencyView`, `DocumentCurrencyDetailView`, `NewerVersionStatus`, `ValidityStatus` [015]
- `RelationCreate`, `RelationDirection`, `RelationListView`, `RelationType`, `RelationView` [015]

### `GET /v1/collections` (DKMS-011)

- `request-parameter-added-optional` query `scope` (`mine`, `shared`, `all`; default `all`)
- `response-enum-value-added` `CollectionVisibility`: `TENANT`

### `POST /v1/collections` (DKMS-011)

- `request-property-added-optional` `CollectionCreate.visibility` (default `PRIVATE`)
- `response-enum-value-added` `CollectionVisibility`: `TENANT`
- `response-status-added` `403` (sharing gate, `HTTP_ERROR`)

### `GET /v1/collections/{collection_id}` (DKMS-011)

- `response-enum-value-added` `CollectionVisibility`: `TENANT`

### `PATCH /v1/collections/{collection_id}` (DKMS-011)

- `request-property-added-optional` `CollectionPatch.visibility`
- `response-enum-value-added` `CollectionVisibility`: `TENANT`
- `response-status-added` `403` (sharing gate, `HTTP_ERROR`)

### `GET /v1/collections/{collection_id}/documents` (DKMS-015)

- `response-property-added` `DocumentDetailView.valid_from` (required, nullable date)
- `response-property-added` `DocumentDetailView.valid_to` (required, nullable date)

### `GET /v1/documents` (DKMS-015)

- `request-parameter-added-optional` query `valid_on` (ISO date)
- `response-property-added` `DocumentDetailView.valid_from` and `valid_to` (required, nullable date)

### `POST /v1/documents` (DKMS-011)

- `response-status-added` `403` (`metadata.visibility` = `TENANT` refused by the sharing gate; nothing reserved)

### `GET /v1/documents/{document_id}` (DKMS-015)

- `ref-renamed` 200 `application/json`: `DocumentDetailView` to `DocumentCurrencyDetailView`. The new
  schema is compared structurally with the old one: every property of the old model is still present with
  the same type, format, nullability and enum values. What it adds is listed below.
- `response-property-added` `DocumentCurrencyDetailView.currency` (required; the currency block)
- `response-property-added` `DocumentCurrencyDetailView.valid_from` and `valid_to` (required, nullable date)
- `doc-text-changed` `DocumentCurrencyDetailView` `title` and `description` (the model names of the two classes)
- `request-parameter-added-optional` query `as_of` (ISO date)

### `PATCH /v1/documents/{document_id}` (DKMS-011, validity DKMS-015)

- `operation-added`: new operation. Its body (`DocumentVisibilityPatch`: optional `visibility`, `valid_from`,
  `valid_to`) and its 403, 412, 422 and 428 responses are new surface. The tool does not descend into a new
  operation: it is ADDITIVE as a whole.

### `POST /v1/documents/{document_id}/relations`, `GET` and `DELETE` on the same path (DKMS-015)

- `path-added` `/v1/documents/{document_id}/relations` with `GET`, `POST` and `DELETE`. New operations.

### `GET /v1/documents/{document_id}/processing` and `POST .../versions/{version_id}/reindex` (DKMS-014)

- `response-enum-value-added` `JobKind`: `REFRESH_LEXICAL` (one entry; listed under both operations)

### `POST /v1/knowledge/search` (DKMS-015)

- `request-property-added-optional` `SearchRequest.as_of`
- `request-property-added-optional` `SearchFiltersRequest.valid_on`
- `response-property-added` `SearchResponse.as_of` (required)
- `response-property-added` `SearchResponse.stale_result_count` (required)
- `response-property-added` `SearchResult.currency` (required; the currency block)

### Unchanged endpoints

`GET /health/live`, `GET /health/ready`, `GET .../versions`, `POST .../versions`, `GET .../versions/{version_id}/chunks`,
`GET .../versions/{version_id}/content`, `GET .../versions/{version_id}/extraction`, `DELETE` and
`GET` on `/v1/collections/{collection_id}/documents/...` membership, and `DELETE /v1/collections/{collection_id}`
have no schema difference.

## 4. The known changes, classified by the rules

No change was special-cased. Each one is an entry of section 3.

- **The GET document response model switched** (`DocumentDetailView` to `DocumentCurrencyDetailView`). The
  rules compare the two structures. Nothing of the old model is removed, retyped, made nullable or made
  optional, so the change is ADDITIVE: a ref rename, the new `currency` property, and the two validity
  properties. The model titles and descriptions differ, which is doc-text.
- **Required arrays gaining new response properties** (`DocumentDetailView`, `SearchResponse`,
  `SearchResult`, `DocumentCurrencyDetailView`). The rules judge the properties, not the array. Each new
  property is `response-property-added` (ADDITIVE). The array change itself is not reported separately.
- **Enum widened**: `CollectionVisibility` (`TENANT`) and `JobKind` (`REFRESH_LEXICAL`) are new values in
  responses, ADDITIVE by the explicit rule. `CollectionVisibility` is also a request enum (`CollectionCreate`,
  `CollectionPatch`); its request-side properties are new, so no request enum was narrowed.
- **PATCH body `visibility` no longer required.** This relaxation does not appear in the diff. The Stage 1
  baseline has no `PATCH /v1/documents/{document_id}` operation, so its body is new surface
  (`operation-added`). The rule for a body property that goes from required to optional is
  `request-property-required-to-optional` (ADDITIVE), and the unit tests cover that direction. Nothing in
  the baseline was relaxed in this way.
- **Constraints.** The diff contains no tightened request constraint. Each response-side and request-side
  constraint rule is covered by the unit tests.

## 5. Findings for the driver

1. **Null is allowed in the schema, refused by the server (new fields).** `DocumentVisibilityPatch.visibility`
   and `CollectionPatch.visibility` are `anyOf [enum, null]`. The server refuses `visibility: null` with
   `422` (`docs/api.md` says so), and the `DocumentVisibilityPatch` description says "never null". The
   schema therefore overstates what the server accepts. This is not a Stage 1 compatibility break (both
   fields are new), but a client generated from the schema could send null and receive a 422. Recommended:
   remove `null` from these two schemas before release. That is a change to the OpenAPI snapshot and to
   the route models, so it is a driver decision and was not made here. Removing null from a request
   property that existed in a baseline would be BREAKING under these rules; for a new field it is not.
2. **Headers read outside the schema are invisible to the diff.** `Content-Digest` (RFC 9530, S11-013c) is
   read by the upload receiver, and `docs/openapi.json` does not declare it (`grep -c -i content-digest`
   returns 0). The schema diff cannot classify it. It is documented in `docs/contracts.md` and, after this
   ticket, in `docs/api.md` (POST /v1/documents). Recommended for the next API ticket: declare it as an
   optional header parameter so the diff can see it.
3. **Operational default changed, not in the schema.** `DKMS_PARSER_TIMEOUT_SECONDS` default went from
   300 to 240 (ADR-014 addendum, deliberate). Parses longer than 240 seconds are now terminal
   `PARSE_TIMEOUT`. The ADR calls the code `PARSER_TIMEOUT`; the code and `docs/contracts.md` use
   `PARSE_TIMEOUT`. The ADR text should be corrected by the driver.
4. **Security is not in the document.** Neither document declares a `security` scheme (identity comes from
   trusted gateway headers). The diff cannot judge authentication changes. The tool would classify a new
   `security` keyword as BREAKING (`operation-keyword-changed`), but none exists in either document.

## 6. Tests

`tests/unit/test_openapi_compat_s11_017c.py` (112 tests, marker `unit`, run by `make test-unit`):

- one case per rule and direction for response schemas, request schemas, property presence, parameters,
  request and response bodies and media types, status codes and headers, paths and operations, components,
  document metadata and unknown keywords (fail closed);
- the same schema change judged in both directions (for example `nullable` added: BREAKING in a response,
  ADDITIVE in a request);
- input errors: an unresolvable `$ref`, a `$ref` outside `components/schemas`, a `$ref` cycle, a document
  without `paths`; CLI exit codes 0, 1 and 2 and the JSON output;
- determinism: two runs give the same ordered list;
- the real baseline: the fixture's sha256 is checked, the fixture is compared with `docs/openapi.json`,
  zero BREAKING is asserted, the ADDITIVE summary is printed (`pytest -s` shows it), and the known Stage 1.1
  surfaces are asserted present as ADDITIVE;
- the reversed comparison must detect the removals.

## 7. Limits

- Schema level only. The diff does not run requests, so it cannot show that a response value, an error
  code, a default or a status in a body behaves the same. Behaviour is in
  `docs/evidence/s11-017-stage1-client.md`.
- Headers read outside the schema, security, server URLs, and the content of examples are not judged by the
  schema rules (finding 2 and 4).
- A new operation is ADDITIVE as a whole. Its request and response details are not classified one by one.
- Documentation text (descriptions, titles, examples) is ADDITIVE with kind `doc-text-changed`. It cannot break a
  client, and the counts are kept to two classes as the ticket requires.
- The rules are conservative where the wire meaning cannot be proven from the schema (for example a changed
  `pattern`, a changed `multipleOf`, or any keyword the rules do not list). Such a change is BREAKING until
  someone reviews it. None occurred in this diff.
- The comparison is between two documents. It cannot prove that the baseline is the document Stage 1 clients
  were written against. That relies on the baseline commit (`f05e781`) being the last Stage 1 head, which the
  progress ledger records.
