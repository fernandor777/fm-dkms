# Runbook: visibility changes (documents and collections)

Stage 1.1, S11-017c. Decision records: `docs/adr/014-stage11-as-built-mapping.md` (S11-011c addendum)
and `docs/adr/007-collections.md`. Contract: `docs/contracts.md` (document and collection PATCH). Field
reference: `docs/api.md`. Validity dates (`valid_from`, `valid_to`) travel in the same document PATCH
but are not covered here beyond what is said in section 2.

Visibility has two values: `PRIVATE` (owner, same-tenant admin) and `TENANT` (every member of the tenant
may read, subject to the read rules). `TENANT` never grants write or mutation rights.

## 1. Who may change what

| Object | Route | Who may change it | Everyone else |
|---|---|---|---|
| Document | `PATCH /v1/documents/{document_id}` | The document owner, or a same-tenant admin (`DKMS_ADMIN` in `X-User-Roles`), while the document is ACTIVE | Uniform `404 DOCUMENT_NOT_FOUND`. A tenant reader of a `TENANT` document cannot change it |
| Collection | `PATCH /v1/collections/{collection_id}` | The collection owner, or a same-tenant admin | Uniform `404 COLLECTION_NOT_FOUND` for a collection they cannot manage |

The identity comes from the trusted gateway headers `X-User-Id`, `X-Tenant-Id` and `X-User-Roles`.
A caller in another tenant always gets the same 404 as a missing object.

## 2. How to change visibility

Both PATCH routes require `If-Match` (the optimistic-lock revision). The ETag is the strong validator
`"<row_revision>"`:

1. Read the current revision.
   - Document: `GET /v1/documents/{document_id}` returns `row_revision` in the body. **The GET response
     carries no `ETag` header in Stage 1.1**: take the number from the body.
   - Collection: `GET /v1/collections/{collection_id}` returns the `ETag` header (`"<revision>"`).
2. Send the PATCH with `If-Match: "<row_revision>"` and a body that names the field:

   ```http
   PATCH /v1/documents/{document_id}
   If-Match: "7"
   Content-Type: application/json

   {"visibility": "TENANT"}
   ```

   A collection PATCH is the same shape on `/v1/collections/{collection_id}`. Its body also takes `name`,
   `description` and the context fields; send only what you change.

3. Read the result:

   | Status | Meaning |
   |---|---|
   | `200` with a new `ETag` | Changed. The `ETag` is the new revision |
   | `200` with the same `ETag` | No effective change (the value already matched). No revision bump and no audit row |
   | `412 PRECONDITION_FAILED` | The `If-Match` is missing its quoted number or does not match the current revision. Someone else changed the object. Read it again and decide |
   | `428` | `If-Match` is missing |
   | `422 VALIDATION_ERROR` | Empty body, or `visibility` is null, or a validity range is inverted |
   | `403 HTTP_ERROR` | The sharing gate refused a change TO `TENANT` (section 4) |
   | `404` | Missing, another tenant, archived (for documents), or not manageable by the caller |

A document PATCH with the same visibility is a no-op. A PATCH that names only validity dates does not
change visibility and writes only the validity audit row, if the dates change.

## 3. Audit events

Each real change writes one audit row in the same transaction as the change. The metadata carries only
the old and the new value, never a title or a file name.

| Action | Written for | `metadata` | Object column |
|---|---|---|---|
| `DOCUMENT_VISIBILITY_CHANGED` | A document visibility change | `{"old": "PRIVATE", "new": "TENANT"}` | `document_id` |
| `DOCUMENT_VALIDITY_CHANGED` | A change of `valid_from` or `valid_to` | `{"old": {"valid_from": ..., "valid_to": ...}, "new": {...}}` (ISO dates or null) | `document_id` |
| `COLLECTION_VISIBILITY_CHANGED` | A collection visibility change | `{"old": "PRIVATE", "new": "TENANT"}` | `collection_id` |
| `COLLECTION_UPDATED` | Any collection PATCH that changed a field | `{"fields": "<comma-separated names of the changed fields>"}` | `collection_id` |

Refused requests (404, 412, 422, the 403 gate) write no audit row, which is the write-denial convention of
the services. The gateway access log and the API access log still record the requests (client address, method,
path without the query string, status). Neither carries the audit `request_id`: the gateway writes its own
`rid`, and the API access log has no ID. Match a refused request by time, path and client address.

Each audit row carries `actor_user_id` (the caller), `request_id` (the `X-Request-ID` of the request), and
`occurred_at`.

## 4. The TENANT sharing gate

`DKMS_TENANT_VISIBILITY_REQUIRES_ROLE` (default `false`):

- `false`: any owner may set `TENANT` on a document or a collection, on create, upload or PATCH.
- `true`: setting `TENANT` requires one of the roles in `DKMS_TENANT_SHARING_ROLES` (default
  `DKMS_ADMIN`). Otherwise the change is refused with `403 HTTP_ERROR`, detail "Your roles do not allow
  TENANT visibility.", and no audit row is written. Clearing to `PRIVATE` is never refused.
- The gate starts up only with at least one role named in `DKMS_TENANT_SHARING_ROLES`. An unknown role
  name fails startup.

The gate never grants read or write. It only decides who may set `TENANT`. Changes take effect on the
next request.

