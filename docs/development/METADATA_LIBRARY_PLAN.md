# Relational library metadata: v2.0 delivery plan

For the agreed cross-workflow requirements, see the
[Metadata Data Contract](METADATA_DATA_CONTRACT.md).

Decision date: 2026-12-11. **Design, not a description of shipped behavior.**
M0 records scope. M1 checkpoints the existing editor. Stop for review before
the first migration. Names below describe logical tables, not final DDL.

## What the library owns

An issue can have metadata before a user owns a file. Searching, comparing,
refreshing and enriching the library must not require a comic or silently
rewrite one. The unit of acquisition and reading remains the issue.

| Layer | Responsibility |
| --- | --- |
| Library columns and relations | Accepted, queryable values. One accepted value or ordered set per field, not an untyped property bag. |
| Provider observations | Last successful normalized comparison per verified target and source. Offer alternatives without treating them as accepted. |
| Metadata baselines | Last committed reconciliation values, origins, protection, revision and diagnostics. Commit alongside the library projection, never as an independent edit. |
| Transport cache | Expiring responses for request reuse. Expiry is not a metadata deletion. |
| Files | Portable ComicInfo.xml, MetronInfo.xml and series.json projections, subject to their own review, file identity and publication guards. |

See [database standards](DATABASE_STANDARDS.md), [Series editor](SERIES_METADATA_EDITOR.md),
[Issue editor](ISSUE_METADATA_EDITOR.md) and [passive LOCG enrichment](LOCG_METADATA_ENRICHMENT.md).
The current release-feed contract stays valid even when the optional LOCG
provider is absent, disabled or unavailable.

## Field inventory and ownership

Keep existing columns and junctions where their meaning matches. Add nullable
typed columns for individual facts, child rows for repeated facts and real
foreign keys for shared resources. Distinguish missing, deliberately cleared,
unknown, zero, approximate and not applicable. Keep exact identifiers as text.

| Owner | Fields and relationships |
| --- | --- |
| Series | Title, sort title, description, publisher, imprint, start/end year and uncertainty, volume, total volumes, publication status, series type, archive/publication format, language, country, frequency, color, dimensions, paper stock, binding, publication notes, cover artwork. Preserve status overrides. Keep provider-declared counts separate from the accepted issue catalog. |
| Series relationships | Ordered localized publication titles (name and language), search aliases, genres, keywords, related series and relation type. A matching alias is not a translated title. |
| Issue | Exact number and existing numeric sort key, title, description, description kind (including solicitation), issue type, alternative number (including legacy numbering), cover date, store/on-sale date, final order cutoff, publication date text/precision/uncertainty, catalog page count and certainty, age/content classification, imprint override, indicia publisher, brand, format override, collection title, manga volume, manga/reading direction, black-and-white flag, main character or team, notes, review, artwork. |
| Issue relationships | Creator roles, characters, teams, locations, genres, universes and designations, tags, keywords, ordered reference links and primary flag, series groups, crossover series/number/count, descriptive arc names/positions, story-title list, reprints, editions and source-specific community ratings. ComicInfo AlternateNumber is a crossover position, not MetronInfo AlternativeNumber or the tracked issue number. |
| Edition or printing | Parent issue, variant name, cover type, printing, base edition reference, format, artwork, provider references, identifier scheme and literal (ISBN, UPC, GTIN, supplement, distributor SKU), normalized lookup value, price amount, currency, country and original representation. A cover alone is not proof of the owned printing. |
| Ratings | Separate provider, score, scale, vote count if known, observation time and selected score for export. Content classification is not a community score. A manual rating must not inherit provider votes. |
| Arc | Title, sort title, description, publisher, language, first publication year and uncertainty, disambiguation, notes, keywords, cover, provider identities and related arcs. Keep the three existing editable fields and their protections. |
| Arc membership | Existing reviewed chapter order, provider ordinal, unresolved chapters, match evidence and synchronization state. Descriptive issue/content arc references are not tracked memberships. |
| Indexed content | Issue, optional verified edition, source entry ID, sequence, type, title, inferred-title flag, feature, synopsis, first line, fractional page count and uncertainty, job number, notes, keywords, genres, credits, appearances, teams, locations, universes, arc references, reprint origins and destinations. |
| Shared resources | Publishers, publisher-scoped imprints, creators, characters, teams, locations, universes, genres, tags and keywords. Preserve IDs, disambiguation, display names, order and attribution when available. |
| File only | Scan information, technical image/page data, archive layout, checksums, physical paths and unmodeled document extensions. Preserve existing file-associated snapshot values; never propagate these to another copy as bibliographic facts. |
| Evidence only | Provider links, observed crosswalks, freshness, attribution, release week, listing/display title, variant count, popularity and pull/have/read/want/pick counts. Protect identity and artwork via their own workflows. Never persist proxy secrets or expiring signed artwork URLs as metadata. |

## Relational design

- Extend `series`, `issues`, `story_arcs`, `publishers`, `creators` and
  `issue_creators` rather than replacing them. Add `imprints`,
  `series_publication_titles`, `series_aliases` and `series_relations`.
  Use typed junctions for shared resources. Preserve credited-as text, roles,
  order, uncertainty and signatures. Do not combine creators by display name.
- `issue_editions` has one issue parent, zero or more identifiers, prices and
  artwork rows. Scope a base-edition link to the same issue. Keep unmatched
  edition data as evidence; never infer ownership or make a second wanted issue.
  Use exact amounts, not floating point. Currency does not imply country.
  Index scheme plus normalized identifier for lookup, not global ownership.
  Keep the original price string when a compound price cannot be parsed safely.
- `issue_ratings` retains each provider separately. `issue_links` preserves
  order and at most one primary. Keep crossover data independent of identity.
- `issue_contents` stores occurrences, not globally unique stories. Include
  comic and text stories, illustrations, covers, editorial pages and other
  typed entries. Preserve untitled and repeated entries. Index issue plus
  sequence and a stable tiebreaker. Do not derive reader page offsets from
  catalog page counts. A title-only XML list is not authority to manufacture
  provider entries, combine stories or erase richer contents.
- `content_external_identities` binds exact provider entries to the verified
  parent. `content_credits` and appearance rows carry their own roles,
  credited names, appearance type, universe and origin/flashback/death flags.
  Keep text-only evidence where a structured match is unproven. A story credit
  must not become an issue-wide credit by accident.
- `issue_arc_references` and `content_arc_references` preserve descriptive
  names, provider references and optional positions without adding, reordering
  or monitoring an arc. `reprint_relations` records direction, source, target
  and notes. Allow external references without creating missing issues.
- Use existing namespace ownership, verification, review and revision checks.
  Extend the series observation pattern to issues and arcs, keyed by verified
  identity **and source** so Local and API can differ. Bind observations to
  the current target and link revision. Record checked time, source version,
  normalized values, completeness and provenance. Never replay a stale link.
  Retain the last successful comparison on errors; mark it stale, not current.
- Use standard keys/timestamps, uniqueness constraints and bounded values.
  Index common lookup/filter paths and reverse junctions. Avoid eager loading
  detailed graphs on grids. Test batch query counts and plans on SQLite and
  PostgreSQL before adding speculative indexes.

### Example acceptance cases

