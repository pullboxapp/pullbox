# Recheck A Saved Import Review

## Guided Import Contract

Collection imports use the same five stages for Mylar and folder sources:
Source, Analyze, Review, Import, and Finish. The normal path is intentionally
task-oriented:

- Step 1 asks for the source and copy versus keep-in-place behavior. Pullbox
  automatically uses the sole or default writable managed root for copied
  imports. **Where new files go** appears only when there is a real choice or
  no writable destination is available; layout overrides and manual path
  mappings remain under progressive disclosure.
- Mylar path analysis groups a shared root problem into one actionable card.
  When at least one source is available, missing or stale Mylar references are
  retained as non-blocking follow-up instead of requiring an acknowledgement.
- Step 3 shows Ready, Needs attention, and Deferred follow-up first. **Import
  all ready comics** selects the safe canonical set without requiring the user
  to visit every deferred group. Detailed status tables remain available under
  **Review details**.
- Dangerous archive content stays in **Cannot import**. **Acknowledge** excludes
  every dangerous file shown for that series from the import, records the
  decision, and leaves the source files and safe siblings unchanged.
- Unsupported extensions stay in **Cannot import** with the detected extension,
  the supported comic types, and **Recheck** and **Skip** actions. Recheck may
  adopt one exact same-folder, same-stem converted file after normal source and
  safety validation; it never chooses between multiple replacements.
- Unclassified safety failures appear in **Fix source** with **Recheck** and
  **Skip** because Pullbox has not established that the file is dangerous.
- Trusted, complete Mylar or ComicInfo Story Arc evidence may create a logical
  Story Arc automatically. Inferred or incomplete arc evidence is retained for
  later review and never blocks canonical comic import.
- Source-mutating actions are not presented during Review. Import Follow-up
  owns unresolved matching and cleanup actions. Import History owns the
  optional clean-library organizer.
- In-place imports keep existing files associated with their current roots. If
  a selected series spans multiple roots, Step 3 requires one writable root for
  future downloads and replacements without relocating the existing files.

Use this maintenance procedure when a review was generated before the Mylar
sidecar parser and comic-content checks were corrected. Normal completed-job
recovery is available in Import Follow-up and does not require an
offline command. It works for Mylar and folder imports. This is not a full
rescan, a database restore, or an import.

## Managed File Publication

Mylar and folder imports publish completed sibling staging files with an atomic
no-overwrite rename where available (Linux `RENAME_NOREPLACE`, macOS
`RENAME_EXCL`, or Windows exclusive rename). Copy mode therefore does not
require hard-link support. If exclusive rename is unsupported, the existing
link/unlink publication remains a fallback. Pullbox never falls back to an
overwriting rename or exposes a partially copied final file. Existing targets,
including dangling symlinks, remain protected; journaled stages and source
restoration retain their existing recovery rules.

Confirmation and execution preflight exercise publication and collision
protection with disposable files under each selected managed destination.
Failure returns an actionable storage message before bulk work starts. The
probe runs off the event loop, does not change import source files, and does not
run for reference-only in-place imports. A root probe cannot guarantee that
every existing subdirectory has the same permissions or that a mount will stay
available; execution failures retain the destination and underlying filesystem
error for retry. No database migration is required.

## Mylar Inventory And Missing References

Copy and keep-in-place scans retain the same Mylar file inventory, including
recorded filenames that no longer exist. Missing-only annual groups retain their
own series identity; a missing annual must not disappear in copy mode or become
an ordinary numbered issue. Keep-in-place reference-root checks still apply
independently of discovery.

With **Keep files in place**, Step 4 registers the existing comics rather than
copying them. The **Imported** count in Step 5 counts those registrations.
Rolling back from Results or History removes registrations made by that import;
it does not delete the referenced comics or change the Mylar database.

Steps 2 and 3 report available file records separately from missing references.
Every unresolved missing reference remains visible in the dedicated Missing
references lane, including when the same series has ready files in another lane.
It counts as an unsettled review decision until the user pairs it to a verified
replacement, restores and rechecks its recorded path, or explicitly skips the
reference. It is not counted as an available comic or archive safety decision. Durable
`scan_total_files` and `files_total` remain record totals for compatibility.
`files_present` and `files_missing_references` expose the split. Mylar batch
diagnostics also record the handling mode and reconciled-reference count.

A renamed source can replace a stale Mylar path only when a same-folder file has
an independent, agreeing ComicInfo issue ID. When more than one proven candidate
exists, the user chooses the replacement and the background worker verifies that
exact selection before pairing it. Reconciliation checks the
issue publication year, not ComicInfo.Volume's series start year. A Mylar
ordinary-issue row may represent a collected volume only when its saved
filename explicitly identifies a volume. Conflicting IDs, numbers, publication
years, annual types, and competing copies remain unresolved. Source signature,
root boundary, archive safety, and manual-review protections still apply.

