# Series Folder Rescan

The series detail **Rescan folder** action reconciles local files with the existing
issue catalog. It is separate from metadata refresh and library organization.

- Scans only the configured series folder and its subfolders, plus individually
  registered paths for that series. It never scans those other paths' parent
  folders or an entire library root.
- Inspects archives off the event loop using the shared safety, content, local
  metadata, conflict, and semantic matching helpers. No metadata-provider calls
  are needed. Exact issue-number text preserves lettered and fractional issues.
- Plans the complete candidate set before registration. Ambiguous copies, foreign
  series, weak matches, unsafe archives, one-page archives, and recently modified
  files require review instead of being silently chosen.
- In a shared folder, Rescan excludes another series' owned, managed edition
  only when its saved publication belongs to that issue and its path, library
  root and checksum still match. Rescan the owning series to reconcile that
  edition. An unregistered file or a changed checksum is never excluded this way.
- Rechecks source signatures, root policy, catalog identity, current ownership,
  active imports, and downloads before registering a file. A nested library root
  has its own policy, even if it is disabled or managed-only.
- Verifies a known checksum before matching by name. A unique checksum can
  identify a moved copy even after a rename, provided the previous path is
  missing and the issue, edition and root checks still pass. Repairs keep the
  registration ID and storage mode. Conflicting, duplicate or unavailable copies
  do not cause ownership loss or trigger downloads.
- Registers a new comic as managed only with verified embedded issue identity
  in its configured managed series folder. The root must permit managed writes
  and the file must be private and writable. Registration retains the original
  embedded metadata and checksum. A filename or sidecar alone cannot grant
  write access. Otherwise eligible files can be referenced where allowed;
  existing references stay referenced.
- Registration never moves, renames, converts, overwrites or deletes a comic.
  A separate, opt-in metadata job can update eligible managed files.

## Renames and Rollback

Library Rename, Series folder rename and Mass Rename keep the same registered
file and issue IDs. Before changing paths, they retain an existing file hash
or carry forward the expected checksum from a verified conversion, import
placement or documented enrichment output. They do not hash the current file to establish
ownership, change the original import evidence, or transfer path-specific size
approvals. Rescan verifies the actual bytes at the new path.

Library Auto Rename and Mass Rename use each library's effective templates.
Folder templates are relative to the library root, so a folder can move even
if its final name is unchanged. Manual browser renames stay in the same parent.
The server rebuilds previewed destinations before applying them. It rejects
stale selections and excludes missing, referenced or ambiguous items and
occupied destinations from the actionable count. The queue publishes each
move with its path updates and rollback record, not in the preview worker.

Mass Rename rollback uses the same path updates in reverse. It cannot overwrite
an occupied name or rename a referenced copy. New folder jobs record the
folder identity and a digest of the tree, including relative names, entry
identities, file contents and link targets. Links are never followed. The
worker reads the files outside the database lock, then the mover rechecks
the tree's stat information before publication. This lets a file rename
and its undo change directory timestamps without blocking a later folder
undo. A changed tree or replaced folder still blocks rollback. Older jobs
without a tree digest retain their original identity checks.

## Integrity Check and Conversion

Rescan, Integrity Check and conversion use the current registered checksum
first, then a completed conversion bound to the current registration, then
a verified post-import metadata write, then the original placement checksum.
These checks are local and do not fetch provider metadata.

Quick and Deep Integrity Check report archive health separately from checksum
agreement. A readable but changed file gets a warning. Checking a file never
replaces a saved checksum or establishes a missing one. With quarantine enabled,
only confirmed damage to a managed primary file with a matching trusted
checksum can move it to Trash. Unregistered files, references and issues with
additional copies stay in place. A missing file, unsupported format, reader
limit, access error or file changed during inspection is not confirmed damage.
Quick and Deep count visible reader pages, never catalog or XML page counts.
Deep also checks individual pages. Report only is the default.

Quarantine rechecks ownership and carries forward protected cover choices,
chapter references and synchronization and conversion history. Optional
replacement searches run only for the affected issue, after commit, subject
to the usual automatic acquisition checks. They never widen to the series.

Library Convert, File Type Converter and Mass Convert stop before conversion
if a known checksum disagrees. On success they register the final output
checksum and page count on the same library file, including when the path
stays the same. Original import evidence is retained. A subsequent Rescan
checks the converted bytes, not the original archive.

