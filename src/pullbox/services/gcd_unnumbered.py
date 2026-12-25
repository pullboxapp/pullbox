"""Verify GCD standalone editions without treating an unnumbered designation as #1."""

import json
import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.edition_evidence import text_fact, title_key
from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code, native_kind
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead
from pullbox.schemas.series_metadata_links import EditionComparison, EditionFacts
from pullbox.services import editor_observations, locg_editions
from pullbox.services.gcd_edition_fallback import (
    API,
    api_parent,
    local_can_verify,
    verify_api_edition,
)
from pullbox.services.issue_upc_matching import EditionCode, edition_codes
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry

if TYPE_CHECKING:
    from pullbox.schemas.metadata_snapshot import MetadataValues
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState


@dataclass(frozen=True)
class EditionWitness:
    label: str
    revision: int
    sale: date
    gcd_id: str | None = None
    title: str | None = None
    binding: str | None = None


class ReviewedEdition(BaseModel):
    """Scope a date exception to the reviewed base printing, not to the whole series."""

    model_config = ConfigDict(frozen=True, strict=True)
    parent: str
    issue: str
    year: int
    sale: str
    binding: str
    numbered: bool = False


def reviewed_edition(link: IssueExternalIdentity, parent: str) -> ReviewedEdition | None:
    if not link.evidence_locator or '"gcd_edition"' not in link.evidence_locator:
        return None
    try:
        data = json.loads(link.evidence_locator)
        reviewed = ReviewedEdition.model_validate(data["gcd_edition"])
    except (KeyError, TypeError, ValueError):
        return None
    if (
        data.get("action") == "confirm"
        and data.get("actor") == "user"
        and data.get("local_id") == link.issue_id
        and reviewed.parent == parent
        and reviewed.issue == link.external_id
        and data.get("identity")
        == {"namespace": "gcd", "entity_kind": "issue", "external_id": link.external_id}
        and data.get("parent_identity")
        == {"namespace": "gcd", "entity_kind": "series", "external_id": parent}
    ):
        return reviewed
    return None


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
        local = await catalog.standalone_edition(candidate.series_external_id)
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


def needs_edition_check(issue: ProviderIssueRead, approved: ReviewedEdition | None) -> bool:
    return is_gcd_unnumbered(issue) or (
        approved is not None and issue.identity_namespace is IdentityNamespace.GCD
    )


def numbered_edition_conflict(state: "SeriesRefreshState", candidate: ProviderIssueRead) -> bool:
    """A numbered standalone book can still be the wrong printing."""
    if len(state.issues) != 1 or state.series.values.issue_count != 1:
        return False
    member = state.issues[0]
    sale = member.values.store_date
    supplied = (
        str(candidate.store_date) if candidate.store_date else candidate.gcd_store_date_partial
    )
    return bool(
        candidate.identity_namespace is IdentityNamespace.GCD
        and member.issue_type not in (None, IssueType.ISSUE)
        and member.values.issue_number_text == candidate.issue_number_text == "1"
        and sale
        and supplied
        and not sale.isoformat().startswith(supplied)
    )


def _catalog(registry: MetadataSourceRegistry) -> GcdLocalSource:
    source = MetadataSource.GCD_LOCAL
    if not registry._unavailable(source):
        runtime = registry.runtime[source]
        if runtime.gcd_snapshot:
            return GcdLocalSource(runtime.gcd_snapshot)
    raise ValueError("To verify an unnumbered issue, enable a validated GCD Local catalog.")


def proof_token(
    registry: MetadataSourceRegistry, candidate: ProviderIssueRead | None = None
) -> str | None:
    if candidate and candidate.source is API and candidate._gcd_api_proof:
        if registry._unavailable(API):
            return None
        revision = registry.runtime[API].policy.revision
        return f"api:{revision}:{candidate._gcd_api_proof}:{proof_token(registry)}"
    local = registry.runtime.get(MetadataSource.GCD_LOCAL)
    if not local or not local.gcd_snapshot or registry._unavailable(MetadataSource.GCD_LOCAL):
        return None
    snapshot = local.gcd_snapshot
    return f"{local.policy.revision}:{snapshot.sha256}:{snapshot.validated_at.isoformat()}"