1. Marvel Comics Presents (1988) #158 has four eight-page comic stories plus
   non-story entries in GCD. Preserve the contents without creating four
   library issues or accepting an extract as a complete comic.
2. Wolverine #42's story Vendetta references Civil War. Ingesting the reference
   must not subscribe to Civil War, alter a bookmark or change reading order.
3. A price of `1.50 USD; 2.10 CAD` can yield two amounts. Neither country is
   inferred. An unresolved variant's barcode cannot be applied to the base issue.
4. Selecting identical GCD Local credits can correct the saved source without
   changing the text. Locking or unlocking alone must not change that source.

## Provider and refresh boundaries

| Input | Use and constraints |
| --- | --- |
| Comic Vine Local | Core catalog, aliases, numbers, dates and artwork references. Absence of API-only details is not an explicit clear. |
| Comic Vine API | Descriptions, credits, appearances, locations, arc references and artwork where returned. |
| Metron | Series, publication and issue detail, credits, ratings, prices, identifiers, variants, references and crosswalks. Preserve existing account holds, quotas and queued-request checks. |
| GCD Local / API | One identity namespace, separate observations. Publication, edition, story and reprint data. Preserve uncertainty. Never substitute a story synopsis for an issue summary. |
| LOCG on demand | Independent opt-in Pullbox provider. Search, verified series and issue/edition linking, complete paginated catalogs, details, artwork and editor choices. No Story Arc capability. |
| What's New / Upcoming | Existing passive Pullbox Data release summaries and matching rules. No new scraper dependency, provider activation or inferred barcode/variant ownership. |
| Embedded documents | Keep the existing paired XML and sidecar contracts. Copying is explicit; reading alone never establishes provider ownership. |

The LOCG provider has **no shared runtime, parser package, credentials or
deployment** with Pullbox Data. No changes to that service. Keep compatible
timeout, concurrency, retry, backoff, jitter, pacing and freshness settings
with conservative local defaults. Use Pullbox's encrypted per-provider proxy
selection for requests and artwork. Do not fall back to direct traffic when a
selected proxy fails. Stop on access denials and honor rate limits. No scheduled
website crawl, raw HTML archive, challenge solver or live provider dependency in
tests. Establish keyword search, complete catalog pagination and variant handling
with fixtures before enabling Add Series. A recent-release subset is not a catalog.

LOCG Add Series saves the exact Store date from each reviewed primary issue or
standalone edition and records LOCG as its source. A year alone is not a date.
This does not set Cover date or Publication date, use variant dates or request
individual issue pages.

Series metadata refresh checks verified LOCG issue details regardless of Store
date. Upcoming issues follow the same cache, request limits and access holds
as published issues.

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

When adding, linking or explicitly refreshing from Metron, accept its explicit
Comic Vine and GCD IDs as verified links when ownership and prior review
decisions permit. Issue IDs require a matching series ID from Metron for the
same provider. Never infer identity from an issue number alone. Show new
links in the link preview and recheck ownership before applying them together.
Do not fetch every issue to fill a sparse catalog, initiate a second refresh
or rewrite comics just because a provider was linked. Scheduled refresh and
missing-value enrichment do not opt into this automatic linking step.

### Reviewing issue matches after a series refresh

Keep every unresolved catalog candidate with the background job, including
the local issue, designation, provider and external issue ID. A match is not
a failed lookup: **Review matches** opens a paged list on the series, not a
retry. Loading this list never contacts a provider. Reviewing a candidate
uses the usual issue link preview and requires explicit confirmation.

Check the saved series parent and current issue links when reading completed
jobs. Local and API sources share the same provider identity. An exact verified
link clears the candidate; a different ID needs review and is never replaced
by this workflow. Keep unrelated notices. Older truncated messages may be
reconstructed from a complete matching local GCD catalog; otherwise ask for
another refresh rather than guessing the missing IDs.

### Diagnosing metadata jobs

**Utilities > Queue** shows the active stage, checked issues and scheduled
resume time. Open **View exceptions** for a running job or expand a row in
**Utilities > History** to see the exceptions recorded during that run.
Provider waits are informational. A catalog stop before the first issue is
checked is a job failure, not a failure of every issue. Several failed
lookups on the same checked issue count once in the issue total.

Refreshes, retries and file writes have distinct job IDs. Keep issue and
provider IDs, reason codes, affected fields and related job IDs in sanitized
utility logs, not raw provider responses or comic metadata values. History
retains that evidence for the life of the job. Offer **Review matches** and
**Retry failed lookups** only for the current eligible run. Resolving a match
does not rewrite the original log. For older jobs without detailed logs,
only show information from a retained checkpoint with the same run ID.

### Series and issue artwork

Store the full available image under the configured covers root by series
ID, with grid derivatives in its `thumbnails/` subdirectory. Search
thumbnails have a separate bounded 30-day cache and are not full covers.
Keep custom covers and healthy cached files. Prefer the first page of an
owned comic, then enabled sources with artwork in Artwork priority order
(otherwise metadata priority). Use an exact LOCG issue only as a fallback
when enabled. GCD Local is not an image service.

Opening a cover at full size can upgrade an older managed thumbnail without
running a series rebuild. A series and its first issue can share that fetch
only if both resolve to the same single artwork source. Browsing thumbnails
alone does not trigger an upgrade. Failed attempts preserve existing artwork.

Utilities > Rebuild cover cache previews one series without provider requests.
By default, extract from verified owned files or reconnect valid local images.
Allow online artwork and Include skipped issues are independent opt-ins.
Update the preview after changing either. Show online-first covers, local
fallbacks and possible covers per provider, not guaranteed request counts.
An excluded issue cannot supply a representative series cover.

Recreate missing, stale or damaged grid thumbnails from healthy managed
originals, including previously requested variants and verified character
and creator portraits. Do not fetch profiles to discover missing portraits.
Keep identical primary copies without counting them as failures. Protect
disagreeing copies and unsafe paths. Story Arc artwork is separate.
Before publishing a new primary image, checkpoint its expected fingerprint.
After an interruption reconnect only that exact output for the same owner,
destination, registered source and provider links, without another download.

Confirmation queues only missing, damaged, thumbnail-only or disconnected
covers with an approved source. Preserve that scope across restarts and
never merge another request into the manual job. Verify the registered
checksum using Rescan evidence before extracting a page. Leave missing
baselines for checksum review. Stop on an identity mismatch rather than
substituting provider artwork. Recheck the source and destination before
publishing, including the exact image on reconnect. Cancelling keeps
completed repairs. Comics, provider links and preferences stay unchanged.

If artwork sources or priorities change, recompute the affected repair
in the same job, up to three replans per cover across waits and restarts.
Automatic repairs can use newly verified links. Manual rebuilds can only
use sources from their preview. Do not expand older checkpoints that
lack this proof. Stop on changed identities, destinations or files, and
count a healthy managed cover as already current without fetching it.
Report replans and specific skip reasons in job history without URLs or paths.

Each series has one active artwork job in Background Activity and Utilities >
Queue. View opens its cover repair progress. Pause stops between images;
Resume continues that plan without releasing any provider access hold.
Cancel and the 30-day plan expiry preserve completed images and close the
job in History. Search thumbnails remain on demand rather than creating a
job for each result.

