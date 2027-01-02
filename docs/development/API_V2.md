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
| `reading:read` | View the key owner's reading activity |
| `reading:write` | Update the owner's progress, lists and bookmarks (also requires `reading:read`) |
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

All paths below are relative to `/api/v2`. Catalog GET requires `read`. Use Pullbox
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

## Dashboard, Pull List and What's New

These GETs require `read`. They do not change monitoring, trigger searches,
probe providers or refresh feeds. They return no personal reading history,
download links, raw provider payloads, local paths or action tokens.

| Path | Result |
| --- | --- |
| `/dashboard` | Library counts, active downloads, pending decisions, near-term release risk, health alerts, review and search counts, ranked priority signals and computation time. No parameters. |
| `/pull-list` | Series and issue counts with library-wide `summary` totals. `total` counts only matching series. |
| `/whats-new` | Grouped cached releases, matching local series and issue IDs when known, issue state and cache freshness. |

Both lists accept `limit` (default 25, maximum 100), `offset` (default 0),
`q` and `sort`. Prefix a sort with `-` for descending order. Filtering and
grouping apply before pagination.

**Pull List:** `filter` accepts `monitored` (default), `wanted`, `complete`,
`paused`, `review` or `arcs`. Review and arc demand can include paused
series. Search matches literal text in titles, sort titles and start years.
Sort by `title` (default), `owned`, `wanted`, `downloading`, `total`,
`progress` or `status`. Ownership counts distinct issues with registered
files, not copies. Completion uses the monitored issue total in the summary
and the individual series total on each row.

**What's New:** `window=current` (default) returns the newest cached
This Week feed. Supply `date=YYYY-MM-DD` for a specific cached feed.
`window=upcoming` returns all Coming Soon weeks; use a date from `weeks`
to select one. An issue's own Store date can differ from its week's date.
Use `publisher` for an exact case-insensitive publisher name. Sort by
`release` (default), `date`, `issue`, `publisher`, `pulls`, `rating`, `price`
or `variants`. A search can match a grouped variant title.

The requested window never silently switches. `cache.status` is `fresh`,
`stale` (still readable) or `missing` (empty page). A missing upcoming
week in an existing feed returns an empty page with the feed's actual status.
LOCG listing IDs are strings, separate from numeric Pullbox IDs. A series
match alone does not establish issue ownership. Later printings and
variant-only listings are not marked owned based on the original issue.

## Monitoring and Watches

These changes affect the whole library. `GET /whats-new/watches` requires
`read` and lists active Watches (`watching` and `needs_confirmation`),
including those whose release is no longer cached. Use `limit` (default 50,
maximum 200) and `offset`. Watch routes return 404 when What's New actions
are disabled.

All monitoring and Watch POSTs require **all three** scopes: `read`, `library:write` and
`acquisition:write`. Append `/preview` to the path below and review the
response. To proceed, POST to the same path with `/confirm` instead,
repeating the original input and adding the returned `confirmation` string
and `"confirm": true`. Resuming a series, marking an issue Wanted, enabling
an arc or creating a Watch also requires `"confirm_acquisition": true`.
Omit that flag for Pause, Skip and Cancel Watch.

| Path before suffix | Preview body |
| --- | --- |
| `/pull-list/{series_id}/monitoring` | `{"monitored": false}` to pause or `{"monitored": true}` to resume |
| `/issues/{issue_id}/monitoring` | `{"status":"wanted"}` or `{"status":"skipped"}` |
| `/story-arcs/{arc_id}/monitoring` | `{"monitored":true}` to enable or `{"monitored":false}` to pause |
| `/whats-new/watches` | `{"window":"upcoming","locg_issue_id":"1514020","locg_series_id":"180901","library_root_id":1}` |
| `/whats-new/watches/{watch_id}/cancel` | `{}` |

**Pull List** previews distinguish status changes from already Wanted issues
that become eligible again. They show counts eligible now, waiting for
release or review, and also monitored by Story Arcs. Pause and Resume
preserve manual skips, registered files, active transfers and independent
Story Arc monitoring. Resume can trigger searches after commit.

**Issue:** A manual Skip suppresses automatic search across the library,
including monitored arcs. An automatic Skip from a paused series does not.
Compare `current_manual_skip` with `manual_skip` even when both statuses
say `skipped`. Wanted clears a manual Skip without resuming the series.
Automatic search still requires a monitored parent or a resolved chapter
in a monitored active arc, an open release window and no pending review.
An issue with a registered file, active acquisition or inconsistent
ownership or transfer status cannot be changed here.

**Story Arc:** Only an active arc can change monitoring. Review the
membership and resolved counts, manual skips and waits. `eligible_before`
and `eligible_after` are counts of distinct resolved issues eligible for
automatic search, not queued downloads. They include demand from monitored
parent series and other arcs. On an issue preview those fields are booleans.
Confirmation rechecks the arc revision, membership and issue evidence.
Monitoring does not change chapter order, skipped chapters, issue status,
parent series or file synchronization settings. Scheduled discovery may
later update monitored provider arcs.

Neither issue nor arc confirmation starts an immediate search, cancels
transfers or writes files.

**Watch** uses the latest fresh `current` or `upcoming` feed, not a historical
week. Use the primary release and parent IDs from `/whats-new` and an
explicit writable managed destination from `/library/roots`. The preview
shows the series, Store date and destination. Watch saves intent, not an
immediate Add or grab. A later release refresh can add a monitored series
and start acquisition. Cancel Watch removes only that pending intent. It
does not require a fresh feed or accessible root and cannot undo an Add.

Confirm with the same API key within 15 minutes. A changed selection,
eligibility, destination, or expired confirmation returns 409. Re-read and
preview again instead of replaying an earlier approval.

## Personal reading