The shared checks cover fresh Mylar discovery and saved-review reconciliation.
They do not modify Mylar, rename source files, or change completed-import
recovery and ownership rules. No metadata-provider requests are introduced.

Before copy/conflict grouping, matching reconciles automatic provisional issue
targets against exact identities discovered in the same import-series row.
This runs after all file pages, so an untagged CBR and a later tagged CBZ cannot
escape copy review merely because their identities were learned at different
times. Only an unambiguous target with the same exact issue designation and
issue type is reused; annuals, lettered issues, conflicting metadata, manual
decisions, skips, and safety blocks are not overridden. Reads are paged, source
signatures and files are unchanged, and no provider requests are added. The
shared finalization applies to Mylar and folder imports in either handling mode.

Provisional targets use each file's inspected issue type, not the type of the
first same-number file in a matching page. This preserves numbered collected
volumes when deferred ComicInfo changes an initial ordinary-issue classification
and keeps regular issues separate from same-number annuals.

An unrecorded annual can join an already identified annual series in the same
source folder when its filename and ComicInfo agree on the annual title and
exact issue designation, its publication year matches, and exactly one trusted
series is eligible. Conflicting IDs, dates, competing series identities, safety
blocks, and manual decisions remain untouched. This only changes the import
review grouping: it never moves source files, borrows a missing reference's
issue ID, or dismisses that reference. Normal issue matching and duplicate review
still run afterward. The rule applies to Mylar and folder imports, for both
copy and keep-in-place modes, without metadata-provider requests.

Exact issue designations retain letter suffixes and their hyphens, including
`13A`, `50-X`, and `50-O`. ComicVine metadata, local catalog reads, Mylar and
folder discovery, and release validation share this identity policy. A dashed
letter suffix is not a numeric range or a plain issue number; sibling letters
must not collapse into the same target. Refreshing live metadata can correct
an older zero-number fallback using its existing ComicVine issue ID without
discarding ownership. No schema migration or source-file rename is required.

## Source Volume Folders And Mylar Provenance

Automatic folder discovery recognizes `Series/v2017`, `Publisher/Series/v2017`,
`Series/v2`, and `Publisher/Series/v2`. The parent supplies a series-name hint;
`v2017` supplies a series-year hint, while `v2` is an ordinal volume, never an
issue number or a year. Filename identity with an issue designation or agreeing
local sidecar/ComicInfo evidence must corroborate the parent. Layout recognition
is not a confirmed ComicVine match. An ordinal folder without an explicit
series-year or series ID remains in the existing series-review workflow.

Step 1 remains filename-only and does not open archives or call providers.
The scan reuses its existing local metadata reads for corroboration. Weak or
contradictory evidence stays reviewable per file, while proven per-file identities
continue through existing mixed-folder recovery. A legitimate series named `V2`
is not replaced by its parent. Custom source layouts remain authoritative, and
parent sidecars are not inherited across releases. No source folder or file is
renamed, moved, or rewritten by this recognition, and it never selects a future
managed-library layout. Existing copy/in-place policies remain independent.

Mylar scans log `mylar3_source_provenance`, including optional
`mylar_info.DatabaseVersion`, series count, Story Arc/reading-list presence,
reading-list count, and supported configuration key names. Missing or malformed
version data becomes `unknown`; future numeric versions remain diagnostic data,
not admission gates. `config.ini` remains optional and no configuration values
or credentials are logged. Both paged and full snapshot readers remain read-only.
This introduces no database migration, monitoring change, or new import card.

## Import Follow-up

The Follow-up tab groups actionable work by import job rather than rendering
one flat, cross-import backlog. Selecting an import opens its matching,
recovery, cleanup, Story Arc, failed-file, and exhausted metadata work in one
bounded workspace. Each bulk action has an exact count, three representative
filenames, and an on-demand detail view limited to 25 files per page. Imports
with only successful, duplicate, skipped, or still-hydrating metadata outcomes
do not appear.

Step 5 remains a concise completion receipt. When follow-up exists, it shows an
above-fold count and a direct link to that import's Follow-up workspace.

**Recheck deferred files** checks availability under the approved import roots.
Unavailable files stay in review. Reopen Follow-up after restoring the mount.
The signed preview covers the available files and their filesystem identities;
the worker cannot expand that selection to include a subsequently restored file.

**Retry metadata** belongs to the original issue and file registration. A
detached write stays in review without a retry button. If a later completed
import owns the same verified Comic Vine issue in the same series, the old
write drops out of active Follow-up. This is a read-time decision, not a
change to the old result or permission to write to the replacement.

