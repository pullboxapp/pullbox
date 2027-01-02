# Metadata Data Contract

**Status: agreed product requirements, not a statement of implementation.**
Applies to Series, Issues, Story Arcs, their related records and every managed
copy. It governs new data and upgrades. It does not authorize migrations,
provider requests, library repairs or file writes.

The library owns one accepted value (or ordered set of relationships) per
field and scope. **Provider priority selects evidence when accepting data.
It does not select a different answer for each reader.** A displayed value
must be explainable from persisted library state without contacting a provider.

## The twelve rules

1. **Standardized persistence.** Import, add, link, refresh, discovery,
   reconciliation, editor, API, acquisition, rescan and upgrade paths must
   apply the same field-specific validation and normalization before writing.
   Store queryable typed values, not display strings. Save accepted columns,
   relationships, origins, protections and reconciliation baseline atomically.
   Reject stale revisions. Editing one field is not permission to migrate
   unrelated fields. Distinguish missing, unknown, zero, cleared and inapplicable.
2. **Original evidence.** Preserve the original import facts and their source
   (file name, folder, sidecar and root XML documents when present), and the
   first verified structured provider observations per identity. Keep them
   separate from later values. Never reconstruct unknown originals from the
   current state. Original evidence is immutable during ordinary edits,
   normalization, refresh and synchronization. Honor explicit unlink, deletion
   and retention policies. Do not require an indefinite raw response archive.
3. **Independent observations.** Keep the latest successful comparison per
   verified source, entity and edition with its source ID, check time and
   identity revision. A comparison is not acceptance; a cache is not history.
   Missing, expired or failed lookups must not erase accepted values. Record
   the source and decision for accepted changes. Keep any retained previous
   and new values in protected history, not general logs or diagnostics.
4. **Field-level provider priority.** Use Settings > Metadata > Metadata
   priority, including LOCG. Core metadata, Issue catalogs, Artwork and Story
   arcs can override global order. Filter for enabled, capable, verified
   sources and correct parent, entity, edition and scope first. For an
   eligible field, take the best usable value, falling through independent
   gaps. A lower source cannot downgrade an accepted higher-priority value
   just because a request failed. No rank can override an identity, printing,
   ownership or safety conflict. Changing order alone does not rewrite data
   or change which publication facts and sources appear on read. Record
   the order when accepting competing verified observations. Where older
   observations agree but no selection was recorded, show **Verified providers**
   rather than attributing the choice to today's highest-ranked provider.
5. **Inheritance and derivation.** An explicit accepted value wins. An
   intentional protected blank stops fallback. Otherwise use only a documented,
   unambiguous inherited value, then a permitted derivation, else empty. Resolve
   per field, not with a blanket inheritance rule. For example, an inherited
   imprint follows its series until explicitly set or pinned. Preserve the
   source and scope; never materialize an inherited value as a manual override
   on a no-op save. Competing evidence stays available for review.
6. **User intent.** Save an explicit choice ahead of automatic priority, with
   its true origin. Source choice and refresh lock are independent. A locked
   field, including a locked blank, survives automation. Distinguish clear,
   reset to inheritance and unlock for future eligible refreshes. Preserve
   user-added and excluded relationships individually until reset; keep
   unrelated relationships eligible for discovery. Confirm any shared spelling
   correction affecting locked records separately and preserve the locks.
   Show **Library** for a populated value with no matching source history.
   Use **Custom** for a recorded manual edit, including an unlocked one.
   Preserve the actual source of a copied or pinned choice, and distinguish
   Pullbox-derived values from provider data. A blank has no source value;
   report its protection separately.
7. **Consistent consumers.** Reopening the editor, details, lists, search,
   filtering, reports, exports and supported file fields must agree on the
   effective library value for the same scope and revision. Formatting, masking,
   splitting and joining are allowed, not new source selection. Label raw
   evidence or explicit-only exports separately. Report synchronization that is
   pending, failed or needs review; never imply a successful library save also
   committed every file.