To turn the gate on, set `DKMS_TENANT_VISIBILITY_REQUIRES_ROLE=true` on the API (the roles default to
`DKMS_ADMIN`; set `DKMS_TENANT_SHARING_ROLES` only to change them) and restart the API. Confirm with one
refused and one allowed request in a test tenant. `docs/environment.md` lists the variables; record the
value in the deployment's configuration record.

## 5. When a change takes effect and what it does not reach

### Immediate effect

- The new value is visible from the moment the transaction commits. Nothing is cached in the database or
  the API for authorization: the read predicates in `dkms.adapters.db.scope` run on each request.
- A `TENANT` document appears in search and in reads for every member of the tenant on the next request.
  A `PRIVATE` document disappears for everyone except the owner and same-tenant admins on the next
  request. A purged document is unreadable for everyone, admins included (the purge gate in
  `document_read_predicate`).
- A collection's visibility changes who can list and read the collection. It does not change the
  visibility of its documents, and document visibility does not change collection membership. Both
  checks apply independently: a member of a `TENANT` collection still needs read access to each document.
- Requests already running when the change commits may return the old state. This is the normal
  read-committed behaviour.

### What is NOT retroactive

Changing visibility back does not recall what was already disclosed:

| Copy | What happens |
|---|---|
| Originals already downloaded (`GET .../versions/{version_id}/content`, audited as `VERSION_DOWNLOADED`) | The bytes are outside DKMS. Nothing can recall them. Record the download in the audit and treat it as a disclosure |
| Chunks, extractions and search snippets already returned to clients | Held by the client. Not recalled |
| HTTP responses cached by intermediaries | Every `/v1` JSON and problem response carries `Cache-Control: private, no-store` (S11-016c). A proxy that ignores it can keep a copy: check the proxy |
| The process-local artifact cache | Holds validated content per version and generation in each API process. Authorization is checked in SQL before a cached artifact is returned (`read_service._active_evidence`), so a cached entry is never served to a caller who cannot read the document. Other replicas keep their entries until eviction. This is a retention matter for memory, not an authorization path |
| Access logs (gateway, API) | Keep the `document_id` in the URI and the client address for their retention window (`docs/runbooks/backup-retention.md`). The visibility value is not logged |
| Audit rows of earlier reads and searches | Unchanged. `SEARCH_EXECUTED` stores a query hash, not the text |
| Backups and replicas | A restored backup brings back the visibility it held when taken. After any restore, check the visibility of the affected documents against `audit_events` |
| Documents in a collection that becomes `PRIVATE` | Keep their own visibility. Only the collection's listing changes |

If a document was disclosed by mistake, the visibility change stops further access. It does not stop the
disclosure that already happened. Escalate it under the incident procedure with the audit evidence in
section 6.

## 6. Find who changed what

Every change is in `audit_events`. The queries below are read only. Replace `<tenant>`, `<document_id>` or
`<collection_id>`.

Visibility and validity changes for one tenant, newest first:

```sql
SELECT occurred_at, actor_user_id, request_id, action, document_id, collection_id, metadata
FROM audit_events
WHERE tenant_id = '<tenant>'
  AND action IN ('DOCUMENT_VISIBILITY_CHANGED', 'DOCUMENT_VALIDITY_CHANGED',
                 'COLLECTION_VISIBILITY_CHANGED')
ORDER BY occurred_at DESC
LIMIT 100;
```

The full history of one document, including its reads and downloads:

```sql
SELECT occurred_at, actor_user_id, request_id, action, outcome, metadata
FROM audit_events
WHERE tenant_id = '<tenant>'
  AND document_id = '<document_id>'
ORDER BY occurred_at;
```

The changes to one collection:

```sql
SELECT occurred_at, actor_user_id, request_id, action, metadata
FROM audit_events
WHERE tenant_id = '<tenant>'
  AND collection_id = '<collection_id>'
  AND action IN ('COLLECTION_VISIBILITY_CHANGED', 'COLLECTION_UPDATED')
ORDER BY occurred_at;
```

Who changed a document to `TENANT` in the last 30 days:

```sql
SELECT occurred_at, actor_user_id, request_id, document_id
FROM audit_events
WHERE tenant_id = '<tenant>'
  AND action = 'DOCUMENT_VISIBILITY_CHANGED'
  AND metadata ->> 'new' = 'TENANT'
  AND occurred_at > now() - interval '30 days'
ORDER BY occurred_at DESC;
```

The `request_id` of an audit row is the request's `X-Request-ID` (the API adopts a sane one sent by the
client, or generates one). The API returns it in the `X-Request-ID` response header and in error bodies.
Do not paste titles, file names or document content into the ticket: the audit rows carry none, and
the logs do not carry them either.

## 7. Never do these

- **Do not change `documents.visibility` or `collections.visibility` with SQL.** A direct update takes
  effect without an audit row, without the revision bump and without the `If-Match` check. Use the PATCH.
- **Do not delete or edit `audit_events` rows** to hide a change.
- **Do not promise recall.** A visibility change is a control on future access only (section 5).
- **Do not use a `TENANT` setting to grant write access.** Writes stay with the owner and admins.

## 8. Checklist for a change request

1. The requester names the object (document or collection ID), the new value, and the reason.
2. The owner (or a same-tenant admin) makes the change through the PATCH with `If-Match`. The operator
   does not do it with SQL.
3. Read back the object: the new value and the new `ETag` (or `row_revision`).
4. Check the audit row (section 6). Neither access log carries the audit `request_id`, so match the access
   log by time, path and client address.
5. If the change exposes content to a wider audience, record the decision with the data owner.
