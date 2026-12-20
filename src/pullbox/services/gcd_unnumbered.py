"""Exact standalone evidence for GCD's unnumbered designation, never a number alias."""

import re
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.library import LibraryFile
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead
from pullbox.schemas.series_metadata_links import EditionComparison, EditionFacts
from pullbox.services import editor_observations, locg_editions
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry


@dataclass(frozen=True)
class EditionWitness:
    label: str
    revision: int
    sale: date
    gcd_id: str | None = None
    title: str | None = None
    binding: str | None = None


async def edition_witnesses(
    session: AsyncSession,
    series_id: int,
    issue_id: int,
    edition: locg_editions.Edition | None,
    parents: dict[IdentityNamespace, str],
    issues: dict[IdentityNamespace, str],
) -> tuple[EditionWitness, ...]:
    """Only verified links can corroborate an edition, never an unbound search result."""
    witnesses = []
    if (
        edition
        and edition.issue_id == issue_id
        and not edition.legacy
        and issues.get(IdentityNamespace.LOCG) == edition.external_id
    ):
        row = edition.publication
        if row and row.store_date and row.year in (None, row.store_date.year):
            binding = _binding(row.format_label)
            if binding:
                title = re.sub(
                    r"\s+(?:tpb?|trade paperback|hc|hardcover)$", "", row.title, flags=re.I
                )
                witnesses.append(
                    EditionWitness(
                        f"LOCG {edition.external_id}",
                        edition.event_id,
                        row.store_date,
                        title=title,
                        binding=binding,
                    )
                )
    eligible = (
        parents.keys() & issues.keys() & {IdentityNamespace.COMICVINE, IdentityNamespace.METRON}
    )
    if not eligible:
        return tuple(witnesses)
    bindings = await editor_observations.issue_bindings(session, issue_id, series_id)
    others: editor_observations.Bindings = {
        key: link for key, link in bindings.items() if key in eligible
    }
    for source, saved in (
        await editor_observations.retained(session, others, ProviderIssueRead)
    ).items():
        if not saved:
            continue
        detail = saved[1]
        namespace = source.identity_namespace
        if (
            detail.source is not source
            or detail.identity_namespace is not namespace
            or detail.external_id != issues.get(namespace)
            or detail.series_external_id != parents.get(namespace)
            or not detail.store_date
        ):
            continue
        name = "Metron" if namespace is IdentityNamespace.METRON else "Comic Vine"
        for ref in detail.cross_identities:
            if (
                ref.namespace is IdentityNamespace.GCD
                and ref.entity_kind is MetadataEntityKind.ISSUE
            ):
                witnesses.append(
                    EditionWitness(
                        f"{name} {detail.external_id}",
                        others[detail.identity_namespace].revision,
                        detail.store_date,
                        gcd_id=ref.external_id,
                    )
                )
    return tuple(sorted(witnesses, key=lambda w: w.label))


async def _supporting_edition(
    catalog: GcdLocalSource,
    candidate: ProviderIssueRead,
    series_year: int,
    witnesses: tuple[EditionWitness, ...],
) -> EditionWitness | None:
    sale = candidate.store_date
    if not sale or sale.year == series_year or not witnesses:
        return None
    if any(w.gcd_id and w.gcd_id != candidate.external_id for w in witnesses):
        return None
    # Reuse the same strict cross-year proof: one canonical [nn], exact parent
    # and issue, and a certain on-sale date in GCD's publication year.
    member = await catalog.unnumbered_issue_id(
        candidate.series_external_id, series_year, store_date=sale
    )
    if member != candidate.external_id:
        return None
    for witness in witnesses:
        if witness.sale != sale:
            continue
        if witness.gcd_id == member:
            return witness
        local = await catalog.unnumbered_edition(candidate.series_external_id)
        if not local or local[1].external_id != member:
            continue
        binding = local[0].publication_choices.get("binding")
        if (
            isinstance(binding, str)
            and _binding(binding) == witness.binding
            and witness.title
            and re.findall(r"\w+", witness.title.casefold())
            == re.findall(r"\w+", local[0].title.casefold())
        ):
            return witness
    return None


def is_gcd_unnumbered(issue: ProviderIssueRead) -> bool:
    return (
        issue.source in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}
        and issue.identity_namespace is IdentityNamespace.GCD
        and issue.issue_number_text == "[nn]"
    )


def _catalog(registry: MetadataSourceRegistry) -> GcdLocalSource:
    source = MetadataSource.GCD_LOCAL
    if not registry._unavailable(source):
        runtime = registry.runtime[source]
        if runtime.gcd_snapshot:
            return GcdLocalSource(runtime.gcd_snapshot)
    raise ValueError("To verify an unnumbered issue, enable a validated GCD Local catalog.")


def proof_token(registry: MetadataSourceRegistry) -> str | None:
    local = registry.runtime.get(MetadataSource.GCD_LOCAL)
    if not local or not local.gcd_snapshot or registry._unavailable(MetadataSource.GCD_LOCAL):
        return None
    snapshot = local.gcd_snapshot
    return f"{local.policy.revision}:{snapshot.sha256}:{snapshot.validated_at.isoformat()}"


async def automatic_unnumbered_match(
    registry: MetadataSourceRegistry,
    candidate: ProviderIssueRead,
    year: int,
    store_date: date,
) -> bool:
    """A provider list alone cannot prove that [nn] is the library's #1."""
    if candidate.store_date != store_date or not proof_token(registry):
        return False
    try:
        member = await _catalog(registry).unnumbered_issue_id(
            candidate.series_external_id, year, store_date=store_date, automatic=True
        )
    except MetadataSourceError:
        return False
    return member == candidate.external_id