Reading uses the key owner's browser reader data, never a supplied user ID.
GET requires `reading:read`; PUT requires both `reading:read` and `reading:write`.
Neither `read` nor `admin` grants access. If the reader is disabled these
routes return 404. No route serves comic pages, downloads or cache controls.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/reading` | Continue Reading by default. Set `view=continue`, `want-to-read` or `read`; use `offset` and `limit` (default 24, maximum 100). |
| GET | `/reader/issues/{issue_id}/state` | Readability and personal state without opening the comic. |
| GET | `/reader/issues/{issue_id}/manifest` | Actual page count, file revision, initial zero-based page, state and Story Arc entries. |
| PUT | `/reader/issues/{issue_id}/completion` | Send `{"expected_version":0,"completed":true}` to mark read. |
| PUT | `/reader/issues/{issue_id}/want-to-read` | Send `{"expected_version":0,"want_to_read":true}` to add a readable comic. |
| GET, PUT | `/reader/series/{series_id}/bookmark` | Read or set the Series position. |
| GET, PUT | `/reader/story-arcs/{arc_id}/bookmark` | Read or set the exact Story Arc entry. |
| PUT | `/reader/issues/{issue_id}/progress` | Save a settled page and one bookmark together. |

Use the latest `state.state_version` for `expected_version` (zero before
the first save). Set a flag to false to clear it. Marking an issue read
removes it from Want to Read.

GET the relevant bookmark first. When `saved` is false, an available
position is only a suggested start. An unavailable saved position does
not silently advance. To move only the bookmark, PUT its `revision` as
`expected_revision` with `issue_id` and, for an arc, the exact `entry_id`.

For progress, use the manifest's `revision` and `page_count`, not the
catalog's page count. For example, to save the second page in a Series:

```json
{
  "expected_version": 0,
  "revision": "<manifest revision>",
  "page_count": 24,
  "page_index": 1,
  "bookmark": {"series_id": 12, "expected_revision": "<bookmark revision>"}
}
```

For a Story Arc replace `series_id` with `story_arc_id` and `entry_id`
from the selected manifest entry. Only set `completion_candidate` on the
last page or `reread_started` on page zero. A stale version, changed file
or conflicting position returns 409 without saving either change. Reload
the state, manifest and bookmark before deciding whether to retry.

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

## Add Series and Add Story Arc

These operations are under `/api/v2/add`. All require `read` and
`metadata:write`. Confirmation also requires `library:write`. Search for
metadata is distinct from searching for downloads.

1. GET `/options` for writable managed root IDs, available providers,
   search-on-add policy and the configured arc placement method. No local
   paths or provider credentials are needed.
2. POST `/series/search` or `/story-arcs/search` with a `query` and optional
   `sources` (for example, `["metron_api"]`). Inspect per-source outcomes.
   Continue with the source's `next_offset` in `offsets` for a Series or
   `next_page` in `pages` for an Arc. Keep the same query and page size.
3. POST `/series/preview` or `/story-arcs/preview` with the selected
   `source`, string `external_id` and integer `library_root_id`. Review the
   returned title, chapter or issue IDs, destination and requested actions.
4. POST `/series/confirm` or `/story-arcs/confirm` with `confirmation` from
   the preview and `confirm_add: true`. A 201 returns the new local `id`.
   The default is **unmonitored and logical only**. No download search,
   series folder, series.json or arc placement is requested.

For example, preview a Series with:

```json
{"source":"metron_api","external_id":"8","library_root_id":1}
```

Optional actions must be selected at preview time. Do not modify a
confirmation token or post catalog metadata back to Pullbox.

| Preview choice | Required approval or effect |
| --- | --- |
| Series: `create_folder: true` | Include `confirm_write: true`. Add `create_series_json: true` to the preview for an initial sidecar in that new folder. A `sidecar` result of `review` means the series exists but the file needs attention. |
| Series: GCD catalog contains excluded entries | Review every `excluded` issue and include `confirm_exclusions: true` to omit just those entries. |
| Arc: `ordered_issue_ids`, `skipped_issue_ids` | Preview again with the complete member order and/or skipped subset. Use provider ID strings. Skipped chapters stay in the reading order. |
| Arc: `place_files: true` | Review `placement_destination`, `file_policy` and `synchronize`. Requires enabled file defaults and `confirm_write: true`. Initial placements run after commit. |
| Either: `search: true` | Requires enabled search on add. Use `/confirm-and-search` instead of `/confirm`, with `confirm_search: true` and the additional `acquisition:write` scope. This enables monitoring and requests a download search. |

Use `confirm_write` only when `requires_file_write` is true. File and search
approvals are independent. The response reports requests, not completion of
background work. No choice changes global settings.

**LOCG** uses POST `/series/locg/search` with `query`. Use `selected` with
the series ID for editions, `next_offset` as `offset` for more cached rows
or `more_ticket` to request more provider results. Preview with `source:
"locg"`, the same query, selected ID and root. For standalone editions
send the result's `edition_parent_id` as well. HTTP 202 means no decision is
available: honor `wait_seconds` and repeat the same preview. Pullbox advances
the catalog cursor, never approving partial pages. Confirmation uses the
reviewed LOCG selection without an issue-detail lookup.

Confirmations last 15 minutes and belong to the same key, user and kind of
addition. Other providers' catalogs are rechecked on confirmation. If the
catalog, destination or policy changed, preview again. An existing identity
is not a refresh or a request to complete a partial series. After an
interrupted response check the library before requesting another addition.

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

## Background Activity and Utilities

The following local snapshots require `read`. They show shared progress, not
private job results. They omit paths, free-text messages, configuration,
credentials and operator details. Reading a snapshot never starts work or
acknowledges attention items.

| GET | Result |
| --- | --- |
| `/activity` | Visible operations, attention and spinner counts, and a suggested refresh interval in milliseconds. The default limit is 20, maximum 100. |
| `/utilities/queue` | Queued, running and paused jobs, plus queue statistics. |
| `/utilities/history` | Finished jobs, newest first. Filter by `job_type` or `status` (completed, partial, failed, cancelled, rolled_back). |
| `/utilities/jobs/{job_id}` | One utility job, including progress, available controls and any restore hold. |

Activity embeds a `job` for utility work. Timing, provider waits and resume
times are reported when known. Queue and History paginate utility jobs only.
Their separate `scheduled` list appears on the first page without a job-type
filter. Running scheduled tasks count towards queue statistics, not the
paginated `total`. Scheduled tasks are read-only.

### Review a job action

Use the job's `workflow` (refresh, reconcile or synchronize) and `id` (run ID).
An empty `controls` list means there is no available action for this key.
Only the same user and API key that started the run may control it. Both
steps require `read` and `metadata:write`, plus `library:write` for Synchronize.
Browser jobs, other keys' jobs and jobs held after a restore cannot be
controlled here.

1. POST `/metadata/{workflow}/{run_id}/control/preview` with
   `{"action":"pause"}`, `{"action":"resume"}` or `{"action":"cancel"}`.
   Review the returned `job` and `effect`. This does not change the queue.
2. POST `/metadata/{workflow}/{run_id}/control` with the same action, the
   returned `confirmation` and explicit approval, for example:

```json
{"action":"pause","confirmation":"<token from the preview>","confirm":true}
```

All three v2 control routes now reject action-only requests (422). The
confirmation expires after ten minutes and is specific to this job, key,
action and progress checkpoint. On 409, reload and review again. Resuming
a Synchronize write can continue previously approved file changes. Cancelling
does not undo completed changes. There is no rollback or history removal here.

## System Tasks and Health

These seven GET endpoints require `read`. They return local snapshots only.
They never start tasks, trigger probes, change schedules, clear history or
contact a provider. Use the normal `limit` and `offset` parameters for lists.

| GET | Result |
| --- | --- |
| `/system/tasks` | Scheduler running flag and visible registered tasks, ordered by task ID. |
| `/system/tasks/{task_id}` | One task's effective schedule, next run, queue and execution state, last result, missed runs, overlaps, exclusive blocks and available sweep progress. |
| `/system/tasks/{task_id}/history` | Up to eight saved runs, most recent first, with outcome, completion time and duration. |
| `/health` | Overall status, counts by severity, latest check time and current component summaries. |
| `/health/{component}` | Current summary and paged checks. Without a filter, includes subject summaries and their checks. |
| `/health/{component}/history` | Saved component checks, newest first. A run's summary appears only if it has no detailed checks for that same component and subject. |
| `/health/incidents` | Incident spans, occurrence counts and resolution times. Filter by `component` or set `include_resolved=false` for open incidents only. |

Task schedules reflect runtime overrides. Interval schedules use
`schedule.interval_seconds`; cron schedules use `schedule.cron` and
`schedule.timezone`. A waiting sweep can have a `resume_at` without a running
worker. A saved result requiring review is reported as `partial`, consistent
with Utilities history. LOCG metadata and artwork are separate tasks and checks.

For example, read `/health/download_clients`, then use an item's non-null
`subject_key` with both the current and history endpoints, such as
`/health/download_clients/history?subject_key=direct-provider%3A23`.
Without a subject filter, history returns component-level observations only.
Subject keys are scoped to their component. Use IDs returned by the API, not
display names, URLs or paths.

Health returns HTTP 200 for a successful read, even if the reported status is
`unhealthy`. Check `status` and `last_checked` rather than treating the HTTP
response as a fresh probe. An unobserved component has `unknown` status and
no summary. Current observations use the same stale-data and neutral-state
rules as Health; history preserves the original observations. Dynamic check
names return `null`. Raw messages, labels, settings and task arguments are
not included.

## Search, downloads and Intervention

Use `read` for the local snapshots below. They never contact a source or
poll a download client. The POST operations require **both** `read`
and `acquisition:write`.

| GET | Result |
| --- | --- |
| `/search/history` | Paged search counts and the issue number and publication recorded at search time. Older logs may have no publication snapshot. |
| `/downloads/queue` and `/downloads/history` | Paged active and past client transfers, respectively. Post-processing history is separate. |
| `/downloads/{download_id}` | Current library identity, client, protocol, state, safe recovery status and recovery events. |
| `/downloads/direct/{attempt_id}` | State of a direct acquisition, including before it has a download history row. |
| `/intervention` and `/intervention/{match_id}` | Paged matches or one match. The list defaults to pending. Use `status=approved`, `rejected` or `expired` for past decisions. A recovery or a held submission has no decision actions. |

**Search does not download.** POST `{}` to `/issues/{issue_id}/search` for the
interactive indexer and direct-source search. Pass `{"include_dc":true}` to
also check enabled AirDC++ search clients. The response includes a search
log ID when recorded, up to 200 matches and 200 rejections, and a `partial`
flag for unavailable sources, incomplete searches or truncated results.
Only a selectable match includes a non-null `confirmation`. If
`acquisition_blocked` is present, check the issue and pending transfers first.

To request **one new acquisition**, POST the chosen match to
`/issues/{issue_id}/acquire`:

```json
{"confirmation":"<opaque choice>","confirm_acquisition":true}
```

Never supply a download URL, title or route. The response identifies the
download or direct attempt. A rejected result cannot be overridden.

For **Intervention**, POST `{"action":"approve"}`, `{"action":"reject"}` or
`{"action":"blocklist"}` to `/intervention/{match_id}/preview`. Check the
returned issue, release and effect. POST its `confirmation` and exactly one
matching true flag to `/intervention/{match_id}/confirm`:

| Action | Flag | Effect |
| --- | --- | --- |
| approve | `confirm_acquisition` | Request a new download, never replace an owned copy. |
| reject | `confirm_reject` | Reject the match for this issue only. |
| blocklist | `confirm_blocklist` | Block this release across the library. |

Choices are single-use, scoped to the issuing key and exact selection, and
valid for at most ten minutes. They live in a bounded process-local store.
Use the same worker for confirmation. A restart, eviction or changed target
requires a new search or preview. On a conflict, check current state first.
**Do not resubmit** after a timeout or HTTP 202 (`unconfirmed`). Check the
queue, recovery status and history. Replacement and clearing holds are not
API v2 operations.

## Reviewed transfer actions

Use the Pullbox download ID, not a remote transfer ID. Both steps require
`read` and `acquisition:write`. These actions do not replace an owned comic,
clear a hold, delete a file or remove a history entry.

1. POST `{"action":"retry"}` or `{"action":"cancel"}` to
   `/downloads/{download_id}/preview`. This is a local check. Inspect the
   returned `download`, `action` and `effect` before approving.
2. POST the returned `confirmation` and exactly one matching true flag
   to `/downloads/{download_id}/confirm`. For example:

```json
{"confirmation":"<single-use token>","confirm_retry":true}
```

| Effect | Flag | What happens |
| --- | --- | --- |
| `retry_once` | `confirm_retry` | Retry one failed transfer on the original configured client or verified direct route, with no automatic resubmission. |
| `recreate_missing_bundle` | `confirm_retry` | Verify the original AirDC++ bundle is missing and the file hash is absent from the queue, then request the same file once. |
| `cancel_transfer` | `confirm_cancel` | Check the exact active queue item and request its removal without deleting data. |
| `stop_scheduled_retry` | `confirm_cancel` | Stop a pending retry locally. AirDC++ also requires a read-only queue check at confirmation. |
| `stop_paused_direct` | `confirm_cancel` | Close a paused, idle direct attempt while keeping the partial file and its checkpoint. |

Retries and scheduled stops support SABnzbd, NZBGet, qBittorrent,
Transmission and Deluge. Active cancellation excludes NZBGet because
file preservation cannot be guaranteed. Unverified destinations, unconfirmed
submissions, replacements and post-processing recoveries are not eligible.
A retry also respects
ownership, manual skips, competing downloads, rejections and blocks.

**Direct downloads:** Only a failed, transient transfer with a single
verified provider, file and mirror can be retried. The saved plan must
still cover the requested issue. Partial files, retained data, blocked
routes and fallback choices require review outside this action. A
successful retry approval dispatches one local worker. A restart does
not repeat the transfer. Only paused work and future scheduled retries
can be stopped, never an active worker.

**AirDC++:** Retry requires a previously confirmed bundle reported
missing by the original client. A queue lookup failure is not proof of
absence. A local stop is available only before a scheduled retry of a
rejected request, with no bundle and no corresponding queue file.
Neither action removes a bundle. A merged result or lost acknowledgement
returns HTTP 202. Check `GET /downloads/{download_id}` for recovery status.
Pullbox checks for the exact file after five minutes and either reconnects
or leaves the request for review in Intervention, without resending.

Approvals are valid once for the same key, worker, action and reviewed
transfer for at most ten minutes. A restart, eviction or changed transfer
requires a new review. The response includes `download_id`, `action` and
`state` (`sent`, `cancelled` or `unconfirmed`). Cancellation preserves
Pullbox history as `state: failed` with `cancelled: true`. A downloading
issue returns to Wanted unless manually skipped. Normal future searches
remain separate from this action.

On HTTP 202, the client handoff is unconfirmed. **Do not resubmit**.
Check the existing download and its recovery status. On 409 recheck the
record before previewing again. On 502, 503 or a timeout, check the
original client and Downloads first. A missing cancellation acknowledgement
does not mark the transfer cancelled; automatic retries are disabled once
the remote cancellation is attempted.

## Blocklist

With `read`, use `GET /blocklist` to list release blocks and
`GET /blocklist/{entry_id}` to inspect one. These are local reads. The list
accepts `limit` (default 50, maximum 200), `offset`, `series_id`,
`reason=failed|rejected|manual` and `block_type=title|direct_route`. Use
`q` for release, group, host or series text, or an issue designation such
as `#0.5` (URL-encode the hash as `%23`). Sort by `created_at`, `title`,
`series`, `release_group` or `reason`; prefix with `-` for descending
order (default `-created_at`).

