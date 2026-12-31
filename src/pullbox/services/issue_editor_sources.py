"""Issue editor comparisons: exact linked details, never a search or a refresh."""

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.featured_names import APPEARANCE_FIELDS, MAX_NAMES
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.publication import (
    PHYSICAL_LABELS,
    PUBLICATION_FIELDS,
    comicvine_label,
    publication_choices,
)
from pullbox.core.publication_colors import COLOR_OPTIONS
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.schemas.issue_metadata_editor import LIBRARY_ISSUE_FIELDS
from pullbox.schemas.metadata_sources import (
    Comparison,
    ComparisonSource,
    LocgComparisonSource,
    MetadataDomain,
    ProviderIssueRead,
    SourceCapability,
    SourceOutcome,
    SourceStatus,
)
from pullbox.services import editor_observations as observations
from pullbox.services import gcd_variants, locg_issue_editor
from pullbox.services.gcd_unnumbered import is_gcd_unnumbered, recheck_standalone_issue
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.issue_metadata_editor import (
    custom_issue_value,
    display_editor_value,
    structured_rows,
)
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_editor_origins import featured_choices, sign_comparison
from pullbox.services.metadata_issue_collection import (
    catalog_only,
    matches_issue,
    save_issue_catalog,
)
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.metadata_story_titles import Inferences, gcd_inferences, profile_story_title
from pullbox.services.series_metadata_links import SOURCE_LABELS

if TYPE_CHECKING:
    from collections.abc import Awaitable


def _values(profile: ProviderIssueRead, inferred: Inferences = frozenset()) -> dict[str, str]:
    label = (
        comicvine_label(profile.title)
        if profile.source.identity_namespace == IdentityNamespace.COMICVINE
        else None
    )
    values = publication_choices(title=label, issue=True)
    for field in LIBRARY_ISSUE_FIELDS:
        if field in {
            "description_kind",
            "series_groups",
            "foc_date",
            "cover_type",
            "printing",
            "edition_format",
            *PUBLICATION_FIELDS,
            *COLOR_OPTIONS,
            *PHYSICAL_LABELS,
            "distributor_sku",
            "genres",
            "tags",
            "alternate_series",
            "alternate_number",
            "alternate_count",
            "collection_title",
            "manga_volume",
            "main_character_or_team",
            "review",
            "black_and_white",
            "manga",
        }:
            # No exact provider equivalents. Never infer these from series, cast or summary.
            continue
        fields = profile.edition_choices if field in EDITION_FIELDS else profile
        if fields is None:
            continue
        value: object
        if field == "variant_name":
            # Only GCD's label names the actual edition. Metron's "Main listing"
            # is context for its prices and barcodes, not a variant name.
            if profile.source not in (MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2):
                continue
            value = profile.edition_choices.label if profile.edition_choices else None
        elif field == "cover_date":
            value = profile.confirmed_cover_date
        elif field == "publication_date":
            value = profile.publication_date_choice
        elif field == "alternative_number":
            value = profile.alternative_number_choice
        elif field == "notes":
            value = profile.notes_choice
        elif field == "keywords":
            value = profile.keyword_choices
        else:
            value = getattr(fields, field)
        if field == "page_count" and profile.page_count_choice:
            value = profile.page_count_choice
        text = display_editor_value(value)
        if not text:
            continue
        try:
            values[field] = display_editor_value(custom_issue_value(field, text))
        except ValueError:
            continue
    for key, kind in (("characters", "character"), ("teams", "team"), ("locations", None)):
        names = profile.list_choices.get(key)
        if (
            profile.source is MetadataSource.GCD_LOCAL
            and kind
            and len(profile.featured_names) < MAX_NAMES
        ):
            # GCD's free-text "appearance" records have no reliable type.
            names = tuple(name for group, name in profile.featured_names if group == kind)
        if not names:
            continue
        try:
            values[key] = display_editor_value(custom_issue_value(key, "\n".join(names)))
        except ValueError:
            continue
    if "title" not in values:
        title = profile_story_title(profile, inferred)
        if title:
            values["title"] = title
    return values