def edition_catalog_pages(value: object, baseline: MetadataSnapshot | None) -> int | None:
    """Old imports and manual XML selections could store a file length as a catalog value."""
    if not isinstance(value, int) or value <= 0:
        return None
    if (
        baseline
        and baseline.values.page_count == value
        and any(
            origin.field == "page_count"
            and (
                origin.embedded_documents
                or origin.copied_from in {"ComicInfo.xml", "MetronInfo.xml"}
            )
            for origin in baseline.origins
        )
    ):
        return None
    return value


async def edition_file_counts(session: AsyncSession, issue_id: int) -> tuple[int | None, ...]:
    """Two distinct counts suffice to rule out a single unambiguous file count."""
    return tuple(
        await session.scalars(
            select(LibraryFile.page_count)
            .where(LibraryFile.issue_id == issue_id)
            .distinct()
            .order_by(LibraryFile.page_count.nulls_last())
            .limit(2)
        )
    )


def edition_date_warning(
    library_year: int | None,
    library_sale: date | None,
    provider_year: int | None,
    issue: ProviderIssueRead | EditionFacts,
) -> str | None:
    partial_date = (
        issue.partial_store_date
        if isinstance(issue, EditionFacts)
        else issue.gcd_store_date_partial
    )
    sale = str(issue.store_date) if issue.store_date else partial_date
    if not library_sale or not sale or library_sale.isoformat().startswith(sale):
        return None
    years = (
        f"Publication year: {library_year} in your library, {provider_year} on GCD. "
        if library_year and provider_year and library_year != provider_year
        else ""
    )
    partial = " (partial)" if partial_date else ""
    return (
        f"{years}Store date: {library_sale} for library #1, {sale}{partial} on GCD. "
        "Check the series link and printing. Open #1 and choose Link provider "
        "to review the edition."
    )


async def automatic_unnumbered_problem(
    registry: MetadataSourceRegistry,
    state: "SeriesRefreshState",
    profile: ProviderSeriesRead,
    candidate: ProviderIssueRead,
) -> str | None:
    """Return the reason a sole [nn] needs manual review, or None for a proven match."""
    series = state.series.values
    member = state.issues[0]
    year = series.year_start
    sale = member.values.store_date
    if not year or series.year_start_uncertain or not profile.year_start:
        return "The publication year is missing, uncertain or different."
    if profile.year_start != year:
        return f"Publication year: {year} in your library, {profile.year_start} on GCD."
    if any(ref.namespace is IdentityNamespace.GCD for ref, _, _ in member.claims):
        return "An existing GCD issue link needs review."
    if any(w.gcd_id and w.gcd_id != candidate.external_id for w in member.witnesses):
        return "Another linked provider identifies a different GCD issue."
    if candidate.gcd_store_date_unverified:
        return "The GCD Store date is uncertain or invalid."
    catalog = _catalog(registry) if proof_token(registry) else None
    if candidate.source is API and not await local_can_verify(catalog, candidate):
        if not sale or candidate.store_date != sale:
            return "Automatic matching requires the same exact Store date on GCD and library #1."
        if _conflicting_codes(member.values, candidate, candidate, member.linked_codes):
            return "The edition identifiers (ISBN or barcode) disagree."
        try:
            verify_api_edition(profile, candidate, year, sale)
        except ValueError as exc:
            return str(exc)
        return None
    if not catalog:
        return "Enable a validated GCD Local catalog in Metadata settings to verify this edition."
    try:
        if sale and candidate.store_date:
            if sale != candidate.store_date:
                return f"Store date: {sale} for library #1, {candidate.store_date} on GCD."
            identifier = await catalog.unnumbered_issue_id(
                candidate.series_external_id, year, store_date=sale, automatic=True
            )
            if identifier == candidate.external_id:
                if (
                    member.linked_codes
                    or member.values.isbn
                    or member.values.upc
                    or member.values.gtin
                ):
                    base = await catalog.standalone_edition(
                        candidate.series_external_id, review_base=True
                    )
                    if not base or _conflicting_codes(
                        member.values, base[1], candidate, member.linked_codes
                    ):
                        return "The edition identifiers (ISBN or barcode) could not be verified."
                return None
            # The API can know the day when the local dump has only a year or month.
            # Never accept that as exact proof; require the full edition checks below.
        local = await catalog.standalone_edition(
            candidate.series_external_id, require_single_printing=True, cover_sale=sale
        )
    except MetadataSourceError:
        return "GCD Local could not be read. Check the catalog in Metadata settings."
    if local is None:
        return "GCD Local could not verify a single standalone printing."
    if local[1].gcd_store_date_unverified:
        return "The GCD Local Store date is uncertain or invalid."
    if sale and candidate.store_date and not local[1].gcd_store_date_partial:
        return "GCD Local could not verify the standalone issue and exact Store date."
    return _undated_edition_problem(state, profile, candidate, *local)