A `title` block applies to the normalized release title across the library.
A `direct_route` block applies to one direct-download route only. Records
distinguish `release_group` from `route_host` and include current linked
publication details when available. Private locators and raw errors are
omitted. For temporary failures, `cleanup_eligible_at` is the earliest
cleanup date, not a guarantee that the block will be removed then. It is
null for permanent blocks or when cleanup is disabled.

Both steps below require `read` and `acquisition:write`:

1. POST `{}` to `/blocklist/{entry_id}/unblock/preview`. Review the
   returned `entry` and `effect` (`remove_title_block` or
   `remove_direct_route_block`). The preview does not change eligibility.
2. POST to `/blocklist/{entry_id}/unblock/confirm` with the same entry ID,
   the returned confirmation, the exact reviewed block type and explicit
   approval. For example:

```json
{"confirmation":"<opaque choice>","block_type":"direct_route","confirm_unblock":true}
```

The confirmation is single-use and bound to the API key and reviewed
record for at most ten minutes on the same worker. On HTTP 409, recheck
the entry and preview again if needed. A restart, eviction, removal or
change to the reviewed evidence invalidates the approval.

Removing a block can make a release eligible for future searches. It does
not start a search, retry a transfer, remove other blocks on that release,
change release-group rules or undo issue-specific rejections. There is no
bulk unblock operation.