def _apply_choices(
    row: ComparisonSource,
    profile: ProviderIssueRead,
    issue_id: int,
    inferred: Inferences = frozenset(),
) -> None:
    row.values = _values(profile, inferred)
    if "title" in row.values and not (profile.title or "").strip():
        row.field_labels["title"] = f"{row.label} (story title)"
    row.resource_ids = {
        key: ids
        for key, ids in profile.resource_ids.items()
        if key in APPEARANCE_FIELDS
        and key in row.values
        and len(ids) == len(row.values[key].splitlines())
    }
    if worlds := structured_rows(profile.universe_choices):
        row.values["universes"] = display_editor_value(profile.universe_choices)
        row.structured["universes"] = worlds
        if (ids := profile.resource_ids.get("universes")) and len(ids) == len(worlds):
            row.resource_ids["universes"] = ids
    row.featured_choices = featured_choices(
        profile.featured_names,
        issue_id,
        row.source,
        profile.external_id,
        profile.series_external_id,
    )
    edition = profile.edition_choices
    if edition is None:
        return
    for field in EDITION_FIELDS.intersection(row.values) - {"variant_name"}:
        details = [edition.label] if edition.label else []
        if field == "gtin" and edition.gtin_from:
            details.append(f"from {edition.gtin_from}")
        if details:
            row.field_labels[field] = f"{row.label} ({', '.join(details)})"


