# Pullbox API v2

V2 is additive. Do not point a v1 client at v2 or reuse its credential.
Existing v1 keys, the browser session and the operator-only registry are not
v2 integration credentials. The registry in **Security > API Access** creates
and revokes keys for either version. The raw key appears only at creation.

## Discovering access

Send a scoped key in the `X-API-Key` header over HTTPS, never in the URL.
`GET /api/v2/capabilities` returns the scopes granted to that key and the
implemented operations it can use. Check the returned `operations` list for
the method and path template, such as `PATCH /api/v2/issues/{issue_id}`.
`GET /api/v2/library/stats` uses the same library counts as v1.

| Scope | Intended access |
| --- | --- |
| `read` | Library reads |
| `metadata:write` | Metadata decisions |
| `acquisition:write` | Search and download actions |
| `library:write` | Managed library and file operations |
| `admin` | Administrative operations exposed to integrations |

Scopes are independent. No permission implies another, and even `admin`
cannot mint keys. Choose only the permissions needed. Reserved permissions
will apply to future operations as they become available. Revoke and replace
a key to change its grants. Revocation, expiry and inactive accounts take
effect on the next authentication.

## Reading the catalog

All paths below are relative to `/api/v2`. GET requires `read`. Use Pullbox
record IDs in the path, not provider IDs.

| Paged GET | Optional filters |
| --- | --- |
| `/series` | `q` (literal title substring), `monitored` |
| `/issues` | `series_id`, `status` |
| `/series/{series_id}/issues` | `status` |
| `/story-arcs` | `q`, `monitored`, `lifecycle` (defaults to `active`; use `archived` for archived arcs) |
| `/story-arcs/{arc_id}/memberships` | None. Includes unresolved chapters in reading order. |

GET `/series/{series_id}`, `/issues/{issue_id}` or `/story-arcs/{arc_id}`
for the accepted metadata, protected fields, source labels and revision.
`provider_ids` reports verified identities at the resource's own level.
An LOCG edition ID is not a parent series ID. On Series, `issue_count` is
the catalog count and `library_issue_count` counts issue records. On Issues,
`number` is text, `inherited_fields` identifies inherited values, and
`catalog_page_count` is independent of `files[].page_count`. File paths and
checksums are not part of these responses.

## Reading relationships

These are paged GETs under `/api/v2` requiring only `read`. They use the local
library. No request refreshes a provider profile, downloads artwork, changes
membership or selects a digital cover.

| Path | Contents and optional filters |
| --- | --- |
| `/issues/{issue_id}/creators` | Saved bylines grouped by resolved profile, retaining each credited name, role and scope. |
| `/issues/{issue_id}/characters` | Saved cast and verified roles in library order. |
| `/issues/{issue_id}/subjects` | Saved appearances. Filter by `kind=teams`, `locations` or `universes`. |
| `/issues/{issue_id}/contents` | Provider entries in sequence order. Filter by `kind=story`, `preview`, `supplement` or `unclassified`. |
| `/issues/{issue_id}/variants` | Current registry covers, provider listings, cover credits and identifier confidence. |
| `/issues/{issue_id}/ownership` | Registered digital files, primary first, and each file's cover decision. |
| `/creators/{profile_id}/issues` | Issues with saved creator credits. Optional `role`, e.g. `penciller`. |
| `/characters/{character_id}/issues` | Saved issue appearances with consolidated counts. Optional `role`. |
| `/subjects/{subject_id}/issues` | Issues with a current saved link to that team, location or universe. |

For a non-null `profile_id`, GET `/creators/{profile_id}`,
`/characters/{character_id}` or `/subjects/{subject_id}` for its profile.
Use the returned library ID for navigation, not an external ID. A merged
profile returns its canonical ID and the contributing identities. Provider
namespaces such as `gcd` are distinct from data sources such as `gcd_local`.
An unresolved label can remain in the library without a profile. A profile
that no longer resolves returns 404. Malformed saved credits return 409.

Content entries require both a verified issue and its matching parent.
Different providers can describe the same story; each observation keeps its
original `type`, nullable title, credits, appearances and external references.
`inferred_story` reports corroborating evidence without rewriting the original
classification. Preview-only names do not create main issue memberships.

Variant IDs describe the catalog, not ownership. Match an ownership row's
`id` to an issue file ID. A `manual` decision supplies a `variant_id`; an
`unidentified` or `review` decision does not. An empty collection of digital
copies makes no claim about physical ownership.

## Editing library metadata

PATCH the same detail path with both `read` and `metadata:write`. Copy the
latest GET's `revision` string unchanged into `expected_revision`. Send only
the fields to change. For example, to edit an issue:

