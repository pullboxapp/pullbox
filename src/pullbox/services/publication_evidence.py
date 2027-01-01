"""Publication evidence for review. Only local catalogs and verified saved responses."""

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import batched
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.edition_evidence import title_key
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.issue_publication_date import parse_publication_date
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.publication import comicvine_label, normalize
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesProviderObservation,
)
from pullbox.models.series import SeriesType
from pullbox.providers.base import IssueMetadata
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.locg import IssueDetails
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    PrioritySource,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourcePolicyRead,
)
from pullbox.schemas.publication import PublicationFacts
from pullbox.services import (
    editor_observations,
    locg_cache,
    locg_editions,
    locg_issue_editor,
    locg_series_editor,
    metadata_read_cache,
    publication_title_proof,
    series_editor_sources,
)
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_edition_fallback import local_can_verify, verify_api_edition
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.gcd_unnumbered import is_gcd_unnumbered, reviewed_edition
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_edition_refresh import (
    confirmed_edition_codes,
    provider_offers,
)
from pullbox.services.metadata_enrichment import cached_policies, locg_cache_enabled

type ComparisonGap = Literal[
    "disabled", "configuration", "missing", "expired", "changed", "conflict", "invalid", "catalog"
]


@dataclass(frozen=True)
class Evidence:
    source: PrioritySource
    facts: PublicationFacts
    reason: str = ""
    edition: publication_title_proof.EditionProof | None = None


@dataclass
class Catalogs:
    policies: list[SourcePolicyRead]
    api: list[SourcePolicyRead]
    gcd: GcdLocalSource | None
    cv: bool
    notices: set[str] = field(default_factory=set)

    def missing_reason(self, namespace: Namespace) -> ComparisonGap:
        if namespace == Namespace.LOCG:
            return "missing" if locg_cache_enabled() and locg_enabled() else "disabled"
        policies = [p for p in self.policies if p.identity_namespace == namespace]
        if any(p.identity_namespace == namespace for p in self.api):
            return "missing"
        if any(p.configuration_status or p.enabled for p in policies):
            return "configuration"
        return "disabled"

    @classmethod
    async def open(cls, db: AsyncSession, policies: list[SourcePolicyRead]) -> "Catalogs":
        enabled = {p.source: p for p in policies if p.enabled and not p.configuration_status}
        catalogs = cls(policies, cached_policies(policies), None, False)
        if local := enabled.get(Source.GCD_LOCAL):
            try:
                snapshot = await active_snapshot(db)
            except ValueError:
                snapshot = None
            if snapshot and snapshot.path == local.settings.database_path:
                catalogs.gcd = GcdLocalSource(snapshot)
            else:
                catalogs.notices.add("GCD Local needs validation in Metadata settings.")
        if Source.COMICVINE_LOCAL in enabled:
            catalogs.cv = get_catalog_reader().available
            if not catalogs.cv:
                catalogs.notices.add("Comic Vine Local is unavailable. Check Metadata settings.")
        return catalogs


_TITLE_MISMATCH = "The provider title is missing or differs from the library title."
_YEAR_MISMATCH = "The series start year is missing, uncertain or different."