async def compare_issue_sources(
    session: AsyncSession,
    issue_id: int,
    *,
    remote: bool,
    gcd_api_enabled: bool,
    locg: LocgDiscovery | None = None,
    locg_cursor: str | None = None,
    locg_refresh: bool = False,
) -> Comparison:
    before = await issue_editor_state(session, issue_id)
    member = before.issues[0]
    links = {ref.namespace: ref.external_id for ref in member.identities}
    parents = {ref.namespace: ref.external_id for ref in before.series.identities}
    bindings = await observations.issue_bindings(session, issue_id, before.series.local_id)
    experimental = await locg_issue_editor.prepare(session, locg, before, bindings)

    async def recheck() -> None:
        if before != await issue_editor_state(
            session, issue_id, lock=remote
        ) or bindings != await observations.issue_bindings(
            session, issue_id, before.series.local_id
        ):
            raise ValueError("This issue changed. Reopen the editor before comparing.")

    if locg_cursor is not None or locg_refresh:
        if not remote or not experimental:
            raise ValueError("The LOCG link is no longer available. Reopen the editor.")
        await session.rollback()
        page = await experimental.compare(
            before, remote=True, cursor=locg_cursor, force=locg_refresh
        )
        await recheck()
        await experimental.remember(session, accept_publication=False)
        return Comparison(sources=[page], can_fetch=True)

    retained = await observations.retained(session, bindings, ProviderIssueRead)
    reader = MetadataSourceRegistry(
        await load_source_runtime(session, gcd_api_enabled=gcd_api_enabled),
        gcd_api_enabled=gcd_api_enabled,
        read_cache=source_read_cache(session),
        revalidate_reads=remote,
        include_issue_contents=True,
    )
    await session.rollback()
    capability = SourceCapability.ISSUE_DETAILS
    sources = [
        source
        for source in reader.ordered_sources(domain=MetadataDomain.ISSUES)
        if source.identity_namespace in links
        and source.identity_namespace in parents
        and source in reader.factories
        and capability in reader.factories[source].capabilities
    ]
    local = {
        source
        for source in sources
        if SourceCapability.OFFLINE in reader.factories[source].capabilities
    }

    async def matches(source: MetadataSource, profile: ProviderIssueRead) -> bool:
        return await matches_issue(reader, before, source, profile, cache_only=not remote)

    started = datetime.now(UTC)
    fetched: list[tuple[ProviderIssueRead, datetime]] = []
    choices: dict[MetadataSource, ProviderIssueRead] = {}

    async def compare(source: MetadataSource) -> ComparisonSource:
        external_id = links[source.identity_namespace]
        row = ComparisonSource(
            source=source, label=SOURCE_LABELS[source], status=SourceStatus.NOT_QUERIED
        )
        unavailable = reader.source_availability(source, capability)
        retry = None
        if unavailable:
            row.status = unavailable
        elif remote or source in local:
            if (
                remote
                and source not in local
                and reader.read_cache
                and (source not in retained or retained[source] is not None)
            ):
                saved = await reader.read_cache.peek_issue(
                    source, reader.runtime[source].policy.cache_revision, external_id
                )
                previous = retained.get(source)
                if (
                    saved
                    and (not previous or saved[0] >= previous[0])
                    and await matches(source, saved[1])
                ):
                    choices[source] = saved[1]
                    row.status, row.checked_at, row.notice = (
                        SourceStatus.OK,
                        saved[0],
                        "Using cached issue details.",
                    )
                    fetched.append((saved[1], saved[0]))
                    return row
            result = await reader.issue(source, external_id)
            row.status = result.status
            retry = result.retry_after_seconds
            if row.status == SourceStatus.OK:
                if result.data and await matches(source, result.data):
                    choices[source] = result.data
                    row.checked_at = started
                    if source not in local:
                        fetched.append((result.data, started))
                else:
                    row.status = SourceStatus.INCOMPATIBLE_RESPONSE
        if source not in local and (
            row.status == SourceStatus.NOT_QUERIED or row.status in observations.TRANSIENT
        ):
            last = retained.get(source)
            if reader.read_cache and (last is not None or source not in retained):
                cached = await reader.read_cache.peek_issue(
                    source, reader.runtime[source].policy.cache_revision, external_id
                )
                if cached and (not last or cached[0] > last[0]):
                    last = cached
            if last and await matches(source, last[1]):
                row.checked_at = last[0]
                if row.status == SourceStatus.NOT_QUERIED:
                    row.status = SourceStatus.OK
                choices[source] = last[1]
        if row.status not in {SourceStatus.OK, SourceStatus.NOT_QUERIED}:
            row.notice = (
                source_access_detail(
                    SourceOutcome(source=source, status=row.status, retry_after_seconds=retry)
                )
                or "No matching issue values returned."
            )
            if row.checked_at:
                row.notice += " Showing the last successful comparison."
        return row

    lookups: list[Awaitable[ComparisonSource | LocgComparisonSource]] = [
        compare(source) for source in sources if not remote or source not in local
    ]
    if experimental:
        lookups.append(experimental.compare(before, remote=remote))
    rows = await asyncio.gather(*lookups)
    catalogs = [profile for profile, _ in fetched]
    if remote:
        catalogs.extend(await catalog_only(reader, before, local))
    variants = (
        await gcd_variants.issue_variants(reader, before, catalogs)
        if remote and gcd_api_enabled
        else ()
    )
    await recheck()
    for catalog in catalogs:
        if is_gcd_unnumbered(catalog):
            await recheck_standalone_issue(
                session, reader, before.series.local_id, issue_id, catalog
            )
    inferred = await gcd_inferences(session, issue_id, [*choices.values(), *catalogs])
    for row in rows:
        if isinstance(row, ComparisonSource):
            if profile := choices.get(row.source):
                _apply_choices(row, profile, issue_id, inferred)
            namespace = row.source.identity_namespace
            sign_comparison(
                row, MetadataEntityKind.ISSUE, issue_id, links[namespace], parents[namespace]
            )
    from pullbox.services.issue_reference_pages import remember_metron_pages

    await remember_metron_pages(session, ((issue_id, profile) for profile, _ in fetched))
    for profile, checked in fetched:
        await observations.remember(session, bindings, profile, checked)
    await save_issue_catalog(session, issue_id, catalogs, accept_publication=False)
    await gcd_variants.save_variants(session, issue_id, variants)
    if experimental:
        await experimental.remember(session, accept_publication=False)
    return Comparison(
        sources=list(rows),
        can_fetch=experimental is not None
        or any(
            source not in local and reader.source_availability(source, capability) is None
            for source in sources
        ),
    )
