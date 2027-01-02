# Signed development images

The opt-in `edge` channel packages selected, validated commits from `develop`.
It is not a general-availability release and does not update `latest`, create a
version tag, or create a GitHub Release. Builds are manual; merging to `develop`
does not automatically run full validation or publish an image.

This workflow change must be merged into `develop` before using this runbook.
Local workflow tests do not demonstrate that an image has been published.

## Maintainer publication

1. Select a reviewed commit on `develop`. The application version must end in
   `-dev`. Coordinate merges while validating so all four runs test the same SHA.
2. Explicitly run the existing full validation workflows against `develop`:

   ```bash
   gh workflow run ci.yml --ref develop
   gh workflow run security.yml --ref develop
   gh workflow run workflow-hygiene.yml --ref develop
   gh workflow run docker-validate.yml --ref develop
   ```

   These are full runs, including the Python matrix, browser/accessibility
   tests, migration checks, security checks, and trusted production Docker
   validation. They consume CI resources. The image workflow never dispatches
   these checks on its own.

3. Wait for all four to complete successfully and confirm they tested the exact
   same commit that is still selected on `develop`. For each workflow, inspect
   its manual runs, for example:

   ```bash
   gh run list --workflow ci.yml --branch develop --event workflow_dispatch \
     --json databaseId,headSha,status,conclusion
   ```

4. Explicitly publish that validated development snapshot:

   ```bash
   gh workflow run docker-release.yml --ref develop
   ```

   There is no custom tag input. A manual run on a feature branch, `main`, or a
   version tag is rejected before checkout and before using a self-hosted Docker
   runner. Stable releases still use the existing signed version-tag push flow.

5. Wait for the complete Docker Release workflow, including signature
   verification and promotion, to succeed. Share its run URL, source SHA, and
   published digest with testers. The `release-image-digest` artifact contains
   `digest.txt`; `tag.txt` is intentionally empty for a development build.

The development gate reads GitHub Actions evidence with read-only `actions` and
`checks` permissions. For each of the four workflows it requires the latest
manual `develop` run for the exact SHA, from this repository, with trusted
GitHub Actions check-suite provenance. The workflow must have succeeded and its
required jobs and meaningful steps must have completed successfully. PR
aggregates, preflight-only checks, release-sync shortcuts, skipped jobs, older
successful runs superseded by failures, and another commit's checks do not
qualify. Missing or malformed API evidence blocks publication.

### Historical edge exception (expired)

The following record explains earlier releases. The December 8, 2026
deadline has passed. None of these approvals authorize a new build.

The edge following PR #198 could use its reviewed inventory of 52 High findings
only on the exact merge commit of the release-controls PR. Its first parent must
be the merge of #198 (`bfe720976d50c0a9f26c848039cf0d8c9dd0676a`), with no
application changes. The image identifies the controls merge as its revision.
The approval ends after 2026-12-08 UTC or at the next base refresh, whichever
comes first. Both final architecture digests must match the entire inventory,
including package versions and fix states. A new Critical, an available fix,
or any inventory difference blocks promotion. This replaces the one-time #197
grant; it does not change the policy for stable tags or other edge commits.

On December 4, the same exact inventory was also approved for one notification
follow-up edge. Before publication, its validation exposed a test-server port
race and a fast-rollback hydration bug. The approval was extended to their
narrow fixes for the same single publication. The approved application is now
`a02f1f8e982f006b6691c82f4452b3f8546fb3a2`. Only the direct follow-up merge of
`feature/ci-partial-reruns` may use this approval. Its allowlisted diff contains
CI/release controls, E2E grouping tools and evidence, their regression tests,
and development runbooks. Application code, the changelog, dependencies, image
definitions, and vulnerability policies cannot change.
The existing deadline, exact base digests, both-platform inventory checks, and
rejection of new findings or newly available fixes are unchanged. No subsequent
edge commit or stable release inherits this approval.

On December 5 the single-publication approval was extended to the narrow
OpenSSL security overlay and its CI readiness fixes in PR #205. It replaces
all three OpenSSL runtime packages with Debian `3.5.10-1~deb13u1` and removes
their 27 exceptions. Only the remaining 25 previously accepted matches are
permitted, with unchanged identities, versions, fix states and deadline. Both
local architecture inventories match that strict subset exactly; both final
native architecture digests must independently pass the same checks before
promotion. The reduced inventory fingerprint is
`579af5b0537a01dac3db130353d28c25f65513ab6b09facd0a665478ed24cbea`.
The workflow is bound to PR #205's exact merge directly after the approved
application commit, its named CI/security files, the exact policy checksum,
unchanged DHI base manifests and the original December 8 deadline. New findings,
available fixes, a changed inventory, another source commit, stable tags or
future edge builds are not authorized by this grant.

### Promotion checks

Immediately before edge promotion, both architectures are scanned again from
the signed immutable index. Signing-only retries retain the image generation,
not an older vulnerability assessment. A newly available fix or finding blocks
promotion without forcing an unrelated platform rebuild.