Mass Convert previews and queues CBR, CB7 and PDF files by default. Existing
CBZ files require **Advanced options > Repack existing CBZ files** for each
job. Repacking preserves the path and saves the original in Trash. All jobs
verify the output before replacing the original, even with synchronization
disabled. If the eligible file selection changes before dispatch, preview
again rather than converting a different set of files.

**Synchronize metadata** requires a managed file linked to an issue. Mass
Convert checks that specific copy using the existing-file reconciliation
rules before staging ComicInfo.xml and MetronInfo.xml together. Verified
collections use CollectionTitle without turning the title into a new story.
Conflicting files stay untouched for review in Edit metadata; other files
can finish. With synchronization off, conversion preserves embedded metadata
without applying library values.

For a CBZ repack with synchronization, a saved metadata size approval applies
only to the approved copy and limit. Pullbox verifies the original checksum
and checks the approval again before publication. A verified repack or rollback
updates the approval for the new checksum without expanding its scope or
restoring revoked approval. This does not change the global size limit.

Queue and History show the affected file, review reason and an issue link
when a match is available. Recovery verifies the published CBZ and backup
before restoring rollback details. Unverifiable conversions are marked failed
for inspection, not replayed.

## Historical Checksum Recovery

For older conversions that omitted the library checksum, Pullbox can compare
the file against the output SHA-256 recorded at conversion time. The completed
record must match the owned file, issue, managed root, path, size and recorded
modification time. A remount can change the device and inode. A detached,
ambiguous or rolled-back record, a scan result or a filename alone cannot
establish a conversion checksum.

New managed files and authorized replacements record the SHA-256 of the
final artifact at registration. A verified deferred metadata write advances
that checksum without replacing the original import proof. Re-registering an
existing file does not reset a missing or disputed checksum.

