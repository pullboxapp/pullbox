# Single-Issue Metadata Editor

## User Workflow

Choose **Metadata Sources > Edit metadata** on an issue, even before
acquiring a file. Edit the accepted library record, not a provider's profile
or the raw XML. See the [field inventory](#current-field-inventory) for
editable fields, compatibility values and file projections. Use the
[Series editor](SERIES_METADATA_EDITOR.md) for series-wide facts.

A lock protects a value, including a blank, from refresh. Undo restores the
saved value without changing its lock. Closing with unsaved changes asks
whether to discard them. File updates depend on the save path and settings;
a library-only issue save rejects stale drafts and does not write files.

Opening uses local details, cached values and the last successful comparison
for each verified provider link. **Fetch provider values** asks enabled APIs
for current values under the matching parent series. If a provider times out,
is temporarily unavailable or rate limits requests, its previous choices
remain available with their original check time. Changing the issue or
parent link requires a new comparison. Retaining a comparison does not
authorize refresh to use stale or unverified evidence.
Choosing a comparison value records its provider or XML document without
refreshing or linking anything. **Selected source** identifies the pending
choice; **Saved source** changes only after saving. Choose a source again
to correct the attribution even when the text matches. Typing a correction
instead saves it as **Custom**. Changing the lock alone preserves the source.
See the [acceptance rules](METADATA_DATA_CONTRACT.md#the-twelve-rules) for
how provider choices, overrides, protected blanks and defaults interact.

### Publication fields and inheritance

**Publication type**, **Issue designation**, **Edition**, **Binding**,
**Construction**, **Distribution**, **Imprint**, **Genres** and **Keywords**
show the issue value when present. Otherwise, an unlocked field can show a
series default directly in the control. **Saved source** identifies the
series and, when known, its provider, for example **Series (GCD Local)**.
The dropdown contains only standard choices, not a second set of series
options. A list of multiple editions or distributions is not a single choice.
Imprints must belong to the series publisher. Genres and Keywords can use
verified story consensus when the series has no list.

If series providers disagree on **Binding**, **Construction**, **Publication
type** or **Issue designation**, that field stays unset unless the issue
has its own value. Other fields still inherit. Choose a value for the issue
or leave it unset to follow the series when the disagreement is resolved.
**Derived from library classification** identifies a value inferred from
how the library tracks the issue, not a saved provider value. A default
inferred from the series is labeled **Series (derived from library classification)**.

**Cover color**, **Interior color**, **Cover type**, **Paper stock** and
**Dimensions** follow the same rules only when the series description is
unambiguous. Unqualified color or paper describes the interior, never the
cover. For example, "Glossy cover; matte paper interiors" supplies both
fields. Conflicting cover finishes leave the cover unset without discarding
clear interior evidence. Dimensions must be a recognized size or a complete
measurement with units. An existing ComicInfo BlackAndWhite value takes
precedence over a series color. An inherited palette alone does not write a
flag to the comic; saving a locked palette makes it an issue value.

Opening the editor or saving an unrelated change does not copy a default
into the issue. Lock the displayed value to keep it on this issue even if
the source changes later. Clear an override and save unlocked to follow the
default again. To keep a field empty, clear it and lock it before saving.
Unlocking a protected blank allows inheritance again. Inherited genres retain
their separate file synchronization safeguards; keywords remain library only.

### Embedded evidence and compatibility

Pullbox selects ComicInfo.xml and MetronInfo.xml independently, ignoring
capitalization. A single copy at the archive root takes precedence over all
copies of that document in folders. Nested copies cannot supply missing
values, override identifiers or trigger a comparison with the root. Without
a root copy, Pullbox can read one nested copy as a fallback. Multiple copies
at the root, or multiple nested copies without a root, require review.
A malformed primary document never falls back to another copy.

When writing metadata, Pullbox writes the updated documents at the root and
preserves nested files at their original paths with their original contents.
The entire archive is still checked for unsafe paths and resource limits.
Disagreements between the selected documents or with the library still use
the normal review process. Library-only edits leave the archive untouched.

**Compare writer credits** appears when a managed CBZ has two plain writer
lists in one ComicInfo.xml, including the older lowercase writer tag.
Choose **First list**, **Second list**, or **Combine**. Combine keeps the
first occurrence of each exact name in file order. It does not infer aliases.
Select **Continue to editor** to correct **Creator credits** or resolve
other differences. Applying the final preview consolidates the lists and
syncs MetronInfo.xml. Neither automatic sync nor a library-only save chooses
a list or changes the file. Changing either list invalidates the review.

**Review provider IDs** appears when an otherwise identifiable managed CBZ
contains unverified provider IDs. Issue refresh can verify individual links
independently, but an unresolved ID still blocks automatic file changes.
New series links require corroborating series and issue cross-references
to verified Comic Vine records and a unique match in the native catalog.
An in-progress series synchronization never adds a new parent link.

A verified issue link takes precedence over an older, unverified observation
from the same provider. Opening the editor does not change the link, saved
snapshot or file. A different ID in the current comic, a new provider
response or a previously verified link still requires review.

Compare the issue under its linked series and confirm the provider match
before correcting a file. Linking alone does not edit the archive. For a
single conflicting MetronInfo issue ID, **Preview ID correction** shows
the old and verified IDs. **Correct provider ID** changes only that ID;
other field differences remain for normal review. There is no free-form
ID override, and a stale preview cannot authorize a replacement.

If the provider has no verified issue link, **Review provider IDs** can offer
**Preview ID removal** for a single unverified MetronInfo issue ID in a CBZ.
Both root documents must agree with the library issue number, and the file
must independently identify the verified series and issue from the same
provider. A primary ID cannot be removed if other IDs would be left behind
or resource IDs depend on its source. Confirm the exact ID and choose
**Remove provider ID** to change just that element. This does not link or
unlink providers, assign a replacement, or apply other metadata changes.
Automatic synchronization never removes an unverified provider ID.

**Verified file differences.** When Metron identifies both the linked series
and issue, an empty library volume need not erase the comic's series volume.
The Issue editor preserves it in MetronInfo, leaving ComicInfo's volume year
alone. Series refresh can fill a missing library volume from the provider;
editing one issue does not assign its volume to the series.

For a library publisher of Image, synchronization can use Image Comics in
both documents when that exact name and publisher ID 4 are already present
in the verified Metron document. This does not rename the library publisher.

**Publisher IDs.** Skybound is a cover brand, not an alias for Image Comics.
GCD Local must confirm the brand and its parent on this exact issue.
The parent can use an accepted spelling such as Image for Image Comics.
The file must identify the verified Metron series and issue. If Comic Vine
is primary instead, both documents must match the series ID, title and
issue number, and MetronInfo.xml must also contain the verified Comic Vine
and GCD issue IDs. This does not add a Metron link.

Choose the library publisher for both XML files, review the preview and explicitly
confirm removal of Skybound's publisher ID from MetronInfo.xml. Back clears
the confirmation. Keeping Skybound retains its ID. Neither choice changes
the shared series, provider links or other comics. A cover brand does not
create an imprint. An existing imprint is reconciled separately.

Automatic synchronization cannot remove or reassign a publisher ID. The
write endpoint and queued job both recheck the approved preview, the exact
ID and the local catalog evidence. Missing or conflicting evidence blocks
removal. Pullbox does not guess a replacement ID.

For **Cover date**, the editor and automatic cascade use provider priority
among providers that supply a complete date. An explicit first of the month
from Comic Vine or Metron is valid. GCD's index key is not a Cover date
choice unless a definite printed day agrees with it. Partial and uncertain
labels remain available as Publication date. LOCG release dates supply Store
date, not Cover date.

File synchronization checks existing evidence without a network request.
The first day of a month is not automatically a placeholder. When GCD Local
and Comic Vine Local lead the linked providers under **Core** priority, both
catalogs must independently confirm the saved Cover date and Store date for
the exact issue and series. The two dates can differ. ComicInfo must match the
saved Cover date, and MetronInfo must have the first of that cover month,
the same Store date and the verified GCD issue ID. Only the file date changes.
If ComicInfo identifies only the Comic Vine series, both documents must
identify that same parent, title and number. MetronInfo must use Comic Vine
as primary and identify both the Comic Vine and GCD issues. The registered
checksum must match the file, and GCD's printed date must agree to at least
the month. The index key can corroborate the saved day, not supply it.

The Comic Vine and Metron comparison still requires a shared Store date and
confirmation of their respective embedded dates: the Store date in ComicInfo
and the first of that month in MetronInfo. The winning source must match the
unchanged library Cover date. A missing ComicInfo issue marker needs additional
proof from the original import and matching provider IDs for this comparison.
Protected dates, missing evidence and other differences stay in review.

**Summary** stays editable. Editing it leaves the saved summary type, its
source and its refresh lock unchanged.

**Story arcs**, below **Appearances**, shows confirmed chapters from active
reading lists when the issue has no saved list or protected blank. The total
counts chapters in the tracked arc, not downloaded files. A chapter awaiting
identity or reading-order review is not inherited. Editing the issue's list
only changes descriptive metadata. Manage membership and order on Story Arcs.

Existing crossover labels appear here for reference. A compatible name and
optional positive number can be copied into the list. Pullbox does not infer
membership from those labels or convert positions like 003-B to 3.

**Series groups** are no longer shown in the Issue editor. Existing library
values and ComicInfo.xml's SeriesGroup tag are preserved independently. They
do not become Story arcs or change MetronInfo.xml's CollectionTitle.

**Alternative issue number** includes legacy numbering across series relaunches.
Enter the printed label, including leading zeroes or letters. The tracked issue
number and crossover position stay separate. Existing legacy numbers move here
when the field is empty and unlocked. Identical labels retain either lock.
If the saved labels disagree, including a protected blank, **Metadata Sources**
flags the issue. Open **Edit metadata** and choose which label and lock to keep.
That decision updates the library only. The comic stays untouched during review.

If a verified provider Summary ends with a separate paragraph such as
**LEGACY #281**, an empty, unlocked Alternative issue number can offer
**Legacy number from Summary**. Choose it to enter the number as a manual
edit. It is not selected automatically. The original Summary stays intact.
Inline mentions, competing labels and the tracked issue number are not suggestions.

**Final order cutoff** is the date when retailers must finalize orders.
It is separate from the cover, publication and store dates. It does not
schedule a download. The cutoff can be left empty, has its own lock and
is not inferred from release summaries or written into XML.

**Genres** has its own ordered list, source and lock. Choose a genre or add a
custom name. Changing Genres does not change Tags or Keywords.

**Keywords** is a library-only list. Enter one keyword per line, including
commas within a phrase, or choose a list supplied by the linked GCD issue
from GCD Local or the API. A single conflicting story or another printing
cannot supply the default. Choosing or clearing Keywords does not
change Tags, Genres or either XML document.

Use **Title** for the book name on a verified collected edition. A managed
file save can write the same descriptive title to ComicInfo.xml's Title and
MetronInfo.xml's CollectionTitle, keeping prefixes such as `Volume 1:`.
A binding or volume number alone is not a book name. When both the library
and ComicInfo title are empty, a plain CollectionTitle can fill an unlocked
Title. A different existing collection label, a protected blank and individual
Story titles are preserved. A rename follows the saved title only when both
documents still match it. Series groups and Story arcs remain independent.

The Issue editor no longer shows **Tags**, **Manga**, **Manga volume**,
**Main character or team** or **Summary type**. Existing values and locks
remain in the library. Editing other fields preserves these labels in
each XML file, even when their tag lists differ. Use **Appearances** for
Characters and Teams, and **Physical publication details** for Interior color.

**Review** is multiline text, separate from Summary, Notes and ratings.
Type a review or choose one from ComicInfo.xml. When comic synchronization is enabled,
Pullbox also writes this field to
ComicInfo.xml, not MetronInfo.xml. Scan information stays file-specific.

**Publication date** preserves the printed wording separately from **Cover date**
and **Store date**. Use the dropdown for a linked GCD Local or GCD API issue,
or enter a year, month, full date or printed label. For example, the editor
keeps `December 2009`, while Issue Details uses your date format and shows
only the month and year. Labels such as `Winter 2009` stay as written.
A date ending in `?` remains uncertain. This field is library-only: saving
it alone does not start a file job, even with comic synchronization enabled.

**Content rating** is one field. Choose a provider, library or embedded value,
or enter a label. The field displays known equivalents such as **Rated T+**
as **Teen Plus**. Choosing a source preserves its original wording and attribution
in the library. A community score is a different field.

If only ComicInfo.xml has **Parental Advisory**, **MA15+** or **Teen 13+**, synchronization
can fill an empty, unprotected Content rating from that document. The editor
shows this under **Auto reconciled**. Pullbox preserves the original spelling,
does not infer an age threshold and does not invent a MetronInfo.xml rating.
Conflicting labels and protected blanks still need review.

A provider's **Unknown** is comparison evidence, not a rating to apply during
automatic refresh. A person can still select **Unknown**. To recover an older
provider placeholder, Pullbox checks the verified series and issue IDs, both
issue numbers, the saved source and any protected choices. Matching native
ratings for Everyone, Teen or Mature can supply the library value. Everyone
or Teen in ComicInfo can also fill **Unknown** in MetronInfo. An approved
file rating must match both documents already. When only the library needs
the recovered value, automatic sync saves its source without rewriting the comic.
Teen and Teen Plus are different ratings, not spelling variants.

For a verified Metron pair with **Mature 17+** in ComicInfo.xml and **Unknown**
in MetronInfo.xml, sync can fill an empty, unprotected library rating and
write **Mature** to MetronInfo.xml. This requires an exact linked GCD Local
issue and no contrary rating in its catalog or retained Metron or GCD API
observations. A label such as **Teen Plus** still requires a choice.

With comic synchronization enabled, Pullbox translates the selected rating
for each document. Refresh can fill missing or Unknown values when the saved
rating is unambiguous. It won't replace a conflicting rating automatically.

| Content rating | ComicInfo.xml | MetronInfo.xml |
| --- | --- | --- |
| Everyone, Teen or Unknown | Same label | Same label |
| Mature | Mature 17+ | Mature |
| Teen Plus or Explicit | Not set | Teen Plus or Explicit, respectively |
| Adults Only | Adults Only 18+ | Adult |

Removing an existing rating requires confirmation. Clearing the field is
different from choosing Unknown: clearing removes both XML elements. Adults
Only also requires confirmation because the formats differ on the meaning
of Adult. Other unrecognized labels stay in the library without guessing
an XML rating.

**Cover prices** uses one price per line. Enter a two-letter country before
the amount, a three-letter currency after it, or both. For example:

```text
US 3.99 USD
CA 4.99 CAD
GB 0.00
```

For a price without a known country, such as `2.99 USD`, choose **Keep changes in library only** if prompted.
Pullbox never guesses a country from a currency. A file write needs a country
on every price and keeps the currency in the library. Repeated countries,
zero amounts, decimal spelling and order are preserved.

**Physical publication details** separates the kind of publication from
its construction. Use **Publication type** for the item, **Issue designation**
for Regular, Annual or Special, and **Edition** for labels such as Omnibus.
**Binding** can be Hardcover or Trade Paperback; **Construction** can be
Squarebound. **Cover type** describes a finish such as Foil. Set **Volume
designation** (Volume, Book or Part) and **Volume number** together for a
numbered book. They share a lock and do not renumber the issue or series.

There are no separate **Edition format**, **Variant name** or **Printing**
controls. Preserve legacy fields and verified provider observations for
classification, matching and variant attribution. They are not evidence
that a particular file contains that cover. On **Library File**, choose
**Digital cover** and **Save cover** for the individual file. Unidentified
is the default; a provider match alone does not make this decision.

**Distributor SKU** is the distributor's order code for this edition.
Enter up to 40 printable characters on one line. Pullbox keeps the exact
code in the library, including leading zeros and punctuation. It has its
own lock and does not change the barcode or either embedded XML document.

**ISBN**, **UPC** and **GTIN** are text, not issue numbers. Enter the codes
for the printing you want to record. Pullbox validates the check digits
and keeps punctuation, leading zeros and UPC supplements. If a GTIN and
the corresponding ISBN or UPC disagree, correct or clear one before saving.
An issue link alone does not establish your printing. Refresh checks the
full UPC (including the five-digit cover supplement) or normalized ISBN
against the selected library edition. Without a selected identifier, two
independent linked providers must agree. GCD Local and GCD API count once.
An ambiguous alternate cover or a conflicting code needs manual selection.
An identity-only link to a different GCD printing is not an edition match.

An exact edition match makes the verified identifiers, price and edition
evidence eligible for field priority and lock checks. A bare dollar sign
does not identify a currency. A price with currency but no country stays
in the library; Pullbox never guesses a country to write MetronInfo.xml.

Open the field's dropdown to see choices from the linked GCD Local issue
and cached provider details. **Fetch provider values** checks GCD API and
Metron. Check the edition label against your copy before selecting a value.
Pullbox does not mix in alternate printings. A **GTIN** labeled **from UPC**
omits the add-on; choosing it does not change **UPC**. Selecting a provider
value keeps its source, while typing your own value records **Custom**.

For a managed CBZ, the editor also compares eligible ComicInfo.xml and
MetronInfo.xml values. Choose **Save changes**. Settings > Metadata
controls synchronization for managed comics and series.json independently.
See the [synchronization matrix](SERIES_METADATA_PROPAGATION.md#operator-workflow)
for first setup and existing libraries. If automatic comic synchronization
is off, choose **Review comic file** to include this comic explicitly.
Pullbox checks both XML documents before queuing the update. You do not need to
lock a field to write its new value. The lock controls future refreshes.

With synchronization enabled, **Refresh metadata** checks existing files even
when providers return no changes. A clean Metadata Sources card has no separate
file menu. On an Issue, **Review comic file** opens the same editor when a
difference needs attention. On a Series, **Review comic files** shows affected
issues and **Review series.json folders** checks the affected folders. Review
the preview before approving a replacement. A retry is only offered for
unfinished work, not as permission to replace a conflicting value.

A series refresh can finish without linking every provider issue. If the
number matches an existing verified issue but the source supplies no shared
ID, Pullbox leaves that provider's issue values out and shows its ID under
**Metadata Sources**. You can open the issue and use **Link provider** to
compare them. The verified library issue can still synchronize with its file.
Contradictory IDs still stop the refresh.

Automatic synchronization can create a missing XML document when the
existing values agree. It can fill empty, unprotected issue fields from
the comic without changing the shared series. An embedded provider ID
alone cannot prove a link. Pullbox checks the verified parent catalog,
the issue number and an existing verified issue identity first.

An existing MetronInfo.xml can receive missing verified issue IDs alongside
independently verified corrections, such as language or publisher spelling.
Pullbox checks the entire set of ID and source pairs against verified links.
Existing IDs and the primary provider stay unchanged. Adding IDs does not
authorize changes to creator billing, an existing roster or an existing story
list. The queued write rechecks the file and links. If a change needs review,
the synchronization warning identifies the affected fields without logging
their values.

For an existing XML pair, a full Series or Issue refresh can fill a missing
ComicInfo title, MetronInfo store date or series volume, or a Summary or
creator list absent from both files. The saved value must still match its
verified provider baseline. Pullbox checks the registered checksum, the
original XML identities, the series title and issue number before writing.
Existing creator billing is not replaced by this rule. A verified Comic Vine
issue marker may follow existing Notes only if the original text stays intact.
This does not import file values into the library or broaden a Series edit.

In the other direction, a verified XML pair can fill a missing library
Summary, creator list or MetronInfo cover price. Both files must identify
the issue, the embedded parent must match a verified series link, and the
registered checksum must match. If both files supply a value, they must
agree. Pullbox records the original source documents and respects protected
blanks and existing decisions. When no XML changes are needed, it updates
the library without rewriting the comic.

For an existing creator list, an extra ComicInfo role needs independent
confirmation for that exact name, role and issue. A cover or supplemental
credit does not prove an interior role. A full Series refresh uses the same
review as an Issue refresh. Unconfirmed changes need review in Edit metadata.

When creating MetronInfo.xml for an exactly identified issue, Pullbox can
normalize spaces around commas in a plain ComicInfo **Characters** or
**Teams** list. Both documents must retain every distinct name in order.
Quoted, incomplete or ambiguous lists do not qualify for this correction.
Series title punctuation is checked even when a publisher correction is
needed in the same preview.

If the series language is blank and unlocked, Pullbox keeps an agreed
two-letter language code from either XML document for that comic only.
It writes lowercase codes to both documents (for example, `EN` becomes
`en`) without changing the series, its other issues or series.json.
Different languages, protected blanks and unsupported codes such as
`en-US` are not automatically reconciled.

For an identified issue, automatic sync can use the library series title
when only a colon versus a spaced dash differs or a final period is missing
from an abbreviation like **DC K.O.** This does not rename files or change
the series. For an older managed ComicInfo-only import with no embedded
issue ID, Pullbox requires the original series marker, issue number, title,
registration, verified issue ID backfill and unchanged checksum. It rechecks
the registration against the source digest before replacement. Different
words, unrelated punctuation and protected titles are not automatic corrections.

ComicInfo keeps the existing order and comma spacing of multiple creators
within a role when the complete names match exactly. Sorting the library
credits does not change that billing order. A different name or role is
not an ordering correction.

For repeated ComicInfo pencillers, automatic synchronization keeps each
exact name once in first-billed order. It checks the complete penciller list
against the reconciled credits and keeps other roles separate. Ambiguous
names, protected credits and conflicting roles still need review.

**Auto reconciled** also lists new creators and roles from a verified
library source when both XML documents still match the last confirmed
write. Pullbox checks the file checksum, issue and series links, and requires
every existing name and role to be retained. This does not approve other
file changes, such as adding provider IDs.

For an identified comic with unlocked provider-managed credits, Pullbox can
also keep additional ComicInfo billings when every extra name and role has
an exact match in verified credits for that issue. A story can confirm an
interior credit; a cover credit cannot. Preview, supplementary and variant
records do not count. Competing names for the same role, ambiguous profiles,
unverified entries or a conflicting MetronInfo roster still need review.
Pullbox rechecks that evidence before writing.

When ComicInfo has an additional editor and its other credits match the
imported Artist billing, **Combine (suggested)** keeps both sets of roles.
You still choose whether to combine. Selecting a source that would drop
credits lists those names and roles before saving. The file preview also
warns about removals from manual edits, including clearing the field.

The exact split roles `editor, assistant` and `assistant, editor` mean
**Assistant Editor** in the library and MetronInfo. ComicInfo has no separate
field for this role. Pullbox preserves assistants already listed in **Editor**
without adding them to files that credit them only in MetronInfo. A standalone
**Assistant** or a different combination of roles is not this correction.

The library keeps the original roles when writing a comic. **Library only**
beside a creator identifies roles with no XML equivalent. ComicInfo writes
only the roles it can represent. MetronInfo keeps the credited name even
when none of that person's roles can be written. It uses **Designer** for
**Design**. Pullbox does not substitute **Other** or assign a different job.
An existing role can stay with its original name when you edit another
role. Unknown roles found only in the file are not automatic gap fills.

For **Assistant, Colorist** or **Assistant, Inker**, choose **Edit** to
review a suggested **Color Assists** or **Ink Assists** when a verified
issue or story credit on this issue supports it. Replacing **Assistant**
keeps the other role. Remove that role separately only if it is wrong.
This does not merge names, link profiles or change provider records.

Older managed imports used ComicInfo's **Penciller** field for **Artist**.
Pullbox keeps that field without adding a second library role when the
import record, issue identity, checksum and complete credit list agree.
MetronInfo keeps **Artist**. After a paired save, only the verified output
of that save can carry this exception forward. It does not apply to
protected credits, a changed file or a different set of contributors.

Some imports also kept an existing **Inker** credit. When the library lists
one person as **Artist, Cover** and ComicInfo already names that person as
the sole **Penciller** and **Inker** and a cover artist, Pullbox can retain
that billing. All other credits must match, and the verified import must
record exactly one source ComicInfo. The library and MetronInfo keep
**Artist, Cover**. Pullbox never adds an Inker credit based on Artist alone.

One older importer also omitted a contributor from **Penciller** whenever
they had a cover credit. If the entire credit list matches that importer,
Pullbox can restore an explicit library **Penciller** credit alongside the
existing names and fill a missing **Translator**. A cover or generic artist
credit alone never adds someone to **Penciller**. Names containing commas
are checked against the full credited names, not split on punctuation alone.

If creator credits differ or the two XML files disagree on a genre, for
example, open the affected issue and choose **Edit metadata** to decide
which values to keep. **Resolve metadata differences** lists the choices
at the top. With comic synchronization on, the editor fills eligible empty,
unprotected fields when the available file values agree. These are draft
values, not writes. A library-only save leaves untouched suggestions out.
For compatible credits and genres, **Combine** previews the merged
value and is never preselected. Choose it explicitly or edit the field
below. A combined value is an edit, not a claim that one provider supplied it.

When syncing managed comics, the same genres in a different order do not
need review. Pullbox also recognizes **Superhero** and **Super-Hero** as
the same genre. It keeps each XML list's spelling, order and Metron IDs
rather than merging the lists or picking one as the library value. This
does not override locked fields, accept duplicate genres, or resolve
different sets of genres. Explicit changes to Genres still use the editor.

If both XML files say **Limited Series** or both say **Digital Chapter**,
the editor and automatic sync keep that edition label on a standard series.
Pullbox also recognizes **TPB** and **Trade Paper Back** as **Trade Paperback**,
and **One Shot** as **One-Shot**. It corrects those ComicInfo.xml spellings
when MetronInfo.xml and the library confirm the same format.
For a **Volume**, the volume number does not determine the binding.
On an identified, checksum-verified managed comic, Pullbox can retain a
specific ComicInfo.xml paperback or hardcover label in both documents when
there is no conflicting evidence. It does not set the library binding.
For an **Omnibus**, a stale binding can be corrected to **Omnibus** only
when verified publication evidence identifies both the edition and its
binding and the registered file still matches its checksum.
These rules do not override a locked field or an explicit library archive format.
If the library says **Hardcover** but the comic says **TPB**, you can choose
ComicInfo.xml to write **Trade Paperback** to this comic without changing
the shared series classification.

When only ComicInfo.xml lists characters and the library field is empty and
unprotected, Pullbox can keep the first occurrence of each exactly repeated
name in source order. Different capitalization, invalid entries or existing
MetronInfo resources are not automatically merged. Repeated locations can
be part of a city and state pair. Compare the original ComicInfo.xml text
with **Cleaned-up Locations** before choosing it, or edit **Locations**
under **Additional file fields**. Automatic sync leaves that decision to you.

After a successful write, Pullbox checks the same
file before clearing the series warning. A file changed during editing
or a change outside the approved edit still needs review.
**Back** returns to the draft without writing. Resolve outstanding
conflicts before using **Apply selected changes**. A stale library revision
or invalid file still blocks the write. Library-only editing remains available
if the comic cannot be read. After a completed write, **Back** opens the
editor with saved values and **Close** returns to the issue.

Issue edits never change shared series values, sibling comics or series.json.
If a series field differs, select which value belongs in this comic. Change
shared fields on the Series page. An issue count cannot be adopted from a file.
Use **Preview file changes** to sync saved library metadata without typing
an edit. Recheck the target and selected values before approval.

**Additional file fields** at the bottom of **Edit metadata** contains
only editable fields not already in the main form. Expanding it keeps the
main fields, automatic fills, and unresolved choices visible. For example,
change Title in the form, then type the character names or use the source
chevron to copy a list. **Saved source** identifies the stored value, not
the draft. Typing after a source selection makes the correction your own.
The lock protects a value (including an empty one) from refresh. **Undo**
restores the saved value without changing the lock. Collapsing the section
keeps drafts; reopen it to review any hidden edits before saving.

The ten additional fields can be saved to the library even without a comic.
Reference links, universes and embedded arcs retain their individual URLs,
primary flags, designations and positions. They do not change tracked arcs.
Explicitly typed provider lists are suggestions only. Pullbox does not
turn unclassified appearances into a replacement character or team list.

With experimental LOCG enabled, a verified issue and series can offer
**Creator credits**, **Characters** and **Universes** from the same issue details. Each choice
copies the complete list for that field. Universe names are kept as supplied;
Pullbox does not guess a designation from a name or treat LOCG links as
Metron IDs. Older cached results may not include these fields. **Refresh LOCG**
requests fresh details; opening the editor does not.

Pullbox uses the LOCG issue overview for credits when available. Without
an overview, it requires one unambiguous contributor list. It never combines
separate story lists or offers incomplete credits. Roles for the same person
are grouped, but Artist stays distinct from Penciller and Inker, and Cover
Colorist stays distinct from Colorist. Only the selected edition's cover
credits are included. Choosing the list copies names and roles, not LOCG
person IDs.

Pullbox keeps specific cover credits such as **Cover Colorist** in the library.
Both XML formats use a broader credit: **CoverArtist** in ComicInfo.xml and
**Cover** in MetronInfo.xml. A matching cover credit stays in sync without
losing the original role on refresh. Only a separate interior credit adds
the creator as a Colorist, Inker or Penciller. A conflicting credit already
in the comic still needs review.

When syncing the comic, **Save changes** takes additional edits and regular
edits through one preview. **Back** keeps the draft. Only **Apply selected changes** starts
the write. Opening the section and previewing do not write files or fetch
provider data. The existing progress and cancellation controls still apply.

An additional field can be stored in the issue's metadata snapshot even
without a dedicated issue column. Reading an XML option is not a database
update. The What's New release cache is also separate from that snapshot:
opening the editor does not save release data. During refresh of a linked
LOCG issue, a fresh exact release can supply a community score, store date
or currency-qualified price. Prices must pass the edition checks and cannot
contradict the issue detail amount.

**Catalog page count** describes the publication. **File page count** is
read-only and counts the pages the reader can open in this particular copy.
For example, a 36-page catalog entry can have 37 pages in the file. Pullbox
stores these separately in `issues.page_count` and `library_files.page_count`.
An unchecked or unreadable file shows **Not verified**, not zero.

When writing comic metadata, Pullbox measures the archive with the reader's
page rules. Both root XML documents use that count, even when a catalog count
is missing, different or protected. A stale XML count alone does not require
review. If the count cannot be verified, existing counts are preserved and
missing counts stay absent. File lengths and embedded counts never fill the
catalog or decide an edition match. Series issue totals are independent.

After a download import or an issue-page **Import File** using **Copy**,
**Library File** explains when Pullbox
kept both XML documents instead of writing a conflicting ComicInfo.xml. A
verified full metadata write clears the notice; a partial series edit does not.
A seeding original stays unchanged. For a direct-download pack, the notice and
edits apply to the individual issue, not the whole pack. If the editor names an XML document it
cannot read safely, correct a separate copy and use **Import File** to review
the replacement instead of retrying the same preview.

With ordinary **Import File** set to **Move** and automatic paired writing off,
Pullbox stops before moving a source if it cannot safely update ComicInfo.xml
alongside the existing MetronInfo.xml. **Close** leaves the files as they are.
**Copy instead** rechecks the selected file and asks again before replacing an
owned issue. It preserves both documents in the managed copy and leaves the
original in place. The library's transfer setting stays on **Move**.

If the browser loses the response to a file save, use **Check
this edit**. It reads the saved job for that operator, issue and submission,
not the latest job on the issue. A queued job is not a completed file write.
If no job is recorded yet, check again or choose **Review changes again**.
The draft is retained, and the preview is read-only. Submitting the same reviewed
edit again with its receipt cannot create a second job, even if the first one
finished in the meantime. The receipt does not authorize file access or edits.

**Saved source** identifies the origin recorded for the current library value.
For example, a cover date can come from GCD Local and a store date from LOCG
release context. A manual correction keeps its own label. A value found in
the incoming comic is a choice, not proof of where the library value came from.

For an issue linked to ComicVine and a second verified provider, opening the
issue does not fill a blank description from ComicVine. Use **Refresh metadata**
to apply the saved core provider order. Refresh updates library metadata.
With **Synchronize comic files** enabled, the same action can also trigger
a guarded update of the managed comic. GCD issue summaries are plain text
in the editor and both XML documents:
an ampersand stays an ampersand and literal markup stays text.

Comic Vine descriptions keep headings and paragraphs separate, with line breaks
for table rows and spaces between cells. **Auto reconciled** can restore a
missing sentence space or paragraph break, including when the copies also
differ in apostrophes within words, ellipsis typography, nonbreaking spaces
or spacing around an em dash. Normally the library Summary must be unlocked
and either blank or an exact match for one copy. When ComicInfo identifies
the verified series and issue, an unlocked provider-managed library Summary
can also supply or receive missing sentence breaks, paragraph breaks and
spaces around an em dash, even when there is only one XML file. This comparison
also recognizes straight and curly quotes, equivalent word and separator dashes,
and missing paragraph breaks after quoted sentences. An unchanged, verified
provider Summary can also restore a malformed apostrophe in a file (for
example, "There';s") or a paragraph ending and restarting with ellipses
that the file flattened to a single ellipsis and space. The complete text
must otherwise agree. Pullbox uses the original Summary, not reconstructed text.

For formatting repairs only, both XML documents can share identity evidence
if their Summaries agree exactly. Each must identify the same verified series
ID, match its title and issue number, and one must also supply that provider's
verified issue ID. An unverified or conflicting ID prevents this fallback.
This does not authorize edits to IDs, credits or other fields.

A verified library Summary can restore a single trailing legacy label when
all available prose agrees and no saved or embedded number conflicts. It
never drops the label from a file or assigns the number automatically.
Pullbox takes one complete text, never a blend. A different word, moved
paragraph break or changed sentence punctuation still requires review.
Switching to library-only editing leaves automatic
suggestions out.

**Cleaned-up Summary** is an optional choice, not an automatic edit. Pullbox
can separate a cover table or list of cover credits, a creator byline, a
recognized promotional heading or closing line, or a ComicTagger footer.
If a verified library Summary starts with the exact saved issue Title as
its own paragraph, the same choice can move that heading into Notes.
The Title stays in place and the remaining paragraphs are kept verbatim.
The remaining story text must agree with another complete copy. A verified
provider Summary and one identified XML copy can be enough. Otherwise both
XML copies are required, and a saved Summary must match one of them. Different
wording, competing supplements and legacy numbering are not cleaned up.

Check **Notes after cleanup** to see the existing note and the supplementary
text together. If the library Summary is already correct, it keeps its saved
source. Cleanup does not add creator credits or cover records. The ComicTagger
footer's Comic Vine URL must
already be in both XML link fields and match the verified issue. A ComicTagger
`[CVDB123]` marker becomes `[Issue ID 123]` in the suggested Notes, preserving
the attribution without adding a new machine-readable provider link. Protected
values, differing notes or insufficient room for existing and new verified IDs
prevent the suggestion. Choosing it fills both drafts. Undoing either untouched
draft undoes the pair. Review the proposed changes before applying them.

If a linked provider is unavailable, another verified source can still fill a
blank field. Refresh reports the source that failed and what to check. A saved
higher-priority value and a manual correction stay in place. If no linked source
can respond, no metadata changes. Open **Edit metadata** and check **Saved source**
under each field to see where the value came from.

Both the issue refresh and the detail stage of series synchronization can
also select a printed publication date, indicia publisher, cover brands,
publication frequency, imprint, keywords, alternative number, final order
cutoff date and precise catalog page count. The alternative number never
renumbers the issue. User notes, personal reviews and ownership are not
provider fields. Story genres are not silently promoted to issue genres.

In manual import and recovery, with **Edit issue fields** open,
**Use ComicInfo.xml** or **Use MetronInfo.xml** chooses
that document for the checked fields where it has a usable value. Missing or
incompatible values leave the existing draft choice intact. The shortcut does
not check more fields, resolve series or identity conflicts, or write anything.
Use **Update preview** before applying.

**Select all eligible** leaves fields without a usable library value set to
**Leave unchanged**. They receive no new override, so a provider can still fill
a gap. Choose a saved XML value or enter a correction to adopt a value instead.
Only selected issue fields with a value action acquire correction intent. Clear is explicit and
remains empty during refresh. Remove manual override keeps the current value
now but permits later provider refresh to replace it. Selecting an absent source
cannot erase a nonempty value; the user must choose Clear. Closing before Apply
does not change library metadata or files.

When every selection removes an override and both canonical XML documents
already match the preview byte for byte, Apply changes only the selected fields'
provider-control settings. The comic, file registration, and import rollback
history stay untouched. The utility item records that result in the same database
transaction so a restarted worker cannot release a newer override. If the preview
contains an actual XML change, the normal reviewed archive write still applies.

### Unlink an Issue Provider

Use the unlink icon beside a verified provider in **Metadata Sources**. The
preview does not fetch provider data or change the issue. Check which links,
values, story records and XML documents will change. A link supplied solely by
the selected Metron match is included; independently verified links stay.
Cancel to leave everything untouched.

**Unlink provider** removes the selected issue evidence and its cached details.
Only values still attributable to that provider are eligible for removal.
The preview can offer replacement values from recent, verified comparisons
for the same issue and parent, in metadata priority order. Locked and locally
edited values stay. The issue number, shared creators, parent series,
`series.json`, other issues and shared provider catalogs are not deletion
targets. The operation cannot reconstruct overwritten values with unknown
provenance. Identity history retains the rejection to prevent automatic relinking.
To restore a match, choose **Link provider** and confirm a fresh review of the
same issue under its verified series. This supersedes the unlink for that exact
match, including LOCG. Opening a preview or refreshing does not. A new link is
not a rollback of earlier file edits.

For a managed CBZ/ZIP, Pullbox rechecks the file and library against the
preview, then stages and verifies any necessary edits to ComicInfo.xml and
MetronInfo.xml through the archive publication journal. A comic without
matching embedded changes is not rewritten. Incomplete XML pairs requiring
edits, conflicting identities, unsafe or referenced files, and changed
previews block the operation rather than silently unlinking only the database.
An issue without a registered comic can be unlinked directly in the library.

### Manual Import

When **Import File** finds a descriptive disagreement, the default choices
still apply only to the new file. Choose **Edit issue fields** to save
corrections to that issue as well. In editor mode only the current library
value is selectable for series conflicts. Change shared catalog values through
the series editor, not by editing a single issue.
**Update preview** is read-only. **Import reviewed file** starts the normal
background import; for an owned issue, **Replace File** is a separate decision.
Declining it keeps the review open. A changed source, binding, or reviewed
replacement invalidates approval. Pullbox checks the replacement's content digest
before moving it aside. The selected source file is never the replacement target.

All manual **Import File** paths check for contradictions with verified issue and
series IDs, even with XML writing disabled. The background job checks the selected
file again; a clean preview cannot override a later verified conflict. A
missing tag or an unknown ID without a verified contradiction does not by itself
block import, create a provider link, or switch XML writing on. When
that exact provider issue ID has another verified library owner, **View issue
linked to this ID** opens its details in a new tab. It does not pass a file path,
start an import, or resolve Follow-up. From that tab, **Import File** requires a
fresh file selection and preserves the source. A series ID, an unknown issue ID,
or a stale link does not produce an issue shortcut.

## Current Field Inventory

This table includes preservation and read-only mappings, not just inputs.
An inherited default is not a stored issue override. Library-only physical
attributes do not authorize rewriting either XML document's Format tag.

| Field | Type / validation | ComicInfo | MetronInfo | Behavior |
| --- | --- | --- | --- | --- |
| Title | Bounded text | Title | CollectionTitle on verified collected editions; otherwise a single Stories/Story when not separately reviewed | Editing the book title does not replace an anthology's contents. |
| Story titles | Up to 128 distinct titles, one per line | No native equivalent | Stories/Story | Reorder or correct the contents without renaming the issue. Retained titles keep their IDs. New or renamed titles receive no ID. |
| Indicia publisher | One printable name, up to 255 characters | None | None | Library only. The legal publisher printed inside this issue is independent of the series publisher and imprint. |
| Cover brands | Up to 128 distinct names, one per line, up to 255 characters each | None | None | Library only. Keeps the list in the selected order, with a single saved source and lock. Commas are part of a name. |
| Summary | Bounded text | Summary | Summary | Editable |
| Review, scan information | Separate multiline text fields, up to 20,000 characters each | Review, ScanInformation | No native equivalent | Choose a library or ComicInfo value, enter text, or explicitly clear. Neither field changes the summary, Notes, or MetronInfo. |
| Main character or team | Preserved | MainCharacterOrTeam | No native equivalent | Independent of Characters and Teams. |
| Crossover series, position and total | Preserved legacy values | AlternateSeries, AlternateNumber, AlternateCount | Review compatible labels under Story arcs. No standalone controls or automatic change to tracked membership. |
| Alternative issue number | Single-line text, up to 255 characters | No native equivalent | AlternativeNumber | Kept separate from the crossover position. Both number fields preserve letters and leading zeros. |
| Manga volume | Preserved | No native equivalent | MangaVolume | Keeps leading zeros and letters. Independent of the series volume. |
| Reprints | Up to 128 distinct entries, one per line, up to 4096 characters each | No native equivalent | Reprints/Reprint | Commas are part of the label. Exact, unambiguous retained labels keep their IDs when reordered. Renamed and new entries receive no ID. Clearing removes the list, not any comic. |
| Universes | Up to 128 distinct pairs of name and optional designation, up to 4096 printable characters per value | No native equivalent | Universes/Universe/Name and Designation | Add, reorder, remove, or correct pairs. Two universes can share a name. IDs stay with exact, unambiguous retained pairs and are never copied onto a renamed or redesignated entry. |
| Publication type, Issue designation, Edition, Binding and Construction | Controlled choices | None directly | None directly | Physical publication details. Legacy classification and the owned cover are separate. |
| Volume designation and Volume number | Paired book label and number | None | None | Not the series volume or total volumes. |
| Distribution | Controlled issue override | None | None | Follows an unambiguous series default unless overridden or protected. |
| Cover color, Cover type, Paper stock and Dimensions | Standard choices or validated custom measurements for dimensions | None | None | Keep cover characteristics separate from the interior. |
| Interior color | Controlled choice | BlackAndWhite when representable | No native equivalent | No separate Black and white control. Inheritance alone does not write this flag. |
| Keywords | Ordered labels | None | None | Library only; individual keywords can contain commas. |
| Final order cutoff | Calendar date | None | None | Library only; not the Store date. |
| Distributor SKU | Printable code up to 40 characters | None | None | Not a barcode or provider ID. |
| Manga | Preserved | Manga | No native equivalent | Independent of reader preferences and manga volume. |
| Notes | Plain text, up to 4096 characters including protected markers | Notes | Notes | Choose the prose from either file, enter text, or clear it. Each document keeps its own trailing identity markers. |
| Cover date | ISO date | Year/Month/Day | CoverDate | Editable, distinct from store date |
| Publication date | Printed wording and calendar precision | None | None | Library only. Never substitutes for the cover or on-sale date. |
| Publication frequency | One printable line, up to 255 characters | None | None | Library only. GCD Local and API issue details offer the exact wording, not a calculated series schedule. |
| Cover prices | Amount, ISO 4217 currency and country when known | No native equivalent | Prices/Price with country attribute | Keep currency in the library. Require a country for each projected row. Preserve order and zero amounts. |
| Store date | ISO date | No native equivalent | StoreDate | Editable; does not overwrite the cover date |
| Catalog page count | 0-1000000, up to three decimal places; append `?` for uncertainty | None | None | Library only, including exact whole counts. |
| File page count | Read-only reader measurement | PageCount | PageCount | Derived separately for each comic file. |
| Creator credits | Up to 512 credited names with controlled issue and cover roles | Role-specific elements | Credits | An explicit edit can add a distinct creator while preserving identified Metron credits. Removing or relabeling identified entries is blocked. |
| Content rating | Selected or entered label | AgeRating | AgeRating | Use each format's native spelling as described above. |
| Community rating | Exact score from 0 to 5, up to two decimal places | CommunityRating | CommunityRating/AverageRating | Zero is a score; clearing removes the rating. Metron's optional RatingCount stays only with the same numeric average. |
| Tags | Preserved | Tags, comma-separated | Tags/Tag | The Issue editor leaves each document's tags and resource IDs unchanged. |
| Characters | Up to 512 distinct names, maximum 255 characters each | Characters | Characters/Character | One row per name. A name can contain a comma. Profile choices are local to the issue. |
| Genres | Up to 128 distinct labels, maximum 255 characters each | Genre | Genres/Genre | One label per line, without commas. |
| Teams, locations | Up to 128 distinct names per list, maximum 255 characters each | Teams, Locations | Teams/Team, Locations/Location | One name per row. Commas are part of a name. |
| Issue number, native provider IDs | Identity | Number/Web | Number/IDs | Protected; use validated provider linking |
| Reference links | Ordered public HTTP(S) URLs, at most one primary | Web | URLs/URL with optional primary flag | Preview, reorder, correct, select from an XML document or clear. Provider links stay in their own document. |
| Edition barcodes | Check digit and format | GTIN | GTIN/ISBN, GTIN/UPC | Edit either native identifier independently; explicitly select which one to use in an empty ComicInfo field. Does not change any provider match. |
| Cover artwork URL | Artwork | Existing renderer projection | Existing renderer projection | Protected; artwork workflow |
| Series title, sort title, publisher, summary, dates, type, archive format, status, count, volume, language, artwork | Series-wide catalog values | Existing series projection | Existing series projection | Read-only; no changes to siblings |
| Issue imprint | Single-line name, up to 255 characters | Imprint | Publisher/Imprint | Choose a Metron issue imprint, an existing XML value or a manual label. Requires a series publisher. Renaming does not transfer an XML ID or change sibling issues. |
| Story arcs | Up to 128 unique arc names and optional positive positions | StoryArc and StoryArcNumber | Arcs/Arc/Name and Number | Edit names and positions together. Retained names keep their IDs. Does not create tracked arcs, change memberships, or reorder a reading list. |

Under **Creator credits**, choose **Add creator** or **Edit**. Search the
verified profiles already credited on this issue, or choose **Keep local**.
**Credited as** changes the name on this issue, not the shared profile.
Choose **Issue** or **Cover** before adding each role. Roles accumulate on
the same byline. Remove a role to replace it. **Apply credit** updates the
draft; **Save changes** saves the issue. Undo restores the saved credit list.
Story, supplemental and alternate cover records are not edited here.

If two bylines on one issue link to the same profile, the issue shows one
card with the roles under each saved name. Open that card to see **Saved in
library**. Filtering by role selects issues, not individual credits: each
matching issue still shows all the saved bylines and roles for that profile.
**Provider evidence** shows the original observations separately.

The **Creator Credits** export keeps one entry per saved byline in both JSON
and CSV. A verified link adds `profile_id`, the local navigation target for
that profile group. This is not a provider ID. Local, unresolved and stale
credits keep their names and roles without a link.

To add someone to a book with identified Metron credits, keep the original
names and roles intact and choose **Add creator**.
Existing credit nodes keep their IDs; the new creator and role receive none.
If multiple entries could represent the same person, keep the embedded credits
unchanged. This does not change how automatic metadata writes handle credits.

Choose **Cover prices** to correct or clear a malformed country or amount. The
editor offers this repair only if the rest of the Metron document passes its
schema. The original stays untouched until approval, and the final XML must
validate in full. Annotated price entries are not editable.

**Story titles** and **Reprints** are separate ordered lists in the library,
even if there is no comic file. Enter one item per line. Commas belong to
the text. Each list has its own source and refresh lock. Clearing a reprint
label does not remove a comic, and adding a title does not create an issue.

Refresh uses explicit issue titles first. If **Title** is still blank and
unlocked, a verified provider index with exactly one main story can supply
that story's explicit title. Previews and supplementary entries do not count.
LOCG's **Story** and **Story (Recolor / Remaster)** and GCD's **comic story**
or **story** qualify. A **Text Story** is supplementary even when it's the only
entry. Each entry keeps its original type, sequence, credits and appearances
in the index. Only qualifying stories contribute to the main cast, interior
credits and LOCG's **Story titles** suggestion. Pullbox does not guess from
page count or position. An LOCG entry without a type is unclassified, not
confirmed supplementary material. Its credits and appearances stay attached
to the entry. An unclassified entry prevents a title fallback from that index:
Pullbox cannot tell whether it contains another story.

Two main stories are ambiguous even if one is untitled or both have the same
name. A story can be named **Untitled** or have no title. Neither names the
issue automatically. Inferred titles, standalone format or book labels and
linked issue references such as **Capes #1** are not fallback titles. An
explicit issue title is unaffected. Core metadata priority breaks ties between
eligible providers. A later explicit issue title supersedes an automatic
fallback unless the field is protected.

The **Title** menu marks these provider choices with **(story title)**.
Editing the separate **Story titles** list does not trigger this fallback.

An unreviewed Metron file with a single short story still offers that story as
an issue title, including the usual review if the titles disagree. Multiple
stories, or a native story title longer than Pullbox's issue title limit, are
contents rather than an issue title. Choosing **Story titles** records that
distinction for this issue even if only one story remains or the list is
cleared. It does not approve a different ComicInfo issue title, change the
pages, or qualify a story-only extract as complete.

When comic file synchronization is enabled, issue and series refreshes
fill a missing MetronInfo.xml **Stories** list from the saved **Story
titles**, in reading order. They never copy that list to ComicInfo.xml.
Pullbox can fill an empty list and append verified provider IDs in the
same refresh. It checks the full ordered list and the IDs separately.
A different list needs review unless the unchanged comic still contains
the exact unprotected provider list Pullbox last wrote. In **Resolve
metadata differences**, choose the library or file list, or edit the
titles. A protected blank stays empty. Pullbox keeps IDs on retained
titles, never assigns them by position, and does not overwrite annotated
lists. This does not edit the provider's content entries or their credits
and appearances.

**Story arcs** are descriptive tags on this issue, not tracked
reading lists. For example, an issue can be chapter 14 of one arc and have
no known position in another. The library retains the order of the names
and each optional position independently. Locking or clearing this field
does not change any tracked chapters. When file synchronization is enabled,
inherited chapters can fill empty arc tags in both documents. Pullbox updates
an inherited list only when it can verify its earlier write and the file has
not changed. Existing independent arc tags are not silently replaced.

ComicInfo uses one comma-separated list of arc names and one of positions. If
any position is unknown, Pullbox writes the names but omits the ComicInfo
position list; MetronInfo retains each known position on the correct arc.
Ambiguous or malformed source values cannot be chosen as corrections. Review
the other XML source, enter explicit pairs, or choose **Clear value**.

**Notes** is independent of **Summary**. GCD Local and GCD API offer publication
notes such as on-sale date citations here, not as plot summaries. Selecting a
note records its source. Saving to the library alone does not change the comic.
Upgrading does not move old summaries. During synchronization of a legacy
ComicInfo-only file, Pullbox can keep the library synopsis and preserve an
on-sale citation from Summary in both Notes fields when it exactly matches
the linked GCD Local issue's note. Different notes and protected fields are
not replaced. The editor lists this decision under **Auto reconciled**.

For example, copying a scan note from ComicInfo
to MetronInfo does not copy a trailing `[CVDB1234]` marker. Clearing Notes
removes the prose, not the markers. If a note contains ambiguous identity text,
it stays read-only; other fields can still be edited unless an earlier saved
Notes correction now conflicts with the source. Different notes alone do not
require review during an ordinary import.

Community rating is separate from age rating and from the What's New release
feed. The library accepts scores from 0 to 5 with up to two decimal places.
Zero is a score; clearing the field removes the selection. Selecting a
MetronInfo.xml average also saves its known vote count with the source.
Typing a custom score, even the same number, does not claim those votes.
Library-only saves leave both XML documents untouched.

A Metron average of 4.500 can be chosen as 4.5 without losing its votes.
An average of 4.555 cannot be copied exactly to ComicInfo; leave it unchanged
or explicitly enter the score to keep. Changing the Metron average or clearing
it also removes its old vote count, shown in the preview before approval.
Unselected ratings do not create new import conflicts.

### Remaining XML Fields

These groups are not yet editable in the single-issue review. This inventory
distinguishes missing controls from fields that need a different workflow; it
does not authorize dropping preserved data or writing to a new field on import.

| Source fields | Remaining decision or workflow |
| --- | --- |
| ComicInfo Pages | **All fields** counts the page entries recorded in the XML, not the physical pages in the book or reader progress. Bookmark text and page keys are not displayed in this summary. |
| Metron LastModified | **All fields** shows the source timestamp from the XML. This is not the release date or the file modification time. |
| Metron resource IDs | **All fields** counts entries with IDs, such as credits and tags. Series and issue provider identities are excluded. IDs cannot be assigned by position or inferred from a renamed label. |
| Metron Series/VolumeCount | Use **Total volumes** in the Series editor. With comic synchronization enabled, a shared change can queue eligible comics. |
| Metron Series/AlternativeNames | Edit names and languages under **Alternate publication titles** in the series editor. With comic synchronization enabled, matching files update automatically. If **Review comic files** appears, check the per-file preview before approving changes. |

These three archive summaries are read-only in the import and recovery editors.
The regular Issue editor omits them. They do not appear in **Differences**,
are never selected by **Select all eligible**, and do not create import conflicts.

Arbitrary extension nodes, resource identifiers and page annotations remain under
the existing preservation contract, not editable raw XML. See the separate
[series editor](SERIES_METADATA_EDITOR.md) and [member-file propagation](SERIES_METADATA_PROPAGATION.md)
workflows. Other XML-only fields and bulk editing remain outstanding.

**Edition barcodes.** MetronInfo stores ISBN and UPC separately. ComicInfo has one
GTIN field: choose **Use Metron ISBN** or **Use Metron UPC** to fill it. Pullbox
does not pick one for an empty field. When a corrected native number already
matches the ComicInfo barcode, the preview shows the corresponding change or
clear there too. An unrelated retail number stays untouched. Conflicting
numbers of the same kind require a choice when editing those barcodes; they do
not block unrelated edits or create new import reviews.

Original ISBN punctuation, leading zeros and UPC supplements are retained in
MetronInfo. Projection uses the ISBN-13 or full UPC without the supplement
([GS1 General Specifications](https://ref.gs1.org/standards/genspecs/)).
Checksum validation cannot prove the number belongs to this edition. Barcodes
are never used to create a provider link.

**Reference links.** The library saves descriptive URLs in order, with or
without a comic. Mark one as primary or leave all unchecked. The flag moves
with its URL, independently of the list's refresh lock. These references
do not link providers or start downloads.

The [ComicInfo Web field](https://anansi-project.github.io/docs/comicinfo/documentation#web)
stores multiple URLs separated by spaces; MetronInfo also supports one optional
primary link. Choosing ComicInfo keeps the existing Metron primary if that URL
remains in the list. Clear removes only
descriptive links, never provider URLs or IDs. If a protected provider URL is
primary, it stays primary. The editor does not visit these URLs. Lists containing
credentials, ambiguous text or opaque XML are left alone rather than copied.
If an external edit makes a previously saved link override unreadable, unlock
the field. Saving that change alone releases the override without rewriting
the comic.

The library stores each universe name and optional designation together,
in the order shown. You can save them without a comic. For example, Earth
with designation 001 and Earth with designation Prime are separate entries.
Choosing a MetronInfo.xml list copies both parts, not its formatted label.
Only an explicitly reviewed file write can change the XML; ComicInfo.xml
has no corresponding universe field.

Genres, characters, teams and locations preserve the selected order.
Characters, teams and locations are queryable library lists even without a
comic. Selecting a provider list retains its unambiguous typed resource IDs;
changing only the lock keeps them. When editing Teams or Locations, an
unchanged name keeps its association even if moved. Universes need an
exact name and designation. Adding, renaming or re-entering a removed
name does not claim a provider ID. Choosing a different source replaces
the list; it does not transfer IDs by position. XML IDs remain separate.
Within each field, an exact retained label keeps its Metron resource ID,
a renamed label starts without one, and ambiguous duplicate IDs are never
reassigned. A saved list override does not authorize overwriting later
external changes.

Under **Appearances > Teams, Locations or Universes**, add one row per
entry. Use **Up**, **Down** or **Remove** to change the order or membership.
If there is verified evidence on this issue, search the identity dropdown
by name or provider ID. Choosing a match fills a blank row, but never
replaces an existing name or designation. Choose **Keep local** to remove
a manual link without removing the name. Save the editor to confirm.

An identity selected here applies only to this issue. It does not rename
the shared entry, add a provider ID to the XML or change any story.
The saved source describes the field value, not the identity choice.
An existing ID supplied with a provider list is shown as a label, not a
reassignable choice. If the evidence behind a manual link disappears,
**Review lost link** lets you select another verified match or keep the
name local. Removing the provider detaches its manual links.

On Issue Details, **Teams**, **Locations** and **Universes** show only the
saved entries, in their saved order. Choose a linked name to see other
library issues that use that identity, including the name saved on each
issue. A local name stays visible without a link. When a provider no
longer verifies an identity, review it in **Edit metadata**. For an ID
that came with a provider list, check the provider link and the selected
list rather than assigning a different ID to the row.

In Export Library, **Team Profiles**, **Location Profiles** and
**Universe Profiles** add structured names and any saved designations to
CSV or JSON. A verified relationship also includes the library
`profile_id`. The existing Teams, Locations and Universes fields do not
change. Story appearances and character affiliations never add names to
these lists.

Under **Appearances > Characters**, use **Add character** or **Edit** to
choose a verified character on this issue or **Keep local**. Set the name
to display on the issue, then choose **Apply character** and save the
editor. Removing a row removes only that saved membership. Names, not
Pullbox profile IDs, go to the comic. Provider roles and story credits
are not editable here. A structured list edit retains the original
matching evidence for unchanged names only. It does not assign an
existing resource ID to a new or renamed character.

On Issue Details, choose **Review character** beside an unresolved name.
Compare provider IDs, universes, aliases and roles. **Link profile** keeps
the saved name, **Keep local** suppresses automatic linking for that row,
and **Undo** restores automatic matching. These decisions never write XML.

Open a linked name to see **Saved in library**. The heading identifies
the shared profile. Each issue lists its own saved name alongside any
verified roles and the appearance count. **Provider evidence** keeps
the original observations separate from the names you chose.

In **Export Library**, choose **Characters** for names only. Choose
**Character Profiles** for the same list in the same order, with
`name`, `roles` and, for a verified link, `profile_id`. This ID opens a
local profile group, not a provider page. Unlinked names have an empty
role list and no ID. Both fields work with issue, owned issue and file
exports. CSV stores each list as JSON in one cell.

**Utilities > Library Records > Reconcile library metadata > Character memberships** compares the
saved issue list with the same provider's verified story and supplemental
credits. The read-only preview groups names by issue and shows the original
entry type and title. Check possible main-story names and aliases before
deciding whether a character belongs in the cast. Previewing never edits
memberships, story records or comic files. A confirmed link or explicit
local decision resolves the suggestion; undoing it reopens the review
if the supplemental evidence still applies.

MetronInfo.xml stores each character in a separate `Character` element.
Pullbox writes a name containing a comma in quotes in ComicInfo.xml:
`Lois Lane, "Brainiac 419,732"` represents two characters. Without the
quotes, the same text represents three entries. Pullbox does not guess
which names to join. When the lists disagree, select the correct source
or edit the names before saving. The same rule applies to teams and locations:
`"Capes, Inc", Guardians` represents two teams. Genre labels still cannot contain commas.

## Safety Boundary

Review and scan information are optional. Import does not automatically adopt them.
Oversized text and text containing a recognized comic identifier stay read-only;
other fields can still be edited. A reviewed change cannot alter the identifiers
used to match nested comics, even when an identifier spans neighboring XML fields.
If an externally edited or removed value disagrees with a saved correction,
preview asks which ComicInfo value to keep rather than silently restoring it.

**Alternate series**, **Number in alternate series**, and **Total in alternate
series** describe the book's [ComicInfo crossover grouping](https://anansi-project.github.io/docs/comicinfo/documentation#alternateseries--alternatenumber--alternatecount).
**Alternative issue number** can come from Metron, a parenthesized GCD number,
manual input or MetronInfo.xml. File synchronization uses MetronInfo's
AlternativeNumber; ComicInfo.xml has no equivalent. The
same issue can be 003-b in a crossover and 0150-X in MetronInfo. Neither
number changes the tracked issue, series, filename or reading order. The
editor preserves the original crossover fields, including the distinction
between a missing total, -1 (unknown) and 0.

Writing the comic requires one independently bound, managed CBZ/ZIP. Missing,
referenced/read-only, actively importing and ambiguous files retain the existing
writer's rejection. Native formats require the separate explicit conversion
workflow. There is no implicit conversion, rename, move, download or sidecar write.

In **Intervention → Recovery**, **Review metadata** still opens the usual
conflict choices. If those choices cannot represent a fixable field disagreement,
the modal can open the field editor directly. Nothing is approved automatically.
**Edit issue fields** is available when the recovered issue
has its original verified managed CBZ or ZIP. Choose corrections under
**All fields**, review any separate series conflicts, then **Update preview**
and **Finish recovery**. Neither merely opening the editor nor updating its
preview writes the file. The approved job uses the same retained download
and the same publication journal for registered files. If the registration is missing
and both paired writers are enabled, **Restore and finish recovery** creates a new
managed copy with the approved XML pair and saves the corrections to the issue.
The retained source is not modified or downloaded again. A changed source or occupied
destination stops the restore. A replacement copy, a registered file needing native
conversion, or an incomplete issue keeps its existing recovery path.
When only removing an override, the library update and queue resolution commit
together without rewriting the comic.

Preview binds the exact field actions into the existing evidence key. Apply and
the worker revalidate file identity, ownership and current library state. The
existing archive publication journal publishes the reconciled pair and finalizes
canonical values, credits and provenance. Unselected disagreements still block;
select-all does not approve identity changes or shared XML conflicts.

The optional `FieldOrigin.provider_managed` flag records an unlocked correction
or an explicit override reset without inventing provider attribution.
Existing snapshots remain readable.
New snapshots may contain this flag, so rollback to an older application requires
the corresponding consistent database backup, not just an old container image.
Normal refresh behavior is unchanged unless this explicit flag is present.

## Focused Qualification

Tests cover clean/empty/protected fields, selected XML/custom values, clear/reset
across refresh, stale approval, source replacement, cancellation, preserved pages,
unchanged series values, CSRF and request validation. Browser tests cover all
three themes, mobile bounds, accessible controls, unsaved-value retention,
preview/apply and real progress components. Existing paired-writing/recovery
tests remain part of the focused regression set. PostgreSQL uses the same
parametrized integration tests when its test database is configured; a skipped
PostgreSQL case is not qualification evidence.