def _undated_edition_problem(
    state: "SeriesRefreshState",
    profile: ProviderSeriesRead,
    candidate: ProviderIssueRead,
    volume: ProviderSeriesRead,
    issue: ProviderIssueRead,
) -> str | None:
    series = state.series.values
    member = state.issues[0]
    sale = member.values.store_date or candidate.store_date
    if issue.external_id != candidate.external_id:
        return "GCD Local and the GCD API identify different issues."
    if profile.edition_catalog and (
        profile.edition_catalog.member_count not in (None, 1)
        or profile.edition_catalog.member_id not in (None, candidate.external_id)
    ):
        return "The GCD API does not identify a single matching printing."
    if issue.store_date and sale and issue.store_date != sale:
        return f"GCD Local lists a conflicting Store date of {issue.store_date}."
    # Compare only shared calendar components, including between the two GCD sources.
    known = sale or issue.store_date
    precision = known.isoformat() if known else str(series.year_start)
    for partial in (issue.gcd_store_date_partial, candidate.gcd_store_date_partial):
        if not partial:
            continue
        if partial.startswith(precision):
            precision = partial
        elif not precision.startswith(partial):
            return f"The partial GCD Store date {partial} conflicts with {precision}."
    if volume.year_start != series.year_start or any(
        source.publication_choices.get("year_start_uncertain") for source in (volume, profile)
    ):
        return "GCD could not confirm the publication year."
    return _edition_problem(state, profile, candidate, volume, issue)


def _publisher(value: object) -> str | None:
    # Reviewed aliases only. Removing "Comics" generally can conflate publishers.
    name = text_fact(value)
    if not name:
        return None
    return {
        "dc comics": "dc",
        "aftershock comics": "aftershock",
        "vault comics": "vault",
        "dmg/valiant entertainment": "valiant entertainment",
    }.get(name, name)


def _edition_problem(
    state: "SeriesRefreshState",
    profile: ProviderSeriesRead,
    candidate: ProviderIssueRead,
    volume: ProviderSeriesRead,
    issue: ProviderIssueRead,
    *,
    require_binding: bool = False,
    code_match: bool = False,
) -> str | None:
    series = state.series.values
    member = state.issues[0]
    title = title_key(series.title or "")
    if not title or any(title_key(source.title) != title for source in (volume, profile)):
        return "The series titles do not match."
    publisher = _publisher(series.publisher)
    if not publisher or any(
        _publisher(source.publisher) != publisher for source in (volume, profile)
    ):
        return "The publisher is missing or different."
    local_binding = volume.publication_choices.get("binding")
    binding = _binding(local_binding)
    api_binding = profile.publication_choices.get("binding")
    formats = {
        _binding(label)
        for label in (
            series.series_type,
            member.issue_type.value if member.issue_type else None,
        )
    } - {None}
    # A generic format like "Graphic Novel" says nothing about binding, but a
    # mixed or uncertain binding must not fall back to the page count.
    edition_format = member.values.edition_format
    if edition_format and _BINDING_TERM.search(edition_format):
        formats.add(_binding(edition_format))
    if series.binding:
        formats.add(_binding(series.binding))
    catalog_pages = edition_catalog_pages(member.values.page_count, member.baseline)
    if not require_binding and local_binding == "saddle-stitched":
        # GCD Local verified the one-shot designation. Scan pages may include
        # extras, so compare the published count, never a reader's file count.
        if (
            formats
            or api_binding not in (None, local_binding)
            or series.issue_count != 1
            or not issue.page_count
            or catalog_pages != issue.page_count
            or candidate.page_count not in (None, issue.page_count)
            or not issue.gcd_store_date_partial
            or len(issue.gcd_store_date_partial) != 7
            or not member.values.store_date
        ):
            return "The one-shot requires a matching binding, Store month and catalog page count."
    elif (
        not binding
        or (require_binding and not formats and not code_match)
        or (api_binding and _binding(api_binding) != binding)
        or (formats and formats != {binding})
    ):
        return "The binding is missing or different. Check paperback versus hardcover."
    elif not formats and not code_match:
        # Graphic novel describes the publication, not how it was bound.
        # Only substitute exact page evidence when no library binding is known.
        if series.issue_count not in (None, 1):
            return "The library series count does not indicate a standalone edition."
        pages = issue.page_count
        if pages is None or pages <= 0 or candidate.page_count != pages or catalog_pages != pages:
            return "Library binding is unknown. An exact matching catalog page count is required."
    if candidate.edition_printing and candidate.edition_printing.base_printing is False:
        return "GCD identifies a different printing."
    if _conflicting_codes(member.values, issue, candidate, member.linked_codes):
        return "The edition identifiers (ISBN or barcode) disagree."
    return None


