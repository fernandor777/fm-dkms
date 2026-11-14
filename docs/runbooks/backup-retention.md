# Backup and log retention

Status: PROPOSAL (S11-016e, ADR-015 section 5). Every value is a parameter for the DPO or records
owner to set (DECISION-NEEDED-FROM-USER). Nothing here is configured by the repository today.

| Stream | Parameter | Recommended default | Purge or legal-hold interaction |
|---|---|---|---|
| `audit_events` (non-search) | `AUDIT_RETENTION` | Retention period of the related file, at least 5 years | Kept after purge (identifiers only). Rows of a held document are never aged out. (F-13) |
| `SEARCH_EXECUTED` rows | `SEARCH_TELEMETRY_RETENTION` | 90 days | Cannot be found per document, so time is the only control. (F-13) |
| Gateway access log | `GATEWAY_LOG_RETENTION` | 30 days | Holds the client IP and `document_id` in the URI; no user or tenant since S11-016c. (F-06) |
| API, worker and CLI JSON logs (incl. uvicorn) | `APP_LOG_RETENTION` | 30 days | Ids only; not rewritten on purge. |
| PostgreSQL server log | `PG_LOG_RETENTION` | 14 days | Terse since S11-016c; set `log_min_error_statement` (ADR-015 section 6). (F-11) |
| DB base backups and WAL (PITR) | `BACKUP_RETENTION` | 35 days | The purge record states "residual copies until purge date + `BACKUP_RETENTION`". Restoring a backup re-creates purged data, so after a restore re-run every purge recorded after the backup time. (F-17) |
| Replicas | same as primary | Replicate the purge, no extra window | Logical replicas must replicate DELETEs. (F-17) |
| Object versions, noncurrent copies | `OBJECT_NONCURRENT_EXPIRY` | Versioning off; if on, noncurrent expiry of 30 days or less | The purge must delete every version; object lock prevents purge. (F-10) |
| Idempotency replay | `DKMS_IDEMPOTENCY_TTL_HOURS` | 48 h (existing, unverified) | Purge after `expires_at` (ADR-015 F-04). |
| CI logs (`.ci-logs/`) | n/a | Prune after each release | Synthetic data only. (F-28) |

Legal hold rule (PROPOSAL):
- `legal_hold = true` blocks the purge (design step 1, 409 `LEGAL_HOLD`; not implemented in Stage 1.1,
  the column is stored only).
- A hold does not extend log or backup windows by itself. Where the DPO requires that, the hold must
  suspend backup and object expiry for the affected copies, which needs a separate restorable archive.

Operator checks before loading real data (design 15.4):
1. Record the production bucket versioning, lifecycle and object-lock state in `docs/environment.md`.
2. Configure the log sinks with the windows above.
3. Confirm `BACKUP_RETENTION` is no longer than the legal erasure deadline. If it is longer, revisit
   crypto-shredding (ADR-015 section 4).