def _alias(title: str, year: int) -> str:
    """Compare typography only, never strip an edition, volume or subtitle."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", title)
    # A subtitle can omit its own article. Preserve words within the title.
    words = re.sub(r"(?:\s+[-\u2013\u2014]\s+|:\s+)(?:a|an|the)\s+", " ", words, flags=re.I)
    key = title_key(words).removesuffix(f" ({year})")
    key = key.replace("[", "(").replace("]", ")").replace(" & ", " and ")
    key = re.sub(r"^(?:the|an|a) ", "", key)
    return re.sub(rf"\b{year} annual$", f"annual {year}", key)


async def _series_check(
    db: AsyncSession,
    series: Series,
    title: str | None,
    year: int | None,
    *,
    cover_year: int | None = None,
) -> str:
    if not year or not series.year_start or series.year_start_uncertain:
        return _YEAR_MISMATCH
    exact = bool(title and title_key(title) == title_key(series.title))
    if exact and (year == series.year_start or year == cover_year):
        return ""
    if year != series.year_start:
        return f"Start year differs: {year} from the provider, {series.year_start} in the library."
    if not title:
        return _TITLE_MISMATCH
    # Include other records outside the search results and the current page.
    others = await db.scalars(
        select(Series.title).where(Series.year_start == year, Series.id != series.id)
    )
    key, current = _alias(title, year), _alias(series.title, year)
    if not key or not current or any(_alias(other, year) in {key, current} for other in others):
        return "More than one series could match this title and year."
    return "" if key == current else _TITLE_MISMATCH


async def _series_profile(
    db: AsyncSession, series: Series, profile: ProviderSeriesRead, cover_year: int | None = None
) -> Evidence:
    facts = series_editor_sources.publication_facts(profile)
    reason = await _series_check(
        db, series, profile.title, profile.year_start, cover_year=cover_year
    )
    if profile.publication_choices.get("year_start_uncertain"):
        reason = "The provider marks this start year as uncertain."
    return Evidence(profile.source, facts, reason)


@dataclass
class SeriesEvidence:
    links: series_editor_sources.Links
    claims: dict[int, dict[Namespace, IssueExternalIdentity]]
    reviewed: set[int]
    series: list[Evidence] = field(default_factory=list)
    issues: dict[int, list[Evidence]] = field(default_factory=dict)
    details: dict[int, IssueDetails] = field(default_factory=dict)
    edition: locg_editions.Edition | None = None
    sole_issue_id: int | None = None
    sole_comic: IssueMetadata | None = None
    gaps: dict[Namespace, ComparisonGap] = field(default_factory=dict)

    def add_issue(self, iid: int, evidence: Evidence) -> None:
        if any(evidence.facts.model_dump().values()):
            self.issues.setdefault(iid, []).append(evidence)


async def _gcd_cover_year(
    db: AsyncSession,
    series: Series,
    data: SeriesEvidence,
    catalogs: Catalogs,
) -> int | None:
    """Identify a run dated by its first cover rather than its first sale."""
    if not catalogs.gcd or not series.year_start or series.series_type != SeriesType.STANDARD:
        return None
    first = await db.scalar(
        select(Issue)
        .where(Issue.series_id == series.id)
        .order_by(Issue.issue_number, Issue.id)
        .limit(1)
    )
    if not first or first.effective_issue_number_text != "1" or first.id in data.reviewed:
        return None
    link = data.claims.get(first.id, {}).get(Namespace.GCD)
    sale, cover = first.store_date, first.release_date
    if (
        not link
        or not sale
        or not cover
        or sale.year != series.year_start
        or cover.year != sale.year + 1
    ):
        return None
    try:
        row = (await catalogs.gcd.issue(link.external_id)).data
        if (
            not row
            or row.source != Source.GCD_LOCAL
            or row.identity_namespace != Namespace.GCD
            or row.external_id != link.external_id
            or row.series_external_id != data.links[Namespace.GCD][1]
            or not _number_matches(row.issue_number_text, "1")
            or row.gcd_store_date_unverified
            or row.store_date != sale
        ):
            return None
        if row.cover_date and row.cover_date != cover:
            return None
        if row.publication_date_choice:
            date = parse_publication_date(row.publication_date_choice)
            if (
                date.uncertain
                or date.precision not in ("day", "month")
                or not date.iso
                or not cover.isoformat().startswith(date.iso)
            ):
                return None
        elif not row.cover_date:
            return None
    except (ValueError, MetadataSourceError, OSError, TimeoutError):
        catalogs.notices.add("GCD Local could not verify a first issue's dates.")
        return None
    return cover.year


async def _series(
    db: AsyncSession,
    series: Series,
    data: SeriesEvidence,
    catalogs: Catalogs,
    saved: dict[int, SeriesProviderObservation],
) -> None:
    links = data.links
    cover_year = None
    peer = None
    proof = None
    if (link := links.get(Namespace.COMICVINE)) and catalogs.cv:
        data.gaps[Namespace.COMICVINE] = "catalog"
        try:
            cv = await get_catalog_reader().series(int(link[1]))
        except (ValueError, OSError, TimeoutError):
            catalogs.notices.add("Comic Vine Local could not check some series.")
        else:
            if cv and cv.provider_id == link[1]:
                reason = await _series_check(db, series, cv.title, cv.year_start)
                if not reason:
                    peer = cv
                data.series.append(
                    Evidence(
                        Source.COMICVINE_LOCAL,
                        normalize(title=cv.title),
                        reason,
                    )
                )
    if (link := links.get(Namespace.GCD)) and catalogs.gcd:
        data.gaps[Namespace.GCD] = "catalog"
        try:
            gcd = (await catalogs.gcd.series(link[1])).data
        except (ValueError, MetadataSourceError, OSError, TimeoutError):
            catalogs.notices.add("GCD Local could not check some series.")
        else:
            if gcd and series_editor_sources._matches(gcd, Source.GCD_LOCAL, link[1], links):
                if (
                    series.year_start
                    and gcd.year_start == series.year_start + 1
                    and not gcd.publication_choices.get("year_start_uncertain")
                ):
                    cover_year = await _gcd_cover_year(db, series, data, catalogs)
                local = await _series_profile(db, series, gcd, cover_year)
                if local.reason == _TITLE_MISMATCH and peer and data.sole_comic:
                    try:
                        proof = await publication_title_proof.verify(
                            db, series, data, catalogs.gcd, gcd, peer, data.sole_comic
                        )
                    except (ValueError, MetadataSourceError, OSError, TimeoutError):
                        catalogs.notices.add("The standalone edition could not be verified.")
                    if proof:
                        local = replace(local, reason="", edition=proof)
                data.series.append(local)

    now = datetime.now(UTC)
    for namespace, (pk, external, revision) in links.items():
        record = saved.get(pk)
        if record and record.external_id != external:
            data.gaps[namespace] = "conflict"
            continue
        if record and (record.checked_at > now or not isinstance(record.values_json, dict)):
            data.gaps[namespace] = "invalid"
            continue
        if namespace == Namespace.LOCG:
            if not external.isdecimal():
                data.gaps[namespace] = "invalid"
                continue
            if record:
                hit, locg_error = locg_series_editor.retained_comparison(
                    record.values_json, series.id, external, revision
                )
                if locg_error:
                    data.gaps[namespace] = locg_error
            else:
                cached, expired = await locg_cache.series_comparison(
                    db, int(external), series.title, now
                )
                if expired and catalogs.missing_reason(namespace) != "disabled":
                    data.gaps[namespace] = "expired"
                hit = cached[1] if cached else None
            if hit:
                data.series.append(
                    Evidence(
                        "locg",
                        normalize(
                            title=hit.title,
                            publishing=hit.overview.archive_format if hit.overview else None,
                        ),
                        await _series_check(db, series, hit.title, hit.year),
                    )
                )
            continue
        api = next((p for p in catalogs.api if p.source.identity_namespace == namespace), None)
        saved_offer = None
        first_cover = cover_year if namespace == Namespace.GCD else None
        if record:
            try:
                source = Source(str(record.values_json.get("source")))
            except ValueError:
                data.gaps[namespace] = "invalid"
                continue
            if source.identity_namespace != namespace:
                data.gaps[namespace] = "conflict"
                continue
            comparison, error = series_editor_sources.retained_comparison(
                record.values_json, series.id, source, links
            )
            if comparison is None:
                data.gaps[namespace] = error or "invalid"
                continue
            values = comparison.values
            year = values.get("year_start", "")
            reason = await _series_check(
                db,
                series,
                values.get("title"),
                int(year) if len(year) == 4 and year.isdecimal() else None,
                cover_year=first_cover,
            )
            if comparison.uncertain_year:
                reason = "The provider marks this start year as uncertain."
            saved_proof = None
            if (
                namespace == Namespace.GCD
                and proof
                and reason == _TITLE_MISMATCH
                and values.get("title") == proof.title
            ):
                reason = await proof.comparison_reason(db, values.get("publisher"))
                if not reason:
                    saved_proof = proof
            saved_offer = Evidence(
                source,
                comparison.publication
                or normalize(
                    title=values.get("title"),
                    label=values.get("series_type"),
                    binding=values.get("binding"),
                    publishing=values.get("archive_format"),
                ),
                reason,
                saved_proof,
            )
        if api:
            result = await metadata_read_cache.series_comparison(
                db, api.source, api.cache_revision, external
            )
            if result.profile and (
                not record or (result.checked and result.checked > record.checked_at)
            ):
                if not series_editor_sources._matches(result.profile, api.source, external, links):
                    data.gaps[namespace] = "conflict"
                    continue
                offer = await _series_profile(db, series, result.profile, first_cover)
                if (
                    namespace == Namespace.GCD
                    and proof
                    and offer.reason == _TITLE_MISMATCH
                    and result.profile.title == proof.title
                ):
                    reason = await proof.comparison_reason(
                        db, result.profile.publisher, result.profile.issue_count
                    )
                    offer = replace(offer, reason=reason, edition=None if reason else proof)
                data.series.append(offer)
                continue
            if result.reason:
                data.gaps[namespace] = result.reason
        if saved_offer:
            data.series.append(saved_offer)


def _number_matches(number: str, expected: str) -> bool:
    try:
        return normalize_issue_number_text(number) == normalize_issue_number_text(expected)
    except ValueError:
        return False


async def _comicvine(
    db: AsyncSession,
    numbers: dict[int, str],
    data: SeriesEvidence,
    catalogs: Catalogs,
) -> None:
    parent = data.links[Namespace.COMICVINE]
    claims = {
        c.external_id: c for links in data.claims.values() if (c := links.get(Namespace.COMICVINE))
    }
    if not claims:
        return

    def add(iid: int, source: Source, title: str | None, number: str) -> None:
        if (label := comicvine_label(title)) and _number_matches(number, numbers[iid]):
            data.add_issue(iid, Evidence(source, normalize(title=label)))

    if catalogs.cv:
        try:
            local = await get_catalog_reader().issue_batch([int(key) for key in claims])
        except (ValueError, OSError, TimeoutError):
            catalogs.notices.add("Comic Vine Local could not check some issues.")
        else:
            for key, row in local.items():
                if key in claims and row.series_provider_id == parent[1] and row.provider_id == key:
                    if claims[key].issue_id == data.sole_issue_id:
                        data.sole_comic = row
                    add(
                        claims[key].issue_id,
                        Source.COMICVINE_LOCAL,
                        row.title,
                        row.issue_number_text or str(row.issue_number),
                    )
    source = Source.COMICVINE_API
    api = next((p for p in catalogs.api if p.source == source), None)
    by_id = {c.id: c for c in claims.values()}
    remaining = set(claims)
    for batch in batched(by_id, 200):
        for saved in await db.scalars(
            select(IssueProviderObservation).where(
                IssueProviderObservation.identity_id.in_(batch),
                IssueProviderObservation.source == source.value,
            )
        ):
            claim = by_id[saved.identity_id]
            remaining.discard(claim.external_id)
            if (saved.parent_id, saved.parent_revision, saved.identity_revision) != (
                parent[0],
                parent[2],
                claim.revision,
            ):
                continue
            try:
                profile = ProviderIssueRead.model_validate(saved.values_json)
            except ValueError:
                continue
            if (
                profile.source == source
                and profile.identity_namespace == Namespace.COMICVINE
                and profile.external_id == claim.external_id
                and profile.series_external_id == parent[1]
            ):
                add(claim.issue_id, source, profile.title, profile.issue_number_text)
    if api:
        async for profile in metadata_read_cache.cached_issue_details(
            db, source, api.cache_revision, remaining
        ):
            if profile.series_external_id == parent[1]:
                add(
                    claims[profile.external_id].issue_id,
                    source,
                    profile.title,
                    profile.issue_number_text,
                )


async def _locg(
    db: AsyncSession,
    series: Series,
    numbers: dict[int, str],
    data: SeriesEvidence,
) -> None:
    parent = data.links.get(Namespace.LOCG)
    edition = data.edition
    if not parent and not edition:
        return
    external = edition.parent_id if edition else data.links[Namespace.LOCG][1]
    if not external.isdecimal():
        return
    now = datetime.now(UTC)
    claims = {
        c.external_id: c for links in data.claims.values() if (c := links.get(Namespace.LOCG))
    }
    if edition and edition.publication:
        data.add_issue(
            edition.issue_id, Evidence("locg", normalize(title=edition.publication.title))
        )
    for batch in batched(claims, 100):
        requests: dict[str, tuple[str, editor_observations.Binding]] = {}
        titles: dict[str, str] = {}
        for key in batch:
            c = claims[key]
            if edition and c.id == edition.identity_id:
                binding = edition.binding
            elif parent:
                binding = editor_observations.Binding(c.id, c.revision, parent[0], parent[2])
            else:
                continue
            requests[key] = (numbers[c.issue_id], binding)
        cached = await locg_cache.peek_details(
            db,
            int(external),
            requests,
            now,
            primary_titles=titles,
            require_binding=frozenset(requests)
            if edition or series.series_type != SeriesType.STANDARD
            else frozenset(),
        )
        saved = {
            r.identity_id: r
            for r in await db.scalars(
                select(IssueProviderObservation).where(
                    IssueProviderObservation.identity_id.in_([claims[k].id for k in batch]),
                    IssueProviderObservation.source == "locg",
                )
            )
        }
        for key, (number, binding) in requests.items():
            c = claims[key]
            hit = cached.get(key)
            if record := saved.get(c.id):
                previous = locg_issue_editor.verified_observation(
                    record, binding, key, external, number
                )
                if not previous or previous[0] > now:
                    continue
                if not hit or previous[0] > hit[0]:
                    hit = previous
                    titles.pop(key, None)
            if hit:
                detail = hit[1]
                data.details[c.issue_id] = detail
                if key in titles:
                    data.add_issue(c.issue_id, Evidence("locg", normalize(title=titles[key])))
                data.add_issue(
                    c.issue_id,
                    Evidence(
                        "locg",
                        normalize(
                            label=detail.edition_format,
                            construction=detail.cover_type,
                        ),
                    ),
                )


async def collect_page(
    db: AsyncSession, page: list[Series], numbers: dict[int, dict[int, str]], catalogs: Catalogs
) -> dict[int, SeriesEvidence]:
    links = await series_editor_sources.verified_series_links(db, set(numbers))
    evidence = {sid: SeriesEvidence(refs, {}, set()) for sid, refs in links.items()}
    saved = {
        r.identity_id: r
        for r in await db.scalars(
            select(SeriesProviderObservation)
            .where(
                SeriesProviderObservation.identity_id.in_(
                    [ref[0] for refs in links.values() for ref in refs.values()]
                )
            )
            .execution_options(populate_existing=True)
        )
    }
    for sid, claim in await db.execute(
        select(Issue.series_id, IssueExternalIdentity)
        .join(Issue)
        .where(
            Issue.series_id.in_(numbers),
            IssueExternalIdentity.verification_state == State.VERIFIED,
        )
        .execution_options(populate_existing=True)
    ):
        data = evidence[sid]
        data.claims.setdefault(claim.issue_id, {})[claim.identity_namespace] = claim
        if (
            claim.identity_namespace == Namespace.GCD
            and Namespace.GCD in data.links
            and reviewed_edition(claim, data.links[Namespace.GCD][1])
        ):
            data.reviewed.add(claim.issue_id)
    for series in page:
        data = evidence[series.id]
        members = numbers[series.id]
        if len(members) == 1 and series.issue_count == 1:
            data.sole_issue_id = next(iter(members))
        if (
            Namespace.LOCG not in data.links
            and len(members) == 1
            and any(Namespace.LOCG in c for c in data.claims.values())
        ):
            data.edition = await locg_editions.linked_edition(db, series.id)
        if Namespace.COMICVINE in data.links:
            await _comicvine(db, members, data, catalogs)
        await _series(db, series, data, catalogs, saved)
        await _locg(db, series, members, data)
    return evidence


async def _printing_number_matches(
    db: AsyncSession,
    profile: ProviderIssueRead,
    series: Series,
    issue: Issue,
    snapshot: MetadataSnapshot,
    data: SeriesEvidence,
    catalogs: Catalogs,
) -> bool:
    number = issue.effective_issue_number_text
    if not is_gcd_unnumbered(profile):
        return _number_matches(profile.issue_number_text, number)
    # Never equate [nn] with #1 globally. The linked catalog must prove this exact book.
    sale = issue.store_date
    if (
        not series.year_start
        or series.year_start_uncertain
        or data.sole_issue_id != issue.id
        or issue.id in data.reviewed
        or number != "1"
        or snapshot.values.issue_number_text != number
        or not sale
        or profile.store_date != sale
        or profile.gcd_store_date_unverified
        or snapshot.values.store_date != sale
    ):
        return False
    try:
        if profile.source == Source.GCD_API_V2 and not await local_can_verify(
            catalogs.gcd, profile
        ):
            api = next((p for p in catalogs.api if p.source == profile.source), None)
            if not api:
                return False
            parent = await metadata_read_cache.retained_detail(
                db,
                api.source,
                api.cache_revision,
                profile.series_external_id,
                SourceCapability.SERIES_DETAILS,
                MetadataFetch[ProviderSeriesRead],
            )
            if not parent:
                return False
            verify_api_edition(parent, profile, series.year_start, sale)
            return True
        if not catalogs.gcd:
            return False
        exact = await catalogs.gcd.unnumbered_issue_id(
            profile.series_external_id, series.year_start, store_date=sale, automatic=True
        )
    except (ValueError, MetadataSourceError, OSError, TimeoutError):
        catalogs.notices.add("GCD could not verify a standalone printing.")
        return False
    return exact == profile.external_id


async def verified_printing(
    db: AsyncSession,
    series: Series,
    issue: Issue,
    snapshot: MetadataSnapshot | None,
    data: SeriesEvidence,
    catalogs: Catalogs,
) -> bool:
    """Use the same identifier and ambiguity checks as refresh, without merging fields."""
    iid = issue.id
    detail = data.details.get(iid)
    if not snapshot or not detail:
        return False
    choices = locg_issue_editor.locg_choices(detail)
    now = datetime.now(UTC)
    locg = locg_issue_editor.edition_offer(detail, choices, now)
    if not locg.codes or locg.ambiguous():
        return False
    claims = data.claims[iid]
    bindings = await editor_observations.issue_bindings(db, iid, series.id)
    saved = await editor_observations.retained(db, bindings, ProviderIssueRead)
    profiles: list[ProviderIssueRead] = []
    for source in dict.fromkeys([Source.GCD_LOCAL, *(p.source for p in catalogs.api), *saved]):
        ns = source.identity_namespace
        if (
            ns not in claims
            or ns not in data.links
            or (ns == Namespace.GCD and iid in data.reviewed)
        ):
            continue
        external = claims[ns].external_id
        profile = None
        if source == Source.GCD_LOCAL and catalogs.gcd:
            try:
                profile = (await catalogs.gcd.issue(external)).data
            except (ValueError, MetadataSourceError, OSError, TimeoutError):
                catalogs.notices.add("GCD Local could not check some printings.")
        elif source in saved:
            if (stored := saved[source]) and stored[0] <= now:
                profile = stored[1]
        elif api := next((p for p in catalogs.api if p.source == source), None):
            profile = await metadata_read_cache.retained_detail(
                db,
                source,
                api.cache_revision,
                external,
                SourceCapability.ISSUE_DETAILS,
                MetadataFetch[ProviderIssueRead],
            )
        if (
            profile
            and profile.source == source
            and profile.identity_namespace == ns
            and profile.external_id == external
            and profile.series_external_id == data.links[ns][1]
            and await _printing_number_matches(db, profile, series, issue, snapshot, data, catalogs)
            and all(
                ref.entity_kind == Kind.ISSUE
                and (
                    ref.namespace not in claims
                    or claims[ref.namespace].external_id == ref.external_id
                )
                for ref in profile.cross_identities
            )
        ):
            profiles.append(profile)
    offers = provider_offers(profiles, now, reviewed_gcd=iid in data.reviewed)
    confirmed = confirmed_edition_codes(snapshot.values, [*offers, locg])
    return locg.confirmed_for(snapshot.values, confirmed)
