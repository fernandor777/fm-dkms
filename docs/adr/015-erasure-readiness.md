# ADR 015: Erasure readiness, purge-execution obstacles and the crypto-shredding decision point (S11-016e)

Status: PROPOSED. Items marked DECISION-NEEDED-FROM-USER need the DPO or records owner (design
open question 2). Nothing in this ADR is decided until the user says so.

Context: design v0.3.0 section 5.5 and DKMS-016, `docs/data-inventory.md` (findings F-01 to F-29),
ADR-014 addenda S11-016b and S11-016c. Drafted by the Opus advisor, finalized by the driver.

Numbering: the design calls this record "ADR-013". That number is taken in the repository
(`docs/adr/013-e2e-worker-pause-seam.md`), so this is ADR-015. Every design reference to "ADR-013
(crypto-shredding)" means this ADR.

Stage 1.1 builds no purge. It reserves `purge_state` and `legal_hold` (migration 0011), hides purged
documents from every reader, removes the leaks found by the inventory, and provides a read-only
`purge-plan`. This ADR records what Stage 2 must decide before a purge can run.

## 1. Errata to design section 5.5 (PROPOSAL, documentation only)

| # | Design text | As built | Evidence |
|---|---|---|---|
| E1 | Step 3a: `tenants/<t>/documents/<id>/` (also 5.3) | Two roots: `originals/<sha256(tenant)>/<document_id>/<version_id>` and `derived/<sha256(tenant)>/<document_id>/<version_id>/<generation_id>/extraction.json`. A purge lists both prefixes. | `src/dkms/adapters/storage/keys.py` |
| E2 | Step 3c: `idempotency_keys` rows by `resource_ids` | The table is `upload_operations`, located by document and version ids | migration 0001, inventory 2.4 |
| E3 | Step 3 list | Add `upload_operations` and `processing_jobs` (holds `document_id`, no content) | F-09 |
| E4 | Step 3e: "null out title ... filenames" | Not possible without a migration (section 2, F-03) | migration 0001 |
| E5 | "ADR-013" | This ADR | above |

## 2. Purge-execution obstacles (options for Stage 2)

Rule for every option: the runtime role `dkms_runtime` never gets these privileges. Every option is a
new migration (0001 to 0011 are checksum-pinned and are never edited) and amends this ADR.

### F-02: derived rows cannot be deleted

Facts. READY and FAILED generations are terminal and a READY generation cannot be deleted (guard
functions and triggers in 0003). `extractions`, `chunks`, `chunk_embeddings` and `chunk_identifiers`
refuse deletion while their generation is READY (0003, 0008). A COMPLETE `generation_embedding_status`
row cannot be deleted (0005). `documents`, `document_versions` and `processing_jobs` block DELETE for
every role (0001, 0003). The runtime role has DELETE on 5 tables only. No foreign key cascades, and
pointers must be cleared first (`documents.search_version_id`, then
`document_versions.active_index_generation_id`).

Options:
- **A (recommended).** A `dkms_purge` role (NOLOGIN, used through SET ROLE or its own login) with
  DELETE on exactly the purge-list tables. Each guard function gets one exception: the row's document
  has `purge_state = 'PURGE_REQUESTED'` AND `current_user = 'dkms_purge'`. The check is by role and
  row state, never by a session setting anyone can set. One migration replaces about nine guard
  functions. Tests: runtime refused; purge role refused when `purge_state` is NULL; purge role allowed
  when PURGE_REQUESTED.
- **B.** One SECURITY DEFINER function `dkms_purge_document(tenant, document_id)` owned by the
  migrator and executable only by `dkms_purge`. Smaller grant surface, but AGENTS.md forbids long
  transactions, so it becomes several step functions and the logic lives in SQL.
- **C (rejected).** `session_replication_role = replica` or disabling triggers. Needs a superuser and
  switches off every guard.

### F-03: the tombstone cannot be written

Correction to the inventory text: `documents` has no immutability trigger on `title`. The runtime role
already has UPDATE on `title`, `description` and `metadata`, so `documents` can take a placeholder
title today and only "null out" is blocked, by NOT NULL (1..512 CHECK). The truly immutable field is
`document_versions.original_filename` (NOT NULL, 1..255 CHECK, no UPDATE grant, guard trigger blocks
every role). `owner_user_id` and `created_by` cannot be updated (F-14).

Options:
- **A (recommended).** Placeholder values that satisfy the CHECKs: `title = '[purged]'`,
  `original_filename = 'purged'`, `description = NULL`, `metadata = '{}'`, `doc_type = NULL`,
  validity dates NULL. Needs an UPDATE grant on `original_filename` for `dkms_purge` only and the same
  role-and-row-state exception in `dkms_guard_version_original_fields`. No NOT NULL change, so the
  API DTO contract stays. A purged row is never returned (scope gate, ADR-014 S11-016b).
- **B.** Drop NOT NULL on `title` and `original_filename` with a CHECK
  `(purge_state = 'PURGED') = (title IS NULL)`. Changes ORM and DTO nullability, needs its own ADR,
  and its downgrade must refuse once NULLs exist.
