# Pullbox Architecture Overview

**Author:** Adam Hernandez
**Version:** 1.1
**Last Modified:** 2027-01-02

## Purpose

This document gives contributors a practical map of how Pullbox is put
together. It explains the major layers, runtime flows, integration seams, and
current repo layout without trying to restate every rule from the standards
docs.

The goal is orientation. A contributor should be able to open this document,
understand where a change belongs, then jump to the right implementation
standard before editing code.

## Current Baseline Notes

- Pullbox is a self-hosted, server-rendered FastAPI application.
- The app follows a layered monolith design with explicit boundaries between
  routes, services, providers, models, and shared runtime infrastructure.
- Python 3.14 is the primary production container runtime while project
  compatibility starts at Python 3.12.
- SQLite is the only officially supported database for v2.0. PostgreSQL
  remains experimental; keep backend differences in the data layer.
- Runtime database access uses async SQLAlchemy.
- The UI is built with Jinja2, HTMX, Alpine.js, and compiled Tailwind CSS.
- Background work is scheduled in-process through the app scheduler and task
  registry.
- Provider integrations use protocol-shaped boundaries for metadata, indexers,
  and download clients.
- Composition helpers centralize shared wiring for providers, services, and
  event buses.
- Detailed implementation rules live in the focused standards documents listed
  below.

## Table Of Contents