LOCG artwork has a separate persistent request history. Settings shows
thumbnail attempts, full-size attempts and search thumbnail cache hits.
New responses record the image type and ID, route label, HTTP status, outcome
and available library IDs, never proxy credentials, URLs or response bodies.
Library covers served from disk do not count as provider requests.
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

### Linking a provider to an existing series

Only **Link this series** checks the selected provider's full paginated issue
list. Search and Review do not start the check. Use the existing source cache,
quota and request limits. Never make a detail call per issue. A timeout,
incomplete catalog or changed set of library issues leaves the confirmed series
link in place without adding issue links. Replaying a confirmation does not
run a second check.

Match only a unique, normalized designation on both sides, including suffixes.
Require a matching provider ID under the confirmed parent, an exact on-sale
date, or a matching title and cover month/year when an on-sale date is missing.
Do not fall back to dates over contradictory IDs, or to a title over conflicting
dates. Leave ambiguous editions, unnumbered issues and previous rejections for
individual review. Check ownership again inside the transaction. Link all IDs
for one issue together or none, without blocking independent siblings.

Count matches by library issue, not by provider ID. Show the unmatched count
with up to five issue numbers. After a successful catalog check, use that
same response to fill missing library values on the series and newly linked
issues. Use the Enrich utility's field list and safeguards, including
intentional clears and classification protection. Only GCD Local may supply
an automatic content rating. Record each field's source. Never follow a
cross-link to another catalog or fetch a detail per issue for this step.

Show the number of fields filled separately from issue links. If the library
baseline fails validation, roll back all fills together but keep the confirmed
links. Linking does not add issues, change monitoring, start downloads, write
series.json or change comic files.

### Linking an individual issue

**Link this issue** uses the same missing-value rules for that issue alone.
Read the exact local entry or reuse the unexpired issue detail cached during
API preview. Do not make a second API request, follow cross-links for more
values or start a refresh. Recheck the source revision, provider and parent IDs,
issue designation and any GCD standalone proof. An unnumbered entry never
changes the library number. A valid link can survive an unavailable or
inconsistent detail; report the skipped fill and offer Refresh metadata.
Replaying the confirmation must not fill additional fields.

### Refresh policy

Follow configured domain priority for eligible sources. A choice of source
and a refresh lock are independent. Preserve user edits and protected blanks.
Neither a missing field nor an incomplete response deletes accepted metadata.
Recheck source policy, exact parent and issue ownership, baseline revision and
current values after I/O in a short transaction. Keep the library and baseline
in sync. A rejected or stale result cannot mutate either. Do not expand a
catalog read into a detail request per issue during normal navigation.

For the experimental LOCG provider, **Refresh metadata** is interactive only.
Scheduled work and API-key automation never request LOCG pages. Configured
providers retain priority. A verified LOCG series link and at least one
verified issue in common are required to extend a standard series. Check
every existing LOCG issue ID and designation against the complete catalog
before adding missing numbers. Do not expand standalone editions, add
variants, or attach an ID to an existing issue by number alone.

Series refresh can fill missing store dates from the catalog and use an
exact series result for title, start year and publisher. The queued issue
step and individual issue refresh use the same eligibility check for
summary, store date, catalog page count, credits and characters. One detail
lookup can supply all eligible fields. Eligibility controls what may be
saved, not what the editor can compare. For a released issue with verified
links, series sync also fetches missing LOCG details when all five fields
are already populated or protected. These comparison-only lookups reuse
fresh details and respect the same request budget and access holds.
Both paths preserve protected blanks and higher-priority values and use
the ordinary file synchronization checks. Opening the editor never requests
LOCG details. Fetch provider values prefers fresh cached results. Individual
Refresh metadata checks upstream.

Edition-specific choices stay in the editor. If a matching What's New
release confirms the amount and currency, offer its price directly. For a
bare dollar amount, require an explicit country and currency choice before
changing the draft. Do not infer a currency, convert the price or fill it
automatically. During an LOCG access hold a complete unexpired catalog
can still be used with a notice, without contacting LOCG. A reference-only
comparison from an earlier failure is not evidence for a refresh.

**Refresh library metadata** keeps the default local catalogs offline and
unchanged. With experimental LOCG enabled, **Local catalogs + cached API
results** rank verified LOCG evidence alongside the other configured sources. A matching cached series can supply publisher and start year.
An exact linked issue can supply its store date from the active catalog or
summary, store date, catalog page count, creator credits and characters from
cached issue details that include those fields.
Catalog and search evidence expires after 24 hours; issue details after
30 days. Retained addresses and old editor comparisons are not evidence.
Preview and Apply never request LOCG pages, link records or write files.
Apply rechecks the reviewed values before saving them to the library.
Creator credits are one field. Never append to an existing list or
repopulate a deliberate clear. Missing values only never replaces a list. Only use a single verified issue
roster, excluding variant billing and ambiguous names. No person pages
are requested and no story records are created.

## Delivery checkpoints

| Step | Testable exit |
| --- | --- |
| M0 | Field ownership, boundaries, examples and migration review defined here. |
| M1 | Shared Issue editor, source attribution, locks, safe save and separate advanced XML controls. No schema change. |
| M2 | Begin with GCD Local content rating on a verified issue. Then extend the scalar, edition and related tables in individually tested slices. |
| M3 | Existing adapters supply verified missing fields and persistent comparisons without overwriting protected values or adding per-row network calls. |
| M4 | Independent LOCG provider with offline search, pagination, fallback, throttling and proxy tests; separate authorization before live qualification. |
| M5 | Typed contents, credits, appearances, arc and reprint references survive refresh. No story UI. |
| M6 | Shared editors expose appropriate library values. Reconcile only representable, approved file projections and preserve unmapped content. |
| M7 | Explicit, resumable **Refresh library metadata** utility, as specified below. |
| M8 | Populated upgrades, fresh installs, SQLite-to-PostgreSQL transfer, performance, recovery and release qualification. |

### M1 acceptance on a test library

1. Open an unowned issue. Edit a title, undo it, change a lock and discard
   the draft. Reopening must show saved values. Saving a library-only change
   must not require an archive or make any file writes.
2. On a verified issue with matching GCD Local credits, unlock the field,
   choose GCD Local (even if the text matches), then save and reopen. The
   saved source must be GCD Local, not Custom. A lock-only change must retain
   that origin. A typed correction must not claim the provider supplied it.
3. On a disposable managed CBZ, enable Synchronize comic files in Settings. An expected
   change should proceed after validation without a second confirmation.
   A changed file, a conflict or extra differences must stop for review.
   Back preserves the draft. A stale library revision rejects the write.
4. Resolve an embedded series difference in Edit metadata. Check that the
   shared series, sibling comics and series.json stay unchanged. Then save
   a shared title from the Series editor with both switches enabled. Confirm
   matching comics and managed series.json synchronize; divergent comic values
   require explicit review.
   **Additional file fields** starts closed and must not repeat the regular
   issue fields or hide outstanding decisions. Collapsing it
   must not let hidden draft choices leak into an ordinary write. Import
   follow-up and recovery retain their existing confirmation steps.
5. Refresh an unchanged series and issue. Check that clean files keep their
   timestamps and Metadata Sources has no file menu. Change a title externally
   in a test comic or series.json and repeat. Review must be available for the
   discrepancy without overwriting the file. A subsequent clean refresh must
   clear the notice.

