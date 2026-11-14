# DKMS-015 acceptance coverage (S11-015f)

Maps each DKMS-015 acceptance bullet (design v0.3.0 and
`docs/plan/DKMS_Stage1.1_Implementation_Issues.md`) to the tests that cover it. Paths are relative to
the repository root. "New" marks the one test module added by S11-015f,
`tests/integration/test_currency_chain_s11_015f.py`. Every other test was written in S11-015b to
S11-015e.

The performance bullet is out of scope for this map. It was moved to the backlog (performance,
user-led) and is NOT MEASURED.

## Map

### 1. v1 hit during v2 QUEUED: `is_latest_version: false`, `newer_version_status: QUEUED`

- `tests/integration/test_currency_s11_015b.py::test_older_hit_names_the_state_of_the_newer_revision[QUEUED]`
- New: `tests/integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published`
  (v2 uploaded over HTTP, then searched)

### 2. v1 hit during v2 PROCESSING: `newer_version_status: PROCESSING`

- `tests/integration/test_currency_s11_015b.py::test_older_hit_names_the_state_of_the_newer_revision[PROCESSING]`
- New: `tests/integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published`
  (v2 claimed by the real queue, then searched over HTTP)

### 3. v2 fails terminally: v1 hit shows `newer_version_status: FAILED`

- `tests/integration/test_currency_s11_015b.py::test_older_hit_names_the_state_of_the_newer_revision[FAILED]`
- New: `tests/integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published`
  (non-retryable failure through the queue, then searched over HTTP)

### 4. After v2 is published the flags disappear (latest hit, no newer status, stale count 0)

- `tests/integration/test_currency_s11_015b.py::test_after_the_newer_revision_is_published_the_hit_is_latest_without_a_newer_status`
- `tests/integration/test_currency_s11_015b.py::test_historical_hit_after_publish_is_not_latest_and_omits_newer_status`
- New: `tests/integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published`
  (reindex over HTTP, publication, then search and `GET /v1/documents/{id}`)

### 5. Unit mapping of every index status to a newer-version state

- `tests/unit/test_currency.py::test_newer_version_status_maps_every_index_status`
- `tests/unit/test_currency.py::test_missing_or_unknown_status_maps_to_nothing`

### 6. REPEALS from a readable document: `legally_superseded: true` on the target

- `tests/integration/test_legally_superseded_s11_015d.py::test_a_readable_repealing_source_sets_the_flag_and_counts_the_target`

### 7. Only SUPERSEDES and REPEALS set the flag (AMENDS and RELATED never do)

- `tests/integration/test_legally_superseded_s11_015d.py::test_only_superseding_relation_types_set_the_flag`
- `tests/unit/test_currency.py::test_legally_superseded_is_omitted_when_false_and_present_when_true`

### 8. Source PRIVATE to another user: the flag is absent (no key, no count, no leak)

- `tests/integration/test_legally_superseded_s11_015d.py::test_a_source_the_caller_cannot_read_leaves_no_trace`
- `tests/integration/test_legally_superseded_s11_015d.py::test_the_source_is_judged_by_the_document_read_predicate[other_member_hidden]`
- `tests/security/test_authorization_sql.py::test_aliased_document_predicate_is_the_same_authority_on_the_alias`

### 9. Source visibility flip is seen on the next request (TENANT gives the flag, PRIVATE removes it)

- `tests/integration/test_legally_superseded_s11_015d.py::test_a_tenant_flip_of_the_source_is_visible_on_the_next_request`

### 10. Invalid date range on upload returns 422 and creates nothing

- `tests/integration/test_validity_relations_s11_015c.py::test_upload_with_a_reversed_range_is_422_and_creates_nothing`
- `tests/unit/test_validity_relations_s11_015c.py::test_validity_range_refuses_valid_to_before_valid_from_with_the_field_name`

### 11. Invalid date range on PATCH returns 422 VALIDATION_ERROR (body range, and merged with stored)

- `tests/integration/test_validity_relations_s11_015c.py::test_patch_range_is_checked_against_the_stored_values_and_refused_with_422`
- `tests/unit/test_validity_relations_s11_015c.py::test_patch_with_a_bad_range_in_the_body_is_422_before_the_service`
- `tests/unit/test_validity_relations_s11_015c.py::test_patch_range_refused_by_the_service_is_a_422_validation_problem`

### 12. Inverted PATCH range over HTTP changes no state (New)

- New: `tests/integration/test_currency_chain_s11_015f.py::test_inverted_validity_range_over_http_is_422_and_changes_no_state`
  (stored dates, `row_revision` and audit rows unchanged; the search block still shows the old dates)

### 13. Currency fields add less than 10% to hybrid-search p95 on the pilot corpus

- MOVED TO BACKLOG (performance, user-led), NOT MEASURED. No test in S11-015f measures it.

## Gaps closed by S11-015f

Rows 1 to 4 were covered at the service level only (`search_cited` and `ReadService`, with uploads and
publication done by the services). The chain module adds the HTTP path for uploads and the reindex
route:

- `test_http_chain_v2_queued_processing_failed_then_published` uploads v1 and v2 through
  `POST /v1/documents` and `POST /v1/documents/{id}/versions`, claims and fails v2 through the real
  queue, reindexes it through `POST .../reindex`, publishes it, and reads every state through
  `POST /v1/knowledge/search` and `GET /v1/documents/{id}`.
- `test_inverted_validity_range_over_http_is_422_and_changes_no_state` covers row 12. The 015c tests
  check the 422 and the audit rows, but not that the stored dates and the search block are unchanged
  after a refused PATCH.

No other gap was found. The REPEALS, PRIVATE-source and PATCH-range cases were already covered.

## Not in this map

- Performance (row 13): see the backlog entry. The `legally_superseded` EXISTS plan at tenant scale
  (ADR-014 S11-015d addendum) remains unmeasured.
- Hybrid mode end to end: no test here, and hybrid is not run in this change.