- **C (rejected).** Move the tombstone to a new table and delete `documents` and `document_versions`.
  Breaks the "IDs remain" rule.

DECISION-NEEDED-FROM-USER (F-14): keep `owner_user_id` and `created_by` in the tombstone (reason:
accountability of the public record) or replace them with a keyed pseudonym. Recommended default:
keep. The DPO must confirm.

### F-04: `upload_operations` keeps digests

Facts. `request_hash` is an unsalted SHA-256 over title, metadata and filename
(`application/document_service.py`). The table also holds `request_body_sha256`, `idempotency_key`,
`actor_user_id` and `object_key`. A trigger makes them immutable (0001), a COMMITTED row must keep
`result_body`, and there is no DELETE path.

Options:
- **A (recommended).** `dkms_purge` gets DELETE on the rows of a PURGE_REQUESTED document. Effect on
  replay: a reused key after the purge finds no row, so within the idempotency TTL it is a new
  request. Run the purge only after `expires_at`, or keep a hash-free "purged" marker row. Verify the
  `processing_jobs.run_key` relationship before choosing (not verified here).
- **B.** Rewrite the digests to NULL or a constant under the purge exception. Keeps an audit trail
  but needs nullable columns or sentinels.
- **C (forward fix, independent).** Make `request_hash` an HMAC under a per-tenant key. Reduces
  guessability, erases nothing. Optional.

## 3. Open items from ADR-014 S11-016b

- **3.1 Table-level INSERT on `documents`.** The runtime role can INSERT with `purge_state` or
  `legal_hold` set; the application never does. PROPOSAL for Stage 2: a BEFORE INSERT trigger that
  refuses non-default values unless `current_user = 'dkms_purge'`. Not a column-level INSERT grant,
  because that must list every other column and breaks silently when a column is added. Accepted in
  Stage 1.1 because no code sets them.
- **3.2 Downgrading 0011 after a purge request** drops both columns and makes a purged document
  readable. PROPOSAL: the Stage 2 migration that adds the purge role refuses its own downgrade while
  any `purge_state IS NOT NULL` row exists. Runbook rule until then: never downgrade 0011 where
  `SELECT count(*) FROM documents WHERE purge_state IS NOT NULL` is above 0.
- **3.3 BUILDING-generation rows of a document purged mid-flight.** The worker refuses the source
  and publication refuses the version, and the reconciler fails stale BUILDING generations.
  PROPOSAL: the purge waits until the document has no BUILDING generation and no leased job (or marks
  them FAILED itself), then deletes. `purge-plan` lists BUILDING rows and the objects under
  `derived/`.

## 4. Crypto-shredding (DECISION-NEEDED-FROM-USER; recommendation: not in Stage 1.1)

What it would change: per-document data keys wrapped by a per-tenant KMS key; envelope encryption of
`originals/` and `derived/` objects. PostgreSQL content (`chunks.content`, tsvectors,
`chunk_identifiers`, embeddings) cannot be encrypted per column without losing full-text and vector
search, so it would need per-tenant databases, or backups would keep DB content until the window
expires. Per-document keys shred one document; per-tenant keys shred only a whole tenant.

Why not in Stage 1.1: no KMS in scope, large schema and search impact, and the DPO has not answered.

Revisit when any of these holds: the DPO requires immediate effect in backups; the backup window
exceeds the legal erasure deadline; backups leave the controlled environment; a tenant-offboarding
obligation appears.

## 5. Retention windows

Parameters, values are user policy (DECISION-NEEDED-FROM-USER). See
`docs/runbooks/backup-retention.md`.

## 6. Logs and caches

- **`log_min_error_statement`** (S11-016c residual). PROPOSAL: set it to PANIC (no STATEMENT lines on
  errors) in both compose files and the production configuration. Cost: harder SQL debugging; bind
  values are already hidden (F-01).
- **Artifact cache TTL** (F-12). PROPOSAL: the purge calls `ReadService.invalidate_artifacts`
  in process and waits a TTL (300 s) before deleting objects so other API replicas drop entries.
  Readability is checked before any cache lookup, so the TTL bounds memory retention only.

## 7. What Stage 1.1 does NOT guarantee

1. No purge runs. F-02, F-03 and F-04 are open.
2. Backups, WAL archives and replicas keep every row and object until they expire (F-17). Nothing is
   configured in the repository.
3. Object versions or noncurrent copies, if the production bucket enables versioning (F-10). The
   bucket state is unknown.
4. `SEARCH_EXECUTED` rows have `document_id` NULL and cannot be found per document; only time-based
   retention removes them (F-13).
5. Pseudonymous user ids stay in owner, creator, audit and membership columns (F-14).
6. Derived objects written before their generation row and orphaned by a crash cannot be located by
   `document_id` except through the prefix listing (F-08).
7. External consumers' caches (design step 7) and operator CLI output (F-28).

## Not verified by the drafter

The idempotency TTL default (48 h, taken from the ledger, not found in `config.py`), and whether 0003
has a reverse trigger blocking changes to the active generation of the version that search points at.
Line numbers in the inventory for 0003 point at the guard functions; the triggers themselves are in
0003 further down.