### M2 content ratings

Keep the publisher's wording in `issues.content_rating` and the optional
classification in `issues.age_classification`. Never silently convert a label
such as `Ages 15+` to Teen or Unknown. The issue editor shows one Content
rating. File synchronization derives the native XML labels from that choice.
Prove lossless database save/reload, protected blanks, stale rejection,
unchanged unrelated fields and no implicit file write. A nonrepresentable
value must not cause competing XML values or obstruct unrelated library edits.

Use additive migrations with a verified backup and rehearsal. Preserve current
values, links, origins, protected blanks, catalog/reading state, files, journals
and rollback evidence. Never infer provenance or fetch provider data during
migration. Verify fresh and populated SQLite and PostgreSQL 16/18, including
transfer checks for new tables, before applying any upgrade to a live library.

Rating decisions:

- Keep the accepted label and its source separate from file ratings. Do not
  infer the library label from an archived string or invent a provider source.
- Everyone and Teen have identical spellings. Mature uses Mature 17+ in
  ComicInfo and Mature in MetronInfo. Adults Only 18+ and Adult require
  explicit confirmation, bound to the reviewed file and edit. See the
  [issue editor](ISSUE_METADATA_EDITOR.md) for details.
- Teen Plus and Explicit have no ComicInfo equivalent. Write the MetronInfo
  label and leave ComicInfo unset. Removing an existing rating requires
  confirmation. Preserve embedded values for unrecognized library labels.
  Existing conflicts must still go through review.

### M2 edition fields

The `library` row in `issue_editions` identifies an accepted selection, not
an owned variant or an assertion that the file is the base printing. Store
ISBN, UPC and GTIN in `issue_edition_identifiers` with the literal, searchable
retail number and optional UPC supplement. The lookup index is not unique.
Keep ordered `issue_edition_prices` as exact decimal text with independent
country and currency columns. Do not compare decimal strings lexically.
Each scheme and the ordered price list have their own baseline origin and
lock. The shared baseline transaction writes only changed selections.

Migration `t7b89012defa` projects accepted baseline values, not incidental
file observations. It does not visit files, change evidence or contact
providers. Restore the pre-upgrade backup to roll back populated edition data.
Provider printing resolution and price parsing from provider text are separate.

### M2 publication dates

Migration `u8c90123efab` leaves existing rows unset. On selection, store
the original `publication_date` label plus `publication_date_iso` (YYYY,
YYYY-MM, or YYYY-MM-DD), `publication_date_precision` (year, month, day,
or text) and `publication_date_uncertain`. A season or range retains its
text without a calendar guess. GCD issue details prefer the printed label;
if absent, a partial key such as 2009-12-00 supplies 2009-12. A complete
sort key alone is not evidence of a separate printed label. This is an
explicit library selection, not an automatic refresh or XML field.

### M2 catalog page counts

Keep whole counts in `issues.page_count`. For a fraction or an uncertain
count, store exact thousandths in `page_count_milli` with the uncertainty flag
and leave the integer projection null. These are alternative representations
of one library value, with one origin and refresh lock. Older rows need no
conversion. XML PageCount in both documents comes only from the reader's
verified length for that file. Never use a catalog count as a reader length
or story offset, or an archive's length to identify a catalog edition. Retain
older XML-derived catalog values and their locks, but do not use those values
as evidence for or against an edition match.

### M2 indicia publisher and cover brands

`issues.indicia_publisher` holds the accepted publisher named inside the issue.
`issue_cover_brands` holds the issue's ordered cover labels, one per position.
Neither field changes the series publisher, an imprint, or an archive. Their
source and refresh protection are independent. Migration `w0e12345abcd` leaves
existing issues unset. Only exact issue detail comparisons offer GCD Local
and GCD API choices; an absent field is not a reason to clear a selection.

### M2 issue imprint and publication frequency

Migration `x1f23456bcde` adds publisher-scoped `imprints` and a nullable
`issues.imprint_id`. Project only accepted baseline imprints with a known
publisher. Preserve old baseline information if the publisher is missing.
Selecting another name changes just that issue's reference, never the shared
name. Metron's explicit issue imprint is a comparison choice. Do not infer
an imprint from the publisher, indicia or a logo. Use exact aliases scoped
to the publisher and reuse matching legacy rows without renaming them.
The Issue editor resolves an unlocked blank against the series imprint on
each read. This default is not an issue ID, baseline value or provider
observation. Only reviewed imprint changes can replace embedded values.

`issues.publication_frequency` preserves the issue's printed wording.
Use GCD issue detail when available; missing or explicitly absent frequency
is not a suggestion to clear a value. This field does not affect scheduling,
series metadata, publication dates or either XML document.

### M2 issue notes

Migration `y2a34567cdef` adds nullable `issues.notes` and projects only
previously accepted Notes corrections. Existing summaries and their sources
are not reclassified. GCD issue notes are explicit editor choices, not plot
summaries or automatic enrichment. Both XML projections preserve each
document's identity markers. Series and arc descriptions are unaffected.

### M2 alternative issue number

Migration `z3b45678def0` adds nullable `issues.alternative_number` and projects
previously accepted MetronInfo corrections. Metron's `alt_number`, GCD's
parenthesized number and MetronInfo's `AlternativeNumber` share this field.
Keep letters and leading zeroes. Numeric discrepancies can disqualify a provider
match after checking the parent and primary number; the secondary label alone
never proves identity. Keep ComicInfo's crossover position, the tracked issue
number, sorting and file paths independent.

### Series volume, total volumes and language

The library stores the accepted volume label, total volumes and language on
`series`. Upgrade copies the exact values from existing Series snapshots,
without reading issue files, inferring a total from the issue count, or
assigning a source. Missing fields stay null. Locks and provenance remain in
the snapshot. Enrichment can still fill only missing volume and language
values, not total volumes. This does not change file synchronization rules.

### M2 collection title and manga volume

Migration `a4c56789ef01` projects accepted MetronInfo labels into nullable
`issues.collection_title` and `issues.manga_volume`. Both are independent
single-line values with their own source and lock. Never derive them from
series metadata, change tracked numbering or use the labels to infer which
printing is owned.

The Issue editor now uses Title for verified collected editions. The older
`collection_title` column, its source and its lock are retained for compatibility.
New book names use Title rather than maintaining a second editable database value.
Managed XML synchronization uses current verified issue or inherited series
publication type evidence, not a binding, filename or volume number.

### M2 featured name and review

Migration `b5d6789af012` projects accepted ComicInfo corrections into
`issues.main_character_or_team` and `issues.review`. Do not infer the featured
name from appearances, or review text from a synopsis, rating or scan credits.
Only a reviewed file save projects these values to ComicInfo.xml. The library
keeps each field's source and refresh protection independently.

### M2 color and manga flags

Migration `c6e789ab0123` projects previously accepted ComicInfo flags into
nullable `issues.black_and_white` and `issues.manga` columns. Preserve explicit
`Unknown`, `No`, `Yes` and (for manga only) `YesAndRightToLeft` separately
from an unset value. Never infer flags from an edition label, read a comic
during migration or change the reader's direction.

### M2 issue crossover details