## Post-Processing Queue and History

Use `read` for these local snapshots. No GET inspects an archive or polls
a source or download client.

| GET | Result |
| --- | --- |
| `/post-processing/queue` | Pending imports and active processing, with the latest recorded phase and transfer measurements when available. |
| `/post-processing/history` | Imported and failed processing attempts. Filter with `result=all`, `failed` or `imported`. |
| `/post-processing/{download_id}` | One queue or history item, including the exact Intervention ID when matched, recovery events and available actions. |

Both lists support `limit`, `offset`, `client` and `q` (series, issue or
release). Use the download ID, not the issue ID. A failed item can stay
in history after dismissal. An empty `actions` list is not permission to
retry a transfer.

All commands below are POSTs relative to `/post-processing/{download_id}`.
They require `read`, `acquisition:write` and `library:write` together.
File actions additionally require `metadata:write` because processing can
write embedded metadata.

| Preview | Action | Effect on confirmation |
| --- | --- | --- |
| `/recovery/preview` | `dismiss` | Close only this recovery and its matching Intervention review. Preserve the error, files and release eligibility. |
| `/recovery/preview` | `finish` | Verify the published file and finalize interrupted registration without rewriting it. |
| `/files/preview` | `retry` | Process retained client files again under current import settings. Never request a new transfer. |
| `/files/preview` | `allow_size` | Process the reviewed oversized archive once. The configured limit stays unchanged. |
| `/files/preview` | `metadata` | Resolve conflicts and write reviewed metadata to the retained library copy. |

1. Preview one advertised action, for example `{"action":"metadata"}`.
   Inspect the returned download, effect, conflicts, changes and size.
   Resolve conflicts by previewing again with `choices`, for example
   `{"action":"metadata","choices":{"series.issue_count":"library"}}`.
   Only a ready preview returns a confirmation.
