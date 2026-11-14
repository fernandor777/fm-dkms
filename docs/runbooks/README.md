# Operator runbooks

Step-by-step procedures for operators. Each runbook names the commands, the configuration it depends on
and the rollback facts. Decision records are in `docs/adr/`; contracts are in `docs/contracts.md`.

| Runbook | When to use it |
|---|---|
| [refresh-lexical-backfill.md](refresh-lexical-backfill.md) | After the 0008/0009 upgrade, after a change of `DKMS_IDENTIFIER_PATTERNS`, or after a lexical identity change: enqueue and monitor the `REFRESH_LEXICAL` backfill |
| [purge-plan.md](purge-plan.md) | Before any erasure request for one document: read the read-only plan of every row and object it holds, with the verdict per place, the orphans, the missing keys and the places the plan cannot list (`python -m dkms.cli purge-plan`) |
| [migration-rehearsal.md](migration-rehearsal.md) | Before the first production upgrade past 0004, and before any downgrade: rehearse the upgrade, the search comparison, the REFRESH_LEXICAL subset and the downgrade refusals on a copy of a Stage 1 database (`alembic upgrade head`, `alembic downgrade`) |
| [dead-jobs.md](dead-jobs.md) | A DEAD job or a FAILED version: find it (metrics, read-only SQL, the processing API, the `JOB_DEAD` audit), read the error code, fix the cause, reindex, and never edit rows by hand |
| [visibility-changes.md](visibility-changes.md) | Changing a document's or a collection's visibility (PRIVATE or TENANT): who may change it, `If-Match`, the sharing gate, the audit events, what is not retroactive, and how to find who changed what |
| [backup-retention.md](backup-retention.md) | The proposed retention windows for backups, logs, audit and idempotency data, and their interaction with purge and legal hold (ADR-015 proposal; the values are for the records owner to set) |