8. **Multi-provider consolidation.** Keep original provider identities,
   labels, scopes and attribution. Use priority for preferred scalar facts;
   combine independently verified relationships only where permitted. Never
   infer identity solely from a shared name, approximate spelling, similar
   role, barcode or priority. Respect negative decisions and incompatible
   incarnations, bindings and printings. Preserve uncertain alternatives
   for review and make confirmed links individually reversible.
9. **Relational integrity.** Creators, characters, content entries, teams,
   locations and universes must support local records without provider IDs.
   Use stable library keys and validated references. Edit an association in
   its scope, not the shared profile. Preview the impact and require explicit
   confirmation for global changes and merges. Removing a relationship must
   not delete the entity or its other relationships. Retain unused profiles;
   prevent dangling references. Restrict deletion of referenced entities
   until dependencies are explicitly resolved. User portraits are optional,
   backed-up assets, not disposable cache entries.
10. **Relationship presentation.** Show the accepted associations, not a
    fresh union of provider observations. Use the same memberships for cards,
    reverse lookups and exports. Preserve distinct roles, credited-as names,
    ordering, story and cover scope. Keep provider suggestions separate. One
    consolidated identity can have several credits without duplicate people.
    A manual exclusion in one scope must not erase another scope's evidence.
11. **Variants and ownership.** Associate the primary cover, alternate covers
    and reprints with the exact issue. Preserve source listings, IDs, names,
    designation, category, printing, incentive ratio, treatments, identifiers,
    cover-only credits and artwork references when supplied. Keep uncertain
    editions separate. Accept a provider-managed variant name using core
    metadata priority on refresh, not artwork priority or retrieval order.
    Use that saved name in the cover list, digital cover selector and exports.
    Show each provider ID once per cover and collapse identical bylines only
    for the same provider, creator profile, credited name and role. Keep the
    individual observations and conflicting identifiers as evidence.
    Display every accepted variant, even without artwork. An unavailable
    image has no download link; it does not change the manual choice.
    Retain the cover key and cache across one-to-one changes in corroboration.
    For merges and splits, retire the previous keys, invalidate recovery
    receipts and require review of affected digital selections. Never guess
    an image's provider from its filename. Selecting Cover A is independent
    of whether alternate listings remain.
    Prefer user artwork; otherwise use eligible artwork priority when obtaining
    a missing image. Cache on demand and reuse the local image. Catalog presence,
    a downloaded image and a file's manually assigned digital cover are distinct
    from physical ownership. Unassigned digital files remain Unidentified.
12. **Page ownership.** Follow the matrix below. No silent provider lookups
    or metadata writes during normal rendering. Optional empty fields can be
    omitted. Mark inherited, derived, supplementary and unresolved information
    where the distinction matters. Missing artwork may use a placeholder.
    Fetching artwork is not a metadata refresh.

## Field ownership and normalization

Apply these rules at acceptance, not by rewriting history when a page opens.
Normalize equivalent representations before deciding that two facts conflict.
Retain their source spellings and precision as evidence. Never normalize a
missing value into a guess or replace a protected blank.