2. Repeat the action and choices with the returned `confirmation` at the
   matching `/recovery/confirm` or `/files/confirm` endpoint. Include
   `"confirm":true` for recovery or `"confirm_write":true` for files.
   Only when `requires_size_approval` is true, also include
   `"confirm_size":true`. Never send paths or file identities.
3. Confirm with the same key within 15 minutes. A changed review requires
   a fresh preview. HTTP 200 means dismissed or imported. HTTP 202 means
   queued, not imported. Direct metadata jobs also return a `job_id`.
   Check the download again rather than resubmitting on timeout.

These operations do not replace a download, cancel a transfer, delete
history or acquire a new copy.

## Starting an Import scan

API scanning is disabled by default. An operator can set the startup variable
`PULLBOX_API_IMPORT_SOURCES` to a JSON object, for example
`{"incoming":"/imports/new-comics"}`. Each value must name a dedicated,
absolute source directory visible to Pullbox. Use a read-only mount where
possible. An alias starts with a letter or digit and contains up to 64 ASCII
letters, digits, hyphens or underscores. Do not expose broad parent folders.
Keys cannot edit this list, browse the server or submit absolute paths.

All three operations require `read`, `metadata:write` and `library:write`.
They use the `/api/v2` prefix.

1. GET `/imports/sources` for configured aliases only. An empty `sources`
   list means no sources are configured. Listing does not test mounts.
2. POST the exact selection to `/imports/scan/preview`. Use one to 200
   distinct, known relative comic filenames with forward slashes. No directory
   walks, hidden components, traversals, symlinks or duplicate file identities.
   The files must pass the configured extension filter. The preview checks
   source identity and root eligibility without launching matching.

```json
{
  "source": "incoming",
  "handling": "managed_copy",
  "target_library_root_id": 7,
  "files": ["Example (2024)/Example 001.cbz", "Example (2024)/Example 002.cbz"]
}
```

3. Check the returned basenames and byte sizes in request order. For
   `managed_copy`, choose an enabled managed destination from `/library/roots`.
   For `in_place`, omit `target_library_root_id`; the source and files must
   belong to one enabled root that permits referenced registrations.
4. Within ten minutes, POST the same selection in the same order to
   `/imports/scan/confirm` with the same key. Add `"confirmation": "<token>"`,
   `"confirm": true` and `"confirm_provider_matching": true`. Confirmation
   is single-use. Expiry, eviction or application restart requires a new preview.

HTTP 202 queues one scan. Matching can contact configured metadata providers.
Check `/imports/{job_id}/activity` or, after a lost response, check
`/imports/collection` and history before taking further action. Do not
automatically resubmit. HTTP 409 means to recheck active imports, source
identity, root permissions and the selection before previewing again.
The worker checks the selected files again; it never substitutes a folder scan.

Success stops at `review`. No comic is copied, registered, converted or
rewritten. Monitoring and acquisition stay off for the scan. Executing an
import requires its own preview and approvals under the current settings.
Mylar3, Story Arc placement, future layout changes and safety overrides are
not supported by these scan endpoints.

## Import review

Use `read` for existing import workspaces. These GETs read the local
database, not source folders, providers or download clients.

| GET | Result |
| --- | --- |
| `/imports/collection` | Active jobs, including paused jobs and those awaiting review. |
| `/imports/follow-up` | Unarchived completed or failed jobs with outstanding work. |
| `/imports/history` | All unarchived jobs. Pass `archived=true` for archived jobs instead. |
| `/imports/{job_id}` | Status, handling mode, saved progress, counts by status and available history actions. |
| `/imports/{job_id}/series` | Staged groups, matched series, file counts and catalog outcomes. |
| `/imports/{job_id}/series/{series_id}/candidates` | Verified library series for an unmatched group, with eligibility and reasons. |
| `/imports/{job_id}/files` | Staged files, original issue numbers, match IDs, edition conflicts and outstanding metadata or misplaced-source reviews. |
| `/imports/{job_id}/files/{file_id}/candidates` | Verified issues in the linked series, with edition details, eligibility and reasons. |
| `/imports/{job_id}/story-arcs` | Staged arcs with entry counts by resolution state. |

Lists accept `limit` and `offset`. Job lists support `handling`, `status` and
`q` (job ID, series, filename, status or source type, not source paths or
private errors). Child lists support `follow_up_only=true`. Series and files
also accept `status`; files accept `series_id` for one **staged** group.
Use staged import IDs for `series_id`, `file_id` and `arc_id`. Only fields
prefixed with `library_` take saved catalog IDs. Never submit provider IDs.

Both POSTs require `read` and `library:write`. Choose one advertised
`actions` value and POST to `/imports/{job_id}/preview`:

| Action | Additional fields | Effect |
| --- | --- | --- |
| `match_series` | `series_id`, `library_series_id` | Link an unmatched group to a verified library series. No file is matched or selected. |
| `match_file` | `file_id`, `library_issue_id` | Match one unmatched file to a verified issue of its linked series. Leave it unselected. |
| `select_series` | `series_id`, `selected` | Set a matched group choice without resetting file exclusions. |
| `select_file` | `file_id`, `selected` | Set one eligible file choice without selecting its parent. |
| `select_arc` | `arc_id`, `selected` | Select or skip a staged arc and its entries. No merge, materialization or placement. |
| `dismiss_file` | `file_id` | Skip one unmatched file, keeping the source. |
| `dismiss` | `series_id` | Dismiss an unmatched group or its single remaining unmatched file, as shown in the preview. |
| `archive` or `restore` | None | Hide an eligible finished job or return it to normal history, retaining rollback evidence. |

For ordinary matched files, `selected` defaults to true unless explicitly
excluded. It describes the file choice, not whether the parent is selected.
Existing-series duplicates require an explicit file selection. A Follow-up
item without actions still needs attention in Pullbox.

Inspect the effect and target. Within ten minutes, repeat the request at
`/imports/{job_id}/confirm` with the same key, the returned `confirmation`
and `"confirm":true`, for example:

```json
{"action":"select_file","file_id":42,"selected":false,"confirmation":"<preview token>","confirm":true}
```

Confirmation returns the updated job. Reload the child list for its current
choices. A changed target or expired preview returns HTTP 409; preview again.
Review never starts a scan or import, changes a match to another issue, writes
comic files, retries metadata, approves a safety exception, deletes history
or runs rollback.