**Rollback import** in Results and History first previews the action journal.
An empty journal has no rollback control. Missing, changed or reassigned
registrations block manual rollback. Confirmation rechecks the plan, and
the worker separately verifies current ownership and the full managed file
signature, including a verified import metadata publication when present.
Rolling back a reference detaches it without modifying the original comic.

For a series created by the import, rollback rechecks the recorded series
and issue state under lock. Later files, user changes or related activity
leave the series in place for review. Otherwise the worker removes the
records and updates the journal in the same savepoint. It does not run
**Delete Series**, cancel downloads or purge a whole cover cache. Only
verified import-owned artwork and empty directories are eligible for cleanup.

A partial issue list is not a queued update. For a partial list or a catalog
that needs manual retry, use **Review follow-up → Issue catalogs to refresh**,
open the series, and select **Refresh metadata**. Results count each series
once even if several import groups contributed files. Catalogs awaiting a
background update or automatic retry stay out of this list. Opening Follow-up
does not contact a provider, rerun the import or write a comic.

In Background activity, **Needs review** means the background work finished,
but the series still has an incomplete issue list. **View** opens that import's
Follow-up. A successful series refresh clears its notice; an unsuccessful
refresh leaves it available. **Waiting to retry** means Pullbox will retry a
provider request automatically, not that you need to start another import.

Available recovery actions are intentionally narrow:

A later task or optional Story Arc failure does not hide these actions after
the canonical import has durably completed. Pullbox also requires the job to be
unarchived, idle, and free of rollback work before exposing or applying any
recovery action. An import that failed before durable completion remains
ineligible.

- **Dismiss stale Mylar references** marks missing database references skipped.
  This includes references confirmed missing by a later source recheck. It does
  not delete a review record or touch Mylar's database.
- **Skip one-page archives** excludes one-page image archives while leaving the
  source files intact. A one-page archive may be cover art, a damaged archive,
  or an intentional one-page comic, so Pullbox does not delete it automatically.
- **Move a reviewed source to Trash** is an individual post-import option for a
  confirmed cover or unwanted one-page source. It appears only in Follow-up,
  uses a red warning modal and an actor-bound signed preview, and
  requires configured Trash plus source write permission. Reference-only Mylar
  roots cannot use it; the non-destructive skip remains available instead.
- **Skip unusable files** excludes empty, unsupported, and page-less files,
  including those confirmed unusable by a later source recheck.
- **Allow oversized files once** retries only decompression-size blocks marked
  overrideable, including failed files whose latest source recheck recorded an
  overrideable size limit rather than a scan-time safety block. The original
  recheck evidence is retained alongside the one-job exception. It does not
  change the global archive safety policy or approve dangerous archive content.
- **Retry source inspection** rechecks files that were unreadable, changed, or
  temporarily could not be inspected, then resumes only work that now passes.
- **Recognize already-owned issues** clears conflicts whose issue already has a
  registered library file.
- **Accept recommended conflict choices** applies only when a conflict group has
  exactly one high-confidence preferred file and the issue is not already
  owned. Alternatives in that group are skipped and the preferred file alone
  is retried.
- **Resolve mixed-folder files** uses exact ComicInfo or trusted sidecar series
  and issue identity to correct files assigned to the wrong imported series or
  issue. Ambiguous titles, filename-only guesses, conflicting target files,
  stale references, and managed files remain review-only. The source path and
  source artifact are never changed.
- **Recover known series** re-evaluates legacy series-level identity rejections
  using saved evidence, without a new scan or provider requests. A unique Mylar
  series ID, or a retained trusted folder/ComicInfo series match, can restore
  only files whose saved series and issue identities agree. Existing catalog
  ownership, issue numbers, per-file conflicts, manual decisions, skips, and
  safety blocks are checked before an actor-bound preview is issued. Ambiguous
  duplicate candidates remain excluded, including another ready file claiming
  the same issue or a manually chosen keeper. Explicit file exclusions and
  safety-review decisions remain protected. Eligible files are isolated into
  new recovery groups with links to their original groups; an unresolved
  sibling no longer blocks otherwise proven files. The actor-bound preview
  authorizes only those groups, not other ready files or Story Arcs in the job.
  The confirmed scope runs through normal background Step 4 source validation
  and the original copy or keep-in-place rules. Successful files and source paths are untouched;
  unresolved files remain in Follow-up. This is not a blanket repair of stale
  IDs or a replacement for manual review when trusted evidence disagrees.
- **Recheck deferred files** checks the remaining unmatched files in a resumable
  background pass. The preview counts distinct physical paths; its signed scope
  still includes every underlying record. Repeated records are consolidated
  only when their path, size, portable timestamp, and available content digests
  agree. The retained record links back to every superseded record. Files already
  registered at the same path and exact issue are recognized without importing
  them again. A different file for an owned issue remains a review decision;
  it is never automatically substituted for the owned copy.