def _conflicting_codes(
    library: "MetadataValues",
    issue: ProviderIssueRead,
    candidate: ProviderIssueRead,
    linked: tuple[EditionCode, ...] = (),
) -> bool:
    # ISBNs and UPCs may coexist on a book. Only compare equivalent schemes,
    # preserving any five-digit cover supplement as an additional constraint.
    codes: dict[str, set[str]] = {}
    values = [
        (field, getattr(record, field))
        for record in (library, issue.edition_choices, candidate.edition_choices)
        if record
        for field in ("isbn", "gtin", "upc")
    ]
    values.append(("upc", candidate.catalog_upc))
    values.extend(linked)
    if candidate.edition_printing:
        values.append(("isbn", candidate.edition_printing.isbn))
    for field, value in values:
        if code := barcode_gtin(field, value):
            codes.setdefault(native_kind(code) or field, set()).add(code.zfill(14))
        if field == "upc" and (cover := exact_cover_code(value)):
            codes.setdefault("cover", set()).add(cover)
    return any(len(group) > 1 for group in codes.values())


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
        if not is_gcd_unnumbered(candidate) and candidate.issue_number_text != "1":
            return None
        series_id = candidate.series_external_id
    local = None
    if proof_token(registry):
        try:
            local = await _catalog(registry).standalone_edition(
                series_id,
                numbered=isinstance(candidate, ProviderIssueRead)
                and not is_gcd_unnumbered(candidate),
            )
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
            # Older cached API observations omitted partial dates. Prefer the
            # actual detail, but don't discard a known month from the same base.
            if (
                candidate.store_date
                or candidate.gcd_store_date_partial
                or candidate.gcd_store_date_unverified
            ):
                member = candidate
            else:
                member = member.model_copy(
                    update={"page_count": candidate.page_count or member.page_count}
                )
        elif candidate.year_start and profile.year_start != candidate.year_start:
            # Do not attach an older dump's issue details to a conflicting API volume.
            profile, member = candidate, None
    binding = profile.publication_choices.get("binding")
    return EditionFacts(
        year=profile.year_start,
        format_label=binding if isinstance(binding, str) else profile.series_type,
        store_date=member.store_date if member else None,
        partial_store_date=member.gcd_store_date_partial if member else None,
        page_count=member.page_count if member else None,
    )


_BINDING_TERM = re.compile(
    r"\b(?:(?P<hardcover>hc|hard[\s-]*(?:cover|back))"
    r"|(?P<paperback>tpb?|(?:trade)?paper[\s-]*back|soft[\s-]*cover))\b",
    re.I,
)