async def provider_edition(
    registry: MetadataSourceRegistry, candidate: ProviderSeriesRead | ProviderIssueRead
) -> EditionFacts | None:
    """Advisory facts only. Never turn a title, binding or page count into identity proof."""
    if candidate.identity_namespace is not IdentityNamespace.GCD:
        return None
    if isinstance(candidate, ProviderSeriesRead):
        if candidate.issue_count not in (1, None):
            return None
        series_id = candidate.external_id
    else:
        if not is_gcd_unnumbered(candidate):
            return None
        series_id = candidate.series_external_id
    local = None
    if proof_token(registry):
        try:
            local = await _catalog(registry).unnumbered_edition(series_id)
        except MetadataSourceError:
            # An optional comparison must not prevent reviewing an API series.
            local = None
    if local is None:
        if not isinstance(candidate, ProviderSeriesRead) or candidate.issue_count != 1:
            return None
        profile, member = candidate, None
    else:
        profile, member = local
        if isinstance(candidate, ProviderIssueRead):
            if member.external_id != candidate.external_id:
                return None
            member = candidate
        elif candidate.year_start and profile.year_start != candidate.year_start:
            # Do not attach an older dump's issue details to a conflicting API volume.
            profile, member = candidate, None
    binding = profile.publication_choices.get("binding")
    return EditionFacts(
        year=profile.year_start,
        format_label=binding if isinstance(binding, str) else profile.series_type,
        store_date=member.store_date if member else None,
        page_count=member.page_count if member else None,
    )


def _binding(label: str | None) -> str | None:
    value = (label or "").strip().casefold()
    if value == "hc" or value.startswith(("hardcover", "hard cover")):
        return "hardcover"
    if value in {"tp", "tpb"} or value.startswith(("trade paperback", "softcover", "paperback")):
        return "paperback"
    return None


async def compare_edition(
    session: AsyncSession, series_id: int, provider: EditionFacts | None
) -> EditionComparison | None:
    if provider is None:
        return None
    books = (
        await session.execute(
            select(
                Series.year_start,
                Series.series_type,
                Issue.id,
                Issue.issue_type,
                Issue.store_date,
                Issue.page_count,
            )
            .join(Issue, Issue.series_id == Series.id)
            .where(Series.id == series_id)
            .limit(2)
        )
    ).all()
    if len(books) != 1:
        return None
    book = books[0]
    counts = (
        await session.scalars(
            select(LibraryFile.page_count)
            .where(LibraryFile.issue_id == book.id)
            .distinct()
            .limit(2)
        )
    ).all()
    library = EditionFacts(
        year=book.year_start,
        format_label=book.issue_type.display_name or book.series_type.ui_display_name,
        store_date=book.store_date,
        page_count=book.page_count,
        file_pages=counts[0] if len(counts) == 1 else None,
    )
    warning = None
    if library.store_date and provider.store_date and library.store_date != provider.store_date:
        warning = "The Store dates differ. Check the binding and printing before linking."
    elif library.year and provider.year and library.year != provider.year:
        warning = (
            "The series years differ, but the Store dates match. Check the edition before linking."
            if library.store_date and library.store_date == provider.store_date
            else "The series years differ. Check the edition before linking."
        )
    elif {_binding(library.format_label), _binding(provider.format_label)} == {
        "hardcover",
        "paperback",
    }:
        warning = "The formats differ. Check whether this book is the hardcover or paperback."
    elif provider.page_count and (library.page_count or library.file_pages) not in (
        None,
        provider.page_count,
    ):
        warning = "Page counts differ. Check the edition before linking."
    return EditionComparison(library=library, provider=provider, warning=warning)


async def recheck_standalone_issue(
    session: AsyncSession,
    registry: MetadataSourceRegistry,
    series_id: int,
    issue_id: int,
) -> None:
    if await session.scalar(
        select(Issue.id).where(Issue.series_id == series_id, Issue.id != issue_id).limit(1)
    ):
        raise ValueError(
            "This library series contains other issues. Review the series link "
            "before matching an unnumbered issue."
        )
    try:
        await _catalog(registry).cache_token()
    except MetadataSourceError as exc:
        raise ValueError("Revalidate GCD Local in Metadata settings, then preview again.") from exc


async def verify_unnumbered_issue(
    registry: MetadataSourceRegistry,
    candidate: ProviderIssueRead,
    local_number: str | None,
    series_year: int | None,
    *,
    store_date: date | None,
    witnesses: tuple[EditionWitness, ...] = (),
) -> EditionWitness | None:
    catalog = _catalog(registry)
    if is_gcd_unnumbered(candidate) and local_number == "1" and series_year is not None:
        try:
            member_id = await catalog.unnumbered_issue_id(
                candidate.series_external_id,
                series_year,
                store_date=store_date if candidate.store_date in (None, store_date) else None,
            )
            if member_id == candidate.external_id:
                return None
            if store_date and candidate.store_date and store_date != candidate.store_date:
                support = await _supporting_edition(catalog, candidate, series_year, witnesses)
                if support:
                    return support
        except MetadataSourceError as exc:
            raise ValueError(
                "GCD Local could not verify this issue. Check the catalog in Metadata settings."
            ) from exc
        if store_date and candidate.store_date and store_date != candidate.store_date:
            raise ValueError(
                f"GCD could not verify unnumbered issue {candidate.external_id} for library #1. "
                f"Store date: {store_date} in your library, {candidate.store_date} on GCD. "
                "Check the GCD series link and printing on Series Details. No link was changed."
            )
    raise ValueError(
        "GCD lists this issue as unnumbered. To link it to library #1, GCD Local must "
        "verify the linked series as a standalone publication with this exact issue as its "
        "only base issue. Check the series link and year. If the years differ, the issue's "
        "Store date must match GCD Local's confirmed on-sale date in the GCD publication year."
    )