The same recheck can repair already-imported, referenced comics in mixed folders,
even when their correct series or issue is not in Pullbox yet. It groups exact
title lookups against the local catalog and requires a unique issue number, type,
and agreeing per-file publication year (within one year for dated files).
Filename-only evidence without a publication year remains review-only. Trusted
embedded IDs must agree. Manual choices, safety decisions, managed artifacts,
duplicate candidates, and targets with another owned file are not overwritten.
Before changing an assignment, the worker rechecks the source path, size, and
timestamp inside an enabled reference-capable root. This also works with a
read-only root; no source bytes, filenames, or directories are changed.

Missing metadata targets are registered as partial catalogs, without creating a
series folder or running file import/conversion. The existing LibraryFile row is
retained and assigned to the verified issue; old and new ownership counters and
import Story Arc links are refreshed. Reading history remains unchanged.
Empty provisional issues left under the wrong series are kept for audit but
marked skipped rather than becoming new wanted downloads.
Each repair records its previous assignment and commits with its recovery
checkpoint. Resume preserves completed repairs, and repeated runs do not create
another file registration. This is logical library repair, not authorization to
reorganize the user's filesystem.

Recovery reads the original per-file ComicInfo title and issue designation even
when older imports saved the parent folder's name as the parsed title. Explicit
reading-order prefixes and `(converted)` annotations are removed for candidate
lookups only; filenames remain unchanged. Deferred and referenced files share
the same per-file catalog checks, including publication dates and issue types.
A date accepted for one file never authorizes another file in the same batch.
Conflicting embedded identities, manual decisions, unsafe sources and duplicate
copies remain protected. Unresolved catalog candidates retain their proposed
series, issue and reason in `mixed_folder_recovery` diagnostics.

The Follow-up issue picker matches exact issue numbers, not numeric sort
values. For example, #50, #50-O, and #50-X are distinct choices. Conflicting
suffixes do not preselect an issue. An existing decision or exact catalog
issue ID still takes priority over a number-only suggestion.
The picker labels its choices with the linked library series title (or selected
catalog title for a new series), not the source group. If ComicInfo names a
different series, the picker withholds a number-only suggestion and explains
how to import the file from the correct issue. It does not assign a new owner.
A recognizable foreign filename also withholds a number-only suggestion.
Trailing issue notes do not override an otherwise exact title and designation.
For unresolved files in an already registered Mylar group, a recorded issue ID
absent from the linked catalog is not a number-only candidate. Follow-up can
link to a currently verified Metron/GCD issue in that series without a ComicVine
ID. This is navigation, not approval to assign or place a file. Without such a
link, the reviewer can open the library series instead.
Follow-up issue links (including issue links reached through **Open library
series**) request copy-only manual import. The background worker preserves
the selected source regardless of the normal transfer method. This does not
approve a metadata disagreement or replacement. Normal issue-page imports
outside this context keep the configured policy.
Terminal retries without a saved identity must also pass the exact-number
check before queuing a file; this does not promote an ambiguous numeric match.
These retries check the title against the linked library series, never the
source folder name. A conflicting filename or ComicInfo title leaves the
file for review; an already proven issue ID keeps its existing precedence.
When that retry explicitly requires an issue decision, the picker reopens
without a selected issue. Saved evidence is not erased by viewing the form.

An issue mistakenly registered under the parent series can itself be reassigned
only when its embedded ComicVine issue ID agrees with the unique catalog target,
it is the current referenced issue, and no other file or imported registration
owns it. The issue ID and reader history are preserved. The old series identity
is retained in the cleanup audit. A provisional issue is not offered under a
folder series when independent file evidence identifies an unrelated series.
In Step 3, even an undated filename or embedded title can rule out a number-only
suggestion under the selected series. It is not proof of ownership elsewhere.
Exact saved issue IDs still take precedence over filename hints.

The deferred pass uses complete local catalogs first. Exact issue identity may
correct stale Mylar ownership only when the file's title, issue number, type,
and embedded identity agree with the target. Conflicting embedded IDs remain
blocked. Filename-only recovery additionally requires an exact series title or
alias, one issue target, matching issue type, a publication year within one year
of the target issue date, and no pack, volume, or identity conflict. It does not
relax the ordinary search matcher.