**Utilities > Library Records > Reconcile library metadata > Legacy file checksums**
offers two reviews. Neither review approves a [file synchronization](METADATA_DATA_CONTRACT.md#synchronize-library-metadata):

- **Review legacy checksums** distinguishes verified conversions, older
  imports without a recorded output checksum and verified AirDC++ transfers.
  For transfers, Pullbox checks the registration, size and completed transfer,
  then uses `rhash` to compare the Tiger Tree Hash with the recorded TTH and
  SHA-256 with the deep integrity check. Missing tooling or a mismatch blocks
  confirmation. No download is retried or marked successful.
- **Review current copies** is for managed files with registration evidence
  but no original checksum or competing history. Rescan, archive integrity
  and page count checks must pass. Review each copy individually before
  trusting it. This establishes a baseline for future checks, not proof
  of the original contents. Known checksum mismatches are never eligible.

Confirmation rechecks the selected files and history before saving the
checksums. It does not rewrite archives, replace import evidence, enable
rollback of older jobs or reassign covers. No library-wide backfill runs.

## Utility Rollback

Convert and Mass Convert verify the saved backup and output checksums before
restoring the original. The queue rechecks the current file, issue, library
root and managed storage policy before moving either copy. A changed output,
changed backup, conflicting registration, occupied destination or missing
proof blocks rollback for that item. A path alone is not proof of ownership.

The original checksum follows the restored file. A manual cover choice on
a legacy file without an import signature follows a verified conversion and
its rollback only if the choice still belongs to that file. Unidentified
files stay unidentified. Rollback does not infer a cover from the artwork.

Undoing an Integrity Check report restores only the previous integrity
result. It cannot undo a rename, overwrite a newer check or change issue
ownership. Quarantine is separate: its rollback verifies the saved bytes
and checks that the file and issue are still available before restoring
the registration, page count, original metadata, naming and cover decision.

Interrupted Integrity Checks and rollbacks pause for review. Resume continues
unfinished items only. If a file registration or report changed while the job
was paused, run a fresh check instead. History offers rollback only for jobs
with saved recovery records, not older scans or untracked files.

Quarantine rollback requires space for a temporary copy beside the original.
Keep the Trash copy until the restore commits. After a restart, Pullbox verifies
both copies and the saved file identity before finishing the restore. A new
file at the original path is never adopted just because its bytes match.
If only part of a rollback succeeds, retry addresses only outstanding items.

## Database Check

Database Check scopes a preview to one enabled library root. It skips nested
roots, hidden staging folders, Trash and Story Arc placements. Untracked files
must pass Rescan identity and edition checks before registration. Otherwise
**Review in Import** opens the folder in place without starting a scan.

Metadata relationship checks are library-wide and report-only. They never
change provider links, story or variant records, or descriptive fields.
File detail updates are scoped to the selected folder and rechecked per file.
They update registration details only, not the comic, embedded XML or catalog
page count. Files without a trusted checksum or required size approval stay
out of the repair plan.

**Remove record** is opt-in. The default is **Skip**, including when a
registered file is missing. A missing folder, uncertain checksum, competing
copy or possible move is not proof of a lost file. A verified move repairs
the existing registration instead. Removing a registration never deletes
physical files or purges Trash. Monitored issues return to Wanted unless
manually skipped; unmonitored issues return to Skipped.

Database Check rollback uses the recovery data in Utilities history. Keep
the job until recovery is complete. Return missing or moved comics to their
original paths before rolling back. Pullbox checks the bytes, location and
ownership again; rollback does not move files or replace a newer acquisition.
Changes to provider identities, chapter membership or digital cover choices
can invalidate the preview or stop rollback. Restoring a missing registration
reconnects its detached synchronization and conversion history only if every
record is unchanged and unclaimed. It never replays those operations.
Retrying a partial rollback only revisits outstanding items. Older jobs,
warning-only checks and corrections to invalid root assignments do not have
a complete recovery record. Run root corrections separately. A file root
correction verifies the checksum and changes only the root assignment.

## Comic File Synchronization

When **Settings > Metadata > Synchronize comic files** is enabled, completing
a rescan queues one file metadata job for newly managed CBZ files and verified
managed moves. The job uses saved metadata, not provider requests. It does not
target unchanged siblings, references, administrative repairs, missing files
or files requiring identity or size review. A paused scan retains its completed
items. Cancelling a scan does not enqueue a follow-up.

Before writing, Pullbox rechecks the setting, ownership, managed folder, root
policy and checksum. The paired writer applies its normal conflict, publication
recovery and file-specific size checks to ComicInfo.xml and MetronInfo.xml.
Approving a single rescan is not permission to write an oversized comic.
An immediate repeat scan can recognize a completed managed write by its saved
size, modification time and checksum without admitting a new file still copying.

File registration and XML results are separate. **Review comic files** in
Rescan results opens the matching synchronization report. Review conflicting
values on the issue; a blocked write does not undo its registration. If a
later job has replaced the report, check Utilities history.

## Progress and Review

`series_rescan` uses the durable utility queue and shared background activity
projection. Initial inspection is indeterminate until the complete candidate set
is known; registration has measured progress. Each result is saved as a job item.
The series dialog shows added, repaired, unchanged, and review counts, with paged
exceptions. **Review in Import** opens an explicit single-file, keep-in-place
import for the existing matching and safety-review controls. This action does not
approve or bypass safety findings. Files still being copied or on an unavailable
mount should instead be rescanned after the source is stable.

The issue panel updates in place on completion, without replacing the page. Jobs
continue when the dialog is closed or the user navigates elsewhere. Saved reports
are also retained in utility history. A repeat click reuses the active series job.

The additive migration `o6i7j8k9l012` extends the utility job-type constraint. No
catalog or ownership rows are backfilled. Downgrade requires removal of rescan job
history first rather than silently reclassifying or deleting its records.

## Regression Coverage

`test_series_rescan.py` covers source preservation, referenced registration,
idempotence, stale ownership/link repair, duplicates, exact letter suffixes,
one-page/unsafe archives, unavailable roots, linked files in mixed folders, active
downloads, durable queue execution, report counts, and duplicate start requests.
`test_rescan_ownership.py` and `test_rescan_sync.py` exercise checksum-based
relocation, managed admission, nested roots, paired writes, permission changes,
conflicts and repeat scans on SQLite and PostgreSQL.
`test_rescan_qualification.py` checks imported editions through rollback,
independent hardcover and paperback ownership in a shared folder, all six
supported file formats, and pause/resume across the synchronization handoff.
`test_rescan_rename.py` exercises shared-folder editions after file and folder
renames, rollback, changed files and deferred import enrichment.
`test_conversion_checksum_recovery.py` covers conversion evidence after
remounts, older imports, rollback, stale confirmations and same-size edits.
Migration coverage preserves dependent history. Browser coverage exercises
progress, completion, saved results, keyboard focus, and stable page identity.
