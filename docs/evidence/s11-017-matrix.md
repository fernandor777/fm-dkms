# S11-017b requirement matrix: design v0.3.0 section 15.3 (Stage 1) and 15.3.1 (Stage 1.1)

Ticket: S11-017b (matrix, gates, flake list, helper cleanup). This file maps every requirement row of
design section 15.3 (18 rows, Stage 1, unchanged) and section 15.3.1 (13 rows, Stage 1.1) to the tests
that cover it, and records the result of the run performed here. It is evidence. It does not accept the
ticket or the release; the driver decides. Nothing is marked passed that was not run in this ticket.

Reading the table:

- "PASSED" means the test's own line `PASSED` appears in the log of the run named in the Command column.
  An e2e test is PASSED only if all three runs show PASSED. The per-test appendix (section 4) gives
  each reference and its source log.
- "NOT RUN" means not executed here, with the reason. "NOT RUNNABLE HERE" was not needed: every
  gate that could be run was run.
- Rows that need real models were run with real models (`make test-ml`: the golden corpus in `eval/`,
  35 documents and 80 queries, BAAI/bge-m3 revision 5617a9f6, Docling, Tesseract). Their results are the results of that run only.
- Performance is not a matrix row in design section 15.3. The backlog performance items are listed in
  section 3: MOVED TO BACKLOG by the user, NOT MEASURED.

Logs: gate and matrix outputs are in `.ci-logs/s11-017b/` (git-ignored). The verify run that produced
the integration and e2e results is `.ci-logs/verify-1794682073-3721246/` (`summary.txt`, one log per
step). The e2e run logs are in `.ci-logs/dkms-e2e-1794682525-3744000/`. The real-model report is
`.ci-logs/dkms-eval-1794683427-3768840/eval-reports/report.json`.

## 0. Gate runs and exit codes

| Gate | Command | Exit | Counts and result | Log |
|---|---|---|---|---|
| Fail-closed release gate | `make verify` | 0 | check 0; test-unit 2889 passed, 1 warning; test-integration 1197 passed, 1 deselected, 1 warning, teardown 0; test-e2e 3 of 3 runs green, 706 passed each, log hygiene 0, teardown 0 | `.ci-logs/verify-1794682073-3721246/summary.txt` |
| check (step of verify) | `make check` | 0 | ruff check and format (379 files), mypy (153 source files), lock, migration checksums (22 entries) | verify `check.log` |
| test-unit (step of verify) | `make test-unit` | 0 | 2889 passed, 1 warning | verify `test-unit.log` |
| test-integration (step of verify) | `make test-integration` | 0 | 1197 passed, 1 deselected (`test_real_worker_process`, ml marker), 1 warning; compose teardown 0 | verify `test-integration.log` |
| test-e2e (step of verify) | `make test-e2e` | 0 | 3 of 3 runs, 706 passed each; `log_hygiene` exit 0; teardown 0 | `.ci-logs/dkms-e2e-1794682525-3744000/` |
| Repository checks | `make repo-checks` | 0 | 8 of 8 PASS (migration head 0011, OpenAPI, lock, images lock, checksums 22) | `.ci-logs/s11-017b/make-repo-checks.out` |
| Trusted ingress gateway | `make test-gateway` | 0 | 81 passed | `.ci-logs/s11-017b/make-test-gateway.out` |
| S3 provider contract | `make test-s3-provider` | 0 | 39 passed (`test_s3_adapter.py` 16, `tests/s3_provider` 23) against `chrislusf/seaweedfs:4.53` pinned by digest `ccad23e1`. A test container, not a production provider | `.ci-logs/s11-017b/make-test-s3-provider.out` |
| Real-model gate | `make test-ml` | 2 | `pytest -m ml tests/ml`: 54 passed (exit 0). Evaluation runner exit 1, report status `FAILED_THRESHOLDS`. MVP-031 acceptance passed. Stage 1.1 gates: `accent_recall_at_10` 1.00 (passed), `exact_id_accuracy` 1.00 (passed), `identifier_negative_clean` (passed), `english_regression` NOT EVALUABLE, `recall_at_10_not_below_stage_1` NOT EVALUABLE (no real-model Stage 1 baseline). Thresholds not changed | `.ci-logs/dkms-eval-1794683427-3768840/eval-reports/report.json`, `.ci-logs/s11-017b/make-test-ml.out` |
| Cited unit and contract tests (verbose) | `uv run --frozen pytest -v` on the 5 unit and contract references | 0 | 23 passed (parametrized cases) | `.ci-logs/s11-017b/unit-cited.log` |

Attempts that did not pass, disclosed. Two earlier `make verify` attempts in this ticket failed at
test-integration, on defects introduced by this ticket's helper move, and were fixed before the reported
run: attempt 1 (`.ci-logs/verify-1794681404-3690733/`) had an ImportError in the e3 module (a name removed
from the helper import), and attempt 2 (`.ci-logs/verify-1794681491-3693313/`) had 12 setup errors in
`test_audit_028b1.py` (an unused-import fix removed the `env` fixture import). A targeted run of the 12
affected modules then passed (174 tests, exit 0) before attempt 3, the reported run.

Integration test count, before and after the helper move: 1197 collected before, 1197 after
(`pytest --collect-only -m integration tests/integration tests/security`). The sorted node IDs are
identical after normalizing the per-run UUIDs that some parametrize IDs embed. Unit and contract count:
2889 before and after.

Not run in this ticket, and why:

- `make test-ml-integration` (real BGE-M3 worker process): not in the requested gates; it is the only
  run of `tests/integration/test_real_worker_process.py`.
- Real TLS, real auth provider, upload scanning, production S3 provider, backup and restore demos:
  not available or not in scope here (design section 15.4). No claim is made for them.
- README-driven fresh install (see S1-17). `make demo` is not implemented.
- Performance (section 3).

## 1. Stage 1 matrix (design section 15.3, unchanged): 18 rows

