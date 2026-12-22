# ADR 017: A clean worker shutdown does not count as an attempt (review02 finding 3)

Status: accepted (user-approved plan). Date: 2026-12-22.

## Context

A stop request made the handler raise a retryable interruption, recorded as a normal failure. A job
on its last attempt became `DEAD` because of a restart or deploy. Design v0.3.0 says every attempt
counts and no job is claimed more than `max_attempts` times, whatever the reason.

## Decision

This is an exception to that rule. When a stop was requested, the lease is still held and the handler
reports `JOB_INTERRUPTED` or `PARSE_INTERRUPTED` within the shutdown deadline, the worker releases
the job: `RETRY_WAIT`, due at once, `attempts - 1`, under the same fence. No schema, API or
configuration change.

Everything else still counts: crashes, kills, missed shutdown deadlines, lost leases and every other
failure. So a document that breaks the worker still reaches `DEAD`.

## Consequences

- The number of claims of one job can exceed `max_attempts` by the number of clean shutdowns that
  interrupted it. `attempts <= max_attempts` still holds, and `claim_generation` still counts claims.
- A job interrupted by every restart never dies from those interruptions.

Known limit (not reproduced): a shutdown that signals the whole process group or cgroup, as systemd
does by default, can end the parse child before the worker sees its own stop request. That is recorded
as terminal `PARSE_RESOURCE_LIMIT`, so the job is `DEAD` and not released. `docker stop` signals only
PID 1. A systemd deployment should use `KillMode=mixed`.
