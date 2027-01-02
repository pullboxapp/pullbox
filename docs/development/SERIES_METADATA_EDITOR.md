# Series Metadata Editor

Edit the series record here. For issue-specific properties use the
[Issue editor](ISSUE_METADATA_EDITOR.md). For bulk updates use the
[library utilities](METADATA_DATA_CONTRACT.md#read-and-write-boundaries).
A save can also queue [file updates](SERIES_METADATA_PROPAGATION.md).

## Publication classification

The internal Series and Issue detail responses include a read-only
`classification`. A book can be a collected edition, an omnibus and a
hardcover at the same time. These facts are distinct from legacy types used
for import, tracking and naming. Standard does not establish a binding, and
a numbered book is not the series run. The [public API](API_V2.md) has a
separate response contract.

The `publication_classifications` table stores normalized observations and
original labels per verified provider link and source. Deleting the link
deletes its observations; stale or superseded revisions are not used.
GCD supplies publication type, publishing format and physical details.
Metron supplies its series type. Comic Vine can supply a format or book
designation in place of an issue title. LOCG can supply edition suffixes
and physical details separately. These observations describe catalog entries,
not which printing or file the user owns.

The classification response summarizes evidence, provenance, inherited
fields and disagreements without contacting providers or writing data.
Provider priority ranks eligible observations; this projection does not
replace accepted values at display time. Explicit issue values and protected
blanks take precedence over defaults. Keep unresolved evidence separate from
editable fields and do not infer ownership from a classification.

## Standalone LOCG editions

The series card shows only the LOCG parent ID and links to the series page.
The issue card links to the exact edition using its publication ID. Multiple books can
reference one parent without claiming its catalog, adding sibling issues or
changing a library folder. Unlinking targets only the selected publication.

On startup Pullbox checks older, confirmed standalone selections offline.
A parent ID must match the saved confirmation event. Search and What's New
caches can supply an unambiguous address for that ID, not a new identity.
If the series address is unavailable, the ID remains visible and the next
verified issue detail page can provide the missing link.

Refresh and Fetch provider values can use the verified parent page for
language, genres, keywords and a description. Automatic refresh only uses
the parent description to fill a gap. The parent title, publisher, dates,
format and issue count do not replace the book's own values.

## User Workflow

Open **Edit metadata** from series details and edit fields directly. A field's
chevron compares values from verified linked sources and eligible `series.json`
files. Each choice names its source; focus or hover a truncated option to read
the full value. Choosing copies it into the editable draft, without changing
the lock or priority. Untouched fields are not submitted as corrections.

Opening reads available local catalogs and the last successful API comparison
without contacting remote providers. **Fetch provider values** requests series
details for the verified, enabled API links. It does not refresh the library,
change issue catalogs or replace any draft. The floating dropdown lists each
source on its own row, even when two sources offer the same value.
Each verified `series.json` offers at most one choice per field. The public field
takes precedence over legacy aliases. A missing field can use its value in the
verified Pullbox snapshot; an explicitly blank or invalid public field cannot.
Title uses only `name`, then `title`, then `series`, and alternate publication
titles use only the verified snapshot. When several managed folders supply a
file value, their choices remain separate and identify the folder.
Failed requests show a source notice and do not overwrite the last successful
comparison. These observations are bound to the verified link, have a checked
timestamp and are independent of the temporary API response cache.

Expand **Alternate publication titles** at the bottom of the editor to edit
titles and their languages. Search by language name or two-letter code. Use the
arrows to reorder titles or the trash icon to remove a row. Collapsing the
section keeps the draft. These titles are separate from **Alternate Names**
used for search and import.

The lock to the right of each editable field disables value editing and protects
the saved value from provider refresh, even when blank. Unlock before typing or
choosing a file value. Editing or clearing the field never changes its lock;
leave it unlocked to allow later provider updates, or lock explicitly before
saving. Required fields cannot be cleared. Undo, beside the lock, restores the
saved value without changing the lock. A lock-only change is undone by toggling
the lock back. The footer counts each changed field once. **Save changes**
validates and saves the draft in one action. If the
library or selected destinations changed since the form loaded, nothing is
saved. **Review latest values** reloads the saved values without discarding
the draft. Saving still requires a fresh server check of the exact edits and destinations.

The editor does not expose legacy Type or bulk issue reclassification.
**Series volume** identifies the run and **Total volumes** is its catalog
count of volumes. A book's **Volume designation** and **Volume number**
belong on the issue, not the series. Use **Alternate Names** for search
aliases, not alternate publication titles or the publisher.

Read **File synchronization** before saving. **Settings > Metadata > Refresh
policy** controls **Synchronize series.json** and **Synchronize comic files**
independently. Either, both or neither can be enabled. The first controls
eligible managed sidecars; the second can queue updates to managed CBZ files
when shared fields change. Disabling sidecars alone does not prevent comic
updates. See the [destination matrix](SERIES_METADATA_PROPAGATION.md#operator-workflow).

**Saved source** beside a library value identifies where that particular value
came from, not every provider linked to the series. It can name a provider,
cached LOCG release data, embedded XML, or a value calculated by Pullbox (such
as issue count). Every editable field shows this line. Saved manual corrections
show **Custom**, whether locked or unlocked. Blank fields and values without
a recorded source show **None**. Editing or previewing a new value does not
change the source shown for the currently saved value. **Selected source**
identifies a pending provider or `series.json` choice. Saving that choice
records its source even if the text already matched. A further manual edit
removes that selection; locking and unlocking do not.

GCD Local and GCD API notes are plain text in the editor, the compiled preview
and the written `series.json`. For example, `R&D` stays `R&D` and a literal
`&amp;` stays `&amp;`. Existing
sidecars are not rewritten on opening the editor. An approved write updates
eligible managed folders only; custom JSON and keep-in-place folders are preserved.

### Unlink and relink a provider

In **Metadata Sources**, choose the unlink icon beside a verified provider.
The preview lists affected issue matches, series fields, existing
`series.json` files and changes to each comic's XML. No provider request,
download or library edit is needed for the preview. Cancel leaves everything
unchanged. The series name, local edits, locked fields and independent matches
stay. A match supplied only by Metron may also be removed; review the list
before choosing **Unlink provider**.

Pullbox checks the current records and managed files against the preview before
writing. Resolve conflicting identities, unfinished recovery, or unsafe files
first. Each changed comic is published separately; if interrupted, completed
changes remain. Review recovery and preview again. The series link stays until
the dependent issue changes have completed.

Unlinking stops automatic reattachment of the exact match. If you unlinked
by mistake, choose **Link provider** and confirm the same series again.
This restores the connection, not a previous file version. To restore an
individually removed issue match, confirm it on the issue page after its parent
series is linked. A new review still checks ownership and provider evidence.

### Refresh priority

Refresh chooses each supported field separately. Pullbox uses the first usable
value in **Settings > Metadata > Metadata priority**, including enabled LOCG.
An advanced order takes precedence for its domain. For example, LOCG can
supply an issue's summary and credits while Metron supplies its Content rating.
Lists such as credits are selected as a whole, not combined across providers.
Check **Saved source** under each field in **Edit metadata**.

Linking checks only newly linked providers. Their values can fill gaps or
replace lower-priority managed values, but a missing or unavailable source
doesn't demote a saved higher-priority value. A locked field stays locked,
even if blank. See [Issue metadata](ISSUE_METADATA_EDITOR.md) for the
additional checks on prices and barcodes.

Up to two series can synchronize at once. Each series advances one step at
a time. Different providers can read independent catalogs or supply different
fields at the same time. A local catalog and its API fallback are still tried
in order. Response speed never changes which source wins a field.

Background lookups share one slot per source. An interactive search or edit
gets the next turn ahead of queued background reads, not ahead of a provider
cooldown. For an issue lookup with a temporary provider wait, Pullbox saves
verified results from available sources and continues checking other issues.
The issue is counted as complete only after its outstanding checks finish.
The stored retry checks the exact provider link again, including its revision.
Changing the link requires review. The series' comic-file stage follows the
issue checks. Pause, resume and cancel still apply to the entire series job.

Use **Background Activity** or **Utilities > Queue** for progress, provider
waits and controls, whether you started a refresh or linked a provider.
**Metadata Sources** shows exceptions such as failed lookups, unconfirmed
matches and files that need review, not routine job updates.

Request spacing and rate limits resume automatically without using up retries.
For a temporary outage, Pullbox retries up to three times, waiting at least
one, two and four minutes, or longer if the provider asks. If those retries
fail, **Metadata Sources** identifies the provider and links to its settings.
After checking access, choose **Resume** in **Background Activity** or
**Utilities > Queue**. This continues the same job and respects any remaining
cooldown. Jobs already paused before the update also need **Resume** once.

Series refresh also considers publisher-scoped imprints, country, publication
frequency and notes, color, dimensions, paper stock, binding, year certainty
and complete keyword lists when the linked series details supply them.
Certainty applies only to the corresponding year. Issue frequency and
individual story genres are not series facts. Verified series evidence can
contribute genres and keywords. Alternate publication titles are not search
aliases. See [field ownership](METADATA_DATA_CONTRACT.md#field-ownership-and-normalization).

New series with both Comic Vine and GCD identities can use a verified publisher
relationship when both local catalogs are enabled. The series titles and start
years must agree, the two publisher IDs and names must match a reviewed pair,
and every GCD base issue must confirm the same publisher-owned brand group.
For imprints, that group must identify the reviewed imprint. For a cover brand,
the group must identify the publisher itself and every emblem must match a
reviewed ID and name. For example, both Storm King Comics and its Ten Year
Anniversary emblem identify Storm King Productions without creating an imprint.
The series publisher retains the exact cover labels as evidence through refresh.
The individual issue's cover brands and indicia publisher remain separate.
Conflicting values or missing evidence leave the original selection intact.
This is not a global alias: a label can publish independently on other series.
For existing series, **Utilities > Library Records > Reconcile library metadata** offers a separate
**Apply selected relationships** action. Only verified series can be selected.
The preview expires after 15 minutes and is bound to the operator. Apply checks
both local catalogs again before locking the selected series. Changes to the
preview, saved metadata, locks or provider identities invalidate the selection.
Publisher and imprint references and the corresponding series metadata are
saved together. This does not rename publishers or change issue imprints,
indicia publishers, cover brands, provider links or files.

The separate **Publisher names** preview handles built-in spelling rules.
When a shared name change keeps the same publisher ID and the only obstacle
is a publisher lock, the preview lists the locked records and the total
affected series and Story Arcs. **Select all** never includes these changes.
Confirm one spelling at a time to update the shared name and its saved
comparisons while preserving every lock and source. A changed preview requires
fresh confirmation. This cannot merge publishers, move a locked record to
another publisher or override an identity or imprint conflict.

The **Imprints** preview compares explicit series and issue imprints
against the spelling rules for their publisher. It excludes inherited values
and blank fields. When a verified series relationship is still pending, the
preview identifies it as a prerequisite, not as an approved issue change.
Locked or unverified differences are held for review. Apply the publisher
relationship first, then review the updated issue proposals. **Apply selected
imprints** rechecks the signed preview and changes only the selected records
and saved metadata. It reuses or creates the exact imprint under the current
publisher without renaming shared rows, changing provenance or writing files.
Neither publisher form selects or applies issue imprint changes.

Story Arc refresh also considers sort title, language, first publication year
and its certainty, disambiguation and catalog notes. This does not change
which provider supplies the chapters or how the reading order is approved.

To change which linked provider supplies a series description, open
**Settings > Metadata > Advanced domain priorities**, enable **Use a separate
order for Core metadata**, move the preferred provider up, and save. On the
series page, choose **Refresh metadata**, then **Edit metadata**.
Under **Description**, check the displayed value and its **Saved source**. The separate
order changes core priority without editing the global setting or granting
permission to rewrite comic files. Turn it off and save to use global priority again.

If another linked source can supply a complete issue list, **Refresh metadata**
can still succeed during an outage. **Series partially refreshed** in
**Metadata sources** identifies the unavailable source and what to do next.
The separate `series.json` report describes only folder writes. If no source
can supply a complete catalog, the refresh stops before changing the library
or writing sidecars. Bring the source back or wait for its reported retry
interval, then refresh again. A healthy refresh clears the source warning.

Locked corrections and intentional locked clears survive provider refresh. Removing an
override keeps the current value until configured refresh supplies a replacement.
To return a corrected description to provider control, unlock Description,
save the change, then refresh the series.
Missing source values cannot silently erase data. Required values cannot be
cleared. User choices remain available after validation errors.

If the editor cannot confirm a save, use **Check saved values**. This reads
only the library and shows each reviewed field beside its saved value and
current override status. A matching value is not proof that this particular
request saved it. No job is created and no sidecar is checked or written.
If sidecar synchronization is enabled, **View sidecar jobs** opens Utilities. To apply
another edit, choose **Review changes again** to preview the retained draft,
then explicitly apply it.

**Add Series** and **What's New > Find & Add** offer **Create series.json in
the new folder**. The choice applies to that add only and starts unchecked.
Only after the series and catalog commit can the writer create the file, using
the new folder's recorded identity and the saved provider identities. An
already-tracked series, pre-existing sidecar, replaced directory, changed
identity or active import never triggers a replacement write. If output is
blocked, **Review series folder** opens the saved series for sidecar review;
do not repeat Add. Import review and automatic Watch additions do not use
this one-time choice. There is no public API operation for adding a series.

On manual **Refresh metadata**, **Synchronize series.json** controls updates
to eligible managed folders from the saved snapshot. This setting does not
govern comic XML, scheduled refresh, import or an explicit Synchronize review.
Unchanged sidecars are not rewritten.

Checking a provider again can advance the library's observation time without
changing its metadata. That alone counts as **already current** and leaves the
sidecar's bytes and modification time untouched. A changed value, verified ID,
field source, provider-supplied revision date, or user override still counts as
a change. An explicit editor save still publishes its reviewed provenance;
recovery continues to check exact file contents, not this comparison.

If a folder is skipped, **Review series.json folders** opens the existing
read-only preview. It explains each folder's status, including files kept in
place. After correcting a writable folder, use **Write series.json** in that
preview; there is no need to contact a provider or repeat the catalog refresh.

Starting another preview clears the previous approval. If a write response is
lost, **Check series.json folders** reads the current files without writing.
**Up to date** describes what is on disk, not which request wrote it. Only a
fresh preview with remaining changes enables **Write series.json** again.

## Field Inventory

| Field | Scope and output |
| --- | --- |
| Series title and sorting title | Library and canonical sidecar; never renames folders or comics |
| Publisher and description | Library and canonical sidecar; does not edit issue summaries |
| Imprint | Use exact aliases within the selected publisher, such as Vertigo Comics to Vertigo under DC Comics. Issues with an unlocked, empty imprint inherit the series label without copying the value. Explicit issue imprints and protected blanks take precedence. |
| Start/end year and status | Series values. Year certainty is not editable separately; changing or clearing a year removes only its old certainty. |
| Distribution | Series default. An issue can override it or protect a blank. |
| Country and language | Standardize recognized values to ISO 3166-1 alpha-2 and ISO 639-1 codes. Display names are labels, not extra stored values. |
| Publication notes | Multiline series notes, separate from the description. |
| Genres and keywords | Independent lists. A genre cannot contain a comma; a keyword can. Both can supply issue defaults. Only genres can project to comic XML. |
| Series volume | Series run label, independent of a numbered book. |
| Total volumes | Positive integer in `series.volume_count`, distinct from issue count. Can project to MetronInfo. |
| Alternate publication titles | Ordered title/language pairs. Separate from search aliases. Eligible for the Pullbox sidecar snapshot and guarded MetronInfo propagation. |
| Legacy type, format, publication frequency and physical descriptions | Retained for compatibility or evidence, not Series editor controls. Edit physical details and printed frequency on the issue. |
| Issue count | Protected catalog value; editing metadata cannot create catalog rows |
| Provider IDs and cover artwork | Protected; use validated provider linking or artwork workflow |
| Aliases and safe custom JSON | Preserved; not a raw JSON editor |

Genres and keywords each accept up to 128 distinct entries of up to 255 characters.
Choosing a list replaces that field only. Its source and refresh lock are independent
of the other list. Sidecars store ordered JSON arrays. A change to an
inherited list is not a manual edit to each issue.

## Safety Boundary

The editor does not move, convert, rename, download or delete comics, change
ownership, reset progress or rewrite import history. Mixed folders, referenced
files, read-only roots and active mutations retain their write protections.

One reviewed series snapshot supplies the canonical metadata and sidecar output.
Revisions, identity and destination evidence are rechecked before publication.
Each sidecar uses the existing atomic publisher; multiple files and the database
are not one atomic transaction. Results must distinguish a saved library record
from completed, blocked or still-pending sidecar writes. A retry must preserve
completed output and never silently broaden the approved destinations.

After Save, one outcome summarizes the library save and any unfinished or
skipped files; folder rows give the reasons. **Back** returns to the editor,
and **Close** dismisses the dialog. Reopening always shows the editor rather
than the receipt. Completed saves have no shortcut back to the receipt.
**View save progress** and **Review unfinished save** remain available only
for active or retryable work. Active or paused writes block a new
save. Closing with unsaved changes (Close, X, Escape, or backdrop) asks whether
to **Keep editing** or **Discard changes**. Discarding closes without saving;
the next open reads the saved values. Closing without changes needs no confirmation.

The library update and retained sidecar job are committed together. Sidecar work
uses the existing background utility queue. Closing the dialog does not cancel
it; cancelling stops unfinished sidecars, not the already-saved library update.
**Retry unfinished sidecars** rechecks the original destinations without applying
the library correction again. New retries retain the earlier folder results:
folders already written stay listed as **Written**, and a reference-only folder
stays listed as **Left unchanged** with its reason, even after reloading the page.
Neither kind of folder is written again. A new preview is needed to reconsider
a folder that was ineligible. An output published before an interrupted receipt
is recognized by its exact contents and is not rewritten. Changed library values,
folder ownership or unexpected sidecar contents require a new preview.

Safe unknown JSON content is retained. Invalid or identity-conflicting sidecars
are not overwritten. Choosing a file value as evidence does not authorize
repairing its source. [Comic synchronization](SERIES_METADATA_PROPAGATION.md)
is a separate background operation with its own eligibility and review rules.

Explicitly edited descriptive fields also update their recognized legacy JSON
aliases, including `summary`/`description`. Unselected aliases and unrelated custom
JSON are preserved. The ordinary sidecar exporter keeps its existing behavior.

## Focused Qualification

Qualify selected edits, explicit clears and resets, stale previews, partial
sidecar publication, retry/cancellation, split managed folders, reference/mixed
root exclusions and unchanged comic bytes on SQLite and PostgreSQL. Browser
checks cover modal bounds, standard controls, focus, all themes, progress and
unsaved-value retention. No PR or full CI is part of this private deployment.