Missing candidate catalogs are fetched once per candidate series per pass, not
once per file. Only trusted saved Mylar, ComicInfo, and sidecar series IDs are
candidates; membership in one catalog plus agreeing file evidence is required
before staging a target. Completed catalog checks are checkpointed. A provider
failure pauses the pass, and Resume continues without repeating completed
checks. Network requests do not hold a database write transaction.
Catalog summaries are converted to JSON-safe checkpoint payloads before they
are stored. Live provider progress does not rewrite the full durable recovery
snapshot; each completed catalog produces one durable checkpoint, so a worker
restart resumes after the last completed catalog without replaying it.

Previously unimported recovered files run through normal Step 4 safety, current-source validation,
ownership checks, and the original copy or keep-in-place settings. Only newly
prepared recovery groups execute, not unrelated ready files or Story Arcs.
Cancellation stops this pass without rolling back the original import or
completed recovery files. Manual choices, skips, ambiguous targets, and safety
blocks remain protected. Empty missing-location groups with no file records
are archived with their evidence retained. These rules are shared by Mylar and
folder imports; no source file is moved, renamed, or deleted by reconciliation.

For older jobs, **Retry failed** first repairs terminal bookkeeping before it
retries file work. A series with any successfully imported file retains its
imported outcome even when another file failed. A series that failed because it
has no ComicVine identity moves to Follow-up instead of being retried without a
target. Files that previously failed to resolve to a library issue are retried
only when their saved identity resolves to one unambiguous issue in the known
Pullbox series; contradictory provider IDs fail closed. Every other unresolved
target becomes an explicit Follow-up decision. Prior errors remain in
diagnostics, counters are rebuilt, and source files remain unchanged. A
status-only correction does not launch another import.

A completed source recheck reports a file ready only after both archive safety
and saved target identity checks pass. Missing, empty, or otherwise blocked
sources are counted as blocked even when the archive-level inspection itself
completed successfully. A `source_identity_changed` result means the current
series or issue identity disagrees with the reviewed match, not that the file
was necessarily modified on disk. Its message directs the user to Follow-up;
it is neither automatically retryable nor overrideable.
Completed-import source rechecks inspect one bounded page before writing its
refreshed evidence, then commit that page before reading more archives. This
keeps slow archive I/O outside SQLite's single-writer window, bounds memory, and
leaves completed pages durable if a later source needs another attempt.

An identity-conflicted failed file remains assignable in Follow-up; archive
safety failures do not become assignable through that exception. A manual
issue assignment may supersede a disagreement between `series.json` and
`cvinfo` only when freshly inspected ComicInfo proves the assigned issue, its
series identity does not contradict the reviewed series, and issue-number
checks pass. The original folder conflict is retained as resolved evidence;
other metadata conflicts retain their specific IDs in the failure diagnostics.
Step 4 also verifies that the assigned issue belongs to the chosen local series.

Known-series, deferred, mixed-folder, and manually assigned recovery can
revalidate a device-number-only change after a container remount. The path,
inode, size, timestamp, and signature version must still agree. An archive
inspection under the approved source roots and an exact embedded issue-ID
check are required before refreshing the saved signature. The pre-inspection
and post-inspection identities must agree, and normal registration revalidates
the root and refreshed signature again. Existing approved size or single-page
exceptions remain scoped to that file; dangerous archive checks still run.
If an approved file has no saved issue target, the execution-time candidate
is only a lookup hint. A device-only remount still requires the same source
signature apart from the device and a fresh, exact embedded issue ID in the
reviewed series before that file can be registered.
Ordinary signature validation, source files, Mylar metadata, and already-owned
library files are unchanged. These recovery rules apply to Mylar and folder
imports, in both copy and keep-in-place modes.

Recovery queries must not expand an entire library into SQL bind parameters.
Mixed-folder lookups join existing references and discard exact same-title
rows before loading archive diagnostics; the final shared identity rules still
decide eligibility. Known-series recovery batches catalog lookups and fails
closed if saved or current ownership evidence changes after preview.

During a Mylar scan, Pullbox can also reconcile one stale recorded path with a
file found in another series folder when the embedded ComicInfo issue ID is an
exact match. If Mylar's issue ID is stale, Pullbox can use a stricter fallback
only when the embedded ComicInfo series ID, series title, issue number, and
issue ID are trusted; the recorded filename is exact; and the missing record
and candidate are both unique. The real embedded issue ID is preserved. Pullbox
links one canonical file in place for import and classifies only byte-identical
extra copies from the exact-ID path as duplicates. Filename guesses, ambiguous
records, conflicting embedded identity, and non-identical candidates remain
untouched for review.

Follow-up keeps the optional physical cleanup separate from the safe
recovery actions above:

- **Move misplaced file** moves one canonical file to the exact missing path
  already recorded by Mylar. It requires an empty destination, revalidates the
  source fingerprint, and updates the Pullbox reference and rollback journal
  together. Its signed confirmation is a one-time authorization for that exact
  move even when the root is otherwise reference-only; the root's permanent
  managed-write policy and Mylar's database remain unchanged.