| Owner | Accepted facts and boundaries |
| --- | --- |
| [Series](SERIES_METADATA_EDITOR.md#field-inventory) | Title and sort title, alternate publication titles, description, publisher, imprint, dates, status, country, language, publication notes, series volume, total volumes, distribution, genres and keywords. A series run, number of volumes and catalog issue count are three different facts. |
| [Issue](ISSUE_METADATA_EDITOR.md#current-field-inventory) | Title and ordered story titles, alternative issue number, dates and their precision, summaries, exact creator roles, appearances, descriptive story arcs, content rating, imprint override, indicia publisher, cover brands, edition identifiers, prices and catalog length. Keep identity and tracked membership changes in their own reviewed workflows. |
| [Physical details](ISSUE_METADATA_EDITOR.md#publication-fields-and-inheritance) | Publication type, issue designation, edition, binding, construction, volume designation and number, cover and interior color, cover type, paper stock, dimensions and printed frequency. Legacy type and format fields are not a second set of editor controls. |
| [Relationships](#relationship-requirements) | Preserve provider evidence separately from accepted bylines, roles, identities, story membership and variant listings. Correcting a label is not permission to merge profiles or assign a file. |
| Registered file | Its checksum, measured page count, original evidence and manual digital cover choice. An exact edition link does not prove ownership of that cover. |

- Store recognized language and country values as ISO 639-1 and ISO 3166-1
  alpha-2 codes. Display labels such as `en - English` are not storage values.
  Use reviewed publisher aliases and publisher-specific imprints. Do not
  normalize an issue's legal indicia publisher into its series publisher.
- Keep an exact amount, ISO 4217 currency and country separate. A bare symbol
  does not prove currency; currency does not establish a country. Preserve
  zero and precision. Distinguish cover, publication and Store dates. Never
  invent a month or day to make partial dates match.
- Resolve an issue value or protected blank first. Only then consider an
  unambiguous default, independently per field. Distribution and imprint
  can follow the series. Genres and keywords can use verified story consensus
  when the series has no list. Keep keywords out of comic XML. Follow the
  Issue guide for the narrower rules on disputed and physical defaults.

## Read and write boundaries

| Operation | Permitted behavior |
| --- | --- |
| Create or import | Collect available local evidence and eligible provider facts. Resolve identity and scope before accepting values. Preserve ambiguity for review. An issue may exist before a file. |
| Open editor or fetch comparisons | Read current accepted values and labeled defaults. Show alternatives separately. Fetch may update observations, never silently accept them. |
| Edit, save, clear or reset | Validate the selected fields or links, persist the exact decision, then reopen from committed state. Preserve untouched fields and protections. |
| Link or refresh | Verify identities. Evaluate eligible managed fields in configured order. Linking need not requery every existing provider. Preserve stronger saved evidence and deliberate exclusions. |
| Refresh library metadata | Default to Missing values only. Refresh existing metadata may also update eligible provider-managed values in the selected groups. Preview and revalidate each change. Protect edits, locks and deliberate clears. Never authorize file writes, new links or catalog expansion here. |
| Reconcile or upgrade | Preview exact differences. Distinguish harmless equivalence, missing values, disputed facts and protected values. Revalidate before Apply. Do not silently convert historical guesses into evidence. |
| Synchronize | Project approved values to eligible destinations. Respect file identity, safety, locks and conflicts. Preserve unsupported information and nested XML. Retry independently of provider access. |
| Remove, unlink or delete | Distinguish removing a relationship, unlinking its provider, deleting a file and deleting an entity. Show affected dependents and never resurrect excluded associations on refresh. |

### Refresh library metadata

**Utilities > Library Records** has three distinct actions. Choose by
destination, not by whether a comic exists. Refresh is the successor to
Enrich; internal job and URL names may retain the old term. It is not the
same as **Refresh metadata** on an individual record.

- Select scope, catalogs and field groups. **Missing values only** is the
  default. **Refresh existing metadata** also considers eligible
  provider-managed values. Never demote a stronger accepted value just
  because its provider is unavailable or outside the selected scope.
- Use local catalogs or explicitly include eligible cached API results.
  Core preview and Apply are library-only. Opening the utility does not
  authorize live requests. Separately initiated discovery, profile or
  [LOCG Overview](LOCG_METADATA_ENRICHMENT.md#live-provider-and-cache-boundaries)
  jobs have their own source choices and limits.
- Preview changes and provenance. Recheck the signed scope, mode, groups,
  identities, evidence, protections and revisions on Apply. Keep the same
  scope through pause and resume, including missing-only scope for older
  jobs. A successful update is not file approval.

### Reconcile library metadata

- Reconcile is offline and library-only. Start a background comparison explicitly.
  A Refresh Apply handoff uses only its completed records; never expand an issue
  to its siblings. Reopening a saved preview must not read the files again.
- Filter **Metadata conflicts** by series title or review the whole managed
  scope. Wait for a complete preview before resolving Title, Summary, Cover
  date or Store date. Verify file evidence for missing summaries or prices.
- Separate verified gaps from disagreements, protected fields, optional cleanup
  and differences which only require a later file update. Do not treat an absent
  library file as a missing registered file.
- Verify the owner, page, original file, current checksum, library revision,
  locks and source choices before saving a decision. A manual choice (including
  keeping the library) is a protected override. A verified missing-value fill
  retains its embedded source, not a manual lock. Save the selected fields,
  provenance and receipt together. Require a new comparison for any remaining
  fields on that record.
- **Metadata conflicts** decisions do not authorize writing a comic or
  `series.json`, linking providers or changing memberships. Keep specialized
  publisher, imprint, publication, character and checksum reviews separate.
  A checksum confirmation establishes a file baseline, not a metadata choice.

### Synchronize library metadata

- Preview offline from the library to eligible managed `series.json` folders,
  CBZs or both. Use the requested library scope or an exact handoff from
  Refresh Apply or saved conflict decisions. A handoff is not permission to
  include siblings or a parent. It never carries write approval.
- Select eligible rows on the current page (up to ten) and choose
  **Write selected files**. A signed selection can queue work only once.
  Nothing is preselected. A series row covers its listed folders; a comic
  row covers both XML documents. Revalidate the selection before writing.
  A submitted job is not a completed write. Check Queue and History for
  per-file outcomes and preview again if evidence changes.
- Manual confirmation does not require enabling automatic synchronization
  or change those switches. For the independent effects of saving or
  refreshing a series, see [automatic synchronization](SERIES_METADATA_PROPAGATION.md#automatic-synchronization).

### Issue file reconciliation

- Manual Synchronize approval is independent of automatic write settings.
  Refresh and Reconcile cannot grant write permission. A saved conflict
  decision can settle only its own field on the same verified file and
  library revision. Recheck destinations, source checksums, size protection
  and the reviewed values before publication. Never convert a comic or
  accept file metadata into the library during this projection, including
  recovery. Record the new file facts and preserve ownership.
- Group identical choices and verified publisher aliases, keeping the original
  sources visible. A recommendation is not a selection. Show the resulting
  library and XML values before applying a decision. A file-specific publisher
  choice cannot rename the series or transfer an embedded publisher ID.
- A printed month can corroborate an exact Cover date's month, not its day.
  Never assume the first is a placeholder or use a Store date to settle a tie.
- When the synopsis agrees and the extra text can be safely retained, offer
  Summary cleanup separately. Skipping it preserves each document's original
  Summary during unrelated changes. Only explicit cleanup moves the extra
  text into Notes. Different wording, uncertain attribution and protected
  fields still require review.

## Display matrix

| Page | Primary source | Context and limits |
| --- | --- | --- |
| Series | Accepted title, description, publisher, imprint, language, country, frequency, dates, status, catalog count and selected artwork | Compute owned, missing, read and wanted counts from library state. Aggregate accepted issue relationships if displayed. Show verified series links, not issue IDs as series links. |
| Issue | Accepted title, number, dates, summary, prices, classification, issue-specific facts, credits, appearances, ordered content and variants | Use the parent series for its title and publisher. Apply eligible inheritance only. Keep descriptive arc references distinct from confirmed memberships. Show registered file facts and manual cover ownership separately. |
| Story Arc | Accepted arc title, description, publisher, artwork, confirmed chapters and reading order | Use current linked issue labels. Label unresolved chapter evidence separately. Only show series publisher consensus when all chapters resolve and agree; do not override a protected blank. Derive progress from actual reading state. |

### Relationship requirements

Route examples below refer to internal, authenticated browser views. They
describe how Pullbox navigates saved relationships, not endpoints available
to integration keys. See the [public API](API_V2.md) for that contract.

- A creator credit needs an identified creator, a controlled role and its
  issue, content or cover target. A credit name may differ from a profile
  name. Retain original role wording; never invent an interior credit.
- A character appearance needs an identified incarnation, classification
  and scope. Unknown is valid when the evidence does not specify a role.
  An absent universe does not establish sameness or a conflict.
- Issue cast decisions bind an exact saved name to one directly verified
  issue or main-story profile, or keep it local. Never use an inferred
  story, a preview or a supplement to authorize an assignment. Spelling
  suggestions are not confirmations. Recheck the provider, issue, parent
  and incarnation before navigation. Lost evidence leaves the saved name
  local for review. Undo restores automatic matching. A list edit keeps
  unchanged names' evidence without transferring it by position. Never
  edit a global profile or write a local decision into an archive.
- Keep ordered content type, original label and sequence even for untitled
  entries. Distinguish stories (including remastered stories) from text
  stories, previews, excerpts and other supplemental material. Preview-only
  appearances stay with that entry, not the main issue cast.
- Creator and character discovery retain the complete verified content
  index, including entries without the requested credits. A verified empty
  roster is not an empty index. Complete missing entries and relationships
  only; do not replace saved lists, reinterpret existing types, or change
  accepted issue fields. Require the current issue and parent links and
  reject a shortened, ambiguous or reordered index. Preserve uncertain
  credits as evidence, not confirmed creator identities.
- Build Story titles from the classified LOCG index, in sequence, retaining
  literal untitled labels. Never use a text story as a comic title or main
  credit. Reconcile only an unprotected gap or the exact provider-managed
  list previously projected with text stories. Correct credit scope in place
  only on an exact verified occurrence, creator and role; never edit selected
  issue credits, original attributions or comic files during reconciliation.
- Edit the ordered Story titles list independently of the issue title,
  indexed content and its relationships. Synchronize that saved list to
  MetronInfo.xml only. Fill gaps, but require review to replace a different
  list unless the last finalized write, file checksum, issue identity and
  unprotected provider values still agree. Never silently discard embedded
  story IDs or annotations. A series-only edit is not a Story titles edit.
- For issue-title fallback, a positive GCD inferred-title flag outweighs
  a missing or negative flag on the same parent, issue, entry and title.
  Preserve both source reports. Never suppress an explicit issue title.
- Count the same linked character in a sole LOCG and GCD Local comic story
  once when their titles agree (including two untitled entries) and at least
  three independent creator identities share matching roles, including a
  writer. Keep separate counts for competing stories, inferred titles,
  related issues or conflicting classifications. Preserve each provider's
  story, appearance, role and identity. Recompute counts from current evidence.
- A sole unclassified LOCG entry can support saved library relationships
  when the linked GCD issue has one distinct comic story and the two entries
  share at least two independently identified creators in matching roles,
  including a writer. Do not infer from a related issue, an inferred title
  or disputed billing. Retain the original type. Recheck on read and never
  use inferred work to establish another identity.
- A team, location or universe needs a name and a local identity; preserve
  designations and disambiguation. A provider ID is not a prerequisite.
  Share a subject only by type, source, typed resource ID and universe
  context. A GCD group-name ID is not the group ID. Resolve it only with
  an unambiguous group reference on that issue. Keep exact aliases on the
  originating rows. A story credit or character affiliation is evidence,
  not an accepted issue membership. Never merge local rows by spelling.
  Keep the saved identity through manual reordering and exact retained
  names (including the designation for universes), not by list position.
  An operator can confirm a local row against a verified comparison or
  direct story on that same issue. Bind the decision to the current issue,
  provider links, subject type, evidence and saved rows. Revalidate before
  publishing and during finalization. Do not offer characters' affiliations,
  inferred stories, previews or supplements as issue-level identities.
  An identity-only choice does not replace the field's source, transfer a
  provider's native ID or edit shared data. Detach manual links independently
  of their labels on provider unlink.
- A local variant needs an issue and an identifying label. Portraits and
  cover uploads are optional. Never discard user assets on a cache rebuild.

### Identity and membership decisions (rules 8-10)

- Resolve identity, accepted membership and credit role separately. Use
  verified explicit cross-references and scoped confirmations first. Keep
  rejections and undo decisions. A new provider claim or a competing ID
  must not silently extend a reviewed group.
- Project accepted creator roles separately for each XML format. Preserve
  the library byline and exact roles, including roles neither format can
  represent. Compare files to their projections, not the full library
  role list. A matching byline on a verified issue or story may suggest a
  more specific assist role, but never assigns it or links two identities.
- Inferred links require unique compatible primary identities and at least
  two distinct verified issues from the same provider pair. Count a series
  and issue designation once, not each file, role, story or feed. Require
  compatible creator billing on both issues, including evidence of the exact
  printing for a cover. Never infer a third link by transitivity.
- A single middle initial may be omitted, or written with or without a
  period, between the same full first and last names. Keep the two-issue
  rule. A competing initial or another same-provider ID using either form
  requires review. Do not drop suffixes, full middle names or first initials.
- For creator identity only, Artist is compatible with both Penciller
  and Inker credited to one profile on the same identified interior story
  in one provider feed. Neither role alone qualifies. Count at most one
  vote per issue designation, never combine stories, and do not generate
  an Artist credit or infer pencils and inks from the Artist label.
- Compare case, spacing and typographic equivalents without rewriting
  original names. Kal-El and Kal El are equivalent aliases. A trailing
  parenthetical can be an independently attested alias, an incarnation
  (Earth Alpha), or an unknown qualifier. Never discard it blindly. Missing
  alternate names and universes are neutral. Conflicting evidence or rival
  identities require review, even with repeated shared issues.
- Suggest close spellings and adjacent letter transpositions on shared
  issues for review only. Neither a similarity score nor source priority
  proves identity. A decision concerns the exact profiles, not their names.
- Normalize Penciler/Penciller, Colorist/Colourist and Letterer/Lettering
  within the same scope. Keep Artist, Inker, Penciller, Editor and Assistant
  Editor distinct. Once identity is established, differences in roles do
  not create another person. Preserve every original role and credit target.
- For an unresolved saved byline, Editor and Assistant Editor, or Artist and
  Penciller (including saved pencils with inks), can support navigation when
  the same local creator and provider profile have exact billing on two
  other distinct issues.
- A saved Penciller or Penciller with Inker can also link to an already
  confirmed creator group when two distinct providers directly credit that
  name as an interior Artist on this issue. Count GCD Local and API once.
  Exclude previews, inferred stories and covers. A namesake elsewhere is
  not a rival unless IDs or review decisions conflict. Respect overrides
  and ambiguity on this issue. Show one library card and use only the saved
  roles in both directions. Never infer inks from art or merge identities
  from this rule.
- Review an unresolved credit on the issue itself. A confirmed choice links
  only that saved byline to a profile with direct, verified billing on the
  same issue. Never use a preview, supplement, inferred story or cover alone
  to support interior work. Show possible spelling and role differences for
  manual confirmation only. Preserve saved names and roles, other issues,
  provider evidence, global identity groups and embedded metadata.
- Keep local excludes the byline from automatic linking and missing-credit
  discovery. Undo returns the credit to normal matching. Recheck a chosen
  profile on read: lost evidence leaves the credit local for review, never
  redirected to a namesake. Removing or replacing the credit retires its
  decision; unrelated edits preserve it.
- In the Issue editor, an operator can choose a different credited name
  and one or more standard roles. Profile choices require verified billing
  on that issue for each selected target (issue or cover). Do not use
  alternate cover, preview or supplementary credits to justify a link.
  Changing only the selected profile retains the source of the saved text.
  Recheck the credit list, profile evidence and prior decisions on save.
  Keep the profile decision in the library, including through paired file
  writes and recovery. Never copy a chosen profile ID into an XML ID slot.
- Check discovery coverage per saved byline. Partial billing does not close
  discovery for file or legacy credits. For a known source, check only the
  verified provider issue from which the credits were accepted.
- A verified alternate cover credit can resolve a saved cover byline on
  that issue. It cannot add an issue credit, identify a digital copy or
  merge profiles. A same-name profile from another provider on other work
  does not veto a unique cover credit. Check for competing credits and
  bylines on the issue, duplicate IDs for that name within a provider,
  conflicting provider claims and prior decisions even on single-issue views.
  Exact evidence wins. An accent-only difference can support navigation
  only for a unique variant and artist when the verified structured credit,
  profile and that cover's listing agree. Preserve both original spellings.
  Neither fallback overrides manual edits, explicit IDs or protected blanks.
- Issue cards and library navigation use accepted relationships. A saved
  label lacking a reliable profile link is still visible as library text.
  Never invent a profile link from a name alone. Provider-only evidence
  belongs in a separately labeled view, not in the accepted set. Distinguish
  unpopulated history from intentional clears. Preview changes per issue
  before migrating any legacy associations; never bulk-merge on read.
- For creator issue lookups, `GET /api/v1/creators/{profile_id}/issues?library=true`
  returns saved credits for the linked profile group. Each credit retains
  its byline, role and issue or cover scope. Its source is `library`, not a
  claim that the provider supplied that spelling or role. The navigation
  key is the same local `profile_id` used by cards and Creator Credits exports.
  The default endpoint continues to report provider observations. Only that
  view supports supplemental credits or narrowing to a single provider.
  Never write the library navigation key to either XML file.
- For characters, `GET /api/v1/characters/{character_id}/issues?library=true`
  returns `saved_names` in issue order for that verified profile group.
  Use those names on the library tab, not the profile's display name.
  Roles remain evidence about that group's appearances on the issue.
  The default provider view does not include saved names. Supplemental
  evidence and single-provider filtering belong only in that view.
  Export **Characters** as names, and **Character Profiles** as ordered
  names with roles and the same local navigation key as the issue card.
  No current link means no key and no inferred roles. Neither the key
  nor the relationship decision replaces a provider ID in XML.
- For teams, locations and universes, `GET /api/v1/issues/{issue_id}/subjects`
  reads the saved rows in field order, preserving names and designations.
  A local or unverifiable row has no navigation key. Require the current
  verified issue and parent, the correct resource type and universe context,
  and either the accepted native ID or still-current evidence for a manual
  choice. Never use the GCD group-name ID as the team ID.
  `GET /api/v1/subjects/{subject_id}/issues` lists each linked issue once
  and reports its own saved labels. A provider-only appearance, affiliation
  or cleared membership does not count. The optional profile exports carry
  the same library keys. Neither these keys nor manual confirmations are
  written to the embedded XML.

## Acceptance checks

Test an import, a selected provider value, a custom edit, an intentional
clear, reset, refresh, provider unavailability, priority reorder, unlink
and repeat save. Compare storage, provenance, reopened fields, pages, reverse
lookups, exports and supported projections at the same revision. Verify
unchanged protected values and no duplicate work on repeat.

Examples: store language as `en`, display `en - English`; keep exact price,
market and currency separate; retain partial publication date precision;
write actual file page counts to both XML files, not catalog page counts.
Keep library-only fields such as keywords out of unsupported destinations.
Do not silently overwrite unknown XML or user edits outside Pullbox.

See the [metadata delivery plan](METADATA_LIBRARY_PLAN.md) for implementation
history and the [database standards](DATABASE_STANDARDS.md) for storage rules.