### Matching against the saved library

For a folder import in Review, use the same preview and confirmation
endpoints above. Each action needs its own preview and approval. Matching
uses the staged scan evidence and saved verified Metron or GCD links. It
does not reread the archive, contact providers or change any library links.

The candidate GETs below require only `read`. Use staged IDs in the URL.
Both accept `limit`, `offset` and optional `q` (series title or issue number
or title). Only saved targets with verified Metron or GCD links appear.
Results include blocked rows in the page total. An empty list means no
verified target matched the filters, not that a provider was searched.

Each row includes `eligible`, a machine-readable `blocked_reason` and a
display `message`. Both reason and message are null when eligible. Eligibility
means the target can be reviewed, not that it is the best match. For example,
`issue_number_conflict` means the embedded number disagrees, while `owned`
includes additional digital copies. Listing candidates never selects a target
or returns a confirmation token. Preview and confirmation recheck the evidence.
If the staged item is no longer available for matching, reload Import Review
after HTTP 409. A staged ID outside this job returns HTTP 404.

1. If the group offers `match_series`, use
   `GET /imports/{job_id}/series/17/candidates?q=Harbor`. Preview the group
   and the **library** series using the chosen row's `target_series.id`:

```json
{"action":"match_series","series_id":17,"library_series_id":304}
```

Inspect `target_series`, including its verified `provider_ids`, and the
affected file count. After confirmation the group is a `duplicate`, meaning
the series already exists in the library. This does not establish ownership.

2. Reload the staged files. For a file offering `match_file`, compare the
   `target_issue` and `target_editions` returned by
   `GET /imports/{job_id}/files/42/candidates?q=13A`. Use the chosen
   `target_issue.id` to preview the pair:

```json
{"action":"match_file","file_id":42,"library_issue_id":812}
```

Compare the staged file with `target_series`, `target_issue` and
`target_editions`. A conflicting identity, number or binding, an owned
or downloading issue, a competing file or a stale decision blocks the
match. Resolve conflicts and safety holds in Pullbox. Matching never
reassigns another file or reopens a completed job.

3. After confirmation, use `select_file` with `selected:true` as a separate
   decision if the file should be imported. Execution still requires its own
   preview, source verification and approvals.

### Completed import recovery candidates

Use `GET /imports/follow-up` and the job's `series` and `files` lists with
`follow_up_only=true` to find outstanding work. The following **read-only**
routes are for completed folder imports, not active Review jobs. Both require
only `read`, take staged IDs and accept `q`, `limit` and `offset`.

| GET | Saved library evidence |
| --- | --- |
| `/imports/{job_id}/follow-up/series/{series_id}/candidates` | Verified Metron or GCD series for an unresolved group. A known series identity restricts results to its verified owner. |
| `/imports/{job_id}/follow-up/files/{file_id}/candidates` | Verified issues and edition details for an unmatched file within the linked series. |

For example, `GET /imports/7/follow-up/files/42/candidates?q=13A`
returns the same candidate fields as Import Review. Inspect `eligible`,
`blocked_reason` and `message` on each row. A resolved file can prevent
changing its entire group without preventing inspection of unmatched siblings.
If the series is already linked, go directly to the file candidates.

An empty page means no saved targets matched the filter or page. Pullbox
does not substitute a title search for missing or conflicting IDs. A staged
ID outside this job returns HTTP 404. For HTTP 409, check `error.code`:

| Code | Next step |
| --- | --- |
| `IMPORT_FOLLOW_UP_UNAVAILABLE` | Check Import History for completion, holds or rollback. Use only outstanding items. |
| `IMPORT_SERIES_REQUIRED` | Choose the series in Follow-up before reviewing its files. |
| `IMPORT_SERIES_MISSING` | Review Add Series for the identified series. |
| `IMPORT_SERIES_UNVERIFIED` or `IMPORT_SERIES_CONFLICT` | Compare the saved provider links and source evidence. |
| `IMPORT_SOURCE_RECHECK` or `IMPORT_SAFETY_REVIEW` | Resolve source verification or archive safety in Pullbox. |
| `IMPORT_SOURCE_HELD` | Review an existing selection or conflicting file match. |
| `IMPORT_DESTINATION_REMOVED` | Start a new import with an enabled destination. |
| `IMPORT_SOURCE_UNSUPPORTED` | Use Pullbox for Mylar or Comic Vine decisions. |

Eligibility is not approval to recover a file. These reads do not contact
providers, open files, issue tokens or change the job. The regular Review
routes do not accept completed jobs for matching.

### Choose a saved series in Follow-up

Both POSTs require `read` and `library:write`. Use the **staged group ID**
in the URL and the **saved library ID** from an eligible candidate's
`target_series.id` in the body. This only works for an unselected
`no_match` group with no previous series choice and at least one unmatched
file. Skipped files stay skipped. A conflicting identity, safety hold or
existing file match blocks the group decision.

1. POST to `/imports/{job_id}/follow-up/series/{series_id}/preview`:

```json
{"library_series_id":81}
```

Compare `series`, `target_series`, `affected_files` (unmatched files only)
and `effect`. A verified source identity permits only its saved owner.

2. Within ten minutes, POST to
   `/imports/{job_id}/follow-up/series/{series_id}/confirm` with the same
   API key and the returned token:

```json
{"library_series_id":81,"confirmation":"<preview token>","confirm":true}
```

The response is the updated staged group in `recovery_pending`. The job
stays completed. A changed job, group, file or saved identity invalidates
the preview. On HTTP 409, reload the candidates and review again.

Use the file candidate GET above to inspect possible issue matches. Choosing
a series does not select issues, reopen the job, read or write archives,
contact providers or schedule recovery. Stage an issue choice before reviewing
file recovery.

### Choose a saved issue in Follow-up

Both POSTs require `read` and `library:write`. Use one unmatched, unselected
file in a completed folder import with a verified series link. Use the
**staged file ID** in the URL and the **saved library issue ID** from an
eligible file candidate's `target_issue.id` in the body.

1. POST to `/imports/{job_id}/follow-up/files/{file_id}/preview`:

```json
{"library_issue_id":812}
```