def _binding(label: object) -> str | None:
    """GCD may list construction first or describe multiple printings in one field."""
    value = text_fact(label)
    if not value or re.search(r"\?|\b(?:possibly|uncertain|maybe|or)\b", value):
        return None
    binding = None
    for match in _BINDING_TERM.finditer(value):
        if binding and binding != match.lastgroup:
            return None
        # "No hardcover" negates the binding; "hardcover with no jacket" does not.
        if re.search(r"\b(?:not|no|non|without)\b[^;,]*$", value[: match.start()]):
            return None
        binding = match.lastgroup
    return binding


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
                IssueMetadataBaseline.snapshot_json,
            )
            .join(Issue, Issue.series_id == Series.id)
            .outerjoin(IssueMetadataBaseline, IssueMetadataBaseline.issue_id == Issue.id)
            .where(Series.id == series_id)
            .limit(2)
        )
    ).all()
    if len(books) != 1:
        return None
    book = books[0]
    counts = await edition_file_counts(session, book.id)
    try:
        baseline = (
            MetadataSnapshot.model_validate_json(book.snapshot_json) if book.snapshot_json else None
        )
        pages = edition_catalog_pages(book.page_count, baseline)
    except ValueError:
        pages = None
    library = EditionFacts(
        year=book.year_start,
        format_label=book.issue_type.display_name or book.series_type.ui_display_name,
        store_date=book.store_date,
        page_count=pages,
        file_pages=counts[0] if len(counts) == 1 else None,
    )
    warning = None
    if library.store_date and (
        (provider.store_date and library.store_date != provider.store_date)
        or (
            provider.partial_store_date
            and not library.store_date.isoformat().startswith(provider.partial_store_date)
        )
    ):
        warning = "The Store dates differ. Check the binding and printing before linking."
        if provider.store_date and abs((library.store_date - provider.store_date).days) == 1:
            warning = (
                "The Store dates differ by one day. Comic shops and bookstores may have "
                "different release dates. Check the binding and printing before linking."
            )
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
    elif provider.page_count and library.page_count not in (None, provider.page_count):
        warning = "Catalog page counts differ. Check the edition before linking."
    return EditionComparison(library=library, provider=provider, warning=warning)


async def recheck_standalone_issue(
    session: AsyncSession,
    registry: MetadataSourceRegistry,
    series_id: int,
    issue_id: int,
    candidate: ProviderIssueRead | None = None,
) -> None:
    if await session.scalar(
        select(Issue.id).where(Issue.series_id == series_id, Issue.id != issue_id).limit(1)
    ):
        raise ValueError(
            "This library series contains other issues. Review the series link "
            "before matching an unnumbered issue."
        )
    if candidate and candidate.source is API and candidate._gcd_api_proof:
        if proof_token(registry) and await local_can_verify(_catalog(registry), candidate):
            raise ValueError("GCD Local is available again. Recheck the edition before saving.")
        return
    try:
        await _catalog(registry).cache_token()
    except MetadataSourceError as exc:
        raise ValueError("Revalidate GCD Local in Metadata settings, then preview again.") from exc


async def _review_base(
    catalog: GcdLocalSource, candidate: ProviderIssueRead
) -> tuple[ReviewedEdition, ProviderSeriesRead, ProviderIssueRead] | None:
    numbered = not is_gcd_unnumbered(candidate)
    if numbered and candidate.issue_number_text != "1":
        return None
    local = await catalog.standalone_edition(
        candidate.series_external_id, review_base=True, numbered=numbered
    )
    if not local:
        return None
    volume, issue = local
    sale = str(issue.store_date) if issue.store_date else issue.gcd_store_date_partial
    other = str(candidate.store_date) if candidate.store_date else candidate.gcd_store_date_partial
    binding = _binding(volume.publication_choices.get("binding"))
    year = volume.year_start
    if (
        not year
        or volume.publication_choices.get("year_start_uncertain")
        or not binding
        or issue.external_id != candidate.external_id
        or issue.gcd_store_date_unverified
        or candidate.gcd_store_date_unverified
        or not sale
        or (other and not (sale.startswith(other) or other.startswith(sale)))
        or (candidate.edition_printing and candidate.edition_printing.base_printing is False)
    ):
        return None
    return (
        ReviewedEdition(
            parent=volume.external_id,
            issue=issue.external_id,
            year=year,
            sale=sale,
            binding=binding,
            numbered=numbered,
        ),
        volume,
        issue,
    )


async def _manual_edition(
    catalog: GcdLocalSource,
    candidate: ProviderIssueRead,
    review: "SeriesRefreshState",
    store_date: date,
    witnesses: tuple[EditionWitness, ...],
) -> ReviewedEdition | None:
    current = await _review_base(catalog, candidate)
    if not current:
        return None
    edition, volume, issue = current
    choices = issue.edition_choices
    codes = edition_codes(choices.isbn, choices.upc) if choices else set()
    match = bool(codes.intersection(review.issues[0].linked_codes))
    # A product identifier can corroborate the book despite differing publication
    # and sale years. It cannot identify a particular printing without review.
    if (
        store_date.isoformat().startswith(edition.sale)
        or (not match and not edition.sale.startswith(str(edition.year)))
        or review.series.values.year_start_uncertain
        or review.series.values.issue_count not in (None, 1)
        or _edition_problem(
            review, volume, candidate, volume, issue, require_binding=True, code_match=match
        )
        or any(
            (not match and not w.sale.isoformat().startswith(edition.sale))
            or (w.binding and w.binding != edition.binding)
            or (w.title and title_key(w.title) != title_key(volume.title))
            for w in witnesses
        )
    ):
        return None
    return edition