| ID | Requirement (design text) | Test(s): file::name and result | Command | Result of the run performed |
|---|---|---|---|---|
| S1-01 | Stored original: SHA-256 match after download | `e2e/test_acceptance_1_1.py::test_1_uploads_are_durable_before_any_worker_runs` PASSED in 3 of 3 e2e runs<br>`integration/test_api_documents_read.py::test_unindexed_upload_is_downloadable_and_byte_identical` PASSED<br>`integration/test_s3_adapter.py::test_roundtrip_preserves_bytes_hash_size_and_content_type` PASSED | `make test-integration`; `make test-e2e` (3 runs) | 3 of 3 cited tests PASSED. Test 1 of the e2e acceptance suite downloads every stored original and checks its SHA-256. The download ETag equals the SHA-256 of the bytes. Real S3 emulator only; the SeaweedFS run covers the provider contract, not this upload path. |
| S1-02 | Immutable revisions: old version bytes/hash unchanged after new upload | `integration/test_api_documents_read.py::test_older_version_content_is_unchanged_after_a_new_version` PASSED<br>`integration/test_migration_0001.py::test_original_field_update_is_blocked_by_trigger` PASSED<br>`integration/test_version_append_service.py::test_original_fields_of_a_version_cannot_be_updated` PASSED | `make test-integration` | 3 of 3 cited tests PASSED. Byte equality of the old version after a new upload. The original-field trigger is covered by the migration tests. |
| S1-03 | Collections and memberships: create/rename/archive, attach/detach, same document in two collections; no duplicated original, version or vector | `integration/test_api_collections.py::test_full_lifecycle_with_etag_per_revision` PASSED<br>`integration/test_api_collections.py::test_one_document_in_two_collections_lists_in_both` PASSED<br>`integration/test_api_collections.py::test_membership_and_lifecycle_never_touch_jobs_objects_or_versions` PASSED<br>`e2e/test_acceptance_1_1.py::test_3_second_collection_attaches_without_copy_or_reindex` PASSED in 3 of 3 e2e runs | `make test-integration`; `make test-e2e` (3 runs) | 4 of 4 cited tests PASSED. Membership changes leave the footprint (objects, versions, jobs) unchanged. Rename, archive and two-collection membership are covered. Absence of a duplicated vector is covered by the footprint assertion, not by a separate vector count. |
| S1-04 | Collection-scoped search: keyword/semantic/hybrid filters; one document in two collections | `integration/test_search_scope.py::test_union_of_collections_c1_c2_returns_shared_document_once` PASSED<br>`integration/test_api_search.py::test_one_document_in_two_collections_appears_once` PASSED<br>`integration/test_vector_search.py::test_collection_filter_returns_document_once_across_memberships` PASSED | `make test-integration` | 3 of 3 cited tests PASSED. Keyword and semantic (fake embedder) paths. Hybrid with a collection filter is not cited separately. Real-model semantic quality is S1-12. |
| S1-05 | Collection identity security: cross-tenant IDs, another owner's private collection/document | `integration/test_api_collections.py::test_bob_in_same_tenant_gets_the_uniform_404_for_alice_collection` PASSED<br>`integration/test_api_collections.py::test_cross_tenant_association_is_refused_in_both_directions` PASSED<br>`integration/test_search_scope.py::test_unauthorized_collection_is_scope_not_found` PASSED<br>`security/test_tenant_sharing_http.py::test_another_user_cannot_patch_archive_attach_or_detach_a_tenant_collection` PASSED | `make test-integration` | 4 of 4 cited tests PASSED. Uniform 404 or scope-not-found for another owner's or another tenant's collection and document, with the denial before any write. |
| S1-06 | Collection version stability: update document version while linked to several collections | `integration/test_version_append_service.py::test_sequential_append_retains_v1_and_makes_v2_current` PASSED<br>`integration/test_publication.py::test_v2_published_before_v1_keeps_the_pointer_and_never_regresses` PASSED<br>`e2e/test_acceptance_1_1.py::test_4_version_two_moves_pointer_and_v1_stays_searchable_until_publish` PASSED in 3 of 3 e2e runs | `make test-integration` | 3 of 3 cited tests PASSED. Membership is identical across a v2 append (the test attaches the document to a collection first). The pointer moves at publication. |
| S1-07 | Collection archive semantics: archived collection off the default scope; document unaffected | `integration/test_search_scope.py::test_archived_collection_disappears_on_next_call` PASSED<br>`integration/test_api_collections.py::test_archive_keeps_memberships_documents_and_originals` PASSED<br>`integration/test_api_collections.py::test_archived_collection_refuses_writes_but_allows_detach_and_reads` PASSED<br>`e2e/test_acceptance_1_1.py::test_7_detach_and_archive_keep_documents_originals_and_indexes` PASSED in 3 of 3 e2e runs | `make test-integration`; `make test-e2e` (3 runs) | 4 of 4 cited tests PASSED. An archived collection leaves the default scope. Documents and originals are unaffected. |
| S1-08 | Concurrent revisions: parallel revision uploads with expected version; no silent overwrite | `integration/test_version_append_service.py::test_parallel_appends_with_the_same_expected_pointer_produce_one_winner` PASSED<br>`e2e/test_recovery_concurrency.py::test_concurrent_appends_same_expected_pointer_yield_one_winner` PASSED in 3 of 3 e2e runs<br>`integration/test_api_versions_append.py::test_stale_expected_version_is_409_version_conflict_and_writes_no_version` PASSED | `make test-integration`; `make test-e2e` (3 runs) | 3 of 3 cited tests PASSED. One winner for the same expected pointer. A stale expected version returns 409 and writes no version. |
| S1-09 | OCR and extraction: text PDF, scan, DOCX, TXT, MD fixtures; expected text and provenance | `ml/test_docling_native.py::test_native_pdf_text_tables_pages_and_bboxes` PASSED<br>`ml/test_docling_native.py::test_docx_headings_paragraphs_table_without_pages` PASSED<br>`ml/test_docling_ocr.py::test_english_scan_is_recovered_with_page_bbox_and_ocr_marker` PASSED<br>`ml/test_docling_ocr.py::test_spanish_scan_recovers_accented_words` PASSED<br>`integration/test_worker_pipeline_e2e.py::test_queued_txt_is_published_end_to_end_through_the_real_handler` PASSED | `make test-ml` (real Docling and Tesseract, image `dkms/test-ml:dev`); `make test-integration` (TXT) | 5 of 5 cited tests PASSED. The real-parser tests (native PDF, DOCX, English and Spanish scans) PASSED in `make test-ml`. The Stage 1 OCR phrase acceptance in the eval report passed. This is not a labelled OCR benchmark. |
| S1-10 | Index/vector persistence: count, model profile, vector dimensionality consistent | `integration/test_migration_0003.py::test_vector_column_type_is_vector_1024` PASSED<br>`integration/test_indexing_repository.py::test_chunks_and_embeddings_land_with_both_tsvectors_populated` PASSED<br>`integration/test_indexing_repository.py::test_counts_are_scoped_to_the_tenant_and_generation` PASSED<br>`integration/test_generation_status_publication.py::test_publication_writes_one_complete_status_row_with_own_profile_and_count` PASSED | `make test-integration` | 4 of 4 cited tests PASSED. Vector(1024) dimension check, tsvector population, tenant and generation scoped counts, and one COMPLETE status row with its own profile and count. |
| S1-11 | Keyword search: exact legal reference and document ID give expected top results | `integration/test_postgres_search.py::test_code_identifier_exact_hit_is_flagged_and_ordered_first` PASSED<br>`integration/test_postgres_search.py::test_exact_title_ranks_above_fts_only_hits` PASSED<br>`integration/test_postgres_search.py::test_reference_only_match_anchors_on_first_active_chunk` PASSED<br>`integration/test_eval_lexical_s11_014f.py::test_keyword_golden_gates_on_postgres` PASSED | `make test-integration`; `make test-ml` (eval keyword path) | 4 of 4 cited tests PASSED. Exact code, title and reference hits rank first. The 80-query keyword golden gate passes on real PostgreSQL. In the real-model eval, exact-ID accuracy is 1.00. |
| S1-12 | Semantic search: labeled paraphrase corpus meets the agreed recall gate | `integration/test_vector_search.py::test_semantic_alice_gets_exact_cosine_order_for_visible_chunks` PASSED<br>`ml/test_bge_m3_real.py::test_english_query_ranks_spanish_permit_document_first` PASSED<br>`ml/test_worker_pipeline_real.py::test_permit_query_scores_its_own_passage_above_unrelated_text` PASSED | `make test-ml`; `make test-integration` | 3 of 3 cited tests PASSED. Real models: the Stage 1 acceptance (Recall@5 at or above 0.8) PASSED (report `acceptance.passed` true). The Stage 1.1 Recall@10-vs-Stage-1 gate is NOT EVALUABLE (no real-model Stage 1 baseline; see S11-014f). The integration semantic test checks ordering with fake vectors, not quality. |
| S1-13 | Hybrid search: fused results and duplicate handling, deterministic per configuration | `integration/test_vector_search.py::test_hybrid_combines_keyword_and_vector_with_hand_calculated_rrf` PASSED<br>`integration/test_vector_search.py::test_hybrid_with_disagreeing_keyword_and_vector_orders_has_exact_rrf_and_uuid_tie_break` PASSED | `make test-integration` | 2 of 2 cited tests PASSED. Hand-calculated RRF and tie-break with fake vectors: deterministic ordering, not retrieval quality. |
| S1-14 | Default version search: upload v2 while v1 published; induce failure; v1 searchable until v2 ready | `integration/test_publication.py::test_pending_or_failed_newer_version_leaves_the_searchable_version_as_is` PASSED<br>`integration/test_currency_s11_015b.py::test_older_hit_names_the_state_of_the_newer_revision` PASSED<br>`integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published` PASSED<br>`e2e/test_recovery_concurrency.py::test_kill_worker_after_staging_keeps_previous_version_searchable_then_publishes` PASSED in 3 of 3 e2e runs | `make test-integration`; `make test-e2e` (3 runs) | 4 of 4 cited tests PASSED. v1 stays searchable while v2 is QUEUED, PROCESSING or FAILED, and failures do not move the pointer. |
| S1-15 | Private cross-tenant search: query from an unrelated identity gives zero unauthorized results | `integration/test_api_search.py::test_other_tenant_never_leaks` PASSED<br>`integration/test_api_search.py::test_bob_cannot_see_alices_private_content` PASSED<br>`integration/test_search_scope.py::test_other_tenant_user_sees_only_their_tenant` PASSED<br>`security/test_tenant_sharing_http.py::test_other_tenant_gets_the_uniform_404_or_zero_results_for_every_object` PASSED<br>`e2e/test_authz_matrix.py::test_no_leakage_search_without_filters` PASSED in 3 of 3 e2e runs, 6 cases each | `make test-integration`; `make test-e2e` (3 runs) | 5 of 5 cited tests PASSED. An unrelated tenant or user sees zero matches. Uniform 404 where a single object is requested. |
| S1-16 | Worker recovery: kill during OCR/embedding/publication; eventually succeeds or fails visibly | `e2e/test_recovery_concurrency.py::test_kill_worker_during_extraction_is_reclaimed_without_partial_index` PASSED in 3 of 3 e2e runs, 2 cases each<br>`e2e/test_recovery_concurrency.py::test_kill_worker_after_staging_keeps_previous_version_searchable_then_publishes` PASSED in 3 of 3 e2e runs<br>`e2e/test_smoke.py::test_worker_sigkill_while_paused_after_extraction_is_recovered` PASSED in 3 of 3 e2e runs<br>`integration/test_real_worker_process.py::test_real_worker_process_indexes_and_reindexes_through_publication` NOT RUN: `pytest -m ml`; deselected by `make test-integration`; needs `make test-ml-integration` (not run) | `make test-e2e` (3 runs, real worker processes, text parser, fake embedder); `make test-ml` (real models, eval only); `make test-ml-integration` (NOT RUN) | 3 of 4 cited tests PASSED. Worker SIGKILL recovery PASSED in e2e with the text parser and the fake embedder. A kill during real OCR or real BGE-M3 embedding was NOT RUN: `test_real_worker_process` needs `make test-ml-integration`. |
| S1-17 | Operational reproducibility: fresh Compose environment from README; no manual database edits | none | Not automated. `make test-integration` and `make test-e2e` each start a fresh Compose project from empty volumes and migrate to head through the migrate service | no automated test. NOT RUN as a README-driven first install in this ticket. No manual database edit is used by the gate runs. `make demo` exits 1 by design (not implemented). |
| S1-18 | API contract: OpenAPI snapshot test; no unintended breaking change | `contract/test_schema_snapshots.py::test_key_schema_matches_snapshot` PASSED<br>`contract/test_schema_snapshots.py::test_search_operation_openapi_is_stable` PASSED | `make repo-checks`; `make test-unit` (contract tests, explicit `-v` run) | 2 of 2 cited tests PASSED. `make repo-checks` 8 of 8 PASS, including `openapi: generated OpenAPI matches openapi.json`. The contract snapshot tests PASS. The OpenAPI diff against Stage 1 is owned by S11-017c. |