Compare `file` and `series` with `target_series`, `target_issue` and
`target_editions`. Pullbox checks the saved scan evidence, verified Metron
or GCD links, issue number, edition and ownership. A conflicting match,
download in progress, competing file or safety hold blocks the choice.

2. Within ten minutes, POST to
   `/imports/{job_id}/follow-up/files/{file_id}/confirm` with the same
   API key and the issue preview's token:

```json
{"library_issue_id":812,"confirmation":"<preview token>","confirm":true}
```

The response is the staged file with `status: matched`, `matched_issue_id`,
`selected: false`, `library_file_id: null` and `follow_up: true`. The job
stays completed. On HTTP 409, reload the file and candidates before reviewing
again. A confirmed match cannot be overwritten using these endpoints.

The file remains in Follow-up, even if it was the last unmatched file.
Its outcome lists `recovery_pending` in `follow_up_reasons`. The event
`import_follow_up_issue_matched` records the choice, not a registration.
Neither request opens the archive, contacts providers, changes ownership
or queues work. Recovery requires a separate, fresh review.

### Check recovery readiness

Use `GET /imports/{job_id}/follow-up/files/{file_id}/readiness` with
`read` and the staged file ID. This check is for a confirmed **Follow-up**
issue choice, not an ordinary unselected match. It accepts no parameters.

```json
{
  "job_id": 7,
  "series_id": 19,
  "file_id": 42,
  "library_series_id": 81,
  "library_issue_id": 812,
  "handling": "managed_copy",
  "other_files_to_review": 1,
  "source_check_required": true,
  "ready_for_review": true,
  "blocked_reason": null,
  "message": "Review recovery in Pullbox. The source file has not been checked."
}
```

`ready_for_review` applies only to this file's **saved evidence**. It is
not permission to recover the file. `other_files_to_review` counts siblings
that also require a decision at recovery, including other staged matches.
A positive result does not establish that the group is ready to import.

For a blocked choice the response is still HTTP 200. Use `blocked_reason`
for the first blocker and `message` for the next step. Check again after
addressing it.

| Reason | Where to review |
| --- | --- |
| `archived`, `job_unavailable` | Import History, including active work and rollback holds. |
| `destination_removed`, `destination_unavailable` | The retained destination and its configured permissions. In-place registration requires an enabled root covering the saved source path. |
| `safety_review`, `source_recheck`, `source_changed`, `file_conflict` | The saved inspection, duplicate decisions and safety holds in Follow-up. |
| `series_unverified`, `issue_missing` | The linked series and issue. A removed target may have a null library ID. |
| Other candidate reasons | The same identity, number, edition, source evidence, ownership, download and competing-file checks used for issue candidates. |

An unknown file or a file belonging to another job returns HTTP 404.
HTTP 409 with `IMPORT_RECOVERY_NOT_STAGED` means there is no pending
Follow-up match for this file. Reload its outcome before continuing.

This GET never inspects archives, contacts providers, changes the match,
issues an approval or starts recovery. A separate recovery review must
still verify the actual source, destination and filesystem permissions.

### Recover one staged issue

Both POSTs require `read`, `library:write` and `metadata:write`. Use the
**staged file ID** of a confirmed Metron or GCD match in a completed folder
import. The file must be the only remaining decision in its group. Resolve
other outstanding files, including failures and safety holds, in Import
Follow-up first. Skipped and already imported files stay untouched.

1. POST `{}` to `/imports/{job_id}/follow-up/files/{file_id}/recover/preview`.
   Unlike the readiness GET, this reads the source archive, checks its scan
   identity and safety, and verifies the destination. It does not register
   the file or change the library.
2. Check `file`, `target_series`, `target_issue`, `target_library_root_id`
   and `handling`. A `managed_copy` preserves the original. An `in_place`
   registration must have one eligible reference root and cannot convert or
   update the original. No server paths are accepted or returned.
3. Within ten minutes, use the same key and the **recovery** token to POST
   to `/imports/{job_id}/follow-up/files/{file_id}/recover/confirm`. For
   example, to approve a managed copy with XML updates but no conversion:

```json
{
  "file_id": 42,
  "library_issue_id": 812,
  "confirmation": "<recovery preview token>",
  "confirm": true,
  "confirm_files": true,
  "confirm_conversion": false,
  "confirm_xml": true
}
```

Use `file.id` and `target_issue.id` from the preview. The last two flags
must match `conversion` and `xml` exactly. XML updates use saved metadata
and may require conversion to CBZ. Approve both when shown. These flags
do not override the saved import policy. Moves, replacements, safety
exceptions, acquisition and Story Arc placement are not supported.

Confirmation rechecks the match, ownership, source contents, destination
and approved effects. HTTP 409 means to review the current state and
preview again. HTTP 422 means to check the request and approvals.
HTTP 200 returns the file outcome, not a new job. Check `file.status`,
`registration` and `follow_up_reasons` for the actual result. If the response
is lost, read `GET /imports/{job_id}/files/{file_id}` before taking further
action. Do not automatically resubmit.

## Import activity and file outcomes

These GETs require only `read`. They report committed database state, not a
live worker stream. They do not inspect archives, contact providers, start
work, or change history.

| GET | Result |
| --- | --- |
| `/imports/activity` | The oldest active job and the number behind it. If none is active, the latest unarchived failure or an empty result. |
| `/imports/{job_id}/activity` | Job summary, last saved phase, staged series and file IDs, file progress, saved timing estimates, scan/match/import timestamps and event counts by level. |
| `/imports/{job_id}/events` | Paged event IDs, timestamps, levels, event codes and verified staged references, oldest ID first. |
| `/imports/{job_id}/files/{file_id}` | The staged file record, its registration history, deferred metadata write status and current follow-up reasons. |

Use `state` (`active`, `failed` or `idle`) to distinguish running or paused
work from a historical failure. Jobs waiting for selection in Review are in
Collection, not the worker queue. Direct job reads include archived jobs.

For events, use `limit` and `offset`, or continue after the last returned ID
with `?after_id=42` and offset zero. The total reflects the filtered page
set. Optional `min_level` takes `debug`, `info`, `warning` or `error` and
includes higher severities. Unrecognized levels appear as `other` only
without a severity filter. Unrecognized event names also become `other`.
References use staged IDs in this job. Missing or ambiguous links are
null. Event messages, raw payloads, paths and private errors are omitted.