async def verify_standalone_issue(
    registry: MetadataSourceRegistry,
    candidate: ProviderIssueRead,
    local_number: str | None,
    series_year: int | None,
    *,
    store_date: date | None,
    witnesses: tuple[EditionWitness, ...] = (),
    review: "SeriesRefreshState | None" = None,
    approved: ReviewedEdition | None = None,
    parent: ProviderSeriesRead | None = None,
    cache_only: bool = False,
) -> EditionWitness | ReviewedEdition | None:
    candidate._gcd_api_proof = None
    catalog = _catalog(registry) if proof_token(registry) else None
    unnumbered = is_gcd_unnumbered(candidate)
    numbered = (
        candidate.identity_namespace is IdentityNamespace.GCD and candidate.issue_number_text == "1"
    )
    if (unnumbered or numbered) and local_number == "1" and series_year is not None:
        if candidate.source is API and not await local_can_verify(catalog, candidate):
            if not unnumbered and not approved:
                raise ValueError("Review the GCD edition and Store dates before linking.")
            if any(w.gcd_id and w.gcd_id != candidate.external_id for w in witnesses):
                raise ValueError("Another linked provider identifies a different GCD issue.")
            if review and _conflicting_codes(
                review.issues[0].values, candidate, candidate, review.issues[0].linked_codes
            ):
                raise ValueError("The edition identifiers (ISBN or barcode) disagree.")
            profile = parent or await api_parent(
                registry, candidate.series_external_id, cache_only=cache_only
            )
            if approved and (
                approved.parent != profile.external_id
                or approved.issue != candidate.external_id
                or approved.numbered != numbered
                or approved.sale
                != (
                    str(candidate.store_date)
                    if candidate.store_date
                    else candidate.gcd_store_date_partial
                )
                or not profile.edition_catalog
                or approved.binding != _binding(profile.edition_catalog.binding)
            ):
                raise ValueError(
                    "The reviewed GCD edition changed. Check the printing and issue link."
                )
            verify_api_edition(
                profile,
                candidate,
                approved.year if approved else series_year,
                None if approved else store_date,
            )
            return approved
        if not catalog:
            raise ValueError("To verify an unnumbered issue, enable a validated GCD Local catalog.")
        try:
            if approved:
                current = await _review_base(catalog, candidate)
                if not current or current[0] != approved:
                    raise ValueError(
                        "The reviewed GCD edition changed. Check the printing and issue link."
                    )
                return approved
            member_id = (
                await catalog.unnumbered_issue_id(
                    candidate.series_external_id,
                    series_year,
                    store_date=store_date if candidate.store_date in (None, store_date) else None,
                )
                if unnumbered
                else None
            )
            sale = (
                str(candidate.store_date)
                if candidate.store_date
                else candidate.gcd_store_date_partial
            )
            conflict = store_date and sale and not store_date.isoformat().startswith(sale)
            if member_id == candidate.external_id and not (review and conflict):
                return None
            if (
                unnumbered
                and store_date
                and candidate.store_date
                and store_date != candidate.store_date
            ):
                support = await _supporting_edition(catalog, candidate, series_year, witnesses)
                if support:
                    return support
            # Manual only: a second printing can share the ISBN. Require the
            # sole base issue and matching book details, not an ISBN alone.
            if (
                review
                and store_date
                and not any(w.gcd_id and w.gcd_id != candidate.external_id for w in witnesses)
                and (
                    edition := await _manual_edition(
                        catalog, candidate, review, store_date, witnesses
                    )
                )
            ):
                return edition
        except MetadataSourceError as exc:
            raise ValueError(
                "GCD Local could not verify this issue. Check the catalog in Metadata settings."
            ) from exc
        if not unnumbered:
            raise ValueError(
                "GCD could not verify this numbered edition. Check the Store dates, binding "
                "and printing. No link was changed."
            )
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
