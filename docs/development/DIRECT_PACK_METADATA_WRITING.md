# Direct Pack Metadata Writing

The development-only `PULLBOX_METADATA_PAIRED_DIRECT_WRITER_ENABLED` flag now
covers separable same-series packs as well as single-comic direct downloads.
Embedded metadata updates must also be enabled by the effective import policy.
The Import flag does not control this consumer. Production defaults remain off.

## Batch Boundary

The existing direct executor still owns acquisition state, download history and
the final database commit. Extraction, issue eligibility, naming, permission
application and registration retain their existing services. Already-owned
members are left alone unless the initiating issue explicitly requests a
replacement; non-initiating members still require Wanted or Downloading status.

Before registration, the pack stages all eligible paired outputs through the
same verified metadata assembly and archive reconciler as manual imports.
It then locks and rechecks the acquisition, selected artifact, history,
metadata, issue eligibility, effective policy and destination. Registration
publishes the prepared output without overwriting an unrelated destination.
There are no intermediate per-member commits or separate readers after the
batch starts mutating canonical state.

Both XML documents derive from one canonical metadata state. An unresolved
metadata conflict during staging stops the entire batch before registration.
Recovery identifies the member number and offers **Retry import** on the retained
pack, not **Review metadata** for a single registered comic. After the user
corrects the catalog or pack contents, the runner revalidates the pack and its
eligible members. An unchanged conflict remains pending. No new download is
needed, even when the worker that first encountered the conflict has exited.
Older entries with the exact pre-registration diagnostic and multi-issue coverage
also support a recheck; a single-file copy marker excludes that path. This is
a retry of current evidence, not an override or a per-member XML field editor.

For a CBZ member with a comparable catalog field, expanding Recovery shows
**Metadata at last import check**, for example, Library: 5 and ComicInfo.xml: 7
for the series issue count. These are saved observations, not choices. Opening
the row does not inspect the archive or start a download. Each failed recheck
replaces the previous comparison; older entries have none until rechecked.
Descriptions, credits, and private XML fields are not copied into this display.
Identity and schema failures still block; non-ZIP members are not decompressed
a second time just to add an explanation.

## Safety And Cancellation

Allow-once size approval must match the exact downloaded pack signature. It
raises only the resource bound for its members, not dangerous-path, payload,
integrity or metadata-identity checks. The configured global limit is unchanged.

Archive preparation is interruptible. A process cancellation drains an
already-started short atomic publication before cleanup. A later registration
failure or cancellation removes only the exact unchanged paired outputs owned
by this batch, rolls back registration and leaves history unimported. Existing
replacement-stash rollback still restores the previous comic. Normal successful
completion retains the executor's existing quarantine cleanup.

This is not a new durable pack publication journal. These tests do not establish
hard-crash or lost-final-commit recovery guarantees beyond the existing executor.
Combined books are not split into guessed page boundaries, and mixed-series
packs remain rejected by the existing extractor.

## Overlapping Pack Completion

If another request imports the same issue during pack preparation, the guarded
ownership failure is now `direct_pack_ownership_changed`, not a single-file XML
conflict. Pack completion checks only affected requests; Retry import also uses
this completion path. The exact legacy ownership-guard error is recognized.

Reconciliation verifies a sole owned CBZ, matching embedded issue ID and number,
non-conflicting metadata, archive safety/integrity, and unchanged file/metadata
bindings under the existing mutation lock. Optional descriptive enrichment does
not require rewriting the comic. Missing, ambiguous, unsafe, changed, replacement,
and genuine metadata-conflict cases stay unresolved.

The redundant request is superseded, its Recovery entry is resolved, and its
activity notification no longer requires attention. Original failure evidence
and the retained pack remain available. The failed attempt is not recorded as a
second successful import, and no download or file write is performed.

`tests/integration/metadata_identity/test_direct_pack_completion.py` covers both
completion orderings, legacy recovery, optional enrichment, positive identity
proof, unchanged bytes, cancellation, and concurrent file/metadata changes.

## Qualification

`tests/integration/metadata_identity/test_direct_pack_writer_boundary.py`
exercises the actual executor on disposable SQLite and PostgreSQL databases.
It covers independent writer flags, XML identity/number agreement, later-member
conflicts, concurrent state changes, size approval, native conversion, existing
ownership/replacement, publication failure, cancellation and retry.

Set `PULLBOX_METADATA_TEST_POSTGRES_URL` to the dedicated
`pullbox_metadata_contract_test` database to run the PostgreSQL lane. Tests must
never point at a development or production library database.