### Reviewed public edge

This path is opt-in and does not add ignores to either scan policy. Before
merging or staging a reviewed release, build a private OCI candidate and
review the complete AMD64 and ARM64 Grype JSON, including ignored matches.
Record the reviewed DHI runtime and builder digests. The two architecture
inventories must match the same reviewed fingerprint. The fingerprint is
SHA-256 of the sorted, deduplicated array of all High or Critical
`[id, package type, package name, package version, severity, fix state,
sorted fixed versions]` rows, as compact JSON followed by a newline. An OCI
preflight from an unmerged commit is evidence of the source and dependencies
tested, not authorization to promote an image built from the eventual merge.

Configure two GitHub environments, `edge-release-staging` and
`edge-release-promotion`, restricted to the `develop` branch with a named
required reviewer. The workflow checks the actual required-reviewer rule
and recorded approval; an absent or unprotected environment cannot
authorize an image. No registry secrets belong in these environments.

After the preflight review and separate approval to merge, qualify the exact
merge SHA with the four manual development validation workflows above.
To request one reviewed build, fill in all five `edge_review_*` inputs on
Docker Release: the exact qualified SHA, the reviewed inventory fingerprint,
the runtime and builder index digests, and a UTC expiration within 48 hours.
An omitted review request retains the default release path. For a public
recap, also select `full_edge_changelog`.

1. In the workflow, review the source, fingerprint, base digests and
   expiration. **Staging approval permits public writes**: the existing
   native builders upload content by digest, then assemble a staging tag
   in both public registries. It does not move `edge`. Reject staging if
   public candidate artifacts have not been authorized.
2. After both staged scans succeed, inspect the
   `reviewed-edge-staged-scans` artifact. Approve
   `edge-release-promotion` only for the displayed index digest and
   accepted findings. The review covers only this run, not another
   dispatch or rebuild.
3. The workflow signs and verifies that exact digest in both registries.
   It rechecks current `develop`, approval, expiration, base digests,
   and the fresh complete inventories immediately before promotion.
   Critical, known-exploited or fixable High findings, an inventory change,
   or incomplete evidence block promotion. The final raw reports are in
   `reviewed-edge-final-scans`. Only a successful promotion triggers Discord.

A reviewed Docker Release must complete on its first attempt, so rerunning
jobs cannot inherit an approval after rebuilding a candidate. A failed
reviewed run needs a fresh dispatch and reviews. This does not change
ordinary exact-commit CI retries, the default edge path, or stable release
checks. Expiration blocks reuse of an approval; it does not retract an
already published image.

The existing advisory Bandit findings policy remains advisory, but Bandit must
actually run and upload its report. The development channel requires successful
whole workflow runs: an informational CodeQL job failure may therefore prevent
publication even when the aggregate Security Required check is green.

If `develop` advances between validation and dispatch, validate the newly
selected commit before retrying. The exact-SHA gate is also checked again before
promoting `edge`, so a new failed or unfinished validation run blocks promotion.

For any workflow type, use **Re-run failed jobs** or select one failed job.
Successful independent jobs remain valid on the same commit and workflow run;
GitHub reruns the selected job and its real dependents. A newer failed result
cannot be replaced with an older green one, and a new commit needs fresh checks.

The development gate reads GitHub's effective latest job graph, including
carried-forward successes. It still checks every required job and meaningful
step, exact source, canonical repository, and trusted workflow provenance.
No skipped group, incomplete report, or missing artifact can authorize release.

Preparation outputs identify their own generation. Native builds may reuse that
preparation on a later attempt. Each manifest publication creates a new
run/attempt-specific candidate and build tag from its actual platform digests.
Signing and promotion retries retain that manifest generation and digest instead
of inventing a new build identity. Rebuilding a platform reruns its dependent
validation, manifest, signing and publication jobs; the other architecture need
not be rebuilt. Retry uploads replace only their same-named artifact in that run.

## Tags, digests, and signatures

Both registries carry the same multi-platform digest:

- `ghcr.io/pullboxapp/pullbox`
- `docker.io/pullbox/pullbox`

Development publication uses three kinds of reference:

| Reference | Purpose |
| --- | --- |
| `edge` | Rolling opt-in channel, updated only after both registry signatures verify. |
| `sha-<full-commit-sha>-run-<run-id>-<manifest-attempt>` | Unique publication generation; signing retries retain it, while a rebuilt manifest receives a new tag. |
| `@sha256:<digest>` | Definitive immutable artifact identity; preferred for reproducible tester reports. |

The builders first publish untagged platform digests. After Grype, smoke, and
runtime checks, the manifest job creates `candidate-<run-id>-<attempt>` staging
tags. These staging tags are not the tester channel and may be unsigned if a
later step fails. The signing job signs and verifies the multi-platform digest
in both registries, then promotes that exact index to the development tags
without rebuilding it. SBOM/provenance attestations remain attached.

