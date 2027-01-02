# Series-to-Comic Metadata Propagation

This guide covers one series and its registered comics. For a library-wide
preview or an explicit write independent of automatic settings, see
[Synchronize library metadata](METADATA_DATA_CONTRACT.md#synchronize-library-metadata).
An editor save, a sidecar write and a comic update are separate outcomes.

## Operator Workflow

In **Settings > Metadata > Refresh policy**, check both switches before
predicting the effect of a Series save or refresh:

| Synchronize series.json | Synchronize comic files | Eligible outputs in addition to the library |
| --- | --- | --- |
| Off | Off | Neither file destination |
| On | Off | Managed series folders only |
| Off | On | Shared fields in managed CBZ files only |
| On | On | Both, with independent eligibility and results |

First account setup with an empty library enables each unset switch. Existing
settings are retained. Do not assume an unset value on an existing installation
is enabled. Import, download and explicit manual file approvals are separate.

### Automatic synchronization

The [Series editor](SERIES_METADATA_EDITOR.md) saves library values and
queues eligible work. Its internal `library_only` mode excludes sidecars,
**not** independently enabled comic synchronization. A shared-field change
can queue a comic job even in that mode. A series refresh can also check
existing projections when there is no new value. A sidecar write by itself
does not authorize an XML update.

The worker compares the prior library projection, saved values and managed
file evidence. Update matching values; leave conflicting or protected data
for review. Follow progress in Background Activity or Utilities > Queue.
A successful save or queued job does not prove that every file was written.
A clean Metadata Sources card has no permanent file action.

### Review and recovery

1. When **Review comic files** appears on Series Details, inspect the affected
   files. Use **Review issue** for conflicting values. A Rescan report concerns
   the files it registered, not all other issues in the series.
2. For an explicit field update, select fields, choose **Preview comic files**
   and review the per-file differences. A preview does not change the comics.
3. Choose individual ready files or **Select all ready files**, then confirm
   the update. The internal write request needs the preview job ID and a
   nonempty list of exact issue IDs. This is not a public API operation.
4. Closing the dialog leaves the job running. For a paused job choose
   **Resume preview** or **Resume update**. A completed preview still requires
   separate approval. Cancellation stops unfinished work, not completed writes.
5. Use **Retry unfinished files** only when offered. Retry retains the original
   operation IDs and approvals; completed targets remain in the report. A
   cancelled preview or changed evidence requires a fresh review. If a
   publication cannot be verified, keep its reservation and investigate
   the issue's Library File rather than retrying the old batch.

For a size-only block on an eligible sync, **Allow once and sync** covers
the reviewed operation. **Allow for this file and sync** also remembers the
verified file for [Rescan](SERIES_RESCAN.md). Neither changes the global limit
or waives other checks. Replacements need fresh approval.

## Boundaries

- Manual fields: series name, publisher, language, publication format, sort
  name, start year, series volume, total volumes and alternate publication
  titles. Start year and series volume are not issue dates or issue numbering.
- Automatic synchronization also projects inherited genres to both XML files.
  An explicit issue list, a protected blank or contrary file evidence stops
  replacement. Do not turn a default into a saved issue edit. Keywords stay
  in the library and eligible series sidecars, not the comic XML.
- Issue count is not a selectable propagation field. Refresh can advance
  ComicInfo `Count` and MetronInfo `Series/IssueCount` together when the
  saved catalog is complete and verified, both values match a smaller
  count Pullbox previously published, and the managed comic still matches
  that publication's SHA-256 and identities. If a legacy import supplied only
  ComicInfo's count and MetronInfo omits the count, advancing both also requires
  the original import checksum, the verified import record and exact verified
  Metron series and issue IDs. A present MetronInfo count cannot use this
  exception.
- Without a writer receipt, an older count can also advance when the saved
  registration identifies this series, issue and number, the file matches
  its saved SHA-256, and the XML identifies the exact verified series and
  issue from the same provider. The catalog must be complete, verified and
  unlocked. ComicInfo must supply the smaller count; MetronInfo can omit it
  or agree. Pullbox rechecks the registration and catalog before replacing
  the file. This rule cannot lower counts, bypass a pack receipt or resolve
  two different embedded counts. No file count changes the library catalog.
- A standalone registration can use the original SHA-256 from its saved
  path and size signature when there is no later file checksum. That fallback
  is not valid for imports, conversions or metadata publications. With no
  saved checksum, review the count in Edit metadata or check eligible copies
  under **Utilities > Library Records > Reconcile library metadata > Legacy
  file checksums > Review current copies**. Confirm only a copy you trust,
  then synchronize again.
- A provisional ComicInfo import can regain a missing publisher prefix in the
  series title, or drop a trailing " - Volume" on a volume run. Both Comic Vine
  IDs, the issue number, start year, publisher and original import title must
  match. Pullbox checks the registered checksum and original link history.
  This is not a general title alias or a change to the library title.
- Publisher spelling checks use the same verified title as the preview.
  On an identified issue, a saved GCD Local parent and its reviewed imprint
  or cover brand can also explain an old publisher label. This does not make
  the label a global alias. A locked publisher, different imprint or conflicting
  publisher ID still needs review. Sync does not reassign the ID.
- A verified one-shot or limited series may keep its specific format even
  when tracked as Standard. For a volume, both XML files must identify a trade
  paperback and the publication details must confirm a compatible collected
  edition and binding. A missing binding or conflicting hardcover stays in
  review. These file corrections do not reclassify the series.
- A series refresh can catch up an older `series.json` count when its saved
  series identity, count and provenance match the earlier library snapshot
  in a finalized publication. Other metadata differences and pending file
  operations still block replacement. Issue refresh does not write sidecars.
- **Total volumes** writes only MetronInfo's series volume count. A missing library
  value does not erase an embedded count. To remove it, erase **Total volumes**
  and explicitly lock the empty field, save the series
  change, then preview and approve the affected comics.
- **Alternate publication titles** writes the ordered titles and their languages under
  `MetronInfo.xml`'s `Series/AlternativeNames`. The same title in different languages
  is distinct; an omitted embedded language means English. An exact match keeps its
  original resource ID, and a new title never receives a guessed ID. If a replacement
  would discard an ID, or the list is ambiguous or annotated, that comic is left alone.
  For a blocked ID, **Protected titles and languages** lists the missing title/language
  pairs, not the IDs. The row opens the series editor without saving or carrying
  over the previous write selection. Keep those entries there, save, and run a new
  preview before approving any write. If an entry cannot be shown within the editor's
  limits, the preview reports how many were omitted; the comic remains blocked.
  An empty library value does not erase embedded titles unless you explicitly cleared
  the field in the series editor. Selecting only this field preserves the original
  `ComicInfo.xml` bytes. It is unrelated to alternate names used for matching downloads.
- Only registered managed CBZ files with verified issue/series bindings
  qualify. Explicit field propagation needs a reconciled XML pair. Automatic
  synchronization can complete a missing document through the guarded issue
  writer when additive and safe. Otherwise review the issue; do not invent
  missing metadata.
- Reference-only files, read-only roots, native archives requiring conversion,
  unfinished import/rollback work, identity disagreements, unsupported XML and protected
  issue-level corrections remain unchanged and receive per-file explanations.
- Issue titles, summaries, dates, IDs, credits, reading state and other unselected
  metadata are not refreshed. Series description never becomes issue summary.
- No folder scan, provider fetch, download, conversion, rename, move, library-wide
  utility, story arc copy synchronization or series.json write is performed.
- The bounded preview supports up to 10,000 registered issues in one series.

## Safety Contract

The existing FILE_METADATA executor, staged paired writer, mutation admission lock,
source fingerprints, verified archive manifest and publication journal are reused.
The optional journal propagation mode contains selected fields and exact canonical
snapshots. It checks the staged pair against both the original source projection
and its own idempotent projection before publication. It cannot carry import-owner
authority or change canonical values. Finalization updates only library-file
accounting, not shared series/issue metadata or baselines, so sibling approvals
remain valid. Historical journals without this mode retain their existing behavior.

Completed import history does not prohibit later metadata edits or conversion.
Successful writes retain an edit marker alongside the original import evidence.
Import rollback preserves edited files, their library records and dependent series
state instead of deleting them or moving their parent folder. The rollback result
reports intentional preservation separately from work needing repair. Previews,
no-ops and failed writes do not claim a completed edit. An unfinished publication
preserves its target and parent until recovery establishes its outcome.

For failed download-client handoffs with an existing paired publication,
**Post-processing History > Finish recovery** verifies the registered managed
copy against the output SHA-256. A filesystem remount may change inode numbers,
but the path, root, issue, verified identities, size, mtime and mode must still
match. New verified links are allowed. Recovery rechecks the current file under
the publication lock, records file evidence and finishes the download together.
It never republishes the archive, replays historical metadata, touches the
download source or writes the sidecar. Mismatches keep the reservation.

Tests cover selected scope, stale approvals, explicit selection, CSRF, protected
files, page preservation, no-op previews, journal recovery without rewriting,
SQLite/PostgreSQL parity, theme/mobile modal bounds and visible progress.

## Planet Atmos Testing

On the October 20 home-server snapshot, issues #5 and #6 qualify directly. Removing
the historical import lock reveals existing prerequisites on #1-#4: #1/#4 need
the issue metadata workflow to review their old XML values and establish a paired
document, while #2/#3 contain GCD issue IDs 2837770/2846553 that are not verified
library links. Their ComicVine/Metron links are already verified; repeating those
links does not resolve the extra GCD identity. Verify the GCD series/issue mapping
before attempting their writes, then preview propagation again. Do not detach import history
or bypass identity validation to make the test pass. Real-file checks use private
copies, not production writes or rollback. The private-copy #1/#4 review/write and
propagation check preserved all pages, sidecar state and library records through
the affected rollback actions. Synthetic SQLite/PostgreSQL coverage exercises all
shared workflows independently of these real-file prerequisites.