```json
{
  "expected_revision": "<revision from the issue response>",
  "edits": {
    "title": {"action": "set", "value": "Night Shift"},
    "notes": {"action": "clear"},
    "keywords": {"action": "reset"}
  }
}
```

The existing editors validate and normalize the changes. `set` and `clear`
protect the value or intentional blank from refresh unless `"protect": false`
is supplied. `reset` releases protection under the editor's rules, allowing
inheritance where applicable. It does not fetch data. Only `set` accepts
`value`. Pass genres, keywords, story titles, reprints and cover brands as
arrays of strings; publication titles, story arcs and web links as arrays
of objects. Issue prices use one amount and currency per line, e.g. `3.99 USD`.

Use the PATCH schema for writable field names, not the entire GET response.
Story Arc edits are limited to title, description and publisher on active arcs.
Descriptive issue story arcs do not change tracked memberships. These edits
cannot relink providers, change creator or appearance relationships, start
acquisitions, delete records, contact providers or write comic files or sidecars.

A successful PATCH returns the updated detail. On 409, read the record again
and review the conflict before resubmitting. Do not blindly replay edits with
a new revision. Unknown fields and invalid values return 422.

## Structured issue editing

GET `/issues/{issue_id}/metadata-editor` with `read` for saved values, inherited
values, protection, allowed options and available relationship assignments.
PATCH that same path with `read` and `metadata:write`. Use this editor's
`revision` as `library_revision`, not a provider ID or a file revision.
Send an explicit `protect` boolean on each edit. For example:

```json
{
  "library_revision": "<editor revision>",
  "edits": {
    "credits": {
      "source": "custom",
      "value": "Alex Ink | writer",
      "protect": true,
      "billing": {"revision": "<creator_options revision>", "profiles": {"Alex Ink": 42}}
    }
  }
}
```

Use the actual profile IDs and revision from the editor options. Use `cast`
for characters and `subjects` for teams, locations and universes. Assignments
affect this issue, not the shared profile. A changed revision requires review.
This path does not import file values or write files.

## Comparing provider values

GET `/issues/{issue_id}/provider-values` or `/series/{series_id}/provider-values`
with `read` for saved and local evidence, without live requests. POST the same
path with `{}`, `read` and `metadata:write` for an explicit cache-first fetch.
Configured sources, availability and request limits still apply. Fetching is
not acceptance. Linking and unlinking providers are separate operations and
are not exposed here.

To select a verified field, use the current revision and a `set` decision on
the Series or Issue detail PATCH. Copy the returned value and include
`"selection": {"source": "<source>", "proof": "<proofs for this field>"}`.
Use the corresponding structured rows, resource IDs or rating count when
required by the field's schema. The editor verifies the source and value.
Do not reuse the proof for a different field or record.

## Provider links

Use a Pullbox record ID, not a provider ID. The base paths are
`/series/{id}/provider-links`, `/issues/{id}/provider-links` and
`/story-arcs/{id}/provider-links`, relative to `/api/v2`. A GET with `read`
returns current identities and available sources without a live lookup.
All POSTs require both `read` and `metadata:write`. **Unlink confirmation
also requires `library:write`**, even when no files need changing.

Append the following paths to the appropriate base:

| POST | Request |
| --- | --- |
| `/search` (Series or Story Arc) | One available `source`, `query` and optional one-based `page`. |
| `/candidates` (Issue) | One available `source` and optional `page`. The verified Series link supplies the parent. |
| `/locg/search` (Series) | `query`; use `outcome.next_offset` as `offset`, or `more_ticket` to request more results. Choose an edition group via `selected` and use `check_single` only when offered. |
| `/locg/candidates` (Issue) | Verified `parent_id` and optional `page`. Honor `catalog_progress.wait_seconds` and request its `next_page` before reviewing candidates. |
| `/locg/details` (Issue) | `parent_id` and `external_id` for an optional detail lookup. |
| `/preview` | `source` and the selected `external_id` as a string. LOCG Series selections also need the search `query`, and editions need `edition_parent_id`. LOCG Issues require `parent_id`. Include `release_revision` when provided. |
| `/confirm` | The preview's `confirmation` and `confirm_link: true`. Only when `edition_conflict` is true, also send `confirm_edition: true` after reviewing the printing, binding and dates. |
| `/unlink/preview` | An existing `namespace` and exact `external_id`, e.g. `{"namespace":"metron","external_id":"42"}`. |
| `/unlink/confirm` | The removal's `confirmation` and `confirm_unlink: true`. Include `confirm_write: true` only when `requires_file_write` is true and the listed file changes are approved. |

