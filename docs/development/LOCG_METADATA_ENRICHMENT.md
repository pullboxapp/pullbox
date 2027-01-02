# LOCG release evidence and live provider

This guide distinguishes two inputs. The **What's New** feed comes from
Pullbox Data. A cached release can supply context during metadata refresh
without enabling a website lookup. The optional **LOCG provider** supplies
verified catalog, series, issue and edition evidence. Browsing releases,
viewing saved comparisons and fetching new evidence are different actions.

## Live provider and cache boundaries

- **Add Series** and **Link provider** require verified identities and
  complete catalog evidence where membership is needed. A feed subset
  cannot stand in for the catalog. A separate book can share a parent
  with other books without adopting all its issues. See
  [standalone editions](SERIES_METADATA_EDITOR.md#standalone-locg-editions).
- **Fetch provider values** can obtain comparisons for verified links.
  Opening the editor alone does not request live LOCG details. Series and
  issue refresh can check verified details before the Store date. Compare
  evidence separately from accepting it under [metadata priority](METADATA_DATA_CONTRACT.md#the-twelve-rules).
- **LOCG Overviews** under Refresh library metadata checks retained results
  first and groups books by verified parent. An approved retrieval can
  verify a missing parent address from a linked issue and fetch the missing
  overview. It saves comparisons, not accepted library fields or files.
  Genres contribute to Genres; themes and comic age contribute to Keywords.
  Language and description are series evidence, not an issue summary.
- To use eligible cached results, select **Local catalogs + cached API
  results** in [Refresh library metadata](METADATA_DATA_CONTRACT.md#refresh-library-metadata).
  Preview and Apply do not initiate LOCG lookups. An old comparison may be
  visible in an editor without qualifying as fresh evidence for bulk Apply.
- **Sync New Issues** and **Refresh Metadata** scheduled catalog checks
  use verified cached pages by default. Live catalog reads require the
  separate **Allow scheduled LOCG lookups** setting. This does not schedule
  individual issue-detail retrieval. Health checks and artwork are separate
  from catalog sweeps. Integration keys cannot initiate provider requests.

### Request budgets and artwork

LOCG uses one shared metadata request at a time. After each live attempt,
persist two randomized deadlines: 10 to 20 seconds for interactive searches,
edition results and issue counts, and 15 to 30 seconds for all other reads.
Cache hits do not change either deadline. Allow 120 attempts per rolling hour.
At 100 combined attempts, defer background sync and Overview work to reserve
the last 20 for interactive use. Waiting interactive requests take precedence
over the next background request, including during spacing waits, without
interrupting an in-flight read or bypassing provider cooldowns. Static
covers and search thumbnails share one separate download slot with at least
five seconds between responses and new requests. Add Series, Link provider
and series refresh can pause between catalog pages. Reuse cached pages of
the same generation, and stop on errors or a provider hold. Only complete,
validated catalogs can authorize an add, issue matching or a series update.
Page progress counts raw entries, including variants, not library issues.

Space LOCG artwork requests at least five seconds apart. If the saved
catalog shows no matching primary cover, skip that source for the issue
and representative series image until the catalog changes. Do not use a
variant in its place or fetch details just to check for artwork.
After HTTP 429 or a server error, keep repairs pending for at least five
minutes and respect longer Retry-After delays. HTTP 401 requires artwork
access confirmation in Settings > Metadata. After an artwork HTTP 403,
queued repairs retry automatically after 30 seconds, up to three attempts
for the same image type and ID. Background Activity counts down the wait.
After three denials, skip that image; the installation remembers up to 256
recent failures for 24 hours so shared covers do not restart the cycle.
Consecutive denials across different images start a five-minute wait that
doubles on further denials up to one hour. Longer Retry-After delays win.
A successful response or confirmed missing image ends this backoff.
A 404 or an explicit S3 NoSuchKey for the exact requested image
is a missing image, not a global denial. Try the next verified source in
artwork priority order even when LOCG is unavailable. Neither
confirmation clears the other request type's hold or shortens a cooldown.
Other providers can continue while LOCG waits.

## Cached release context

The feed can fill an eligible publisher, start year, volume or verified
Store date. The admission and freshness rules below apply to that release
context, not to the live provider's catalog or issue-detail cache.

## Adding From What's New

For a published release, **Add Series** uses the configured managed default
and normal search-on-add policy. It requires fresh, agreeing public release
evidence and a configured source for at least one exact series ID. Rendering
the table does not search providers. On click, one complete provider catalog
must corroborate all supplied IDs; Pullbox rechecks the release and destination
before saving. Repeat clicks do not create duplicate series. The selected
release ID is discovery evidence, never a new canonical issue ID.

With the optional LOCG provider enabled, a release with only LOCG IDs
can offer **Review LOCG series** for a published run or **Review LOCG
edition** for a separate book. Both feeds must be fresh and agree on the
parent. Opening the review checks the catalog for the parent and primary
issue IDs and verifies the issue number or binding. Only confirming the
preview adds anything. Adding a hardcover or paperback does not change
monitoring on its parent series. An existing Watch keeps its destination
and is rechecked independently of manual Add.

**Watch** requires an upcoming primary numbered release. A variant,
later printing or separate book alone cannot authorize adding the parent
run. Existing Watches can still be cancelled when the series is paused;
cancelling does not turn monitoring back on.

An active Watch with only LOCG evidence can promote automatically when
LOCG is enabled and a fresh saved search and complete cached catalog
confirm the parent and every relevant primary issue ID and number. Pullbox
rechecks both feeds, the Watch, account and destination before saving.
Missing, stale or contradictory proof requires confirmation. This path
does not fetch a catalog or issue details from LOCG. It does not bypass
a paused series or a Watch already awaiting confirmation.

**Background Activity** shows the release feed refresh and its outcome.
Refresh logs include the phase and counts; Watch promotion and review
are separate events. A Watch needing confirmation is not a feed failure.

**This Week** and **Coming Soon** can recognize an existing verified LOCG
issue when the primary release ID agrees with its canonical issue URL. A
different Store date does not break that link or change the library date.
If the feed omits the parent ID, the issue and its series must both have
verified LOCG links. This can show the local series and issue, but it
does not supply a missing parent for **Track**, **Watch** or **Add Series**.
**Grab** rechecks the cached selection, related covers and current issue
state before searching or acquiring. A variant URL alone cannot override
a different Store date. Conflicting IDs or numbers block the match.

Cover listings share one row only when their validated LOCG issue URLs
identify the same base issue, Store date, binding and printing. Searching
still includes the individual cover titles. When only variants are listed,
the count includes every listed variant; Pullbox does not invent a primary
cover. **Issue owned** means a library file is registered for the issue,
not that any particular cover is owned. Separate variant releases, later
printings and different collected editions do not inherit that status.

If the primary lacks a parent ID, a same-edition cover can supply its own
cached selection for series actions when all supplied parent IDs agree.
This does not change the primary listing, its issue link or its eligibility
for **Grab**.

Publication status describes the series on the UTC day each feed was
fetched. Crossing midnight does not turn a published series back into a
Watch candidate. Direct Add still requires fresh feeds; a future Store
date alone does not prove publication.

**Find & Add** remains available when the feed names the series but omits
provider IDs. If the series record itself is missing, the edition is still
listed. Existing verified library links remain usable, but the row cannot
start a series action or a Grab. Such a row alone does not move a saved Watch
to **Needs confirmation**.

An existing series can show **Tracked** or **Paused** without a saved LOCG
link: a fresh release feed must agree with a verified ComicVine, Metron or
GCD series ID in the library. This read does not need a configured provider
or import destination and does not save links or change monitoring. **Confirm
series link** opens the explicit selection workflow. Until the LOCG series
link is confirmed, the badge alone cannot identify an issue or offer **Grab**.

On a paused series, **Track** turns monitoring on without adding a series or
confirming its LOCG link. The server rechecks the release and its local owner.
Automatically skipped issues become Wanted; owned, downloading and manually
skipped issues keep their status. The table refreshes in place, including
other releases for the series. If that refresh fails after the save, reload
the page to see current issue status; there is no need to track it again.

## Admission

The series must already own a verified LOCG series identity, established by exact
evidence or explicit selection. Titles never establish this link. Only the newest
current-week cache and the unfiltered upcoming cache are read, with the existing
six-hour freshness limit; future timestamps are ineligible. Each payload and the
combined release-ID provenance are bounded to 10,000 entries.

Non-null exact provider series IDs must be valid and agree with verified or
observed provider evidence. Disagreement stops refresh with a review/recheck
message; priority cannot decide it. Crosswalks are checked, not attached.
Variant release IDs are retained as many-to-one discovery provenance, never
converted into canonical issue identities or duplicate issues. Inconsistent
descriptive facts leave the affected gap empty rather than guessing.

## Canonical Values

Provider assembly runs first. Release context normally fills only compatible
blanks. It cannot override protected values or clears, embedded provenance,
archive disagreement or unmanaged dates.

During a managed refresh, a verified primary release may correct a provider
Store date according to the configured LOCG priority. This requires an enabled
LOCG source, verified parent and issue links, a matching canonical primary
URL and issue number. An absent feed parent is acceptable only for that
already verified issue, never for series fields. Older LOCG observations
cannot displace newer ones. Browsing the feed never updates library dates.

An issue store date needs a confirmed local series, a verified local issue
identity and consistent evidence for the issue. Without an exact provider issue
crosswalk, the normalized issue number and date must corroborate the local
issue. Disputed crosswalks do not fall back to a number match. Variant,
book and reprint calendars do not move a primary release. Legacy observations
without primary URLs remain fill-only and must agree.

If the current and upcoming feeds identify the same issue but disagree about
its store date, that issue stays unfilled. Independently proven dates for other
issues in the series can still be used. If a repeated release ID points to
different issues, Pullbox does not use the series' cached issue dates.

`FieldOrigin.passive_release` records the confirmed series ID, distinct release
IDs and oldest contributing cache fetch timestamp. It is separate from
`MetadataSource`, requires the same verified series identity in the snapshot, and
cannot also claim provider, override, derived or embedded origin. Existing
version-one snapshots remain readable; no database migration is required.

After provider I/O, the short caller-owned write transaction locks and rechecks
the contributing cache facts and freshness alongside the existing library,
identity and source-policy read set. Changed or expired evidence requires retry
before canonical mutation. No extra query occurs for an unlinked series.

## Outputs And Limits

Accepting release context updates library metadata. It is not file approval.
An enclosing series or issue refresh can separately trigger
[automatic synchronization](SERIES_METADATA_PROPAGATION.md#automatic-synchronization)
under its normal settings and guards. Feed-context evaluation does not create
or promote Watches, attach identities or change import/recovery decisions.
Watch promotion is a separate workflow.

To verify a date after refreshing, open the issue's **Edit metadata** and
check the saved source for **Store date**. A date from What's New shows
**LOCG release context**. Normal file synchronization rules apply. Only
MetronInfo has a store date field. Pullbox does not use it as a ComicInfo
cover date.

### Public Feed Field Audit

On November 23, 2026, the public [current-week feed](https://api.pullbox.app/api/v1/releases)
returned 514 rows and the [upcoming feed](https://api.pullbox.app/api/v1/releases?upcoming=true)
returned 3,089. None supplied a ComicVine, Metron or GCD issue or series ID.
This is a sample of the public responses, not a guarantee that the optional
fields are always absent. It does mean these releases alone cannot justify
adding a new provider series without user confirmation.

| Release evidence | Canonical use or boundary |
| --- | --- |
| Series publisher, start year, volume; issue store date | Supported where present and corroborated. The release-week grouping date is not an issue date. |
| Series title, release title, display title, issue number | Identification and display context. A listing such as "Absolute Flash #21" is not evidence of a story title. |
| Price and currency | 491 current rows had a price. The Metron price field requires a country. Currency does not establish it. |
| Community score | 367 current and zero upcoming rows had scores. These are timestamped What's New observations, not canonical ratings, age ratings or XML values. Keep manually edited archive scores separate. |
| LOCG URLs, cover URLs | Links belong to the release or edition. Provider URLs are protected identity references, not editable descriptive web links. A variant jacket is not necessarily the owned issue's cover. |
| Publication state and date, variant count, community activity | Discovery and Watch context. They do not establish series completion, issue inventory or personal reading state. |

Qualification lives in `test_locg_series_enrichment.py` (actual refresh on SQLite
and disposable PostgreSQL), `test_locg_issue_enrichment.py` (store dates,
variant ambiguity and stale evidence), `test_metadata_locg_enrichment.py` (provenance and
protected values), and `test_series_sidecar.py` (existing output reuse).