Migration `d7f89abc1234` projects individually accepted ComicInfo values into
nullable `issues.alternate_series`, `issues.alternate_number` and
`issues.alternate_count`. Keep positions as text. Preserve zero, unknown
(-1) and missing totals separately. Never infer these values from Metron's
`alternative_number`, the tracked issue number or a reading list. The issue
editor presents these as legacy sources under Story arcs, not separate inputs.

### M2 issue series groups

Migration `e8a9bcde2345` projects previously accepted ComicInfo labels to
`issue_series_groups` in their saved order. Each issue owns up to 128 group
names, with a single source and refresh lock on the list. Do not infer them
from a series, collection title or arc. Reading a file offers a choice without
changing the library. A library save does not modify either XML document.

### M2 issue tags and genres

Migration `f9b0cdef3456` projects accepted lists into `issue_labels` in
issue, kind and position order. Only exact spellings share an immutable
`issue_label_names` row. They do not share a provider identity, provenance
or refresh lock. Do not infer issue labels from the series, a story, a
folder or an unaccepted file value.

### M2 issue characters, teams and locations

Migration `g0c1def45678` copies accepted names into `issue_appearances`, ordered
by issue, kind and position. Each list keeps its own origin and refresh lock
in the baseline. An intentional blank has no rows and retains its protection.
The upgrade never opens comics or assigns resource IDs from names.

An explicit provider selection can carry ordered IDs from Comic Vine API,
Metron or GCD Local. Sign the IDs together with the list, issue and linked
parent. GCD keys identify character or group **name details**, not canonical
characters. Never merge identities by spelling, classify free-text GCD
appearances, or infer a main character or team. These are issue-level
associations, not indexed stories or evidence of reading order.

### M2 issue universes and designations

Migration `h1d2ef056789` projects accepted lists into `issue_universes`.
Each ordered row belongs to one issue and pairs a name with an optional
text designation. Keep leading zeroes, punctuation and the difference
between a name alone and the same name with a designation. Do not infer
a shared identity from either. The baseline retains the source and lock,
including a protected empty list. The upgrade never opens a comic.

### M2 issue reference links

Migration `i2e3f016789a` projects accepted descriptive URLs into `issue_links`
in issue and position order. A partial unique index allows at most one
primary URL per issue, independent of position. The source and refresh lock
belong to the whole list, including a protected clear. An unaccepted file
observation does not create rows. The migration validates links without
fetching them, rejects invalid accepted lists without printing URLs, and
does not open archives or change provider identities.

### M2 embedded story arcs

Migration `j3f4012789ab` projects accepted issue tags into
`issue_arc_references`. The zero-based list position is separate from the
optional positive `arc_position` of that comic within the named arc. A blank
position remains unknown. Preserve the list's provenance and refresh lock
in the baseline, including a protected clear. Do not infer a provider ID,
create a tracked Story Arc, or change chapter order from a name. The upgrade
does not open archives or copy unreviewed file observations.

When no issue-specific list or protected clear exists, derive the displayed
list from confirmed active memberships. Keep that projection out of
`issue_arc_references` and bind it to the reviewed file write. Never treat
matching names in an existing archive as evidence of a previous managed write.

### M2 issue story and reprint titles

Migration `k40512389abc` projects only accepted `story_titles` and `reprints`
into `issue_title_entries`, ordered by issue, kind and position. Each list
keeps its own source and refresh protection in the baseline, including when
cleared. A title in either list is descriptive text, not a provider identity,
an indexed story or a verified relationship to another issue. Preserve
the single-story distinction and leave unreviewed archive values alone.

### M2 issue community ratings

Migration `l5162349abcd` stores accepted community scores in `issue_ratings`
as integer hundredths on a five-point scale. Keep one row per issue and
source, at most one selected score per issue, and the time it was observed.
Changing a lock is not a new observation. Clearing the score never selects
an older source automatically. Keep protection for an empty field in the
baseline. Backfill only previously accepted scores, not observations from
archives or What's New. Do not infer missing vote counts or fetch ratings.

### M2 issue keywords

Migration `m627345abcde` expands the allowed kinds on `issue_labels`.
Keep existing label IDs, spelling and positions. Keywords have their own
source and lock, including a protected clear. They are library-only and
never inferred from Tags or Genres. Offer only a complete list from the
exact issue detail, never from its series, stories or other editions.
For GCD Local, match both object ID and the dump's GCD issue content type.
For the GCD API use only top-level issue keywords. Neither source chooses
values on the user's behalf.

### M2 issue legacy numbering and final order cutoff

Migration `n738456bcdef` added `issues.legacy_number` and `issues.foc_date`.
The legacy column now only holds unresolved older data. Startup transfers
safe labels and locks to `alternative_number` with the saved baseline. The
same projection is available before backfill completes. Conflicting labels
or protected blanks require an explicit, revision-checked library decision.
Store the retailer cutoff separately as a library-only calendar date, not
a timestamp, release date or scheduling rule.

### M2 edition labels

Migration `o849567cdef0` adds nullable variant name, cover type and printing
to `issue_editions`. Only the library selection is editable. Each label has
its own source and protection, including a protected clear. Store literal
text, not a numeric printing index. Never infer labels from linked artwork,
prices, identifiers, filenames or related issues. GCD Local and API may
offer a variant name from the exact linked listing. Selecting one value
does not choose the rest of the listing or assert ownership of a printing.

### M2 distributor SKU

Migration `p95a678def01` admits a `sku` alongside ISBN, UPC and GTIN in
`issue_edition_identifiers`. Keep one accepted distributor code per edition.
The literal and lookup key are identical: preserve case, punctuation and
leading zeros. Do not parse a barcode supplement, infer the distributor,
or use the code to identify or link issues. Neither provider comparisons
nor archive writes supply this field. A downgrade must not discard a code
or a protected blank.

### M2 edition format

Migration `q06b789ef012` adds nullable `issue_editions.edition_format`.
Keep the accepted edition description independent of the issue type used
for naming and the series format used for XML synchronization. A series
format is not evidence of the issue's printing. Do not backfill this field
or infer it from a title, provider series, file extension or cover.
Preserve existing edition labels and independently protected clears.

### M2 issue summary type

Migration `s28d901a1234` adds nullable `issues.description_kind` with
`synopsis` and `solicitation` as the only accepted values. Do not guess
from provider identity, release date, notes or the text itself. Classifying
an issue summary does not classify any story synopsis or rewrite the summary.
The type is library-only. A downgrade must preserve existing choices and
protected blanks or stop.

### Series publication details

The Series editor accepts a publisher-scoped imprint, country, publication
frequency, color, dimensions, paper stock, binding, publication notes and
separate start/end year certainty. All ten start unset on upgrade. Existing
issue metadata stays independent. The editor projects selected values to
`series.json` only through the existing guarded sidecar workflow.

Linked GCD detail records can offer country, physical details, notes and
explicit year certainty where supplied. Metron can offer an explicit imprint.
These are comparison choices, not automatic replacements. Do not infer
frequency from a publication format or a flag about available issue data.

### Series genres and keywords

Series own independent ordered genre and keyword lists. Only accepted Series
values populate `series_labels`. The spelling dictionary is shared with issues,
but neither list inherits from or propagates to issues, stories or comic XML.
GCD Local uses the series content type and exact linked ID; the API uses only
the series detail's keywords. These are comparison choices, not refresh inputs.

### Story Arc publication details