A file can have `file.status: imported` and still need XML review.
`metadata_write` reports the deferred writer's saved status (`pending`,
`complete`, `failed`, `superseded`, or `unknown` for unrecognized evidence).
Null means there is no deferred write record. Use `follow_up_reasons` for
current work, not old failure events. A single recorded registration can
report its rollback status, storage and transfer modes, conversion and
embedded ComicInfo update flags. Missing or ambiguous registration evidence
returns null. Registration history is not proof of current ownership.

## Executing a reviewed import

Only use these POSTs for an existing collection job in `review`. Both require
`read`, `metadata:write` and `library:write`. If monitoring or Search on add
is enabled for this job, both also require `acquisition:write`.

1. Save selections using Import review. POST `{}` to
   `/imports/{job_id}/execute/preview`. Pullbox checks the selected source
   files against their scan signatures without copying or rewriting them.
2. Check `series_ids` and `file_ids` against the staged series and file lists.
   The preview includes the handling mode, managed root ID when applicable,
   source bytes and approval flags. Managed copies preserve originals.
   In-place imports register references without conversion or XML updates.
3. Within ten minutes, POST to `/imports/{job_id}/execute/confirm` with the
   same key, token and exact list of staged file IDs (1 to 10,000, no
   duplicates). For example, to copy two files with conversion and XML
   updates but without acquisition:

```json
{
  "confirmation": "<preview token>",
  "file_ids": [42, 43],
  "confirm": true,
  "confirm_files": true,
  "confirm_conversion": true,
  "confirm_xml": true,
  "confirm_acquisition": false
}
```

The last three flags must match `conversion`, `xml` and
`requires_acquisition_confirmation` respectively. They approve effects, not
settings overrides. XML updates may also need CBZ conversion. Approve both
when indicated, even if some files are already CBZ. Check `search_on_add`
before approving acquisition. Normal import catalog and metadata work can
contact providers after confirmation.

HTTP 202 returns the queued job, not a completed import. Poll
`GET /imports/{job_id}` for progress, including after a lost response.
Do not automatically resubmit. HTTP 409 means to review the job, sources,
matches, destination and settings before previewing again. HTTP 422 means
the request or approvals are invalid.

Execution cannot start a scan, change the destination, replace an owned
issue, override safety checks, adopt existing library files, repair nested
archives, activate a future layout, import Story Arcs, delete or roll back.
Use Pullbox for these separate decisions.

## Controlling an Import scan or execution

Check `controls` on `GET /imports/{job_id}` or the job in its activity
response before offering actions. Only the key that confirmed the current
stage can control it. The key must still have `read`, `metadata:write` and
`library:write`. Execution also requires `acquisition:write` if monitoring
or search was approved. Browser jobs, older stages without recorded key
ownership and jobs held for recovery have no API controls.

1. POST `{"action":"pause"}` to `/imports/{job_id}/control/preview`.
   Review the returned job, action and effect. Use `resume` or `cancel`
   instead of `pause` only when listed.
2. Within ten minutes, POST the same action, the returned confirmation
   token and explicit consent to `/imports/{job_id}/control`:

```json
{"action":"pause","confirmation":"<preview token>","confirm":true}
```

**Scan:** Pause is available during inventory, analysis, series matching
and file matching. During inventory, `control_request: "pause"` means
Pullbox is finishing the current checkpoint. Wait for `paused` and a
listed `resume` action rather than repeating the request. A stalled scan
can also offer Resume. There is no scan cancellation, deletion or rollback.

Resume rechecks the approved alias, library root and exact source files,
including the staged list when continuing analysis or matching. Interrupted
inventory can reread the selected files. Matching may contact providers
again. A successful scan stops at Review, with no controls until execution
is approved separately. If a different key confirms execution, only that
key can control it.

**Execution:** Pause preserves completed work. Resume continues the approved import from
its checkpoint, including any previously approved monitoring or searches.
Pullbox checks the destination, remaining file signatures and matches again
at preview and confirmation. Cancel is only available while paused in the
queue **before execution starts**. It retains the files, selections and
history; it never requests rollback or deletion. A started import can be
paused but cannot be cancelled through this API.

Read the job again after a lost response. If the job or its evidence
changed (409), review the current state before requesting a fresh preview.
Do not automatically repeat a control request.

## Library and Manual Matching

These GETs require `read`. They read the database, not the filesystem.
They do not expose paths, checksums or original XML.

| GET | Result |
| --- | --- |
| `/library/stats` | File, format, size and assignment totals. |
| `/library/roots` | Paged root IDs, names, enabled state and storage permissions. |
| `/library/files` | Paged registered files with their assignment and linked issue. |
| `/library/files/{file_id}` | One registered file. |

Filter files by `root_id`, `issue_id`, `storage_mode`, `file_format`, `matched`
or `q` (literal filename or parsed series substring). Use `matched=false`
for the Manual Matching queue. A file is matched when it is a primary or an
additional copy, regardless of its confidence score. The file's `page_count`
is independent of the issue's `catalog_page_count`.

Both POSTs require `read` and `library:write`. Use registered file IDs only.

1. POST `/library/files/{file_id}/match/preview` with the unmatched file's
   `revision`. Supply `issue_id` for a particular Pullbox issue, or omit it
   to look for a unique local candidate. No assignment happens in preview.
2. Check the proposed issue, verified series and issue IDs, publication
   details, filename and embedded evidence. LOCG release references are not
   necessarily canonical issue IDs. If there is no unique candidate, use
   `/series` and `/series/{series_id}/issues` to choose one and preview again.
3. Only for a reviewed, ready match, POST
   `/library/files/{file_id}/match/confirm` within ten minutes using the
   same key. Include the explicit issue ID even for a suggested match:

```json
{"revision":"<file revision>","issue_id":42,"confirmation":"<preview token>","confirm":true}
```

Confirmation returns the updated file and marks the issue owned. It saves
the verified checksum for a managed file and preserves referenced storage.
HTTP 409 means the match is blocked or the preview is no longer valid.
Reload the record and review the evidence before trying again. A confirmation
cannot override conflicting evidence, an existing assignment, active work
or a safety check. Neither operation contacts providers, moves or rewrites
files, replaces a copy or releases ownership.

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
