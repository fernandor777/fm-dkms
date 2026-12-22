# ADR 016: Retry backoff that outlasts short outages (review02 finding 2)

Status: accepted (user-approved plan). Date: 2026-12-22.

## Context

A retryable failure waited `uniform(0, min(300, 2**attempts))` seconds. With 5 attempts the four
waits added up to at most 30 s, about 15 s on average. A restart of the object store or a similar
short outage could use every attempt, leaving the job `DEAD` until a manual reindex. Design v0.3.0
8.2 asks for exponential backoff with jitter and a cap, and fixes no numbers.

## Decision

- Upper bound `u = min(900, 30 * 4**(attempts-1))` seconds: 30 s, 2 min, 8 min, 15 min.
- Delay `uniform(u/2, u)`. The lower limit means no retry is near-immediate.
- `max_attempts` stays 5. No schema, API or configuration change. The values are constants.

With the defaults a job waits 765 to 1530 s (about 13 to 26 minutes) before `DEAD`.

## Consequences

- A job that always fails with a retryable error takes that much longer to reach `DEAD`. A reindex of
  its version is refused (409) meanwhile.
- A job interrupted by a worker shutdown is retried after 15 to 30 s (first attempt) or longer, not at
  once. It still consumes an attempt.
- Longer outages still end in `DEAD`.
- Jobs already in `RETRY_WAIT` keep their stored `next_attempt_at`.