Store sort title, language, first publication year, year uncertainty,
disambiguation and notes on the Story Arc and in its metadata baseline.
GCD Local supplies these when present. The GCD API supplies notes, not a
publication year. Missing years stay unknown: neither a chapter date nor
an issue or series year proves when the arc first appeared. Explicit false
means an exact year. A different year cannot inherit the old certainty.

The upgrade leaves existing arcs unchanged. Add, catalog refresh and
**Refresh metadata** use verified provider detail already fetched for that
operation. Comparison alone does not accept values. The editor still only
accepts Title, Publisher and Description. These facts do not rename files,
change chapter membership or reorder the reading list.

### M3 issue and Story Arc comparisons

Verified provider links and saved metadata have separate lifetimes. On link
confirmation, include newly verified IDs in the existing baseline in the same
transaction, even if no fields are filled and the later refresh never runs.
Ordinary startup also checks older baselines in batches. Neither path creates
a missing baseline, accepts provider values, or rewrites files. A removed or
replaced ID or contradictory observation still needs review. Recheck ownership
and revision before writing; keep protected blanks, origins and reading order.

Migration `r17c890f0123` adds `issue_provider_observations` and
`story_arc_provider_observations`. Keep only the last successful comparison
for each verified link and API source, separate from accepted library fields.
Store normalized facts, not raw responses, image URLs, chapter membership
or selection proofs. Revalidate the link revision, parent series for issues,
provider IDs and cross-references before offering any choice. A changed link
invalidates its saved comparison, even if the transport cache is still warm.

Successful refreshes retain verified series, issue and Story Arc details in
the same transaction as the library update. The editor and refresh share
these comparisons. Local catalogs are read directly and never replace their
API counterparts. A series catalog row is not an issue detail response, and
a partial LOCG series result cannot replace a complete Overview.

Keep the original check time when reusing a response. Expiring or clearing
the response cache does not clear comparisons. Never substitute them for a
provider read during refresh. The editor can offer them for manual selection;
the Publication details preview can use verified evidence without live calls.
Distinguish disabled or unconfigured providers, missing comparisons, expired
responses and identity conflicts. A mismatch with the saved library identities
still requires review before Apply.

**Publication details** compares minor title variations only within the same
verified year. A descriptive subtitle difference on a single-issue series
requires independent local Comic Vine and GCD evidence for the same edition,
including the publisher, issue identity and exact Store date. A shorter title
requires the linked GCD issue and a matching Comic Vine issue subtitle. A
repeated subject prefix can also be verified without a GCD issue link when
both catalogs confirm the date and the entire book title is present. Ambiguous
runs and conflicting evidence are not proof. Apply rechecks the evidence and
fills only selected missing publication fields. It never changes a title,
creates a provider link, removes a lock or rewrites a file.

### M5 indexed issue contents: GCD Local

**Refresh metadata** on a single issue can now store GCD Local entries when
the refresh consults that verified source. This uses the same detail lookup
and verifies the issue and parent series before saving. Ordinary browsing,
provider comparison, series refresh and the migration do not index contents.

Store occurrences in `issue_contents` by issue, source and GCD entry ID. Keep
both provider parent IDs, sequence, type, title and inferred flag, feature,
synopsis, first line, job number, notes, and exact thousandths of a page
with uncertainty. A cover, illustration and comic story can share a title
without becoming the same entry. Keep existing rows on an incomplete,
ambiguous, oversized (over 256 entries) or differently parented index.
Missing optional text does not clear an accepted value. A populated table
blocks downgrade; restore a verified backup instead.

The index is not an issue summary, a reading order, proof of which edition
is owned, or a source of new library issues. XML title lists stay separate.
The story UI is deferred beyond v2.0.

### M5 story credits, genres and keywords

On that same GCD Local read, collect attribution for the indexed entries
in batches. `content_credits` preserves role order, credit ID, creator and
name IDs, the credited name, role detail, signature, uncertainty and source
notes. Free-text role notes are literal evidence, not creator identities.
Name matches alone never merge credits.

`content_labels` keeps each entry's semicolon-separated genres and GCD story
keywords in order. Resolve keywords by the exact GCD story content type and
entry ID, not by issue, series or title. Only literal spellings are shared.
Retain previous lists on missing identities, incomplete reads or overflow
(128 per list; 2,048 structured credits and 2,048 keyword assignments per
issue). These records do not alter the existing issue-level credit selection,
labels, editor, API responses, comic files or reading order.

### M5 story appearances

On verified single-issue GCD Local refresh, keep each story's character,
team and universe links in `content_appearances`. Use the exact appearance ID
within its story and kind. Preserve distinct occurrences of the same name,
the name-detail and entity IDs, character role, flashback, origin and death
flags, explicit universe links, designations and notes. The source has no
appearance sequence; use stable link ID order, not a reading order.

Keep original free-text character evidence separately in `issue_contents.cast_text`.
Do not turn it into identities. The November 15 GCD export does not supply
story locations. Storage supports explicit location links, not guesses from
issue-level places or synopses. Preserve a saved list on incomplete, malformed
or conflicting identities or overflow (128 links per story and kind; 2,048
per issue and kind). No user-facing story fields, XML or acquisition changes.

### M5 story arc and reprint references

The same verified GCD Local issue read collects explicit story links in three
bounded queries. `content_arc_references` keeps the provider arc ID, name and
disambiguation, not a subscription, chapter number or reading order.
`content_reprints` records where a story came from (origin) and where it was
reprinted (destination), with the GCD relationship ID, related issue ID,
optional related story ID and link notes. Keep literal `reprint_notes` on
the story separate from confirmed links.

Only attach a link when its local endpoint names this exact story and issue.
An issue-only opposite endpoint is valid; never infer which story it means.
Verify any supplied opposite story against its issue. Reject a retargeted
link and preserve saved lists on partial or invalid reads. Limit each story
to 128 arc references and 128 reprints per direction, and each query to 2,048
links per issue. Never create library issues or tracked arcs, alter bookmarks,
edit files or initiate acquisitions from these references.

### M7 utility contract

**Utilities > Library Records > Refresh library metadata** replaces Enrich.
**Missing values only** is the default. **Refresh existing metadata** also
allows updates to unchanged provider-managed fields. Show the current and
proposed values and provider before Apply. Never substitute a lower-priority
source just because a higher-priority one is outside the selected catalogs.
Protect manual edits, locks, deliberate clears and unresolved archive conflicts.
The mode and field groups are part of the signed review, background job,
recheck and resume. Older saved jobs retain their original missing-only scope.
File synchronization, linking, artwork and catalog changes are separate actions.

**Reconcile library metadata > Metadata conflicts** compares managed series
folders and their issues, optionally filtered by series title. The alternative
entry point after Refresh Apply uses the successfully updated records only.
Both use the saved analysis queue. Previewing is read-only; the queue controls
pause, resume and cancellation. Only complete previews allow decisions.

Review Title, Summary, Cover date and Store date by source. Keep library and
explicit XML choices are protected; incoming missing summaries and cover prices
require the shared verified file evidence and retain their original provenance.
Keep protected values, disagreements requiring specialist controls, optional
Summary cleanup and checks on series.json separate. Use the existing publication,
publisher, imprint, language and relationship reviews for their respective
decisions. No archive or sidecar is written, queued or authorized.

