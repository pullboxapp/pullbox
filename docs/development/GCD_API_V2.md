# GCD API V2

## Current Milestone

Stable v2 shows production GCD API setup by default. Edge and prerelease builds
still require `PULLBOX_METADATA_GCD_API_V2_ENABLED=true`. Explicit `false` on
either build hides the access card and prevents the registry from constructing
a GCD API client, without clearing a saved token. Showing setup does not enable
the source, contact GCD, or transfer credentials from a beta configuration.

## V2.0 Production Connection Checklist

GCD API v2 is in production. The public [production schema](https://www.comics.org/api/v2/schema/)
on 2026-11-28 listed token authentication, series, issues, and Story Arc list/detail.
An authenticated, opt-in production connection is a v2.0 release requirement.
The adapter was checked with anonymous public reads: series search and detail
for Badrock (1995), its two canonical issues (also paged one at a time), and
exact issue 765610. Those anonymous checks are separate from the authenticated
lab qualification recorded under Verification And Manual Test.

- [x] Switch the fixed API base, token exchange and same-origin pagination
  checks together. Require explicit authorization for production credentials;
  don't silently send a saved beta token to the new origin.
- [x] Qualify the saved-token Settings connection test, series search/Add,
  paginated issue retrieval, and series refresh with a real GCD account in
  isolation. Exercise disabled-source, auth and rate-limit behavior separately
  in offline tests rather than deliberately exhausting the real account.
- [x] **v2.0 Story Arc scope:** ship the explicit **Preview with GCD Local**
  fallback. A missing local dump offers setup, not an incomplete reading order.
  Searching the API does not switch the source or add an arc.
  GCD Local's literal `[nn]` is a reading-order entry only: retain its
  source ID, reviewed position and skip choice. Do not seed a series or
  issue for it or auto-link it when a later snapshot supplies a number.
  This exception does not relax issue-number validation for other providers.
- [ ] **After the upstream member endpoint is deployed:** qualify native GCD API
  membership with both a small and a multi-page arc, including Add and refresh.
  This is not a v2.0 release blocker. An arc detail's `stories[].issue` references
  are not a substitute for a verified issue catalog.

For a reviewed **issue link** (not a Story Arc entry), GCD Local normally verifies
the linked series is a completed standalone publication and the selected
`[nn]` ID is its only canonical issue. The library must contain only #1.
This works across formats, including omnibuses, without assigning a number
to GCD or identifying the owned printing. If the series start years differ,
the saved Store date must exactly match a confirmed GCD Local on-sale date
in GCD's publication year. A cover year or a variant date alone cannot qualify.
The same proof applies to GCD API choices, issue refresh and editor comparisons.
If Local is unavailable or lacks the parent, the enabled GCD API can prove
the same edition. The exact parent must be a completed standalone publication
with matching start, end and issue years, one issue and exactly that ID in
the unfiltered active list. The issue must identify the same parent, base
printing and first volume. A filtered issue list alone is insufficient.
A contradictory local record cannot be overruled by the API. A new automatic
link also needs a matching complete Store date and the usual corroboration,
ownership and prior-unlink checks. An already reviewed date exception is
valid only for the same saved printing.

Series refresh uses #1 for comparison only, without changing the cached GCD designation,
attributing the number to GCD or creating an issue from an unnumbered row.
Changing the Store date invalidates an outstanding unnumbered preview.
Link confirmation rechecks the preview against cached evidence without
remote requests. In a combined GCD search, paging stays on the source that
returned the first results. Local-only utilities never initiate API traffic.
For linked arcs, only the same GCD arc ID with complete membership can
substitute for an unavailable local catalog.

With the flag enabled, Metadata settings offers a masked GCD API token field,
explicit enable/disable, token removal, and revision-checked saves. Credentials
use a production-only encrypted system setting saved with the source policy.
Beta builds cannot read it as their provider token. Saving does not make a remote
connection check. The form marks unsaved edits; a successful save updates
the source row from the confirmed policy revision. Choose **Test connection**
under **Metadata sources** to check the saved token. Enabling without a test is
**Not checked yet**, not **Ready**. Disabling keeps the token but disables the
source-list connection check. The credential card's **Test token** works even
when the provider is disabled: it tests the draft (or saved token if blank)
without saving or recording health, and a new or edited token must pass before
the card allows saving.
The optional **Sign in with GCD instead** disclosure exchanges a username and
password once, tests the returned token, and enables the source only after that
check succeeds. You can select **Enable GCD API** before signing in; you
do not need to save the empty token form. A pending token replacement, token
removal, or disable still needs to be saved or undone first. If a sign-in
response is lost, load the saved settings before entering credentials again.
Only the encrypted token is saved, not the username or password.

The source supports series discovery, exact series/issue reads, and canonical
issue catalogs through the existing source-aware preview/Add, linking, and
refresh services. Selection is explicit. A GCD ID is never treated as a
ComicVine or Metron ID, and this source supplies no unproven crosswalks.

## Production Contract

The fixed endpoint is `https://www.comics.org/api/v2/`, authenticated with
`Authorization: Token`. The provider remains disabled until configured and enabled.

- Series discovery currently uses the documented `name` substring filter and
  optional `year_began`, not the proposed ranked/exact search parameter.
- Each query inspects at most 100 candidates in one remote page. Further local
  result pages reuse that response. Broader queries retain the provider total
  and report incomplete results through the existing search outcome notice.
- Issue lists use the documented `variant_of=false` filter. For example,
  Badrock (1995), GCD series 50494, declares two issues but its unfiltered list
  contains five records including three cover variants. Its base catalog is
  issues 765609 and 765610. Cover variants are not separate canonical issues.
- Catalog pages must agree with the exact series ID, have unique issue IDs,
  complete counts, and a valid same-origin continuation. Unsupported or
  inconsistent catalogs stop Add rather than silently constructing membership.
- Issue designations retain letters, dashes and negative numbers. Unknown
  date components are not converted into invented dates. Fractional page counts
  remain unknown rather than rounded into reader page counts.
- Calls have bounded time/body sizes, no automatic retry or redirect following,
  and share account cooldowns. Errors expose typed outcomes, not credentials
  or remote response bodies.
- In Add Series, a GCD API hold does not block matches from other enabled
  sources. A repeated search updates the remaining wait. Once the hold ends,
  searching the API can find the same series added from GCD Local and open its
  existing library page rather than offering a duplicate.

## One-Time Sign-In

The official token endpoint is `POST /api/v2/auth/token/` with JSON
`username` and `password`, returning a `token`. Pullbox sends credentials only
to the fixed production HTTPS endpoint, without following redirects. The browser
clears both fields as soon as the request is submitted and on disclosure close.
The service clears its credential model on success, failure, and cancellation;
neither credentials nor remote response bodies are logged or returned.

The local endpoint requires an interactive operator session and CSRF protection.
Token replacement, token removal and one-time sign-in additionally require
`X-GCD-Credential-Origin: https://www.comics.org` from the production settings
form. This value confirms intent; it never chooses the remote request host.
An open beta settings form must be reloaded before it can submit credentials.
Production forms only submit to `PUT /api/v1/metadata/sources/gcd_api_v2/production`
and `POST /api/v1/metadata/sources/gcd_api_v2/production/sign-in`. An older
server will not recognize these routes; the form never retries a beta route.
Input and response sizes are bounded, errors cannot echo invalid secret inputs,
and exchange/check calls run without a database transaction. Exchange requests
share an endpoint cooldown and do not automatically retry. If sign-in returns a
bounded retry delay, Settings shows how long to wait without echoing the error
body. **Test connection** reports the outcome of that check, not a previous
account error. Its delay is a minimum; the source row shows when Pullbox's
account hold expires if it is longer.

The returned token must pass the existing source connection check before the
revision-checked policy save. Failure preserves the saved token, enabled state,
and source priorities. A concurrent settings edit is not overwritten. Sign-in
cannot silently discard a pending direct-token draft, and a successful save
preserves a pending source-order draft. If the response is lost, **Load saved
GCD API settings** reads back the saved state for both the form and **Test
connection** without repeating the save, sign-in, or connection check. Pending
source-order edits stay separate; resetting them does not undo that status.

## Add Series Thumbnails

Only visible GCD API result cards request artwork. The authenticated Pullbox
route checks the source revision and looks up one non-variant issue belonging
to that series. It uses the signed cover URL server-side without sending the
API token to the image host or following redirects. The client receives a
resized JPEG, never the signed URL. Search thumbnails may be reused for up
to 30 days on disk. Missing artwork leaves a placeholder. Library artwork
uses a separate, verified issue or representative series lookup. Only the
validated image and its local derivative are saved, never a signed ticket.

## Deliberately Incomplete

This milestone does not add conditional refresh,
recent-issue discovery, or automatic identity matching. The authenticated
qualification below covers series search, preview, Add, repeat Add, a multi-page
issue catalog, and series refresh. It does not qualify Story Arc membership.
Production issue detail for Badrock #2 (765610) included a signed cover URL
and two issue-level editing credits. Neither is stored as canonical series
artwork or a complete creator list. Series detail for Invincible (17010) had no cover URL.
No production automatic-writing default, import/recovery policy, reader state,
or file-safety guarantee changes here. Cross-series cover variants are not
implicitly reassigned; inconsistent catalog membership requires review.

## Story Arcs

The adapter supports native arc search, exact detail, and paginated membership
through the shared Story Arc preview, reading-order review, Add, and refresh
workflow. This requires the upstream
[Story Arc member endpoint](https://github.com/GrandComicsDatabase/gcd-django/pull/786)
to be merged and deployed. Until then, an unavailable member endpoint prevents
Add from proceeding; the older detail's `stories` field is never used as a fallback
issue catalog. On November 28, 2026, the production member route for arc 4
returned HTTP 404. Live membership qualification is still required.

In the November 28 public [Civil War detail](https://www.comics.org/api/v2/story-arcs/4/),
24 distinct issue references had only an ID and descriptor, with no parent
series or membership total. The November 15 GCD Local export also returned 24
issues, but only 22 IDs were common to both sets. Knightfall and The Judas
Contract agreed across the two snapshots (two and four issues respectively).
The differing snapshots do not establish which list is more complete. Equal
counts are not proof of equal membership, and the production issues list
documents neither an arc filter nor a batch ID lookup.

When exact arc detail succeeds but the first membership page returns 404,
Add Story Arc offers a separate preview of the same GCD ID from an enabled
local dump, or a link to set up GCD Local in Metadata settings. After validating
the dump, choose **Return to Story Arc preview** to review that same arc using
GCD Local. Saving settings does not open the preview or add the arc. The API
preview never reads the dump automatically. A local preview must pass its own membership
checks and is saved only on explicit Add. Refresh stays on the arc's saved source.
An absent arc, a missing later page, rate limiting, and other failures do not
offer this action.

- Search uses `story-arcs/?name=...&page_size=100&page=...`. Same-named arcs
  remain distinct native GCD identities. Detail notes are escaped, and absent
  artwork stays absent.
- Membership uses `story-arcs/{id}/issues/?page_size=100&page=...` and retains
  exact issue and parent-series IDs. Ordinary members need one request per page,
  rather than one request per issue. Each distinct parent is read by the existing
  catalog workflow, without loading its entire issue catalog.
- GCD's publication sorting is not curated reading order. The preview explains
  this and that story associations may include reprints. Existing reorder and
  skip controls remain authoritative.
- Complete counts, unique identities, same-endpoint continuations, and exact
  parent details are required. Add re-fetches and compares the reviewed snapshot.
  Missing, partial, repeated, changed, or inconsistent evidence stops adoption
  before graph or file writes. Existing catalog limits remain unchanged.
- Variant membership requires explicit `variant_of` evidence. A variant whose
  base belongs to a different series retains its own native identity and parent;
  it is never silently replaced by the base. A same-series cover variant or
  missing base is refused. Only variants whose bases are absent from the page
  need extra exact issue reads, deduplicated within that page and still bounded
  by the existing eight-second operation budget.
- No new flags, migrations, retry loops, concurrency increases, import behavior,
  or file-writing defaults are introduced. Story Arc search uses the same
  explicitly enabled provider as series search.

Offline tests cover the actual upstream wire contract, paginated adoption,
duplicate prevention, preserved skip/order decisions on refresh, stale source
settings, typed failures, and unchanged files after failed revalidation. Browser
tests exercise the shared controls in Light, Dark, and System on desktop/mobile.

## Verification And Manual Test

Offline adapter tests use the observed beta wire fields and exact public GCD
identities. Owning API tests exercise real authentication, encrypted policy
saves, exact preview/Add, repeat safety, and wrong-parent refusal. Browser tests
cover the flag, token lifecycle, concurrent priority drafts, stale revisions,
safe failures, token-only sign-in, cancellation, transaction-free network calls,
mounted pending controls, and expanded Light/Dark/System accessibility. System
coverage checks both OS preferences, reload persistence, and preference changes.
Tests never contact the live GCD API.

The installed-package browser rehearsal uses the real Settings, source search,
thumbnail proxy, Add and refresh routes with synthetic upstream responses.
Fresh and v1.3-upgrade libraries open Badrock #1 and #2 with the same issue IDs
after refresh. The upgrade starts without a default managed destination; retry
does not contact the provider until the operator sets one. Its existing comic
and sidecar retain their bytes and timestamps. No GCD Local dump is mounted.

The fallback browser test starts with a missing API member endpoint, adds the
arc from a disposable GCD dump, and checks for updates against a second dump.
The local preview and membership comparison do not call the API. Saving may
consult an enabled source for descriptive fields, but an unavailable arc
description does not block the local update. The saved order and skipped issue
survive; a new member is appended pending reading-order review before placement.

Separately, on November 28, 2026, the 8585 lab recorded a successful connection
check with its saved production token. A read-only search through the app's
configured GCD API source returned Badrock (1995), series 50494. Its preview
returned exactly issues #1 (765609) and #2 (765610), not extra entries for cover
variants. The lab then ran the application Add command twice against its
dedicated managed test root with search-on-add off. The first created one
unmonitored series and one folder; the second returned the same series. Both
issues retained their GCD IDs and neither was marked owned. The separate 2026
series, its issue and file records, and both original file hashes were
unchanged. This exercised the Add command, not a click in a signed-in browser.

An authenticated read of the Invincible (2003) catalog for GCD series 17010
returned 100 canonical issues on page one and 45 on page two. All 145 issue
IDs were unique, each had the requested parent, and the second page had no
continuation. The series was not added to the lab.

For refresh, an isolated in-memory library started with Badrock (1995) and
only its verified first issue. GCD API v2 was its only enabled source. The
application refresh command retrieved the live catalog, kept the first issue's
local ID, and registered the missing second issue. A repeat refresh kept the
same two local and external issue IDs and added nothing. No comic files were
created; the 8585 library database was opened read-only for this check.

For an explicitly feature-enabled development instance:

1. Open Settings > Metadata, enable GCD API, enter a real token, then choose
   **Test token** and **Save token**.
   Use Test connection after saving; never put the token in chat or diagnostics.
   Alternatively, expand **Sign in with GCD instead** and submit your GCD
   credentials. The fields clear immediately; a successful check enables GCD
   and saves only its token. Save pending direct-token edits before using this
   option. Do not send credentials to anyone assisting with testing.
2. In Add Series, select **GCD API** and search for a specific title/year.
   A broad search may be incomplete; narrow it instead of assuming absence.
3. Preview Badrock (1995), GCD 50494. Confirm the two-issue catalog and intended
   managed library root before Add. If a migrated library has no managed
   default, open **Configure library roots**, set a writable default, then
   return to the open preview and choose **Retry preview**. This does not turn
   GCD Local on or change the files in the old library. Repeat Add must not
   create a duplicate.
4. Confirm the series retains its GCD identity without a fabricated ComicVine
   ID. Existing paired writing still requires its normal identity, reconciliation,
   file ownership, and explicit approval checks.
5. Disable the source and save. The token is preserved until explicitly removed;
   an unsaved token draft must never be sent by Test connection.