- **Move all verified files** applies the same checks to the complete current
  exact-identity scope. The signed preview covers the scope digest and actor;
  changed, ambiguous, occupied, or inaccessible candidates remain untouched.
- **Move duplicate to Trash** is a separate per-file choice available only for
  an extra copy that remains byte-identical to its canonical issue. It requires
  a configured Trash folder and managed-write permission. Pullbox never removes
  these copies automatically.

All actions use an actor-bound signed preview and restore the physical source
if their database update cannot commit. A reference-only Mylar root remains
non-destructive during import and does not become managed after an explicitly
confirmed cleanup move.

Every mutation requires a fresh, actor-bound signed preview. Pullbox rejects an
expired preview or any action whose row set changed after preview. Bounded,
recoverable actions use a normal confirmation; typed confirmation remains
reserved for permanent deletion. Mutations run in bounded database pages,
recompute import counters, and create import and security audit records.
Dangerous and genuinely ambiguous outcomes remain manual-review items.

## Import History

Search by import number (for example, `#10`), source path, series name, file
name or job error. Search treats percent signs and underscores literally.
Status and file handling narrow the results. **Needs follow-up** uses the
same open-work checks as the Follow-up tab. **Counts** switches the four
numeric columns between series and files. Sorting uses those same outcomes
before pagination. Finished jobs use the saved rows, including zero for a
status with no rows. Only live jobs and older records without detail rows
use the corresponding job totals. These are import outcomes, not an
inventory of the files still owned today.

**Archive finished** previews matching current jobs across all pages.
It excludes active imports, outstanding Follow-up, incomplete rollback and
pending metadata or Story Arc work. Archiving changes only history visibility;
**Show archived** lets you restore the records. Individual archive remains
available for a deliberate decision about one finished job.

Permanent cleanup is a separate choice in the preview. Type `CLEAR` to
delete eligible history records and logs. Archived jobs, import journals,
imported series, files and materialized Story Arcs are protected. Neither
action changes comic files. The ten-minute preview is tied to the operator,
filters and exact job selection. Repeat the preview if the selection changes.

These are internal browser operations, not part of the [integration API](API_V2.md).
API keys cannot preview, archive or delete import history. The browser uses
session authentication and CSRF protection. It previews cleanup with
`POST /api/v1/import/history/cleanup-preview` using `search`, `status` and
`handling` as applicable. The same filters and returned `preview_token` are
required for `POST /api/v1/import/history/archive-finished` (interactive
operators) or `DELETE /api/v1/import/history` (also requires `confirmation`
set to `CLEAR`). Unconfirmed bulk deletes are rejected.

## Building A Clean Pullbox Library

A completed reference-only import can be used as the reviewed source for a
separate clean managed library. Import History exposes this optional organizer
for eligible jobs. Its modal shows the exact file count, series count, and
source size, then requires the operator to choose an enabled writable library
root that does not overlap any source root.

The clean-library build creates a normal background Step 4 import. It copies
only files with an exact, current imported-file to library-file to issue
lineage. The destination root's current folder naming, file naming, CBZ
conversion, and ComicInfo policy are applied. Existing skip-existing behavior
does not prevent this explicit adoption, because each verified source reference
is being replaced by its newly managed Pullbox copy.

The operation is intentionally source-preserving:

- The Mylar database, folders, filenames, permissions, and file content remain
  unchanged.
- The destination must have sufficient capacity under the ordinary managed-copy
  preflight, including conversion workspace reserve when conversion is enabled.
- The preview token is actor-bound, expires after 15 minutes, and covers the
  exact source rows and destination root. Changed scope requires a new preview.
- The background worker verifies the source's SHA-256 checksum before and
  after transfer. For a reference with no saved checksum, the first check
  establishes a baseline for this transfer, retries and rollback. It cannot
  detect changes that predate that check. Plain copies must match the source;
  conversion and embedded metadata updates produce their own output checksum.
- The same library file record keeps its original embedded metadata and
  current manual digital cover selection. Rollback carries a later cover
  selection back to the reference, including a decision to clear it. It
  restores the prior file page count, even when that count was unknown.
- Rollback verifies the original source again before removing the unchanged
  managed destination. It leaves the Mylar file in place. Earlier transfer
  records cannot independently delete a surviving Clean Library copy.
- A missing or changed source, occupied old identity/path, stale database
  lineage, or modified managed destination fails closed and preserves the clean
  managed file for review.
- If rollback needs manual recovery, the summary counts a failed placement
  and registration once when they share the same imported file ID and
  destination. Results lists the first ten affected paths. Unidentified
  actions remain separate, and the journal retains every action for diagnosis.