**Synchronize library metadata** runs a separate, offline preview. Choose
series.json, managed CBZ files, or both. Start with a title filter, the whole
managed library, the records successfully updated by a Refresh Apply job, or
the issues with saved decisions in one conflict review. Never expand those
handoffs to siblings or parent records. Show current records, review items,
eligible changes and submitted jobs separately.

An operator selects specific rows on the current page (up to ten). A series
row covers its listed folders; a comic row covers ComicInfo.xml and
MetronInfo.xml together. No rows are preselected. A signed selection can
queue work once. Follow the write job in Queue and History; submitting a
selection is not evidence that the files were written. Preview again after
an interruption or a change to the approved evidence.

The single-page Refresh option is a
read-only preview for one explicitly selected series. It inspects the series
and up to 25 of its library issues per page, using only verified links to
enabled Comic Vine Local and GCD Local catalogs in configured field priority.
It checks descriptive fields (including dates, catalog page counts, creator
credits and GCD content ratings), not identity, artwork, lifecycle or catalog
membership.
It never fetches remote data or promotes editor-only comparisons. No job or
write is created by previewing.

**Owned issues only** is optional. The default includes the series and all
its issues. Use the same Owned status as the Series grid, not a filesystem
scan. Show owned and total counts in search. In owned-only mode filter before
paging or queuing, omit the shared series record and never queue an empty run.
One owned issue does not make a multi-issue series a standalone publication.

Bind page confirmation to the selected scope. Recheck ownership before saving:
a changed page requires a new preview; a background run skips a lost target
without adding newly owned issues. Preserve scope on resume and Preview again.
Older jobs with no ownership filter retain their original scope.

**Field groups** defaults to all eligible fields. Choose any combination of
Titles and summaries, Publication details, Genres and keywords, Physical
details, Catalog page count, Creator credits, Appearances, Content rating
and community rating, Story titles, Verified edition details, Verified
edition identifiers and Cover prices. Only the first four groups include
series fields. Require independent printing evidence before accepting edition
fields, identifiers or prices. A verified issue alone is insufficient.

**Appearances** checks Characters, Teams, Locations and Universes independently.
Choose one verified list in priority order, never merge lists. Missing values
only skips existing lists. Both modes respect deliberate clears. Keep provider
provenance, supplied resource IDs where supported, and universe designations.
Metron can supply all four lists, Comic Vine API the first three, and GCD Local
characters, teams and universes from structured story records. Experimental
LOCG uses only cached characters as an appearance fallback. Its universe
labels belong to character cards, not the issue. Offer them for explicit
selection in Edit metadata, never automatic refresh or enrichment. Keep
older unconfirmed LOCG universe values in the library without automatically
copying them to a comic. Comic Vine Local
has no cast lists, and GCD API story text is not a typed roster. Do not guess
roles from free text or request individual character pages.

**Character appearances** builds the searchable index independently of the
editable Characters list. Keep verified issue credits from linked sources
even when a different source supplies that list. Never match by name alone.
Discovery checks one series or the entire library for verified issue and
series links without indexed credits. Saved and cached uses saved story
credits and current Metron, Comic Vine and LOCG issue details. It never
requests live data. Select GCD Local for structured story credits or choose
Metron or Comic Vine to preview additional online issue lookups. Preview is
offline for every choice. Confirming includes all preview pages.

Recheck the selection before queueing, and verify each issue, parent,
designation and source again before indexing. Never fall back from an
approved cache hit to a network request. Stop further requests to a provider
on authentication failure, rate limit or outage. Preserve separate universe
identities and keep preview and supplemental credits out of the main cast.
No profile or artwork downloads, changes to the editable issue list, or
file writes are part of discovery.

**Character profiles** is separate from discovery. Preview one series or
the entire library using verified Metron issue and series links. Count each
Metron character ID once, show how many profiles are cached, and list the
missing profiles with an estimated lookup count. Preview makes no provider
requests. Confirming **Fetch profiles** queues all missing profiles across
the preview pages, not just the visible page.

Recheck the selection and Metron settings on submission. Recheck membership
and the shared profile cache before each lookup and before saving. Use the
same Metron request limits and cache as a manual profile lookup. Stop sending
requests on an access hold or provider outage. Keep completed profiles on
pause or cancellation. Resume a paused run or preview again to see remaining
gaps. Only explicit provider IDs can connect character records. Do not fetch
portraits, change issue appearances, or write comic files or series.json.

With comic synchronization enabled, issue and full series refresh can fill
missing Characters, Teams and Locations in both XML files from the saved
issue lists. Universes and their designations belong only in MetronInfo.xml.
Review conflicting lists instead of merging them or transferring provider
IDs. A series-only edit does not authorize appearance changes.

Changing the selection requires an updated preview before Apply. Keep the
selection through paging, whole-series jobs, pause, resume and Preview again.
Confirmations cover the selected groups even if two selections would suggest
identical values. Older jobs without a group selection still check all fields.

**Local catalog** defaults to both local catalogs in the configured priority
for each field. Choosing Comic Vine Local or GCD Local alone restricts both
lookups and provider-link suggestions to that catalog. Do not fall back to
another catalog if the selected one is disabled, unlinked or unavailable.
Comic Vine Local skips content ratings; a ratings-only run requires GCD Local.
Changing catalogs requires a new preview. Preserve the catalog selection on
Apply, pause, resume and Preview again. Older jobs use both local catalogs.

**Local catalogs + cached API results** is an explicit offline option. Include
unexpired Comic Vine, Metron and GCD API detail responses for the current
configuration revision of enabled, configured providers. Respect the GCD API
feature flag. Require verified native and parent links, matching designations
and configured field priority. A cached unnumbered GCD issue alone cannot
prove a standalone. When Local is unavailable, require both the exact cached
parent and issue to pass the shared standalone checks. Content ratings
require GCD Local or eligible cached GCD API or Metron evidence.

Mark cached sources in the preview and receipt, but save ordinary provider
provenance. Estimates count distinct eligible links, not cache hits. Recheck
on Apply: changed proposals require a fresh page preview or a skipped job
record. By itself, this mode never fetches misses, refreshes the cache, reads
editor comparisons or expands provider-link actions to online sources.

**Online lookup** is an additional opt-in for **Choose issues** with local
catalogs and cached results. Default to Off. Choose one enabled, configured API
for this preview only. Show the maximum number of issue lookups before queuing.
Never opt in through navigation, page previews or whole-series, publisher or
library jobs. Ratings alone are not eligible.

Bind the API and configuration revision to the selected-issue job. Check offline
first. Only look up missing detail responses for verified issue/series pairs
with remaining eligible gaps. Use the normal account limits, cooldowns and
credential checks. Do not search or switch APIs on failure. Read new results
back through the same offline validation and field priorities. Pausing retains
the selection; Apply and Preview again stay offline. Expired or changed
evidence cannot be applied.

**Deferred** separates temporary API timeouts, rate limits and outages from
permanent problems in a selected-issue preview. These records still count in
Needs attention. Never infer eligibility from message text. Authentication,
unverified links, mismatches and missing records are not retryable here.