## 2. Stage 1.1 matrix (design section 15.3.1): 13 rows

| ID | Requirement (design text) | Test(s): file::name and result | Command | Result of the run performed |
|---|---|---|---|---|
| S11-01 | Migration safety: upgrade a copy of the Stage 1 DB, compare searchable chunk sets and results, downgrade; identical results; reversible | `integration/test_migration_rehearsal_s11_017a.py::test_copy_without_refresh_round_trip_to_stage1_and_back` PASSED<br>`integration/test_migration_rehearsal_s11_017a.py::test_copy_with_refresh_refusals_and_partial_downgrade` PASSED | `make test-integration` (rehearsal in Compose) | 2 of 2 cited tests PASSED. Synthetic data (17 documents, 42 chunks), `CREATE DATABASE ... TEMPLATE` copies, fake embeddings. This is not a real Stage 1 database. Detail: `docs/evidence/s11-017-rehearsal.md`. The pg_dump and restore procedure in `docs/runbooks/migration-rehearsal.md` was NOT executed. |
| S11-02 | Backward compatibility: Stage 1 client test suite and OpenAPI diff; no breaking change | `contract/test_schema_snapshots.py::test_key_schema_matches_snapshot` PASSED | see S11-017c (OpenAPI diff). Snapshot guard run here: `make test-unit` contract tests (explicit `-v` run) | 1 of 1 cited tests PASSED. see S11-017c. The snapshot tests here guard the current schema, not a diff against Stage 1. Stage 1 test pins were edited additively in Stage 1.1 (progress ledger), so the Stage 1 suite is not byte-identical to Stage 1. |
| S11-03 | Tenant visibility: user B reads/searches/attaches A's TENANT doc; A's PRIVATE doc stays hidden in a shared collection; zero leakage of counts/titles | `integration/test_tenant_visibility_predicates.py::test_bob_reads_and_lists_alice_tenant_document_but_not_her_private_one` PASSED<br>`integration/test_tenant_visibility_predicates.py::test_bob_lists_a_tenant_collection_and_sees_only_readable_members` PASSED<br>`integration/test_tenant_visibility_api.py::test_flip_takes_effect_at_commit_for_other_readers` PASSED<br>`security/test_tenant_sharing_http.py::test_hidden_members_leave_no_entry_count_or_page_boundary_in_a_shared_collection` PASSED<br>`security/test_tenant_sharing_http.py::test_another_user_attaches_a_tenant_document_but_not_a_private_one_and_cannot_append_or_patch` PASSED<br>`e2e/test_authz_matrix.py::test_tenant_collection_hides_private_members_and_scope_shared_lists_only_tenant` PASSED in 3 of 3 e2e runs | `make test-integration`; `make test-e2e` (3 runs) | 6 of 6 cited tests PASSED. TENANT reads, searches and attaches by another user PASSED. A PRIVATE document stays hidden from a shared collection, with no count or page-boundary leak. The visibility flip takes effect at commit. |
| S11-04 | Cross-tenant isolation with TENANT: tenant B queries matching tenant A TENANT content; zero results | `integration/test_tenant_visibility_predicates.py::test_another_tenant_sees_none_of_the_tenant_content` PASSED<br>`integration/test_tenant_visibility_predicates.py::test_other_tenant_gets_zero_results_for_tenant_content` PASSED<br>`integration/test_lexical_query_s11_014d.py::test_cross_tenant_identifier_never_leaks_in_either_direction` PASSED<br>`security/test_tenant_sharing_http.py::test_other_tenant_gets_the_uniform_404_or_zero_results_for_every_object` PASSED | `make test-integration` | 4 of 4 cited tests PASSED. Another tenant gets zero results and the uniform 404 for TENANT content. Cross-tenant identifier queries never leak in either direction. |
| S11-05 | Generation integrity: BUILDING generation chunks never searchable; second ACTIVE generation insert rejected by DB | `integration/test_generation_status_publication.py::test_building_generation_chunks_never_appear_in_semantic_results` PASSED<br>`integration/test_migration_0003.py::test_active_pointer_cannot_reference_building_or_failed_generation` PASSED<br>`integration/test_migration_0003.py::test_search_pointer_cannot_commit_against_building_generation` PASSED<br>`integration/test_migration_0003.py::test_ready_generation_rows_are_immutable` PASSED<br>`integration/test_api_processing_read.py::test_building_and_failed_generations_never_appear` PASSED | `make test-integration` | 5 of 5 cited tests PASSED. BUILDING and FAILED generations never appear in keyword or semantic results. The pointer cannot reference a BUILDING or FAILED generation (DB rejects). READY rows are immutable. ACTIVE is derived from the version pointer (ADR-014), so there is no separate second-ACTIVE row to insert; the pointer and immutability checks are the DB rejections. |
| S11-06 | Poison job: worker-killing fixture; DEAD after exactly max_attempts; old version still searchable | `integration/test_poison_job_dead_letter.py::test_worker_killed_on_every_attempt_dead_letters_with_worker_crash_loop` PASSED<br>`integration/test_poison_job_dead_letter.py::test_crash_loop_on_a_reindex_never_demotes_the_ready_version` PASSED | `make test-integration` | 2 of 2 cited tests PASSED. A job killed on every attempt goes DEAD with WORKER_CRASH_LOOP at max_attempts. The READY version and its chunks stay searchable. |
| S11-07 | Fencing: reclaimed job's stale worker attempts publish; rejected; nothing activated | `integration/test_indexing_repository.py::test_reclaimed_claim_fences_the_stale_worker_and_the_new_claim_stages` PASSED<br>`integration/test_publication.py::test_each_denial_raises_its_code_and_changes_nothing` PASSED<br>`integration/test_refresh_lexical_s11_014e3.py::test_lease_stolen_before_publish_is_denied_and_the_active_generation_is_untouched` PASSED<br>`integration/test_refresh_lexical_s11_014e3.py::test_publication_guard_denies_a_changed_active_generation_and_writes_nothing` PASSED<br>`e2e/test_recovery_concurrency.py::test_stale_publication_is_rejected` PASSED in 3 of 3 e2e runs | `make test-integration`; `make test-e2e` (3 runs) | 5 of 5 cited tests PASSED. A stale publication, a stolen lease and a changed active pointer are each denied, with nothing activated. |
| S11-08 | Idempotency race: N parallel same-key uploads give one object and one version; same key with different payload gives 409 on reuse | `integration/test_document_upload_service.py::test_eight_parallel_same_key_same_payload_produce_one_object_and_one_version` PASSED<br>`integration/test_document_upload_service.py::test_concurrent_same_key_requests_produce_exactly_one_document` PASSED<br>`integration/test_document_upload_service.py::test_same_key_with_different_file_or_metadata_is_rejected_with_409` PASSED<br>`integration/test_api_documents_upload.py::test_concurrent_same_key_requests_create_exactly_one_document` PASSED<br>`integration/test_api_documents_upload.py::test_changed_body_with_same_key_is_409_idempotency_key_reused` PASSED<br>`integration/test_version_append_service.py::test_parallel_appends_with_the_same_expected_pointer_produce_one_winner` PASSED | `make test-integration`; `make test-e2e` (3 runs) | 6 of 6 cited tests PASSED. Eight parallel same-key requests give one object write and one version. The same key with a different payload returns 409 on reuse. |
| S11-09 | Accent-insensitive search: unaccented Spanish queries give expected passages in top 10 | `integration/test_lexical_query_s11_014d.py::test_unaccented_spanish_query_finds_accented_text_through_dkms_es` PASSED<br>`integration/test_lexical_indexing_s11_014c.py::test_unaccented_query_matches_accented_text_through_dkms_es_in_sql` PASSED<br>`integration/test_eval_lexical_s11_014f.py::test_keyword_golden_gates_on_postgres` PASSED<br>`unit/test_eval_stage_1_1.py::test_accent_gate_fails_on_nine_of_ten` PASSED | `make test-integration`; `make test-ml` (keyword eval) | 4 of 4 cited tests PASSED. Integration: accent gate on 12 accent queries PASSED. Real-model eval: `accent_recall_at_10` 1.00 against the 0.95 gate, PASSED. The English regression gate is NOT EVALUABLE in the real-model run (no Stage 1 real-model baseline). |
| S11-10 | Identifier search: identifiers in alternate formats; expected chunk at rank 1; exact-ID accuracy >= 0.95 | `integration/test_lexical_query_s11_014d.py::test_three_forms_of_one_permit_number_rank_its_chunk_first` PASSED<br>`integration/test_lexical_query_s11_014d.py::test_boe_identifier_in_several_forms_finds_its_chunk_first` PASSED<br>`integration/test_lexical_query_s11_014d.py::test_cadastral_reference_returns_its_document_first` PASSED<br>`integration/test_eval_lexical_s11_014f.py::test_keyword_golden_gates_on_postgres` PASSED<br>`unit/test_eval_stage_1_1.py::test_exact_id_threshold_is_inclusive_at_095_and_fails_at_090` PASSED | `make test-integration`; `make test-ml` | 5 of 5 cited tests PASSED. Exact-ID accuracy gate (at or above 0.95) PASSED in integration (keyword, 20 identifier queries) and in the real-model eval (1.00, 20 queries). The real-model Recall@10-vs-Stage-1 gate is NOT EVALUABLE (S11-014f limitation), so `make test-ml` exits non-zero by design. Thresholds were not changed. |
| S11-11 | Version currency: v2 processing / failed / published; flags correct in each state | `integration/test_currency_s11_015b.py::test_older_hit_names_the_state_of_the_newer_revision` PASSED<br>`integration/test_currency_s11_015b.py::test_after_the_newer_revision_is_published_the_hit_is_latest_without_a_newer_status` PASSED<br>`integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published` PASSED<br>`unit/test_currency.py::test_newer_version_status_maps_every_index_status` PASSED | `make test-integration`; `make test-unit` (explicit `-v` run of the unit test) | 4 of 4 cited tests PASSED. Each index state (QUEUED, PROCESSING, RETRY_WAIT, FAILED) and the published state are checked. The HTTP chain drives the real queue. |
| S11-12 | Legal validity: validity range, REPEALS relation, unreadable superseding document; correct validity_status; flag never leaks | `integration/test_validity_status_s11_015e.py::test_valid_on_removes_exactly_the_expired_and_not_yet_documents` PASSED<br>`integration/test_validity_status_s11_015e.py::test_http_search_echoes_as_of_and_reports_each_status` PASSED<br>`integration/test_legally_superseded_s11_015d.py::test_a_readable_repealing_source_sets_the_flag_and_counts_the_target` PASSED<br>`integration/test_legally_superseded_s11_015d.py::test_a_source_the_caller_cannot_read_leaves_no_trace` PASSED<br>`integration/test_validity_relations_s11_015c.py::test_relation_create_list_both_directions_and_delete` PASSED | `make test-integration` | 5 of 5 cited tests PASSED. Validity range, REPEALS flag from readable sources only, relations in both directions, valid_on boundaries. An unreadable superseding document leaves no trace in the response. |
| S11-13 | Erasure readiness: purge-plan vs independent scan; log/audit content scan; 100% coverage; no content found | `integration/test_purge_plan_complete_s11_016f.py::test_plan_lists_every_database_row_the_independent_scan_finds` PASSED<br>`integration/test_purge_plan_complete_s11_016f.py::test_plan_objects_equal_the_independent_bucket_scan` PASSED<br>`integration/test_purge_plan_complete_s11_016f.py::test_plan_output_contains_no_fixture_content` PASSED<br>`integration/test_purge_plan_s11_016d.py::test_plan_lists_every_artifact_and_object_of_the_fixture_document` PASSED<br>`e2e/test_log_hygiene_s11_016f.py::test_run_leaves_no_fixture_content_in_logs_audit_or_job_rows` PASSED in 3 of 3 e2e runs | `make test-integration`; `make test-e2e` (log hygiene of the 3 runs, exit 0) | 5 of 5 cited tests PASSED. The plan equals the independent DB and bucket scan for the fixture document and its negative controls. It is not a proof for every document. The e2e logs, audit and job rows contain no fixture content. Production log sinks, real OCR and real BGE-M3 output were not scanned. |