Validate the managed library before disabling or retiring the legacy Mylar
root. Source retirement is a separate operator decision; this workflow never
deletes the legacy tree automatically.

## Safety And Scope

- Stop Pullbox and back up its database before running the command. `--offline`
  is the operator's acknowledgement, not an automatic container stop.
- The job must be idle at Step 3 (`REVIEW`) or finished (`COMPLETED`). Do not
  run this against a scan, import, rollback, or job with a pending control
  request.
- For a `REVIEW` job, only automatically rejected series with
  `trusted_source_identity_conflict` are examined by default. Repeat
  `--series-id` to narrow the operation to specific **import-review series
  IDs**, not ComicVine or library series IDs.
- For a `COMPLETED` job, prefer the matching in-app recovery action. **Retry
  failed** remains available for ordinary import failures; **Retry source
  inspection** handles completed safety rows whose source should be checked
  again.
- An entire series is left untouched if it has manual overrides, selected
  files, explicit skips, approved exceptions, or other completed file decisions.
  The report counts these as `skipped_series`; discuss them individually.
- `--source-root` must name a specific directory visible inside the container.
  Repeat it for multiple mounts. Both lexical and resolved paths must remain
  inside an explicitly permitted root; traversal, sensitive paths, and escaping
  symlinks are not accepted.
- No sources, Mylar databases, ComicInfo files, or library files are changed.
  The command inspects only saved candidates, using bounded database pages and
  one folder-sidecar read per folder in a series. It makes no provider requests.
- This is deliberately transactional. Without `--apply` no changes persist.
  With `--apply`, failure before the final commit rolls back the recheck.

## Docker Compose Example

Replace `pullbox.yml`, the service name, job ID, and source root with the actual
deployment values. The image must contain this command. Keep all existing data,
source, and config mounts on the one-off maintenance container.

```bash
docker compose -f pullbox.yml stop pullbox
```

Back up the stopped instance's database with the deployment's normal backup
procedure. Keep any SQLite WAL sidecars together with a filesystem backup;
do not copy a database file alone while writers are running.

Preview first:

```bash
docker compose -f pullbox.yml run --rm --no-deps --entrypoint python pullbox \
  -m pullbox.cli recheck-import --job 1 --source-root /mnt/comics --offline
```

For a Step 3 review, the JSON result reports `series_prepared`,
`files_checked`, `blocked_files`, and `skipped_series`. For a completed import,
it reports `files_prepared`, `files_checked`, `blocked_files`, and
`skipped_files`. `applied: false` confirms it was only a preview. Review the
counts before running the same command with `--apply`:

```bash
docker compose -f pullbox.yml run --rm --no-deps --entrypoint python pullbox \
  -m pullbox.cli recheck-import --job 1 --source-root /mnt/comics --offline --apply
docker compose -f pullbox.yml start pullbox
```

The successful command stages affected series for local matching. Normal
startup recovery resumes from `MATCHING`, preserving the directory inventory
and unaffected review decisions, and returns to Step 3. It does not select
files or start Step 4. Genuine source-identity conflicts remain in review.

For a completed import, restart Pullbox, open that import in Follow-up, and
choose the relevant recovery action. Only the previewed scope is prepared; successful
files and series remain untouched. A file that is still missing, outside an
approved root, unreadable, or unsafe remains excluded with refreshed
diagnostics.

## Replaced Files

Changed or missing scan signatures normally remain blocked. After deliberately
replacing a defective file, preview a targeted recheck with
`--accept-replaced-files` and, when useful, one or more `--series-id` filters.
This explicitly accepts new scan evidence only after containment and archive
checks; it is not an archive-safety override. Then repeat the reviewed command
with `--apply` if appropriate.

A renamed file at a different path is not automatically discovered by this
command. Do not use broad filename guessing to repair ownership.

## Stale Mylar Filenames

Use `reconcile-import-paths` for a different problem: Mylar remembers a filename
such as `Firefly Bad Company #1 (2019).cbr`, while the saved review already has
`Firefly Bad Company 001 (2019).cbz` matched in the same folder. This command
does not enumerate the library or restart matching. The job stays in Step 3.

The image must include this command. Stop Pullbox and back up its database as
above, keeping the deployment's existing mounts on the maintenance container.
Preview first:

```bash
docker compose -f pullbox.yml run --rm --no-deps --entrypoint python pullbox \
  -m pullbox.cli reconcile-import-paths --job 1 --source-root /mnt/comics --offline
```

Repeat `--source-root` for additional approved mounts. Use `--series-id` to
limit the preview to particular **import-review series IDs**, not ComicVine IDs.
The report includes:

