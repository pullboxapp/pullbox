# Pullbox integration API

Pullbox exposes one public integration contract under `/api/v2`. Use the
instance's `/docs`, `/redoc` or `/openapi.json` for current parameters and
response schemas. The browser and its internal URLs are not integration APIs.

## Upgrading

Replace **every** existing API key, including earlier scoped reading keys.
Old records remain available for revocation in Settings > Security > API Access.
They cannot authenticate and are not automatically upgraded. Generate one key
per integration, update the client, verify its capabilities and revoke the old
record. Changing a URL alone does not migrate a client.

Send the new key in the `X-API-Key` header over HTTPS. Never put it in a URL.
The value is shown only once. Sessions and local sign-in cannot substitute for
a key. Browser endpoints do not accept API keys.

## Operations

Paths below are relative to `/api/v2`. All operations require a valid key.
Start with `GET /capabilities` to discover the operations available to that
key on this installation. It requires no additional grant. The four grants
below do not permit changes to library metadata, downloads or import jobs.

| Permission | Operations |
| --- | --- |
| Any valid key | GET `/capabilities` |
| `library:read` | GET `/library/stats`, `/series`, `/series/{series_id}`, `/issues`, `/issues/{issue_id}` |
| `library:read` | GET `/story-arcs`, `/story-arcs/{arc_id}`, `/story-arcs/{arc_id}/memberships` |
| `library:read` | GET `/pull-list`, `/whats-new` (cached releases) |
| `library:read` | GET `/downloads` (saved queue or download history) |
| `health:read` | GET `/health` (saved summary, no live probes) |
| `reading:read` | GET `/reading`, `/reader/issues/{issue_id}/state` |
| `reading:read` and `reading:write` | PUT `/reader/issues/{issue_id}/completion`, `/reader/issues/{issue_id}/want-to-read` |

Filter issues by `series_id`. Reading is private to the key owner. When the
reader is disabled its operations are neither registered nor documented.
To update a reading flag, first retrieve the issue state and supply its
`state_version` as `expected_version` alongside the boolean `completed` or
`want_to_read`. A stale version requires rereading the state before deciding
whether to retry.

## Download Status

`GET /api/v2/downloads` returns saved queue entries, newest first. Use
`?view=history` for download outcomes ordered by last update. Both views
accept `limit` (1 to 200, default 50) and `offset` (default 0). For example:
`GET /api/v2/downloads?view=history&limit=10`.

Each item identifies the library series and issue, protocol, state, size in
bytes when known, and timestamps. A submission awaiting confirmation shows
`confirming` or `needs_review`; user cancellations show `cancelled`. A
`completed` transfer is not proof of import. Imported items and processing
failures belong to Post-Processing, not Downloads.

This read never polls clients, starts transfers or changes the queue. Release
names, paths, URLs, client identifiers and raw errors are not returned.

## Maintaining the contract

Register only approved integration operations in the public router. Use a
single `Require` dependency and its permission declaration for each operation.
Authorization, capabilities and OpenAPI must agree. Keep browser, setup,
key-management and infrastructure handlers off the public router. Test the
exact method and path set with Reading enabled and disabled. Keep the table
above in sync with the router, including the required permissions. Hiding
a handler from the schema does not retire it.
