# ADR 018: The OpenAPI document declares what the server already requires

Status: accepted (user-approved plan). Date: 2026-12-22.

## Context

The generated document had no request body for the two uploads and no identity headers, because both
are read from the raw request. Swagger UI and generated clients could not call the API. The Stage 1
compatibility test fails on any change it classes as breaking.

## Decision

- Declare the multipart body of both uploads, the three identity headers as security schemes, and
  `If-Match` as required on collection PATCH and DELETE. Declare the optional `Content-Digest`.
- `dkms.api.openapi` adds what route declarations cannot express. Request handling is unchanged.
- `metadata` is a string part with a `contentSchema`, so that it is sent as a form field.
- The compatibility test accepts an exact list of entries (`ACCEPTED_BREAKING`). Any other breaking
  entry still fails.

## Consequences

- A client generated from the new document differs from one generated from the Stage 1 document
  (required parameters and bodies appear). The requests the server accepts are the same.
- Identity headers are declared although the gateway sets them in production; the descriptions say so.