Search and preview can use providers and save observations. They do not bind
an identity. Compare the current record with the candidate and inspect
`additional_links` before confirming. A null confirmation is not actionable.
Issue confirmation may fill eligible missing library values. A conflicting
GCD edition confirmation authorizes only the link, not a date replacement.
Linking does not start a series-wide refresh, synchronize comic files, or
replace a Story Arc reading order.

Review dependent removals, cleared fields, replacements, preserved values,
affected issue documents, sidecar count and cached artwork before unlinking.
Standalone LOCG editions display the parent on the Series; unlink the Issue
using `edition_issue_id` as its local ID and `edition_external_id` as its
provider ID. Removing an arc catalog preserves its chapters and reading order.
Manual relinking requires a fresh preview.

Confirmations expire after 15 minutes and are specific to the reviewing
user, key, operation and record. Do not log them or pass them in URLs.
A 409 requires rechecking the review. Series file changes are journaled
individually: after interruption check completed work before previewing
again. Never assume a failed request undid earlier file changes.

## Background metadata jobs

All operations below require both `read` and `metadata:write`, **including
polling**. Use the same user and scoped key throughout. Synchronize apply
and control additionally require `library:write`. Other keys and browser
jobs are not accessible by run ID.

POST `/metadata/{workflow}/preview` to queue a preview. HTTP 202 returns
a job receipt, not a completed change. GET `/metadata/{workflow}/{run_id}`
with the receipt's `id` for progress and results. Results use one-based
`page` and optional `result` (default `all`), with `page_size`, `total` and
`has_more`. Review the results before using a `confirmation`. Confirmations
expire after 15 minutes. Reload and review changed evidence on 409.

| Workflow | Preview input | Separate decision |
| --- | --- | --- |
| `refresh` | Choose one of `series_id`, `publisher_id` or `whole_library: true`. A series may include up to 100 distinct `issue_ids`. | POST `/metadata/refresh/{run_id}/apply` with `confirmation`. This accepts the **whole reviewed proposal set**, not just the visible page, into the library only. |
| `reconcile` | Supply a `query`, `{}` for all records, or `refresh_run` for a completed Refresh **apply** job. | POST `/metadata/reconcile/{run_id}/resolve` with `confirmation`, `page`, `result` and `selected` choice codes from one issue. This saves library decisions only. |
| `synchronize` | Use a query, all records, a Refresh apply ID in `refresh_run` or a reviewed `reconcile_run`. Set `destination` to `comics`, `series` or `both` (default). | POST `/metadata/synchronize/{run_id}/apply` with an explicit selection from the signed page. Only approved targets are queued. |

Refresh defaults to `mode: "missing"` and `catalog: "local_cached"`. Use
`mode: "managed"` to include eligible existing fields. Set `owned_only` or
`groups` to narrow the preview. Only selected issues can request an explicit
`online_source` with the default catalog. Refresh returns 25 rows per page;
Reconcile and Synchronize return 10 and support `ready`, `review` and `applied`
filters. Repeat the exact page and filter when confirming a page selection.

Example Synchronize approval:

```json
{
  "page": 1,
  "result": "ready",
  "confirmation": "<confirmation from this preview page>",
  "confirm_write": true,
  "issue_ids": [123],
  "series_ids": [45]
}
```

An issue selects its ComicInfo.xml and MetronInfo.xml pair. A series selects
series.json only. Omit either list to leave those files alone. This manual
approval does not change automatic synchronization settings. Poll the write
job for progress and the original preview for per-target outcomes. A changed
file can still require review after approval.

POST `/metadata/{workflow}/{run_id}/control` with `{"action":"pause"}`,
`{"action":"resume"}` or `{"action":"cancel"}` when allowed by the job state.
Cancellation does not undo completed changes.

## Shared contracts

- Register public operations before building the integration contract. Use
  one `Require` dependency and its `schema` as the operation's `openapi_extra`.
  Every listed scope is required. A missing or mismatched declaration stops
  registration. Keep interactive controls out of the integration contract.
- Use strict input models that reject unrecognized fields. Do not silently
  discard edits. Use shared library services and the metadata data contract;
  do not reimplement provider priority or treat raw evidence as accepted data.
- Use `Page` for catalog lists: `limit` defaults to 50 (1 to 200), `offset` defaults
  to 0. Return `items`, `total`, `limit`, `offset` and `has_more`.
- Errors use `{"error":{"code":"...","message":"..."}}`. Use the HTTP status
  and code, not message text. An invalid key returns 401, insufficient grants
  return 403, and invalid input returns 422. Include `X-Request-ID` from the
  response in support reports, not the credential.
- Preserve v1 URLs, public schemas and validation responses. An operator
  request specifying scopes must never silently create an unrestricted v1 key.
