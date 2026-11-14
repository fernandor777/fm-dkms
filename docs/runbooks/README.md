# Operator runbooks

Step-by-step procedures for operators. Each runbook names the commands, the configuration it depends on
and the rollback facts. Decision records are in `docs/adr/`; contracts are in `docs/contracts.md`.

| Runbook | When to use it |
|---|---|
| [refresh-lexical-backfill.md](refresh-lexical-backfill.md) | After the 0008/0009 upgrade, after a change of `DKMS_IDENTIFIER_PATTERNS`, or after a lexical identity change: enqueue and monitor the `REFRESH_LEXICAL` backfill |