- `missing_references`: missing entries in the requested scope.
- `candidates_checked`: entries with one matched same-folder counterpart and
  the same stored ComicVine issue ID. This alone does not authorize a repair.
- `references_reconciled`: entries that pass current filesystem, signature,
  archive safety, content, and independent ComicInfo identity checks.
- `remaining_missing_references`: entries that would remain after applying.
- `retained_reasons`: counts explaining why entries remain, including
  `no_unique_matched_counterpart`, `review_or_source_protected`,
  `source_check_failed`, `file_safety_review`, and `identity_unconfirmed`.
- `samples` and `retained_samples`: bounded examples, including original paths.

After reviewing the preview, repeat with `--apply`:

```bash
docker compose -f pullbox.yml run --rm --no-deps --entrypoint python pullbox \
  -m pullbox.cli reconcile-import-paths --job 1 --source-root /mnt/comics --offline --apply
docker compose -f pullbox.yml start pullbox
```

Only the obsolete review reference is removed. Its original path and review ID
remain in the real file's reconciliation diagnostics. The real file keeps its
match and selection state; counters are recomputed and a summary is logged.
An interrupted command rolls back; repeating a successful command is safe.
The grouped candidate query runs once and streams bounded batches rather than
rescanning the database for every page.

Safeguards:

- Require independent, equal ComicVine issue IDs from Mylar and inspected
  ComicInfo, compatible series/issue/type evidence, and no identity conflicts.
- Require one missing reference and one existing counterpart in the same
  folder. Ambiguous copies and cross-folder guesses remain unresolved.
- Refuse changed files, symlinks, root escapes, unreadable files, corrupt or
  content-blocked archives, and files requiring a safety override.
- Leave an entire series alone when it has manual matches, selections, skips,
  approvals, or completed decisions. Never delete a referenced review row.
- Do not edit Mylar's database, rename files, rewrite ComicInfo, download
  metadata, or import anything. Existing source files remain untouched.

New scans perform the same identity check after archive inspection, reusing
the cached member evidence. Folder imports share the identity/content safety
rules but have no stale Mylar database references to repair. Missing-path copy
does not assume a file disappeared after the scan: it may never have existed
under the database's recorded name.

## Completed Recovery Checkpoints

`Recheck files` includes selected, confirmed files stranded under completed
series groups when their saved issue target is still intact. The signed request
captures their IDs and update timestamps. Recovery isolates those files into
retry groups, checkpoints each batch, and leaves skipped, unselected,
conflicting, or subsequently changed rows alone. Ordinary Step 4 source and
ownership checks still run before registration.

`Resolve and retry` for mixed folders queues background preparation rather
than applying the entire reconciliation in the HTTP request. Batches contain
at most 25 previewed resolutions; each mutation and cursor commit together,
with progress published afterward. Changed evidence is left for another review.
Only groups containing newly prepared files enter Step 4. Pause/restart resumes
the saved cursor, and Cancel preserves the original import and completed repairs.
Transient SQLite lock failures retry from that cursor; persistent contention
leaves the job stalled and resumable, not failed. Unrelated database errors are
not retried as lock failures.

Source rechecks retain a one-time size or single-page approval only when the
inspected file matches the approved signature. A mount device number may change;
the path, inode, size, and modification time may not. Inspection validates that
signature again so replacement races cannot inherit an old approval. Dangerous
archives remain blocked.

Legacy generic identity failures without recorded conflicts can be reinspected;
explicit identity conflicts remain manual. A previously approved mixed-folder
ComicInfo match rejected only for lacking an embedded issue ID can also be
rechecked. Fresh exact title, issue, type, and compatible date evidence must
agree with the saved target, without contradictory IDs or filename evidence.

## Content Outcomes

- `archive_no_pages`: there are no non-empty supported image members. A
  `ComicInfo.xml` declaring 27 pages does not establish that those pages exist.
  Replace or skip the file; it cannot be allowed once.
- `single_page_comic`: possibly an alternate cover, but also possibly an
  intentional one-page comic. Inspect it and approve individually or skip it.
  Bulk archive-size approval does not approve these files. Moving the source to
  Trash is never automatic and is available only from completed-import cleanup
  after an explicit red warning on a writable source.
- Archive read failures remain distinct from empty archives. An unavailable
  RAR backend, corrupt archive, permissions problem, or disappearing source is
  not evidence that the archive has zero pages.
- Two or more image members pass this content heuristic, not a full image
  integrity guarantee. It deliberately avoids decoding every page or using an
  arbitrary file-size cutoff. PDF/EPUB keep their existing validation paths.

Verify the resulting review and diagnostic logs before asking the user to
confirm an import. A reported host-restart recovery is useful evidence, but
does not replace checking the current job's durable state.