Run-specific tags avoid accidentally reusing a commit tag when rebuilding the
same source. This is not a claim of bit-for-bit reproducible builds or registry
enforced tag immutability: timestamps, build provenance, dependencies, or base
image updates can change the digest. Pin the digest to reproduce the exact
artifact. Staging references are retained on failure for investigation; registry
cleanup is a separate deliberate maintenance operation.

Verify the digest before running it, substituting the digest reported by the
successful workflow:

```bash
cosign verify \
  --certificate-identity 'https://github.com/pullboxapp/pullbox/.github/workflows/docker-release.yml@refs/heads/develop' \
  --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \
  'ghcr.io/pullboxapp/pullbox@sha256:<digest>'
```

For Docker Hub, use the same command with
`docker.io/pullbox/pullbox@sha256:<digest>`. Signing establishes artifact origin
and integrity, not stability or freedom from bugs. Docker does not automatically
enforce this Cosign verification when pulling an image.

Promotion is not a cross-registry transaction. If the second registry update
fails, one registry's `edge` may advance while the other remains on the previous
snapshot; the workflow fails and both candidate signatures have already been
verified. Do not advertise the build as successfully published until the entire
workflow is green. Investigate and retry signing/promotion for the same verified
candidate digest; do not bypass verification or manually point `edge` at an
unsigned candidate. Changed source or artifact inputs require regenerating and
revalidating the affected dependency chain.

## Discord edge announcements

After signing, verification, and promotion succeed in both registries, the
Docker Release workflow posts to the existing announcements webhook. Configure
`DISCORD_WEBHOOK_ANNOUNCEMENTS` in the app repository's Actions secrets. No
additional webhook or support-bot configuration is required.

Each publication is labeled **Edge / Preview** and identifies the application
version, source commit, build tag, and image digest. Notes include complete new
or edited entries from `CHANGELOG.md`'s Unreleased section since the previous
successful edge publication. Wrapping-only changes do not repeat an entry.
If no earlier edge publication exists, the latest stable ancestor tag supplies
the baseline. A rebuild with no changed notes still announces its build identity
and explains that no curated entries changed. Changelog and documentation links
refer to the published commit rather than the moving `develop` branch.

For a first announcement or an intentional recap, explicitly select
`full_edge_changelog=true` when dispatching Docker Release. It posts the entire
current Unreleased section, labeled as a full changelog, without stable release
history. This option defaults to false, so later publications stay incremental:

```bash
gh workflow run docker-release.yml --ref develop -f full_edge_changelog=true
```

The first message contains an intentional `@here`, with everyone-mention parsing
enabled for that fixed message text. User and role mentions remain disabled.
Discord applies channel permissions and each member's notification settings;
`@here` targets online members. Long notes continue in numbered messages without
another mention or push notification. The formatter does not truncate entries.
The first delivery is confirmed only if Discord returns the expected message
content and `mention_everyone=true`; otherwise it stops for review without
retrying the ping. Its delivery record explicitly records `@here confirmed`.

Each message has a separate delivery record in the `pullbox-discord-edge`
GitHub Deployment environment. Confirmed messages are skipped on a notification
retry. A reserved message without confirmed success blocks further delivery
until a maintainer checks Discord and the workflow evidence, preventing an
uncertain send from causing another ping. Notification failure does not undo
the already published images. The notification job may be retried on its own;
signing-only retries retain the publication identity and confirmed deliveries.

To inspect payloads without contacting Discord, use the notification module's
`--dry-run` option and an explicit `--previous-sha`, together with the published
`--version`, `--sha`, `--build-tag`, `--digest`, and `--run-id`. This preview reads
both changelogs from Git and prints the payloads without reserving deliveries.
Add `--full-changelog` to preview the full-note option offline.

## Tester isolation and rollback

Use a separate development container with separate host port, appdata/database,
library, downloads, and import-source copies. Do not share a production `/data`
mount or let development automation modify the production library or downloader
queue. Use a dedicated downloader category/destination if testing acquisition.

Prefer pinning the supplied digest over following `edge` with an automatic
container updater. Keep the source SHA, image digest, architecture, and run URL
with each test report. Before upgrading a test instance, take a consistent full
appdata backup (including `config.xml`) and protect any test files you need.

Database migrations run at startup. Changing the image back to a GA tag does
not roll the database or filesystem back. Restore the matching pre-upgrade
appdata backup and necessary files into the isolated test environment, or start
again with fresh test state. Do not attach a development-migrated database to an
older production image.

## Verification references

- [GitHub workflow-run API](https://docs.github.com/en/rest/actions/workflow-runs)
- [GitHub job evidence for a specific run attempt](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt)
- [Docker manifest-index copying](https://docs.docker.com/reference/cli/docker/buildx/imagetools/create/)
- [Cosign verification](https://docs.sigstore.dev/cosign/verifying/verify/)
