# ADR 007: Collection lifecycle, membership and ETag rules

Status: proposed (MVP-015). Date: 2026-11-05.

## Context

MVP-015 adds the collection routes of plan section 7.1: create, list, read, patch, archive, attach,
detach and list members. Collections are flat, PRIVATE, and separate from document permission.
The schema (migration 0002) already provides the tables, constraints, trigger and grants.

## Decision

- **Access.** Every collection operation requires the owner or a same-tenant admin
  (`collection_owner_predicate`). Missing, other-tenant and not-manageable collections return one
  body: `404 COLLECTION_NOT_FOUND`. Membership grants no document permission.
- **Document access on attach.** Attach requires `document_write_predicate` (owner or same-tenant
  admin). TENANT visibility does not grant association. Archived documents are not attachable
  and return `404 DOCUMENT_NOT_FOUND`.
- **Lock order.** Mutations take the collection row `SELECT ... FOR UPDATE` first. Attach then takes
  the document row `FOR SHARE`. Detach and list take no document lock. Attach and archive are
  serialized on the collection row. An attach after the archive commits sees ARCHIVED and is refused.
- **Precedence.** Collection missing or denied (404), then ETag (412), then ARCHIVED (409), then
  context validation (422) for PATCH. For attach: collection 404, then collection ARCHIVED 409,
  then document 404. For detach: collection 404, then the membership row is deleted; only when
  no row existed is the document required to be readable (404 DOCUMENT_NOT_FOUND otherwise).
  This keeps an existing membership removable by the collection manager even after the document
  becomes unreadable, while a non-member cannot probe documents it cannot read.
- **ETag.** Strong `"<row_revision>"`. Creation sets `"1"`. Each real mutation (PATCH with at least
  one field, archive) adds 1 to the revision. `If-Match` absent is 428. Malformed (`W/`, `*`,
  unquoted, lists, zero, non-numeric, beyond bigint) is 412. A value that differs from the locked
  row is 412. The comparison happens after the row lock.
- **Empty and unchanged PATCH.** Requires `If-Match`. A field counts as changed only when its
  effective value (after merging with the locked row) differs from the stored value. A patch with no
  effective change, including an empty body or values equal to the current ones, is a no-op: 200,
  same ETag, no revision bump, no audit. A real change bumps the revision once and the audit lists
  only the fields that actually changed. `name` is assigned only when it is non-null.
- **PATCH semantics.** Omitted means unchanged. Explicit null clears nullable fields. `name` cannot
  be null. The context triple is validated after merging with the locked row (type and ID both set
  or both null, and a system needs the pair).
- **Archive.** ACTIVE: set ARCHIVED, bump the revision, audit once, 204 with the new ETag. Already
  ARCHIVED at the current revision: 204, no change, no audit. Stale: 412. Memberships, documents,
  originals and derived rows are not touched.
- **Membership.** `INSERT ... ON CONFLICT DO NOTHING RETURNING added_at`. A new row is 201 and
  audited. A replay is 200 with the original `added_at`, not audited. Detach is idempotent (204)
  and audited only when a row was deleted.
- **Listing.** Collections: ACTIVE only by default, newest first (`created_at`, `id` descending),
  optional paired context filter (and system with the pair). Archived collections stay readable by
  ID. Members: documents that are members AND readable by the caller (`document_read_predicate`
  applied in the same query). Member listing works on archived collections, which is documented as
  read-only access. Neither list returns counts.
- **No side effects.** No collection operation creates or changes processing jobs, chunks,
  embeddings, versions, index generations or objects.
- **Create validation.** Context rules (and the whole create command) are checked by the service
  before any SQL. A violation is `422 VALIDATION_ERROR`, the same as the PATCH path.
- **Audit actions.** `COLLECTION_CREATED`, `COLLECTION_UPDATED` (metadata `fields` lists the
  changed field names), `COLLECTION_ARCHIVED`, `COLLECTION_DOCUMENT_ATTACHED`,
  `COLLECTION_DOCUMENT_DETACHED`. All use outcome `SUCCESS` and carry `collection_id`.

## Consequences

- `CollectionHooks` is a deliberately inert seam. Production never sets it. When set, it is invoked
  inside the collection row lock (only in tests) so that races can be held at a known point.
- No new `ErrorCode` values are needed. The existing `COLLECTION_NOT_FOUND`,
  `COLLECTION_ARCHIVED`, `DOCUMENT_NOT_FOUND`, `PRECONDITION_REQUIRED`, `PRECONDITION_FAILED`
  and `VALIDATION_ERROR` cover the routes.
- `GET /v1/collections` gained an optional `context_system` filter (paired with type and ID). That is
  additive. The collection DTO snapshots are unchanged.
- `MembershipView` is a new response DTO for attach.
- Archived documents cannot be attached. They return 404, not a new 409 code, so no code was added.
  A later ADR may add `DOCUMENT_ARCHIVED` if the product needs the distinction.

## Addendum (S11-011b): association rule for TENANT documents

The "Document access on attach" rule above is superseded for Stage 1.1. Attach requires document
READ access (owner, `TENANT` visibility in the same tenant, or same-tenant admin), checked with the
document read predicate under a `FOR SHARE` lock. Document write rights are not required. The
collection side is unchanged: the caller must own or administer the collection in the same tenant,
otherwise `404 COLLECTION_NOT_FOUND`. A `PRIVATE` document of another user stays
`404 DOCUMENT_NOT_FOUND`. Cross-tenant attach is refused in both directions. Basis: the Stage 1.1
acceptance in docs/plan/DKMS_Stage1.1_Implementation_Issues.md (S11-011: "B can add it to B's own
collection"). Membership still grants no document permission.
