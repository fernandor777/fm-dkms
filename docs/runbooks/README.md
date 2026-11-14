# Operator runbooks

Step-by-step procedures for operators. Each runbook names the commands, the configuration it depends on
and the rollback facts. Decision records are in `docs/adr/`; contracts are in `docs/contracts.md`.

| Runbook | When to use it |
|---|---|
| [refresh-lexical-backfill.md](refresh-lexical-backfill.md) | After the 0008/0009 upgrade, after a change of `DKMS_IDENTIFIER_PATTERNS`, or after a lexical identity change: enqueue and monitor the `REFRESH_LEXICAL` backfill |
| [purge-plan.md](purge-plan.md) | Before any erasure request for one document: read the read-only plan of every row and object it holds, with the verdict per place, the orphans, the missing keys and the places the plan cannot list (`python -m dkms.cli purge-plan`) |
| [migration-rehearsal.md](migration-rehearsal.md) | Before the first production upgrade past 0004, and before any downgrade: rehearse the upgrade, the search comparison, the REFRESH_LEXICAL subset and the downgrade refusals on a copy of a Stage 1 database (`alembic upgrade head`, `alembic downgrade`) |