## 3. Performance rows (backlog)

MOVED TO BACKLOG by the user, not measured. Items in the backlog (`docs/plan/DKMS_Stage1.1_Implementation_Issues.md`,
section "Backlog"): DKMS-015 p95 overhead of the currency fields (< 10% on hybrid search), the tenant-wide
`legally_superseded` EXISTS plan (ADR-014 S11-015d addendum), and the Stage 1.1 latency checks. The real-model
report contains latency fields; they are environment observations, not a gate, and are not reported as a result.

## 4. Per-test outcomes for every cited reference

| Test (file::name) | Source of the outcome | Result |
|---|---|---|
| `tests/e2e/test_acceptance_1_1.py::test_1_uploads_are_durable_before_any_worker_runs` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_api_documents_read.py::test_unindexed_upload_is_downloadable_and_byte_identical` | integration | PASSED |
| `tests/integration/test_s3_adapter.py::test_roundtrip_preserves_bytes_hash_size_and_content_type` | integration | PASSED |
| `tests/integration/test_api_documents_read.py::test_older_version_content_is_unchanged_after_a_new_version` | integration | PASSED |
| `tests/integration/test_migration_0001.py::test_original_field_update_is_blocked_by_trigger` | integration | PASSED |
| `tests/integration/test_version_append_service.py::test_original_fields_of_a_version_cannot_be_updated` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_full_lifecycle_with_etag_per_revision` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_one_document_in_two_collections_lists_in_both` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_membership_and_lifecycle_never_touch_jobs_objects_or_versions` | integration | PASSED |
| `tests/e2e/test_acceptance_1_1.py::test_3_second_collection_attaches_without_copy_or_reindex` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_search_scope.py::test_union_of_collections_c1_c2_returns_shared_document_once` | integration | PASSED |
| `tests/integration/test_api_search.py::test_one_document_in_two_collections_appears_once` | integration | PASSED |
| `tests/integration/test_vector_search.py::test_collection_filter_returns_document_once_across_memberships` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_bob_in_same_tenant_gets_the_uniform_404_for_alice_collection` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_cross_tenant_association_is_refused_in_both_directions` | integration | PASSED |
| `tests/integration/test_search_scope.py::test_unauthorized_collection_is_scope_not_found` | integration | PASSED |
| `tests/security/test_tenant_sharing_http.py::test_another_user_cannot_patch_archive_attach_or_detach_a_tenant_collection` | integration | PASSED |
| `tests/integration/test_version_append_service.py::test_sequential_append_retains_v1_and_makes_v2_current` | integration | PASSED |
| `tests/integration/test_publication.py::test_v2_published_before_v1_keeps_the_pointer_and_never_regresses` | integration | PASSED |
| `tests/e2e/test_acceptance_1_1.py::test_4_version_two_moves_pointer_and_v1_stays_searchable_until_publish` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_search_scope.py::test_archived_collection_disappears_on_next_call` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_archive_keeps_memberships_documents_and_originals` | integration | PASSED |
| `tests/integration/test_api_collections.py::test_archived_collection_refuses_writes_but_allows_detach_and_reads` | integration | PASSED |
| `tests/e2e/test_acceptance_1_1.py::test_7_detach_and_archive_keep_documents_originals_and_indexes` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_version_append_service.py::test_parallel_appends_with_the_same_expected_pointer_produce_one_winner` | integration | PASSED |
| `tests/e2e/test_recovery_concurrency.py::test_concurrent_appends_same_expected_pointer_yield_one_winner` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_api_versions_append.py::test_stale_expected_version_is_409_version_conflict_and_writes_no_version` | integration | PASSED |
| `tests/ml/test_docling_native.py::test_native_pdf_text_tables_pages_and_bboxes` | ml | PASSED |
| `tests/ml/test_docling_native.py::test_docx_headings_paragraphs_table_without_pages` | ml | PASSED |
| `tests/ml/test_docling_ocr.py::test_english_scan_is_recovered_with_page_bbox_and_ocr_marker` | ml | PASSED |
| `tests/ml/test_docling_ocr.py::test_spanish_scan_recovers_accented_words` | ml | PASSED |
| `tests/integration/test_worker_pipeline_e2e.py::test_queued_txt_is_published_end_to_end_through_the_real_handler` | integration | PASSED |
| `tests/integration/test_migration_0003.py::test_vector_column_type_is_vector_1024` | integration | PASSED |
| `tests/integration/test_indexing_repository.py::test_chunks_and_embeddings_land_with_both_tsvectors_populated` | integration | PASSED |
| `tests/integration/test_indexing_repository.py::test_counts_are_scoped_to_the_tenant_and_generation` | integration | PASSED |
| `tests/integration/test_generation_status_publication.py::test_publication_writes_one_complete_status_row_with_own_profile_and_count` | integration | PASSED |
| `tests/integration/test_postgres_search.py::test_code_identifier_exact_hit_is_flagged_and_ordered_first` | integration | PASSED |
| `tests/integration/test_postgres_search.py::test_exact_title_ranks_above_fts_only_hits` | integration | PASSED |
| `tests/integration/test_postgres_search.py::test_reference_only_match_anchors_on_first_active_chunk` | integration | PASSED |
| `tests/integration/test_eval_lexical_s11_014f.py::test_keyword_golden_gates_on_postgres` | integration | PASSED |
| `tests/integration/test_vector_search.py::test_semantic_alice_gets_exact_cosine_order_for_visible_chunks` | integration | PASSED |
| `tests/ml/test_bge_m3_real.py::test_english_query_ranks_spanish_permit_document_first` | ml | PASSED |
| `tests/ml/test_worker_pipeline_real.py::test_permit_query_scores_its_own_passage_above_unrelated_text` | ml | PASSED |
| `tests/integration/test_vector_search.py::test_hybrid_combines_keyword_and_vector_with_hand_calculated_rrf` | integration | PASSED |
| `tests/integration/test_vector_search.py::test_hybrid_with_disagreeing_keyword_and_vector_orders_has_exact_rrf_and_uuid_tie_break` | integration | PASSED |
| `tests/integration/test_publication.py::test_pending_or_failed_newer_version_leaves_the_searchable_version_as_is` | integration | PASSED |
| `tests/integration/test_currency_s11_015b.py::test_older_hit_names_the_state_of_the_newer_revision` | integration | PASSED |
| `tests/integration/test_currency_chain_s11_015f.py::test_http_chain_v2_queued_processing_failed_then_published` | integration | PASSED |
| `tests/e2e/test_recovery_concurrency.py::test_kill_worker_after_staging_keeps_previous_version_searchable_then_publishes` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_api_search.py::test_other_tenant_never_leaks` | integration | PASSED |
| `tests/integration/test_api_search.py::test_bob_cannot_see_alices_private_content` | integration | PASSED |
| `tests/integration/test_search_scope.py::test_other_tenant_user_sees_only_their_tenant` | integration | PASSED |
| `tests/security/test_tenant_sharing_http.py::test_other_tenant_gets_the_uniform_404_or_zero_results_for_every_object` | integration | PASSED |
| `tests/e2e/test_authz_matrix.py::test_no_leakage_search_without_filters` | e2e | PASSED in 3 of 3 e2e runs, 6 cases each |
| `tests/e2e/test_recovery_concurrency.py::test_kill_worker_during_extraction_is_reclaimed_without_partial_index` | e2e | PASSED in 3 of 3 e2e runs, 2 cases each |
| `tests/e2e/test_smoke.py::test_worker_sigkill_while_paused_after_extraction_is_recovered` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_real_worker_process.py::test_real_worker_process_indexes_and_reindexes_through_publication` | integration | NOT RUN: `pytest -m ml`; deselected by `make test-integration`; needs `make test-ml-integration` (not run) |
| `tests/contract/test_schema_snapshots.py::test_key_schema_matches_snapshot` | unit | PASSED |
| `tests/contract/test_schema_snapshots.py::test_search_operation_openapi_is_stable` | unit | PASSED |
| `tests/integration/test_migration_rehearsal_s11_017a.py::test_copy_without_refresh_round_trip_to_stage1_and_back` | integration | PASSED |
| `tests/integration/test_migration_rehearsal_s11_017a.py::test_copy_with_refresh_refusals_and_partial_downgrade` | integration | PASSED |
| `tests/integration/test_tenant_visibility_predicates.py::test_bob_reads_and_lists_alice_tenant_document_but_not_her_private_one` | integration | PASSED |
| `tests/integration/test_tenant_visibility_predicates.py::test_bob_lists_a_tenant_collection_and_sees_only_readable_members` | integration | PASSED |
| `tests/integration/test_tenant_visibility_api.py::test_flip_takes_effect_at_commit_for_other_readers` | integration | PASSED |
| `tests/security/test_tenant_sharing_http.py::test_hidden_members_leave_no_entry_count_or_page_boundary_in_a_shared_collection` | integration | PASSED |
| `tests/security/test_tenant_sharing_http.py::test_another_user_attaches_a_tenant_document_but_not_a_private_one_and_cannot_append_or_patch` | integration | PASSED |
| `tests/e2e/test_authz_matrix.py::test_tenant_collection_hides_private_members_and_scope_shared_lists_only_tenant` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_tenant_visibility_predicates.py::test_another_tenant_sees_none_of_the_tenant_content` | integration | PASSED |
| `tests/integration/test_tenant_visibility_predicates.py::test_other_tenant_gets_zero_results_for_tenant_content` | integration | PASSED |
| `tests/integration/test_lexical_query_s11_014d.py::test_cross_tenant_identifier_never_leaks_in_either_direction` | integration | PASSED |
| `tests/integration/test_generation_status_publication.py::test_building_generation_chunks_never_appear_in_semantic_results` | integration | PASSED |
| `tests/integration/test_migration_0003.py::test_active_pointer_cannot_reference_building_or_failed_generation` | integration | PASSED |
| `tests/integration/test_migration_0003.py::test_search_pointer_cannot_commit_against_building_generation` | integration | PASSED |
| `tests/integration/test_migration_0003.py::test_ready_generation_rows_are_immutable` | integration | PASSED |
| `tests/integration/test_api_processing_read.py::test_building_and_failed_generations_never_appear` | integration | PASSED |
| `tests/integration/test_poison_job_dead_letter.py::test_worker_killed_on_every_attempt_dead_letters_with_worker_crash_loop` | integration | PASSED |
| `tests/integration/test_poison_job_dead_letter.py::test_crash_loop_on_a_reindex_never_demotes_the_ready_version` | integration | PASSED |
| `tests/integration/test_indexing_repository.py::test_reclaimed_claim_fences_the_stale_worker_and_the_new_claim_stages` | integration | PASSED |
| `tests/integration/test_publication.py::test_each_denial_raises_its_code_and_changes_nothing` | integration | PASSED |
| `tests/integration/test_refresh_lexical_s11_014e3.py::test_lease_stolen_before_publish_is_denied_and_the_active_generation_is_untouched` | integration | PASSED |
| `tests/integration/test_refresh_lexical_s11_014e3.py::test_publication_guard_denies_a_changed_active_generation_and_writes_nothing` | integration | PASSED |
| `tests/e2e/test_recovery_concurrency.py::test_stale_publication_is_rejected` | e2e | PASSED in 3 of 3 e2e runs |
| `tests/integration/test_document_upload_service.py::test_eight_parallel_same_key_same_payload_produce_one_object_and_one_version` | integration | PASSED |
| `tests/integration/test_document_upload_service.py::test_concurrent_same_key_requests_produce_exactly_one_document` | integration | PASSED |
| `tests/integration/test_document_upload_service.py::test_same_key_with_different_file_or_metadata_is_rejected_with_409` | integration | PASSED |
| `tests/integration/test_api_documents_upload.py::test_concurrent_same_key_requests_create_exactly_one_document` | integration | PASSED |
| `tests/integration/test_api_documents_upload.py::test_changed_body_with_same_key_is_409_idempotency_key_reused` | integration | PASSED |
| `tests/integration/test_lexical_query_s11_014d.py::test_unaccented_spanish_query_finds_accented_text_through_dkms_es` | integration | PASSED |
| `tests/integration/test_lexical_indexing_s11_014c.py::test_unaccented_query_matches_accented_text_through_dkms_es_in_sql` | integration | PASSED |
| `tests/unit/test_eval_stage_1_1.py::test_accent_gate_fails_on_nine_of_ten` | unit | PASSED |
| `tests/integration/test_lexical_query_s11_014d.py::test_three_forms_of_one_permit_number_rank_its_chunk_first` | integration | PASSED |
| `tests/integration/test_lexical_query_s11_014d.py::test_boe_identifier_in_several_forms_finds_its_chunk_first` | integration | PASSED |
| `tests/integration/test_lexical_query_s11_014d.py::test_cadastral_reference_returns_its_document_first` | integration | PASSED |
| `tests/unit/test_eval_stage_1_1.py::test_exact_id_threshold_is_inclusive_at_095_and_fails_at_090` | unit | PASSED |
| `tests/integration/test_currency_s11_015b.py::test_after_the_newer_revision_is_published_the_hit_is_latest_without_a_newer_status` | integration | PASSED |
| `tests/unit/test_currency.py::test_newer_version_status_maps_every_index_status` | unit | PASSED |
| `tests/integration/test_validity_status_s11_015e.py::test_valid_on_removes_exactly_the_expired_and_not_yet_documents` | integration | PASSED |
| `tests/integration/test_validity_status_s11_015e.py::test_http_search_echoes_as_of_and_reports_each_status` | integration | PASSED |
| `tests/integration/test_legally_superseded_s11_015d.py::test_a_readable_repealing_source_sets_the_flag_and_counts_the_target` | integration | PASSED |
| `tests/integration/test_legally_superseded_s11_015d.py::test_a_source_the_caller_cannot_read_leaves_no_trace` | integration | PASSED |
| `tests/integration/test_validity_relations_s11_015c.py::test_relation_create_list_both_directions_and_delete` | integration | PASSED |
| `tests/integration/test_purge_plan_complete_s11_016f.py::test_plan_lists_every_database_row_the_independent_scan_finds` | integration | PASSED |
| `tests/integration/test_purge_plan_complete_s11_016f.py::test_plan_objects_equal_the_independent_bucket_scan` | integration | PASSED |
| `tests/integration/test_purge_plan_complete_s11_016f.py::test_plan_output_contains_no_fixture_content` | integration | PASSED |
| `tests/integration/test_purge_plan_s11_016d.py::test_plan_lists_every_artifact_and_object_of_the_fixture_document` | integration | PASSED |
| `tests/e2e/test_log_hygiene_s11_016f.py::test_run_leaves_no_fixture_content_in_logs_audit_or_job_rows` | e2e | PASSED in 3 of 3 e2e runs |

Totals: 106 unique cited references; 105 PASSED in their run logs; 1 NOT RUN
(the ML-marked integration test listed above).

## 5. Limits

- Synthetic data for the rehearsal and the e2e fixtures. No real operational or government documents.
- Fake embedder in integration and e2e: those rows prove ordering and identity, not retrieval quality.
  Real-model retrieval evidence is only the `make test-ml` run above: the golden corpus in `eval/` (35 documents, 80 queries, 74 scored).
- The Stage 1.1 real-model gates `english_regression` and `recall_at_10_not_below_stage_1` are NOT EVALUABLE
  because no real-model Stage 1 baseline exists for this corpus (S11-014f). `make test-ml` exits 2 by design.
- Erasure readiness (S11-13) is a 100% claim only for the fixture document and its negative controls.
  Production bucket versioning (F-10) and production log sinks were not checked.
- Migration safety (S11-01) is a rehearsal on synthetic copies; a real Stage 1 copy was not restored.
- The Stage 1 suite is not byte-identical to Stage 1 (additive pin edits in Stage 1.1). The OpenAPI diff is S11-017c.
- The flake fixes are described in `docs/evidence/s11-017-flakes.md`.