1. [Related Standards](#1-related-standards)
2. [System Shape](#2-system-shape)
3. [Runtime Entry Points](#3-runtime-entry-points)
4. [Project Map](#4-project-map)
5. [Data Model Map](#5-data-model-map)
6. [Provider And Integration Model](#6-provider-and-integration-model)
7. [Search, Download, And Processing Flow](#7-search-download-and-processing-flow)
8. [Import And Library Ingest Flow](#8-import-and-library-ingest-flow)
9. [Background Work And Events](#9-background-work-and-events)
10. [Frontend Architecture](#10-frontend-architecture)
11. [Configuration, Security, And Logging](#11-configuration-security-and-logging)
12. [Required Standards](#12-required-standards)
13. [Current Repo Nuances](#13-current-repo-nuances)
14. [Architecture Audit Checklist](#14-architecture-audit-checklist)

## 1. Related Standards

**Current Pullbox implementation**

This overview owns the project map and the boundaries between subsystems.
Use the following guides for detailed decisions. A delivery plan or historical
test result does not override a current contract. Check implementation claims
against the target checkout, not a preview of a different branch.

| Responsibility | Source of truth |
| --- | --- |
| Engineering | [Code, tests and documentation maintenance](CODE_STANDARDS.md), [database and migrations](DATABASE_STANDARDS.md), [security and authentication](SECURITY_STANDARDS.md), [logging and diagnostics](LOGGING_STANDARDS.md) |
| Delivery | [Branches and review](GIT_WORKFLOW.md), [CI and deployment](INFRASTRUCTURE.md), [development images](DEVELOPMENT_IMAGES.md), [dependency exception history](DEPENDENCY_AUDIT_EXCEPTIONS.md) |
| Presentation | [Design system](DESIGN_SYSTEM.md), [accessibility](ACCESSIBILITY_STANDARDS.md), [wording and actions](UI_COPY_STYLE_STANDARDS.md) |
| External clients | [Public integration API](API_V2.md) for supported operations and permissions, not the browser's internal handlers |
| Metadata | [Data contract](METADATA_DATA_CONTRACT.md) for acceptance, normalization, priority, relationships, projections and the three library utilities; [delivery plan](METADATA_LIBRARY_PLAN.md) for rationale and historical milestones |
| Editing and files | [Series](SERIES_METADATA_EDITOR.md), [Issue](ISSUE_METADATA_EDITOR.md), [series-to-comic synchronization](SERIES_METADATA_PROPAGATION.md) and [Rescan and file continuity](SERIES_RESCAN.md) |
| Provider evidence | [Comic Vine local catalog](LOCAL_CATALOG_V2.md), [GCD Local](GCD_LOCAL.md), [GCD API](GCD_API_V2.md) and [LOCG release cache and provider](LOCG_METADATA_ENRICHMENT.md) |
| Intake and recovery | [Import inspection and batching](IMPORT_PERFORMANCE.md), [review design and test history](IMPORT_REVIEW_REDESIGN.md), [review and recovery](IMPORT_REVIEW_RECOVERY.md), [Metron folder identities](METRON_FOLDER_IMPORT.md) and [direct pack writing](DIRECT_PACK_METADATA_WRITING.md) |

**Required standard**

- Keep this document architectural and navigational.
- Put implementation rules in the focused standards docs.
- Update this document when a new subsystem, cross-cutting runtime seam, or
  major ownership boundary changes.
- Do not duplicate detailed endpoint lists, model fields, or configuration
  tables here unless they are needed to explain the shape of the system.

**Current repo nuances**

- Some older code paths still carry historical naming or compatibility seams.
  The standards docs describe the current preferred behavior.
- This overview is allowed to be less detailed than the code. It should stay
  accurate enough to route contributors to the right files and standards.

## 2. System Shape

**Current Pullbox implementation**

Pullbox is a layered monolith. It runs as one application process, but the code
is split into clear internal layers:

```text
Browser / API client
    |
Presentation layer
    |  FastAPI routes, UI routes, Jinja templates, HTMX fragments, static assets
    |
Application layer
    |  Services, workflow helpers, scoring, matching, import and processing logic
    |
Domain and persistence layer
    |  SQLAlchemy models, Pydantic schemas, domain events, database sessions
    |
Infrastructure layer
    |  Providers, filesystem work, archive readers, HTTP clients, scheduler
```

The monolith is intentional. Pullbox targets self-hosted installs where simple
deployment matters more than distributed-service boundaries. Internal seams are
kept explicit so code can be tested and refactored without splitting the
runtime into multiple services.

**Required standard**

- Keep presentation code thin.
- Put business behavior in services or focused helper modules.
- Keep provider-specific behavior inside provider modules.
- Keep database access behind async SQLAlchemy sessions.
- Keep cross-cutting runtime wiring in composition helpers instead of hiding it
  inside unrelated routes or tasks.

**Current repo nuances**

- Some service modules are intentionally larger because they coordinate complex
  workflows. New behavior should still be placed in the smallest responsible
  module.
- The UI and API often call the same service layer, but they do not always
  expose the same response shape because UI routes may return full pages or
  fragments.

## 3. Runtime Entry Points

**Current Pullbox implementation**

- `src/pullbox/app.py` creates the FastAPI application.
- The app lifespan configures logging, restores runtime settings, registers
  event subscribers, reconciles runtime library paths, starts scheduled work,
  mounts static files, and wires API plus UI routes.
- The [public integration API](API_V2.md) lives under `src/pullbox/api/v2/`.
  The public router supplies the OpenAPI contract and key capabilities.
  Reading operations are registered only when Reading is enabled.
- `src/pullbox/api/v1/` serves internal browser workflows. These routes and
  the UI are excluded from public OpenAPI and do not accept integration keys.
- UI routes live under `src/pullbox/ui/`.
- Background tasks live under `src/pullbox/tasks/`.
- Shared runtime composition lives under `src/pullbox/composition/`.
- The production container starts the app through the Docker entrypoint and
  serves the same FastAPI application.

**Required standard**

- Startup work belongs in the application lifespan or an explicitly called
  bootstrap helper.
- Route modules should not perform heavyweight startup behavior at import time.
- Task modules may register scheduled work at import time through the task
  registry pattern.
- Runtime wiring that is shared by routes and tasks belongs in
  `src/pullbox/composition/`.

**Current repo nuances**

- `src/pullbox/app.py` remains the best first stop when debugging startup,
  middleware, static file mounting, lifecycle, or subscriber wiring.
- Several startup helpers read persisted `SystemConfig` values after the
  database is available, so environment defaults are not the only source of
  runtime behavior.

## 4. Project Map

**Current Pullbox implementation**

```text
src/pullbox/
  app.py                  Application factory and lifespan
  config.py               Settings model and environment-backed defaults
  database.py             Engine, session factory, request dependency
  logging.py              Application logging setup
  startup_messages.py     Startup banner and ready summary

  api/v1/                 Internal browser handlers
  api/v2/                 Public integration routes, contracts and permissions
  composition/            Shared provider, service, and event wiring
  core/                   Cross-cutting runtime utilities
  models/                 SQLAlchemy ORM models
  providers/              Metadata, indexer, and download integrations
  schemas/                Pydantic request and response schemas
  services/               Business workflows and application behavior
  tasks/                  Scheduled and background jobs
  ui/                     Server-rendered routes, templates, JS, CSS
  utilities/              Library utility executors and support code
```

**Required standard**

- Put new ORM entities in `models/`.
- Put request and response validation in `schemas/`.
- Put business behavior in `services/`.
- Put external-system adapters in `providers/`.
- Put route-only HTTP concerns in `api/` or `ui/`.
- Put reusable infrastructure in `core/` only when it crosses multiple
  features.
- Put shared object construction in `composition/` when more than one runtime
  path needs the same wiring.

**Current repo nuances**

- `core/` is intentionally broad, but it is not a dumping ground. A helper
  belongs there only when it is genuinely shared infrastructure.
- Feature-specific helpers can live beside the owning service when that keeps
  behavior easier to trace.

## 5. Data Model Map

**Current Pullbox implementation**

The database model is organized around a comic library and the workflows that
keep it current.

```text
Publisher
  -> Series
       -> Issue
            -> LibraryFile

Creator
  -> IssueCreator
       -> Issue

StoryArc
  -> IssueArc
       -> Issue

LibraryRoot
  -> LibraryFile

IndexerConfig
DownloadClientConfig
SystemConfig
User
APIKey
AuditLog
SearchLog
BlocklistEntry
ImportJob
PendingMatch
MatchingSuggestion
SchedulerTaskStat
HealthCheckResult
```

The highest-traffic domain path is usually:

```text
Series -> Issue -> Search results -> Download -> Post-processing -> LibraryFile
```

**Required standard**

- Follow `docs/development/DATABASE_STANDARDS.md` for all data-layer work.
- Keep relationships explicit and bidirectional when the runtime needs both
  sides.
- Keep enum values backed by typed Python enum classes.
- Keep timestamps timezone-aware through the shared model types.
- Add migrations with model changes.
- Treat database compatibility as part of the feature, especially when behavior
  touches SQLite locking, foreign keys, or bulk updates.

**Current repo nuances**

- Design for SQLite's single writer. No feature may require PostgreSQL.
- Preserve existing PostgreSQL migrations, recovery tools and compatibility
  tests. Passing those checks does not qualify PostgreSQL for production.
- Some tables exist mainly for observability and support workflows, such as
  search logs, audit logs, health results, and scheduler stats.

## 6. Provider And Integration Model

**Current Pullbox implementation**

External integrations are split into provider families:

- Metadata providers under `src/pullbox/providers/metadata/`.
- Indexer providers under `src/pullbox/providers/indexer/`.
- Download client providers under `src/pullbox/providers/download/` and the
  session-oriented AirDC++ adapter under `src/pullbox/providers/airdcpp/`.

The active implementation includes:

- Comic Vine Local/API, Metron, GCD Local/API and opt-in LOCG metadata.
- Pullbox Data public release payloads for What's New and opt-in telemetry.
- Newznab, Torznab, Prowlarr, and Jackett indexers.
- SABnzbd, NZBGet, qBittorrent, Transmission, and Deluge download clients.
- Experimental AirDC++ search, queue reconciliation, and completed-file import.

Provider composition happens through `src/pullbox/composition/providers.py`.
Enabled database configuration is read, secrets are decrypted, clients are
constructed, and provider instances are registered for service use.
AirDC++ uses `src/pullbox/composition/airdcpp.py` because its authenticated REST
session and WebSocket lifecycle are supervised per exact configured client.

The v2 metadata platform has a separate source-aware registry in
`services/metadata_discovery.py`. Its ComicVine local/API adapters share the
ComicVine identity namespace but retain separate priorities, capabilities,
pagination, and typed outcomes. Interactive discovery fans out with bounded
concurrency; automatic discovery cascades and stops only when its caller's
explicit satisfaction predicate succeeds. Search results do not attach identities.

Series Details exposes existing provider links and an operator-only search,
comparison, and confirmation flow. The link preview fetches the exact provider
record outside a database transaction and saves an observation, not ownership.
Confirmation reuses identity review with source-policy, local summary, and
other-provider claim freshness checks. Conflicting provider crosswalks stop the
preview. Confirming a new link can queue a source-specific synchronization.
Replaying the same confirmation does not enqueue it again. Distinguish
confirming a parent from checking individual issue matches, extending an
eligible catalog and projecting changes to files. Each has its own evidence
and safety checks. See [Refresh priority](SERIES_METADATA_EDITOR.md#refresh-priority)
and [automatic synchronization](SERIES_METADATA_PROPAGATION.md#automatic-synchronization).

The following are internal browser routes, not public discovery endpoints.
`/api/v1/metadata/sources` exposes operator-only configuration and connection
checks; `/api/v1/metadata/search` requires authentication. Session writes use
the existing CSRF contract. Database reads end before provider I/O, clients close
after each operation, and one provider failure does not hide other results.
Read-only local catalog work retains at most two owned in-flight operations per
event loop. Cancelled requests can return without abandoning disk cleanup or
creating an unbounded background queue.
The registry also exposes exact series/issue details and bounded issue pages for
ComicVine local/API and Metron. `/api/v1/metadata/series/preview` returns a profile
and the first 100-row issue page with separate outcomes. Subsequent
`/api/v1/metadata/series/issues` requests carry the observed source-policy revision;
configuration changes reject stale results. Both POST endpoints require
authentication and the existing session CSRF protection. Source namespace,
entity identity, issue parent, page completeness and continuation are checked
before returning data. Preview is read-only and is not an adoption proof.

The separate `recent_issues` capability returns at most 100 issues and never
claims complete membership. ComicVine local/API return newest-publication slices;
Metron returns issues modified after an explicit UTC checkpoint. Query totals
and truncation describe only that slice. A truncated modification window needs
a full/bounded reconciliation before advancing its checkpoint. Empty local
results still carry their immutable catalog generation. These reads do not use
the full-page response cache, follow continuation links or attach identities.
The daily issue sweep uses these windows with source-specific checkpoints and
retains the normal continuing/ended-series cadence and full-refresh deadline.

Complete source-aware Add and refresh now persist source-bound catalog
checkpoints with the same atomic library write. The checkpoint retains the
source-policy and verified-identity revisions, exact parent and local generation.
Only proven live catalog reads establish the request-start boundary. Cached
bundles of unknown age and Add of an existing series do not advance progress.
Refresh revalidates captured checkpoints along with metadata and policies, so
an in-flight refresh cannot overwrite newer sync progress. Incremental advancement
preserves the full-sync date and commits with the corresponding issue writes.

`services/metadata_issue_catalog.py` applies either complete membership or an
issue-only batch to the caller's locked, revalidated read set. Full refresh uses
this writer; partial batches do not imply removal, completeness or a new full-sync
timestamp. Both modes preserve issue ownership, local edits, private reading state
and registered artifacts while sharing native identity, crosswalk observation and
canonical-baseline writes. The writer returns exact created issue IDs. Scheduled
refresh uses that receipt, not an ID range that could include another operation's
new issues, when deciding whether to search after commit. Daily synchronization
uses the same writer, overlaps modification cursors by two minutes, and falls back
to full reconciliation for truncated modification windows, changed local catalog
generations, or publication slices that cannot account for known membership.

`services/metadata_series_adoption.py` separates a complete server-side catalog
fetch from transactional adoption. Traversal rejects partial pages, repeated
identities, changed counts and mixed local catalog generations. The writer locks
and rechecks source configuration, uses shared identity attachment and caller-owned
transactions, and preserves existing exact owners rather than treating Add as
Refresh. Native issues require exact parent evidence; foreign issue crosswalks
remain observations until independently verified. Unsupported designations and
conflicting ownership fail without partial library rows. The Add Series API/UI
uses this command with caller-owned transactions, managed-folder rollback and
post-commit events. Source-aware Story Arc search, complete command snapshots,
Add/refresh UI and scheduled membership refresh use the same registry and
existing catalog ownership, placement and reading-order services.

Series, Issues and Story Arcs share the Metadata Sources card and provider
status rows. Edit metadata, Link provider and Refresh metadata have the
same placement. Refresh on an arc reads linked descriptive details in source
order and respects protected fields. Chapter review remains separate. Series and Issues use the same
link dialog: Series searches by title; Issues browse the selected provider's
verified parent series. All issues offer Edit metadata. Managed CBZ issues
offer file review inside that editor; file details and paths
remain in Library File. Arc provider search and chapter preview are read-only
with respect to the library. Confirmation rechecks the
selected catalog and ownership before recording the exact provider link; it
does not adopt a catalog, update chapter membership, reorder, or write files.
Series, Issues and Story Arcs share the metadata editor dialog, field controls,
saved source labels, provider comparisons and discard prompt. For a copied
value the server verifies the displayed choice against the entity, field,
source, value and applicable verified provider IDs, including the issue's
parent. The baseline's `copied_from` is attribution only, not a provider
claim, refresh priority or permission to write files. Issue edits
recheck the saved revision, identities and values and never edit the series.
Settings > Metadata controls series.json and comic synchronization independently.
First account setup in an empty library initializes unset switches; upgrades
preserve existing values and missing settings mean off. With comic sync
enabled, interactive series saves queue changed shared fields for managed
CBZ files. Interactive refresh also checks for existing discrepancies
when the provider returns no changes. Interactive catalog refresh can defer
a number-only collision with a verified library issue when the incoming row
has no crosswalk, no existing provider claim and no owner. That provider row
cannot update fields or attach an identity, and its source checkpoint does
not advance. Contradictory IDs still abort the transaction. Scheduled and
import catalog writes retain their strict policy. The series job inspects all supported
shared fields. It fills missing values and replaces only aligned pre-refresh
values that changed in the library. Agreed edition labels survive a generic
series classification. A differing series.json value outside the old and
refreshed values requires explicit review. Interactive issue refresh checks
the file revision and refreshed fields. Both sync paths can complete a missing
XML pair through the issue-only publication journal when reconciliation is
additive and respects protected fields. One unknown embedded issue ID needs
an existing verified issue ID, a verified parent and a unique exact match in
a complete bounded catalog. Later finalized writes trigger a fresh comparison
before a series exception clears, without rewriting historical job outcomes.
Clean files are not rewritten. Background Activity and Utilities > Queue
show progress. Metadata Sources shows actionable exceptions, not a permanent
file menu.
This policy does not enable import, conversion or acquisition writers.
File writes additionally require an exact XML preview and the original
file job and receipt checks. The shared Issue editor can submit the preview
directly on Save only for the same file revision, with no conflicts or
changes outside the requested fields. This decision uses the full change set
before display limits. The preview key is rechecked on submission and execution.
See [Single-Issue Metadata Editor](ISSUE_METADATA_EDITOR.md).
The operator-only
Story Arc editor saves Title, Description and Publisher to the library only.
Opening compares local and cached details; **Fetch provider values** requests
verified arc details, not chapters. Picking a value changes only the draft.
Existing protected fields start locked. Edits and clears stay open to provider
refresh unless explicitly locked. Undo restores the saved value without
changing its lock. Unlocking leaves the value in place until a later edit or
refresh and cannot authorize a managed folder rename. Saving claims the active arc revision,
rechecks the managed-placement title guard, and never updates provider claims,
chapters or files. This narrow editor does not enable general membership editing.

Story Arc member preview reads allow 150 seconds in the browser: the catalog
can use 120 seconds, and rendering and response delivery need time too.
A stalled read returns control to the user. Retrying from the preview keeps the
current reading order and skip choices. Neither a read nor its timeout adds
an arc or resubmits the Add command.

Normalized remote detail and issue-page reads reuse `metadata_provider_cache`
through `services/metadata_read_cache.py`. Keys bind source, policy revision,
operation, external ID and page; credentials are never cache key material.
Responses are fresh for five minutes (not-found for 15 seconds), with validators
retained for one day. Add and refresh commands always revalidate. Complete series
catalog reads that establish sync checkpoints bypass this cache and its shared
flights; descriptive reads and other consumers retain the existing cache. A not-modified
response requires an exact saved response; outages never become cached success.
The cache is limited to 128 entries of at most 256 KiB each, separate from legacy
ComicVine import entries. It owns short database sessions outside provider I/O,
coalesces at most eight concurrent reads per database, and drains cancelled work.
Availability checks precede cache reads; local catalog reads stay generation-bound
in their existing reader rather than entering this remote-response cache.

`schemas/metadata_snapshot.py` and `services/metadata_assembly.py` define a
versioned descriptive snapshot with per-field source, domain, observation time
and override markers. New source-aware series adoption uses that assembler for
series/issue descriptive fields, after complete-catalog and identity checks.
Snapshots distinguish verified identities from observed crosswalks. Exact-ID or
issue-parent disagreement stops assembly; priority cannot resolve it. Local edits,
including intentional clears, are preserved. Background assembly fills gaps;
explicit refresh can replace tracked provider-managed values under domain priority.

`services/metadata_refresh_snapshot.py` supplies the bounded read phase for
series, issue and Story Arc descriptive refresh. It requests only known exact
identities, revalidates cached responses, cascades by requested domain, stops
unnecessary lower-priority reads and retains typed partial outcomes. It does not
write metadata, attach identities or change catalog membership. The caller must
revalidate ownership and all captured source-policy revisions before applying it.
`services/metadata_baselines.py` persists versioned canonical snapshots in separate
series, issue and Story Arc tables with real cascading foreign keys. Writes are
bounded batches, use caller-owned transactions, recheck verified ownership and
require the expected baseline revision. They acquire the same parent-first locks
as identity writers; the baseline never establishes identity ownership itself.
Corrupt or incompatible snapshots fail explicitly rather than silently removing
override protection. No legacy backfill invents provenance for existing values.

Source-aware Add Series saves series/issue baselines in its catalog transaction,
including final lifecycle/format inference. Derived values have a distinct origin,
not provider attribution or user-override markers. Explicit refresh may replace
those values; background enrichment still fills gaps only. Existing-owner Add
does not replace its baseline or local edits. Manual and scheduled Series refresh
use the revision-checked canonical/catalog writer. Source-bound Story Arc Add also
persists arc provenance and baselines for newly seeded parents/issues in its
existing atomic graph transaction. Reused members retain their metadata and history.
Arc refresh reads current descriptive values under the claimed arc revision,
preserves edits and intentional clears, and saves the new baseline atomically with
membership changes. Scheduled enrichment fills gaps; explicit refresh may replace
provider-managed values. Managed placements keep the arc name fixed without
blocking other safe changes; the baseline records that restriction separately
from user overrides. Existing order, skipped and removed members, partial parent
catalogs and pending-placement review remain unchanged. Legacy snapshots without
normalized source evidence are not silently assigned canonical provenance.
Source-bound manual and scheduled Arc refresh use the shared descriptive cascade
over verified attached identities. Fresh catalog evidence is reused without a
second read of that transport; higher-priority sources can supply descriptive
fields without taking over membership. The read set captures values, baseline,
identity revisions/history, arc state, placement restrictions and source policies.
Provider I/O runs after releasing the reader. Policy-first/arc locks and read-set
revalidation precede the atomic catalog write; concurrent changes reject the whole
refresh. Partial source outcomes are retained as bounded diagnostics. Legacy Arc
browser URLs now delegate to the same source-bound search, preview, Add and refresh
commands. Pre-upgrade forms without a source revision must be previewed again;
existing ComicVine arcs retain their identity and reviewed membership. New Add
adopts the selected source, while refresh uses the descriptive cascade. Provider
cleanup failure cannot supply a successful read for a write; primary cancellation
and rate-limit outcomes remain intact.

Normalized issue reads and canonical snapshots retain bounded descriptive creator
credits. Credit lists follow core-domain authority as a whole; lower-priority
lists do not merge over an existing list. User edits and intentional clears remain
overrides. Source-aware Add, issue catalog writes and newly seeded Story Arc
members persist credits through the existing Creator/IssueCreator relations in
the same transaction as their baseline. Refresh captures current relations in its
read set before provider I/O and rejects in-flight changes. Reads/writes batch at
200 issues; descriptive names never establish a foreign creator identity. No
additional provider detail calls or archive writes are introduced. Remaining
rich metadata/membership fields, legacy consumers and coordinated XML/sidecar
writers are pending.
This does not complete the full metadata feature.

The bounded MetronInfo reader preserves descriptive fields, creator/role resources,
localized aliases and schema-specific resource IDs alongside exact issue/series
evidence. Resource IDs remain opaque document data, not foreign identity claims.
Missing credits differ from an explicit empty list; malformed or over-limit
credits cannot produce a partial list. Unsupported elements and attributes still
raise preservation diagnostics. The paired archive probe reads both XML documents
in one open pass without changing reference files. This is read support, not
offline XSD validation or permission to rewrite either document; coordinated
canonical output remains pending.

`services/archive_metadata_reconciliation.py` compares both embedded documents
into canonical-shaped series/issue values without I/O or persistence. It retains
each document and its raw payload, exposes descriptive disagreements separately
from exact-ID conflicts, and leaves disputed shared fields unset. Missing and
explicitly empty credits remain distinct. Partial ComicInfo publication dates
never become invented dates or series start years. Scoped ComicVine markers and
validated resource URLs yield unverified evidence, not attachments or crosswalks.
Both XML paths share the same bounded envelope; duplicate fields and archive
probe diagnostics remain reviewable. The shared canonical assembler accepts this
comparison only for an independently resolved file/target and parent binding;
it does not perform that matching. Adopted fields retain bounded document-name
provenance, never fabricated API attribution. Local values and explicit empty
credits survive later provider refreshes; user edits/clears remain authoritative.
Unchanged XML that agrees with an existing provider-managed baseline retains its
normal explicit-refresh authority; external XML edits instead require review.
Exact target/parent conflicts and differing issue designations abort assembly.
Descriptive disagreements and unsupported XML remain durable review/preservation
diagnostics rather than becoming provider-filled gaps. Previously observed IDs
survive refreshes without acquiring verified ownership. Existing baseline storage
retains this additive provenance with the same revision/transaction checks.
This comparison and adoption are not write authorization: production file-binding
integration and coordinated atomic writers remain required before the existing
import/writer consumers switch to them.

`core/metroninfo_schema.py` provides the offline output-schema gate. It validates
a bounded, defused document with the bundled, pinned MetronInfo 1.1 XSD through
`XMLSchema11`, including its primary-ID/URL assertions. Schema location hints
cannot trigger network or filesystem access. Validation errors expose fixed
codes, not XML payloads. The schema, MIT license and provenance ship in the
Python package. This gate checks representation, not identity or write authority;
archive integration and ownership authorization are still required.

`services/archive_metadata_rendering.py` renders both XML documents together from
independently bound canonical series/issue snapshots. It preserves supported
schema-specific metadata and refuses unassembled local changes, conflicting exact
IDs, unverified identity promotion, ambiguous primary sources, and resource-ID
reinterpretation. Explicit edits may replace descriptive values; provider refresh
requires an unchanged managed baseline. Shared credit comparisons project only
ComicInfo-supported roles while retaining richer Metron roles. Partial dates are
not expanded into invented days. Existing arc names/order are coordinated without
creating provider identities or canonical membership. Unknown extensions and
unrepresentable values stop for review instead of disappearing. Output passes the
offline XSD and a shared-value cross-check before either document is returned.
This pure renderer makes no provider/database calls or archive-file mutations;
the offline validator loads only its bundled schema resource. Production
archive rewrite/conversion integration, canonical rich-field/membership expansion,
production consumer migration and managed-root authorization remain required;
legacy writers have not switched to this boundary yet.

`services/archive_metadata_writing.py` provides the coordinated CBZ publication
primitive for independently authorized callers. It reads both XML members from
one source archive session, renders the pair, streams approved entries into one
same-directory temporary archive, verifies its manifest and payload CRCs, and
publishes without overwriting an existing destination. Explicit same-path
refresh uses atomic replacement after closing the source handle. Source/staging
identity checks reject detected changes; invoking workflows still own per-file
serialization, binding, managed-root authorization, rollback journals and
interruptible process cleanup. Cooperative cancellation is checked through
streaming, verification and immediately before publication, never after a
successful commit point. Reference-only/keep-in-place callers are not authorized
by this primitive. `core/metadata_archive_source.py` also accepts RAR, 7z and TAR
sources without an intermediate CBZ. RAR/TAR members are streamed; solid 7z is
decompressed once into bounded, private numbered spools under the owner's staging
directory, never archive-supplied filesystem paths. Special/encrypted/split
members and unsafe or oversized payloads fail closed. Cancellation checks cover
extraction, copying and verification. PDF input uses bounded, private page spools
under the same owner workspace. Poppler inspects the page count, encryption and
dimensions before rendering, then renders one page at a time at the requested
quality without silently downscaling. Output bytes, page pixels and helper
deadlines are bounded; cancellation kills/reaps the helper before cleanup.
Both XML documents are still written during the single CBZ construction.
Production conversion callers have not yet switched their metadata content
policy to this paired boundary.

`utilities/executors/archive_metadata_staging.py` hands paired CBZ work to the
interruptible archive worker without giving it a final library destination.
Canonical snapshots use a bounded private request file, not process arguments.
The worker produces one verified private archive; its fingerprint and the
original source fingerprint must still agree when the parent hands it off.
The async context removes its own workspace on failure, cancellation or exit,
without following a replaced workspace or deleting an artifact published out
of it. The owner must recheck current binding/ownership/policy, journal intent,
and revalidate the supplied fingerprints before publication. This context is
not a durable journal, permission to mutate reference files or a filesystem lock.
The shared supervisor reaps workers after task cancellation, including during
spawn and repeated cancellation, and shields pipe draining during kill escalation.
Paired workers on POSIX run in isolated process groups, unwind helper cleanup on
SIGTERM, and terminate remaining helpers after cancellation or abnormal exit.
Legacy operations still publish inside their workers; they have not migrated to
the staged owner-publication contract. Production binding, journal recovery and
consumer migration remain required.

`services/archive_metadata_binding.py` captures one registered managed CBZ's
issue/parent, verified identities and revisions, current values/credits, canonical
baselines, source policies and root policy. It reuses the series refresh mapper
with a bounded exact issue selection rather than loading the whole catalog.
Legacy ComicVine columns must agree with active ownership; stale or conflicted
claims do not disappear from the check. Local XML is assembled only after this
independent binding and cannot acquire identity ownership. Database reads do not
commit or flush pending caller edits. Filesystem probes run separately, off the
event loop, and capture a writable regular file plus its directory identities
inside the recorded root. Final revalidation checks both database state and
canonical-path reference ownership; the owner separately rechecks filesystem
evidence immediately before publication. These read sets are not locks or a
durable journal. Production migration still requires a serialized recoverable
publication boundary, output baseline persistence and crash reconciliation.

`services/archive_metadata_publication.py` now retains bounded publication intent
before replacement. Independent file/path reservations do not expire, and deleting
a library row does not erase recovery evidence. Preparation validates the staged
XML against its canonical snapshots and hashes source/output outside DB sessions.
Publication rechecks binding under policy/parent/issue/root/file locks and holds
the journal lock through the short offloaded stat/rename/directory-sync boundary.
Cancellation joins file work before releasing the lock. Recovery hashes outside
the transaction, then rechecks file evidence and journal revision under that same
lock. It recognizes the verified staged inode/content after a rename/DB-commit
failure, abandons only a proven untouched original, and retains unknown outcomes
for review. Recovery never republishes or deletes a file. The published state is
filesystem evidence only, not completed canonical DB adoption; its reservation
stays active. Production callers remain unchanged pending finalization, rollback,
shared mutation coordination and restart orchestration. Existing legacy writers
and external filesystem programs are not fenced by this new journal.

`services/archive_metadata_finalization.py` completes a proven publication in a
caller-owned transaction. It revalidates identity, policy, user values, baseline
revisions and output evidence before applying one canonical snapshot to entity
values, credits, baselines and file state. The shared descriptive projection is
also used by catalog refresh; finalization never fabricates a catalog refresh or
changes import naming/source evidence. Completed receipts release reservations,
survive file deletion and replay without changing later edits. Failure or
cancellation retains recoverable publication state. Known writer format labels
normalize through a shared reversible mapping when read back; unknown formats and
real disagreements remain intact. File timestamps retain the same stat conversion
used by registration. ComicInfo Count participates in bounded canonical issue-count
comparison, including zero when MetronInfo omits it; malformed, repeated and
disagreeing counts remain reviewable rather than silently falling back.
Import-owner binding now connects publication/finalization to the exact pending
import and placement action. Finalization acknowledges that owner and records a
successor reference without replacing original ownership evidence. Import rollback
accepts only a finalized, action-bound successor whose registered owner and actual
bytes still match. Active publications and later reassignment remain protected.
Startup/enrichment and rollback orchestration now recover retained import-owned
publications before using the legacy writer or removing artifacts. Stopped owners
receive a separate settled receipt and file accounting, not a stale canonical
update; unresolved reservations block legacy enrichment. Recovery never repeats
a filesystem replacement. Shared mutation coordination across other writers,
paired enrichment-worker activation and no-op archive-write avoidance remain required.

Short Library browser and series-folder renames now share a database admission
mutex with new publication intent. They reject retained source/stage reservations,
including folder descendants and orphaned file records, instead of relying only
on a reference-file preflight. Library browser rename cancellation joins workers
and commits before releasing coordination; compensation is identity-checked and
never overwrites another destination. Folder path updates treat `%` and `_` as
literal filename characters. Conversion, deletion, bulk utility writers and
other mutation routes have not yet joined this contract. This does not authorize
paired-writer activation or claim crash recovery for arbitrary legacy renames.

Library browser conversion now prepares output and an independent original backup
in private, interruptible workers, records durable intent, publishes exclusively,
and updates the existing registration before deleting the original. Recovery runs
before startup file writers and never guesses ownership from a filename or removes
unproven output after an ambiguous commit. Same-root and cross-filesystem trash use
the same staged protocol. This retains the existing conversion content behavior;
the paired renderer is not activated by this lifecycle change. Bulk conversion,
deletion and other writers still need to join coordination before paired background
metadata writing can be enabled.

`library_removal.py` adds durable reservation and same-filesystem private staging
for deletion owners. Startup restores uncommitted staging before conversion
recovery. `library_removal_cleanup.py` finishes explicitly authorized, committed
detachment without holding the database writer across copying, hashing or recursive
cleanup. Retained receipts and an OS file lock fence overlapping cleanup workers;
trash publication never overwrites an existing destination. Same-filesystem trash
renames rather than copying large collections. Cancellation leaves owned partial
copies/deletions retryable, and cleanup never follows the old public source path.
The browser, series and bulk deletion commands still need to adopt this lifecycle;
the primitives alone do not enable paired production writers or change public
deletion semantics. Non-POSIX removal locking remains open.

`library_trash_cleanup.py` owns startup retention and interactive trash cleanup.
It checks retained publication/conversion/removal reservations under shared
admission before each short unlink, keeps private preparation directories, and
refuses registered files or library roots inside trash. Directory traversal runs
off-thread in bounded pages without a database transaction. Completed removal
receipts protect a newly trashed tree for its full retention window even when
child files have old modification times. The settings surface reports retained
entries instead of claiming that protected trash was emptied. Public deletion
owner integration remains separate work.

`library_removal_workspaces.py` prunes only proven empty workspaces after a
committed completion or restored abandonment. It keeps original journal receipts,
checks directory identity through non-following descriptors and refuses live
cleanup locks, unknown contents or replaced directories. Startup retries terminal
workspace cleanup in bounded pages, but never resumes payload deletion. An indexed
completion marker prevents repeated filesystem inspection of cleaned workspaces.
Cancellation joins the short worker before releasing mutation admission. No public
series/browser/bulk deletion behavior is activated by this housekeeping boundary.

The existing import/cache consumers have not yet migrated to this registry.
Metron has token settings, bounded transport and
series/issue/arc adapter operations. GCD Local validates and reads an official
SQLite dump in query-only mode for bounded series/issue discovery and refresh.
If only the filesystem device number changes, readers share a fresh validation
of the mounted dump and require the saved SHA-256. The measured digest is
cached in memory for that path and exact file signature. Verification never
rotates the saved catalog, changes its revision or starts under a settings write lock.
GCD API v2 execution remains disabled by the release feature flag. Capability
lists describe implemented adapter operations, not planned features.

`series_sidecar.py` exposes an explicit Series Details preview/write boundary for
`series.json`. It assembles the saved canonical series snapshot without provider
calls or issue-catalog reads, retains verified links and provenance, and preserves
safe existing Mylar/custom JSON fields. Approval binds metadata, root policy,
folder ownership, and existing file evidence. Reference-only, shared, ambiguous,
linked, and read-only locations remain untouched. Split series receive equivalent
compiled metadata only in their individually eligible managed folders. Staging
runs off-thread outside write admission; short atomic publication revalidates
metadata, folder evidence, active imports, and existing publication/removal guards.
Cancellation drains the current short item and its cleanup before stopping. This
does not activate automatic import writers, rewrite archives, or change deletion.

**Required standard**

- Keep provider quirks inside provider modules.
- Keep secret decryption at composition or clearly owned boundary points.
- Keep provider interfaces async.
- Give provider calls explicit timeout behavior.
- Return normalized provider data to services instead of leaking raw external
  payloads upward.
- Log provider failures with useful context and without secrets.

**Current repo nuances**

- Prowlarr-synced Torznab indexers are aggregated through a single Prowlarr
  search path. Persisted indexer IDs resolve to that aggregate for acquisition,
  without duplicating searches or adding manager-owned per-indexer health checks.
- Prowlarr-synced Newznab indexers are kept as individual Newznab proxy
  endpoints because the direct proxy behavior can produce better category and
  result fidelity.
- Jackett is configured through the same test-and-sync workflow as Prowlarr,
  but each configured tracker is registered as an independent Torznab source.
  Jackett owns downstream challenge resolution; Pullbox preserves local source
  policy and retires missing manager rows instead of deleting their history.
- Download clients may be cached across task cycles when config values have not
  changed.
- HTTP torrent metadata is fetched and validated inside Pullbox, then uploaded
  to the selected qBittorrent, Transmission, or Deluge client. This is independent
  of browser-resolver opt-in and applies to manual grabs, automatic acquisition,
  intervention approval, and retries. Magnets remain URL submissions. Descriptor
  fetching is bounded by the configured indexer origin, redirect count, timeout,
  response size, and shared bencode validation. A failed fetch never falls back
  to forwarding the private indexer URL to a remote client. Legacy HTTP downloads
  without an available originating indexer require a new search.
- Pullbox Data is not a general metadata proxy. Installed clients default to
  the public `https://api.pullbox.app` release API, while deployments may use
  `PULLBOX_DATA_API_BASE_URL` for an intentional private-network override.

## 7. Search, Download, And Processing Flow

**Current Pullbox implementation**

Search and acquisition are coordinated through several focused service modules:

- `search_service.py` is the main search orchestration facade.
- `search_targets.py` builds search targets from series and issue data.
- `search_query_helpers.py` builds query variants.
- `search_indexers.py` calls configured indexers.
- `release_parser.py` and matching helpers parse release titles.
- `release_validator.py` rejects mismatches and unsafe candidates.
- Date confidence is separate from query identity. Serial queries retain the
  series start year, but indexer, direct, and Direct Connect results share
  `release_year_matching.py`: known issue cover/store years use the configured
  year tolerance; explicitly labeled volume years must match series identity.
  Only undated regular issues from a continuing series can use the inclusive
  start-year-to-current-year fallback, capped at medium confidence. This uses
  existing catalog data without extra metadata requests and never overrides
  series, issue-number, or issue-type mismatches. Search diagnostics record the
  date-evidence basis. Bare four-digit issues require a known series prefix so
  numeric titles such as `Marvel 1602` remain intact.
- `search_scoring.py` and `search_evaluation.py` rank acceptable releases.
  Within each eligibility and evidence tier, Search Priority orders the
  Usenet, torrent, direct and AirDC++ sources. The quality score includes the
  individual indexer or direct-provider priority; lower numeric priority is
  preferred.
- `download_service.py` sends selected releases to a configured download
  client.
- `wanted_search_sweep.py` persists the complete fair-order target snapshot for
  bounded Search Wanted continuation.
- `search_source_selection.py` applies the existing deterministic scorer to
  indexer and direct-provider candidates, including fallback order.
- `direct_provider_quota.py` owns provider-generic capacity observations and
  the automatic-download reserve policy.
- Post-download and library services process completed files into the library.

The normal happy path looks like this:

```text
Wanted issue or manual search
  -> Build search target
  -> Build query variants
  -> Search enabled indexers
  -> Parse release titles
  -> Validate against series, issue, year, and type
  -> Rank eligible results before review suggestions, then apply source preferences
  -> Grab the selected result, falling through on an expected queue failure
  -> Monitor download
  -> Process completed files
  -> Match or intervene
  -> Move into library
```

**Required standard**

- Preserve explainability when changing search behavior.
- Add characterization tests before changing matching, rejection, or scoring
  behavior.
- Keep manual and automated search on shared parsing, validation, and scoring
  primitives so behavior does not drift.
- Apply source and provider priority consistently in manual-result presentation,
  automated winner selection, and acquisition fallback.
- Make mode-specific search differences explicit, covered, and visible in
  rejected-result explanations.
- Prefer targeted query and scoring changes over broad matching looseness.
- Keep rejected-result visibility useful for support and troubleshooting.

**Current repo nuances**

- Search behavior is intentionally split into smaller modules so parsing,
  validation, scoring, indexing, and orchestration can be tested separately.
- With Two-Pass Search enabled, Fast stops only when a result clears both the
  minimum score and the publication's automatic download rules. Deep retains
  earlier results and reuses the direct lookup. Manual results and automatic
  fallback order put eligible candidates ahead of review suggestions without
  relaxing the checks at acquisition time.
- Publication matching uses the verified classification and the configured
  confidence threshold. A stricter custom rule for the original tracking type
  still applies. Generic indexer fallback matches require review, not every
  deep search result or an independent direct or AirDC++ match.
- Scoring prefers the series language by default, falling back to the global
  preference when disabled or unknown. Preferred size bounds affect ranking,
  not archive safety. An indexer's reported file count can apply the pack
  penalty, but never establishes coverage or the number of issues.
- Saved ignored phrases override the defaults, including an intentionally
  empty list. Changing the default list does not rewrite existing settings.
- Manual search may fan out more broadly than automated wanted search.
- Single-issue automatic search and scheduled search both attach opted-in
  AirDC++ candidates before shared source ranking. The handoff rechecks the exact
  client's enabled/search/automatic flags and readiness. High-confidence results
  use the durable AirDC++ acquisition service; lower-confidence routes are stored
  encrypted in intervention and can be approved after a restart. Active issue
  downloads suppress another queue mutation, and ambiguous responses remain owned
  by reconciliation instead of falling through to a second source.
- Search history counts validation rejections independently of acquisition.
  Exhausted source handoffs report `source_unavailable`, not `no_results`, with
  safe provider notices. SABnzbd NZB retrieval has a 60-second read timeout and
  90-second total deadline; ordinary client API calls retain their 10-second timeout.
- Automatic search, manual grabs, retries and Intervention approvals reserve the
  issue on the download row before submitting to a torrent or NZB client. An
  approval also links the pending review to that attempt in the same commit.
  Recovery validates both records and can still read older review-only
  evidence. A missing acknowledgment never counts
  as a grab or authorizes another source, retry or resubmission. Only a known
  pre-submit failure or explicit refusal allows normal search fallback.
  While a submission is in flight the reservation cannot be cleared. A client
  timeout opens recovery immediately; an interrupted process leaves a two-minute
  grace period from the start of the attempt before recovery becomes available.
  For 30 minutes from the attempt the recovery cycle checks the original client's
  queue and, for NZB clients, recent history. Only one matching torrent info hash
  or per-submission NZB reference can reconnect automatically. Duplicate evidence,
  unverified titles and expired checks stay on hold for Review matches in Downloads.
  Downloads and Background Activity distinguish in-flight submissions, automatic
  checks, manual review and expired checks. The last check time records an actual
  attempt, not a page view or expiry. Only a safe explanation is projected;
  client URLs, hashes, request references and raw errors stay out of activity.
  Reconnecting rechecks ownership (including the exact file for replacements),
  any pending review and client identity, resumes monitoring
  of the existing transfer and never schedules a resubmission. Clearing a hold
  only releases the local reservation; it does not remove anything in the client.
  Intervention and Background Activity link directly to the affected queue row
  without polling the client or changing the hold. After a transfer leaves
  the queue, its link displays the saved outcome while the record exists.
  Automatic reconnections, manual reconnections and local hold clears append a
  UTC timestamp, action and evidence category to the download in the same
  transaction. This history follows the download through post-processing and is
  removed with it. Ordinary acknowledgments and polling are not recovery events.
- Scheduled searches and search-on-add open two calendar days before the
  Store date in the application timezone. If the Store date is missing, use
  the cover date; an issue with neither date remains eligible. Explicit issue,
  series, Story Arc and manually started Search Wanted searches bypass the date
  restriction. Bulk searches still exclude explicit skips, existing library
  files, active downloads, downloads awaiting import and pending matches.
- Search Wanted snapshots every eligible Wanted issue, processes at most 100
  per batch, and resumes the same restart-safe sweep hourly until complete.
  Never-searched issues run first, followed by least-recently searched issues;
  each batch rechecks eligibility using the original sweep's trigger type.
- Direct-source quota, authentication, stale-candidate, and temporary-source
  failures do not create intervention rows. Automatic routing continues through
  the remaining candidates already accepted by the unchanged matcher. Semantic
  uncertainty and actionable resolver/host configuration still use
  intervention.
- An expected indexer queue failure also advances to the next accepted
  candidate. Database errors and unexpected programming failures still surface
  instead of being mistaken for a source failure.
- Quota-capable providers default to five reserved manual downloads. Automatic
  search stops at the configured reserve; manual grabs may consume it. Only the
  latest provider-generic capacity observation is stored, never account download
  history.
- Blocklist behavior is part of the search trust model. A blocked release
  should not keep reappearing as a normal candidate.

## 8. Import And Library Ingest Flow

**Current Pullbox implementation**

Import is a review-first workflow. The import job owns durable progress,
review state, user decisions, and final execution. The broad path is:

```text
Step 1 source selection
  -> Step 2 scan, inspect archives, parse source metadata, and match files
  -> Step 3 Reconcile for Import
  -> Step 4 place, convert, rename, and write ComicInfo.xml
  -> Step 5 results, retryable failures, and deferred unresolved work
```

Step 3 is the active decision point:

- Needs Series Match rows do not yet have a usable ComicVine series.
- Needs Issue Match rows know the series, but one or more files still need an
  issue assignment, skip decision, safety exception, or provisional issue.
- Conflict rows present competing series or file candidates for explicit user
  choice.
- Matched and In Library rows can be selected only by the user; state changes
  must not silently auto-select files for import.

Mylar Step 1 analyzes stored locations before creating a job. Missing folders
inside a visible root are distinct from unmapped prefixes, unreadable paths,
ambiguous roots, and unsafe paths. The preview exposes series identity, stored
and attempted paths, the reason, and a suggested action for every exception.
Its searchable 25-row pages and full JSON export read a saved report instead of
rescanning the filesystem. The most recent report is included in diagnostic
packages even when preflight prevented job creation.

If some locations are accessible and the only exceptions are missing or
unmapped sources, the user can explicitly acknowledge continuing with available
sources. The acknowledgement is bound to the reviewed exception set and is
revalidated at job creation. Unavailable Mylar records remain review exceptions;
they are not silently dropped or treated as owned files. Permission failures,
unsafe paths, ambiguous roots, unavailable configured roots, and truncated
previews still block starting. Preflight never modifies the Mylar database or
creates, renames, or changes permissions on source folders.

Both Mylar and folder imports use the same sidecar parser and comic-content
review policy. Mylar's nested `series.json` metadata and explicit `cvinfo`
ComicVine volume URLs are authoritative local evidence; an unqualified
`series_id` is not. Conflicting explicit identities remain review exceptions.
Archive member inventories, not declared ComicInfo page counts or minimum file
sizes, identify metadata-only and possible cover-only CBZ/CBR/CB7/CBT files.
No-page archives cannot be imported; single-page archives require individual
approval without disabling resource or dangerous-file checks. PDF and EPUB do
not use this image-member heuristic. These checks neither extract page payloads
nor fetch provider metadata.

Affected saved reviews can be rechecked with the offline, dry-run-first
maintenance procedure in [Import Review Recovery](IMPORT_REVIEW_RECOVERY.md).
It does not silently repair existing reviews during an upgrade.

Step 4 is the only place files move into the library. It may reuse Step 2/3
matched summaries, create targeted series and issue rows first, and then mark
the issue catalog as hydrating while full ComicVine issue metadata is fetched
in the background. This keeps imports responsive without pretending the catalog
is complete before hydration finishes.

Completed reference-only imports support two bounded follow-up paths. Exact
ComicInfo or trusted sidecar identity can repair a misplaced file's logical
series and issue ownership without changing its source path. After those
corrections, the operator may create a separate managed-copy import from the
completed results screen. That job reuses the reviewed issue identity, applies
the destination root's current naming, conversion, and ComicInfo policy, and
replaces each old referenced registration only after its managed copy is
published. Its signed preview covers the exact source lineage and non-overlapping
target root. Rollback restores the original reference and removes only a
verified unchanged managed artifact; it never deletes or renames the Mylar
source.

**Required standard**

- Preserve matching quality before optimizing import speed.
- Treat Step 3 decisions as the authoritative import-review state.
- Keep global Unmatched as deferred post-import work, not the normal path for
  active Step 3 reconciliation.
- Do not move, convert, rename, or write ComicInfo.xml before Step 4.
- Keep safety exceptions explicit and narrow, especially archive size and
  decompression-bomb overrides.
- Keep provisional issue creation tied to an already-selected series and a
  user decision.
- Keep partial and hydrating catalog states visible in the UI until background
  hydration succeeds or fails.

**Current repo nuances**

- Targeted-first metadata is a performance optimization, not a semantic
  shortcut. Trusted direct ComicVine volume IDs may avoid search, but uncertain
  metadata still goes through normal matching and review.
- Import progress uses durable snapshots for recovery and live events for
  current-item detail. Refresh, reconnect, pause, resume, and restart behavior
  depend on that split.
- ComicInfo.xml writing merges existing XML but Pullbox-authoritative fields
  are refreshed from the matched series and issue data.
- Import and post-processing may share lower-level file placement utilities,
  but their history rows and failure outcomes remain product-distinct.

## 9. Background Work And Events

**Current Pullbox implementation**

Background jobs live under `src/pullbox/tasks/` and are registered through the
task registry. The scheduler runs recurring jobs for search, downloads,
metadata refresh, health checks, imports, backups, dashboard refresh, blocklist
cleanup, and related operational work.

The header shows recent completions for 15 seconds from the transition to a
terminal state, not from the last client callback. Repeated reports update the
operation without restarting that window. A real retry that returns to active
work gets a new window when it finishes. Failures that need attention remain
visible until dismissed; dismissing a notification does not change the download.

Exclusive scheduled maintenance reserves admission in memory, outside database
stats writes. It waits at most five seconds for other tasks, then releases its
reservation and schedules a retry after 60 seconds if work is still active.
Cancellation also releases the reservation.

Nightly issue and metadata sweeps checkpoint their last completed series and
initial upper bound in `SystemConfig`. Each batch handles at most 25 series and
checks a two-minute budget between series; an individual series has a separate
15-minute timeout. Pending batches resume through hidden continuations, including
after restart. Deferred provider work lives in `metadata_series_retries`, keyed
by task, series and source, rather than holding the shared sweep cursor. Batches
reserve space for fresh work and due retries. Provider reads happen before the
atomic library/progress write; optional cover work follows its commit.
The scheduled metadata refresh selects verified identities backed by executable,
configured sources, including native Metron and local ComicVine without an API
key. It uses the same revision-checked writer as manual refresh but fills gaps
only, preserving existing descriptive values and user overrides. Its metadata
write and sweep checkpoint commit together before search scheduling or optional
cover-cache work. Structured source failures preserve durable retry deadlines;
disabling the last eligible source clears the continuation.
Refresh Metadata uses the configured refresh interval (default seven days)
and monitored series only. Sync New Issues also defaults to monitored series;
checking unmonitored catalogs is opt-in and never schedules searches for them.
When LOCG is enabled, scheduled checks use verified cached catalog pages by
default. Live lookups require a separate opt-in and use the existing background
request budget. No scheduled issue-detail scrape is part of these sweeps.
Unavailable local catalogs without retry deadlines need review, not a timed
retry loop. Timed provider holds and incomplete catalogs retain continuations.

System > Tasks shows the logical sweep across batches, including elapsed time,
the next continuation and up to 100 actionable exceptions. The scheduler keeps
the last eight persisted run summaries per task, subject to the existing write
throttle for frequent tasks. Waiting batches are not separate completed runs.
Prior task records without summaries are not retroactively rated.

Restart scheduling preserves the last execution anchor for the interval
health checks. Overdue local checks are staggered; external checks take the next
regular slot instead of probing clients and providers on startup. Neither cron
maintenance nor missed acquisition runs are replayed as catch-up work.

System Resources runs every 15 minutes by default. Native installations use
host measurements. Containers use their CPU allowance and memory working set
(excluding inactive file cache) against the configured limit. Without a memory
limit, remaining RAM is graded in the shared Linux environment. Container CPU
and limited memory warn at 80% and become unhealthy at 95%. Each enabled
library and application data filesystem is evaluated once; the worst wins.

Swap occupancy is informational. The current health record holds the last
local counter sample. Rechecks within a minute reuse the interval; a restart,
counter reset or gap over an hour starts a new baseline. Paging at 64 KiB/s
requires at least 1% memory stalls (some tasks) for a warning. At 1 MiB/s,
at least 5% stalls across all tasks is unhealthy. Both the one- and five-minute
averages must qualify. Without stall metrics, the memory grade corroborates
paging. Where only container swap occupancy is available, net growth is a
lower bound on writes. Shared VM paging is never charged to a container.

The five-minute Metadata sources health review reads local catalog references,
account holds, quotas, current-configuration response timestamps and separate
LOCG metadata and artwork diagnostics. It does not test credentials, download
data, or change request budgets. Separate live checks for Comic Vine API,
Metron, GCD API, LOCG metadata and LOCG artwork share an eight-hour default.
Settings > Metadata accepts intervals of 1 to 168 hours. Clearing a provider
override restores inheritance. Changes reschedule the affected tasks without
triggering a request. A successful upstream response during the interval can
replace a scheduled check; cache access alone cannot. The checks are staggered
and respect account holds, cooldowns and request budgets. A manual live check
targets one provider and bypasses only the recent-success check.

LOCG metadata checks use a fixed public search. Artwork checks validate one
reference cover without installing it in the library. Both use normal background
admission, independently of scheduled catalog lookups. No local catalog check
makes a network request. Comic Vine retains its separate history and latency
diagnostics. General Health refresh honors the same Comic Vine interval.
Successful responses across all five live checks are healthy up to and
including two seconds, degraded above two seconds and unhealthy above five.
Time starts after admission, not while queued or waiting for request spacing.
A slow response is distinct from an unreachable provider. Local reviews can
reuse a timing only for its original observation; they do not add another
measurement to history. Current timings and recent samples are included in
diagnostic packages. The review time is distinct from the source observation:
saved online and direct-download successes older than 24 hours do not establish
current availability. Waiting, disabled and not-checked states are neutral, not
incidents. An unexplained unknown status remains visible.

Settings links to the saved Health results for metadata sources, indexers,
search managers, clients and direct download routes. Opening Settings does
not run connection tests. Explicit test feedback is separate from Health;
browser cookies cannot override a saved result. Direct providers and hosts
use the same freshness rules on both pages, without a new probe.

On the detail page for a client, manager or indexer, Recheck targets only
that configured service. A known manager outage blocks its dependent check
until the manager recovers. The component summary combines the new result
with saved peer observations, without advancing their timestamps, rewriting
their history or closing their incidents. A disabled or missing target never
falls back to a group check.

Health detail pages and the history API show each run's subchecks, or its
summary if that component and subject have no subchecks for the run. A
later recovery cannot hide an earlier timeout. This rule applies before
search, pagination and API limits. Rows without a run ID stay visible.
The overview and recovery statistics still use summaries.

Sync New Issues, Refresh Metadata and Search Wanted share their committed
checkpoints with Background Activity and the read-only Utilities queue.
These are projections, not executable utility jobs. A wait is visible without
a busy spinner. Each terminal checkpoint records one result using its completion
time; the scheduler's subsequent stats write uses the same time. Utilities
History shows these separately from jobs eligible for rollback or deletion.
Interrupted searches with all targets accounted for finalize their counters
without rebuilding the target list. A database restore holds old work for review.

The daily issue sweep uses the same configured-source eligibility, with partial
windows where a valid source checkpoint permits them. Native and local sources
do not require a ComicVine API key. Failed sources retain their checkpoints,
including when a fallback succeeds. Retry attempts restrict reads to deferred
sources and commit retry settlement with library/cursor changes. Authentication
failures have no timed retry. Changed entity configuration can make an entity
retry eligible, but the account guard still blocks known-failing credentials;
priority edits cannot bypass an authentication hold. Only one-way configuration
scope keys are stored, never credentials.
Cancellation, failed commits and stale attempts cannot discard or resurrect
settled retry work. Infrastructure lock failures retain a sweep-level pause.
Account-wide cooldown admission is separate from entity retries. The source
registry uses `metadata_source_accounts` for remote-source authentication holds,
rate limits and transient outages across tasks, series and process restarts.
Credential scope, not source priority, identifies the account. Local catalogs
and fresh response-cache hits do not depend on account admission. Each provider
read obtains its request slot before claiming a bounded recovery probe; one
probe runs after a cooldown expires and an abandoned probe expires after 45
seconds. Cancellation releases its lease without clearing the previous failure.
Revision-checked outcome writes cannot clear a newer hold. Account transactions
are short and independent of library transactions; provider I/O starts only
after the admission transaction ends. Existing client request pacing remains
in force. Settings shows current credential-scoped holds and a bounded, paginated
list of deferred series work without provider calls or automatic polling. An
authenticated, CSRF-protected Test connection explicitly permits one bounded
authentication probe, never bypassing a timed rate limit. Success makes matching
held retries due in the same transaction as account recovery; failed/cancelled or
stale probes cannot clear newer holds. Older held retries without an account row
are handled by the same manual check. Late authentication results are reconciled
against recovered account state rather than recreating an indefinite hold.
Successful recovery schedules existing continuations after commit, and startup
also restores eligible retries for previously inactive sweeps.
SQLite restore is different from a routine restart. Before starting workers,
Pullbox holds historical continuations, retries, utility and acquisition work
and journals requiring review. The restore receipt and holds commit together.
Interrupted read-only file and chapter checks retain the recovery marker. On
restart, a receipt matching this restore lets workers recover newly queued jobs
while the report resumes. Historical jobs stay held and startup backfills stay
off. File reads run outside database transactions. The review starts no provider sweeps.

ComicVine and Newznab clients share process-local account cooldowns, so creating a
new client does not bypass a throttle response. Newznab also serializes request
pacing per provider/account; unrelated accounts remain independent. Sweep retry
deadlines are durable, while the shared client cooldown registry itself is not.

The event bus is intentionally small and in-process. It supports domain side
effects such as:

- Download completed handling.
- Download failed handling.
- File matched handling.
- Series added handling.

Utility cancellation is shared by the serial utility queue. Repeated requests
are idempotent, and cancellation takes precedence over a pending pause. No new
batch can be leased after cancellation commits. Busy workers observe a per-pool
signal; conversion and metadata stages on disposable outputs use interruptible
archive subprocesses. Source replacement and its result journal finish before
the queue releases its execution slot. Other non-interruptible item operations
finish at their safe item boundary rather than being killed mid-mutation.
Terminal job state and activity progress are committed together. Startup recovery
finishes abandoned `CANCELLING` jobs as `CANCELLED`, preserving completed results
and rollback records without replaying unfinished files.

Export Library uses the selected scope for both the estimate and the CSV or
JSON row count. Series includes empty series. Issues (the default) and Owned
issues use the issue catalog and ownership status, not the presence of a file.
They expose only an unambiguous primary file. Library files includes every
registration, with optional primary, additional copy or detached link status.
The file hash is the stored checksum evidence used by Rescan, not a new scan.
Older jobs without a scope infer it from their requested fields.

CSV and JSON share a field catalog and read saved library values only. Issue
numbers retain printed suffixes. Catalog page counts retain fractional and
uncertain values; file page counts always belong to the individual file.
Publication details use the editor's classification and inheritance rules,
including protected blanks. Optional `_source` columns identify saved sources
or series defaults; Library means no more specific source is known.
Series and issue provider IDs require verified links. Public URLs are generated
from these links or validated local addresses; missing addresses stay blank.
Exports never refresh metadata or fetch artwork.
Standalone LOCG editions are resolved in series batches. Count all issues
before filtering for verified links, honor existing series claims, and
validate the latest exact confirmation before using its parent catalog.
Cached discovery data can supply an address, never an identity.

List fields always use arrays, including single values and empty lists. CSV
stores each array or object as compact JSON in one quoted cell. Choose JSON
for large story or variant lists to avoid spreadsheet cell limits. Only
older jobs with `multi_value_fields` retain the historical pipe formatting
and optional splitting. Plain text in new exports is never split at a pipe.

Creator roles, appearances and universe designations follow the saved issue
metadata. Genres and keywords can inherit from the series or verified story
consensus. Story Arc tags can inherit confirmed chapters; membership exports
list only those chapters, not manually entered tags. Stories are separate
provider occurrences, including previews and supplements, with their own
credits, appearances, labels, arc references and reprints. Both provider IDs
must match the current issue and parent series.

Cover variants describe the verified catalog, including provider evidence,
cover-only credits and identifier confidence. Digital Cover describes only
the selected file, using the same placement and evidence checks as the cover
editor. Catalog entries never establish ownership or identify a file.

Exports are staged in the destination folder and published under a unique name
without overwriting another file. Before publication the queue checkpoints
the stage, destination, file identity, checksum and counts in the leased
item, not the exported rows. Resume verifies and publishes that same stage
or recognizes the original output after an interrupted rename. It never
rebuilds a checkpointed export from newer metadata. Missing or changed
evidence requires review. Rollback requires the original path, file
identity and checksum. An absent output needs no action. Changed, linked or
replaced outputs and older exports without proof are left for manual review.

Composition helpers make event-bus intent explicit:

- `build_domain_event_bus()` returns the shared application event bus.
- `build_scoped_event_bus()` returns an isolated bus for workflows that should
  not trigger global side effects.

**Required standard**

- Keep scheduled jobs idempotent where practical.
- Give background jobs clear session ownership.
- Keep long-running task behavior observable through logs, stats, or history
  tables.
- Use the shared event bus for domain side effects.
- Use scoped event buses only when isolation is intentional and documented by
  the caller.

**Current repo nuances**

- Some task code owns helper construction because it needs task-specific
  dependencies or session lifetimes.
- Shared composition helpers should be preferred when route and task wiring
  would otherwise drift.

## 10. Frontend Architecture

**Current Pullbox implementation**

Pullbox uses server-rendered HTML with progressive enhancement:

- Jinja2 renders full pages, partials, and reusable components.
- HTMX handles partial swaps, polling, boosted navigation, and modal content.
- Alpine.js handles small client-side state for interactive controls.
- Tailwind CSS is compiled from the repo CSS entrypoint into the static CSS
  file.

The UI stack is intentionally not a separate single-page application. Server
routes and templates keep state close to the backend behavior and make
self-hosted deployment simpler.

**Required standard**

- Follow `docs/development/DESIGN_SYSTEM.md` for visual contracts.
- Follow `docs/development/ACCESSIBILITY_STANDARDS.md` for semantic behavior,
  keyboard behavior, labels, and focus management.
- Follow `docs/development/UI_COPY_STYLE_STANDARDS.md` for labels, helper
  text, empty states, errors, and confirmations.
- Keep templates readable and route handlers thin.
- Keep JavaScript small and local to the interaction it supports.
- Keep direct navigation and HTMX history restore working for URLs that can be
  pushed into browser history.

**Current repo nuances**

- Some routes return either full pages or fragments depending on request
  context.
- `HX-Request` is not the only reliable signal for full-page versus fragment
  behavior because boosted navigation can intentionally strip or alter request
  context.
- Table, empty-state, modal, and action-column behavior should use the shared
  contracts already documented in the design system.

## 11. Configuration, Security, And Logging

**Current Pullbox implementation**

Configuration comes from environment-backed settings plus persisted
`SystemConfig` values. Runtime values such as log levels, integration settings,
feature behavior, paths, and UI options may be read from the database once the
app is running.

Bootstrap configuration also includes native HTTPS startup resolution. HTTPS
can be configured through Settings > General, but `PULLBOX_HTTPS_*`
environment values take precedence and make the corresponding UI fields
read-only. Native HTTPS uses the normal Pullbox listener port.

Security-sensitive behavior includes:

- Session authentication for the UI.
- Scoped API-key authentication only for the public v2 router. Interactive
  access and local sign-in cannot substitute for an integration key.
- CSRF protection for unsafe session-authenticated requests.
- Fernet encryption for stored integration credentials.
- Sanitized logs and error responses.
- Security middleware for request handling and headers.
- Optional local-auth bypass with explicit trust-boundary checks.

Logging is structured and event-oriented. Application logs, utility logs, audit
logs, provider logs, and search diagnostics each serve different support needs.

**Required standard**

- Follow `docs/development/SECURITY_STANDARDS.md` for all auth, secrets,
  request safety, dependency security, and deployment security work.
- Follow `docs/development/LOGGING_STANDARDS.md` for log fields, event names,
  severity, and sensitive-data handling.
- Follow `docs/development/INFRASTRUCTURE.md` for CI, Docker, dependency, and
  release automation behavior.
- Keep user-controlled values out of logs unless sanitized, bounded, and useful
  for support.
- Keep runtime config changes visible enough to debug.

**Current repo nuances**

- Environment defaults can be overridden by database settings after startup.
- Environment-managed runtime values should be shown as runtime-managed in the
  UI rather than pretending they are editable database settings.
- Some debug logging behavior is intentionally temporary and expires
  automatically.
- `/ping` remains the lightweight unauthenticated health check used by
  containers and uptime monitors.

## 12. Required Standards

- Start with the owning layer before editing code.
- Add or update tests before changing behavior.
- Keep route handlers thin.
- Keep services responsible for business behavior.
- Keep provider-specific quirks out of services.
- Keep import review, file placement, and metadata hydration boundaries clear.
- Keep shared runtime wiring in composition helpers.
- Keep database work within the session and migration standards.
- Keep security-sensitive changes covered by focused tests and scanner checks.
- Keep UI changes aligned with the design, accessibility, and copy standards.
- Keep documentation updates close to architectural changes so this overview
  does not drift.

## 13. Current Repo Nuances

- Pullbox has several mature workflows that are split across many focused
  helper modules. More files does not automatically mean more architecture. The
  important question is whether ownership is clearer and behavior is easier to
  test.
- Some modules remain natural orchestration points, especially routes, search,
  import, health, and dashboard intelligence. They can stay as facades when
  they delegate real behavior to focused helpers.
- Compatibility facades can be useful when they protect callers during a
  refactor. They should not become permanent hiding places for unrelated
  behavior.
- The event bus is deliberately small. It is not a message queue and should not
  be used as a replacement for direct service calls when the caller needs an
  immediate result.
- Search correctness is more important than search optimism. Returning fewer
  trustworthy results is better than grabbing noisy false positives.
- Import correctness is more important than import speed. Performance work must
  reduce redundant provider/file work without weakening review decisions.
- The app favors self-hosted simplicity. Architecture choices should reduce
  operational burden unless there is a clear user benefit.

## 14. Architecture Audit Checklist

- The owning layer for the change is clear.
- Route changes are mostly validation, dependency handling, response shaping,
  and service calls.
- Service changes keep business behavior testable without a live external
  provider.
- Provider changes normalize external quirks before data reaches services.
- Database changes include migrations, downgrade behavior, and SQLite-friendly
  validation.
- Search changes include matching, rejection, scoring, and visibility tests.
- Import changes preserve Step 3 review semantics and Step 4 file-placement
  authority.
- Background task changes define session ownership, retry behavior, and logging.
- Event-bus changes document whether the shared bus or a scoped bus is
  intentional.
- UI changes preserve full-page and HTMX fragment behavior where both are
  supported.
- Security-sensitive changes include tests for denied and edge-case paths.
- Logs provide enough context to troubleshoot without leaking secrets.
- New architecture concepts are added to this overview only when they help
  contributors find the right code.