After the cooldown, the operator can explicitly retry all deferred lookups in
a new preview for that API. The server uses the saved targets across all pages,
original field and ownership filters and unchanged provider revision. Recheck
scope before queuing and verify each record offline again before any API lookup.
Repeated submissions open the same retry. Checking availability never contacts
the provider. No automatic retries or changes to the original review or Apply.

**Review provider links** is separate from the suggested values in both
preview modes. If gaps remain and an issue has no claim for an available
local catalog linked to the series, offer that issue's provider picker. For
a series without a verified local link, offer the series picker instead.
Do not propose a match or expand catalog reads. Open the picker in a new tab
with the requested local source only if it is still available. Linking is
explicit and requires a fresh preview to incorporate its results.

**Apply** saves only the reviewed page, in one library transaction.
The signed confirmation expires after 15 minutes and is specific to the operator,
series, page, mode, groups, catalog, library state and proposed values and sources. Apply reads the local
catalogs again, then rechecks the library under the metadata write lock. If the
selection or proposals changed, nothing is saved; preview again. Preserve existing
credits and ratings, including a classification without a rating label. Save
field provenance without adopting new provider links. Comic files and
`series.json` stay untouched.

**Work estimate** appears in search before starting a whole preview. Count
the records in scope (including series records only when applicable), review
pages of 25 records and distinct issues with verified issue and series links
in the same selected, enabled local catalog. For ratings alone, count only
GCD links. Use library data only, not catalog reads or a queued job. These
counts do not predict which fields will change. After preview, report the
actual number of records with suggestions that Apply will recheck.

**Choose issues** searches one series by issue number or title, using only
library data. Keep selections across searches and pages of 25. Preview 1 to
100 distinct issues in issue order, never the series record. Reject the
whole selection if any issue is missing, belongs to a different series, or
no longer satisfies the ownership filter. Apply uses the reviewed suggestions
only. Preview again uses the original selection, including issues without
suggestions, and rechecks its scope. Never fall back to a whole-series run.

**Publishers** lists library publishers, not imprints or catalog search results.
Group by publisher ID, even for identical names. Preview publisher queues one
run with the current series and issue IDs for that publisher. Include series
without issues only when checking series fields. Owned issues only excludes
all series records. Identify each issue by series and number in the review,
and send provider-link reviews to that specific series or issue.

Recheck publisher membership before a catalog lookup and under the write lock
before saving. Skip moved or deleted records. Apply covers the reviewed
proposals across all pages. Pause and resume preserve the original targets.
Preview again takes a fresh membership snapshot for the same publisher ID,
ownership filter, field groups and catalog. No publisher record is edited.

**Entire library** estimates all series and issues, including series without
a publisher. Linked issues count distinct verified links eligible for the
selected catalogs, not guaranteed changes. Opening the tab never queues work.
Preview library requires an explicit library selection and the ownership,
catalog and field filters. Never treat a missing series, publisher or issue
selection as a request for the entire library.

Use the same fixed series/issue pairs, review pages and per-record checks as
publisher runs. Issue-only fields and Owned issues only exclude series records.
Apply covers the reviewed suggestions across all pages, not new arrivals.
Preview again takes a new snapshot with the same filters. No online lookups,
file changes or automatic runs on upgrade.

**Preview whole series** queues a read-only comparison of a fixed set of issues
and the series. It does not modify library metadata. Review results in pages of
25 records; the whole-series Apply action explicitly covers every page. The
operator's signed confirmation expires in 15 minutes. Reopening the completed
preview renews the confirmation, not the results. A repeated submission opens
the same Apply job. Each record is fetched and checked again; changed records
are skipped, never replaced. Process the series last so that changes to it do
not invalidate the issue previews.

Progress counts records, not fields. Apply commits each library change with
its queue checkpoint. Pause and cancellation take effect between records.
Resume continues unfinished work, including after restart; cancellation keeps
finished changes and requires a fresh preview for further work. Recent runs
are available from the utility and background activity. Whole-series and
larger previews remain offline.

**Refresh runs** pages through the operator's saved jobs, eight at a time,
newest first. Filter by Previews, Rechecks or Apply before paging. Count an
Apply receipt as Apply even if it came from a recheck. Use the saved owner ID
and job configuration, not a username or display name. Show the creation time
using UI preferences, status and record count when known. Browsing history
and reopening results never start a new run or perform provider lookups.

**Run results** summarize saved records across the full background run. Filter
before paginating: Suggestions (Updated after Apply), Review links, Unmatched,
Check match, Needs attention, Deferred, No changes, Failed and Not processed.
A record with a suggestion and a link to review appears in both filters but
only once in All records.
Field totals are separate. No eligible gaps and no additional catalog values
are normal outcomes, not errors. Filters do not query catalogs, create links
or change the original selection. Only All records and Suggestions offer
Apply, always for the entire signed preview after the usual per-record checks.
Preview again retains the original scope, not the display filter.

Record names in the suggested and saved fields tables and the notices list
open the corresponding library issue or series in a new tab. Keep the current
filter and page. For saved runs, check only the visible page's IDs against the
library. A deleted record or an issue no longer in its original series keeps
its historical label without a link. Never match by name or issue number.

**Unmatched** identifies missing links and provider records not found in the
selected sources. **Check match** separates unverified saved links and matches
that could not be confirmed, including conflicting parent or issue numbers.
Show both numbers when known. Review the series first if the parent link is
missing. Open the affected record or an eligible local picker in a new tab;
do not search or change links automatically. A cache miss, credential failure
or timeout alone is not a missing match. These filters use saved preview
outcomes, never the wording of notices from older runs.

**Recheck** opens a separate one-record preview after the operator reviews a
provider link or match. Use only a completed preview's saved item and its
original series, publisher, ownership, catalog and field restrictions. Check
the selected issue or the series record itself, never its siblings. Do not
inherit online lookup permission. Apply requires fresh confirmation and the
same per-record checks; Preview again on this run or its receipt stays on
that record. Back to results returns to the original filter and page. The
original preview remains a snapshot, not a live list of unresolved matches.

On **Review links**, **Unmatched** and **Check match**, operators can also
recheck the 2 to 25 records on the current filtered page together. Bind the
ordered saved items to the operator, job, filter and page. Reject a missing
or ineligible item rather than silently widening or shrinking the page.
Recheck offline, retaining each record's parent and the original restrictions.
Apply covers only the new suggestions. Preview again from that run or its
receipt rechecks the same page selection, even if only one record was updated.

On return, show **Last recheck** and **View recheck** beside each affected
review row. Use the operator's most recently completed single or page recheck
for that exact original item, not an Apply receipt or an unfinished attempt.
Keep the original reason, counts and Apply selection intact. Reading a saved
outcome makes no provider requests and does not imply the match was resolved.

Let the operator select library, publisher, series or issues, optionally owned
only, and field groups. Use configured priority, selected providers, or strictly
local/cached data. Estimate work from local information before starting. Reuse
existing utility progress, bounded batches, cancellation and resume. Revalidate
each write; fill only absent eligible values under verified links. Preserve
locks, intentional clears and zero values. Report filled, skipped, unmatched,
ambiguous, deferred and failed items. Never change catalogs, provider links,
files, acquisition or monitoring. No automatic upgrade-time sweep.

Out of scope for v2.0: bulk replacement, bulk provider matching, multi-variant
ownership or downloads, individual story UI/reading, dedicated entity-management
pages, smart collections and recommendations.
