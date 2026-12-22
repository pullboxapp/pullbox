"""Publication evidence for review. Only local catalogs and verified saved responses."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.edition_evidence import title_key
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.core.publication import comicvine_label, normalize
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesProviderObservation,
)
from pullbox.models.series import SeriesType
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
    series_editor_sources,
)
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.gcd_unnumbered import reviewed_edition
from pullbox.services.issue_metadata_editor import custom_issue_value
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_edition_refresh import (
    EditionOffer,
    apply_verified_editions,
    provider_offers,
)
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_enrichment import cached_policies


@dataclass(frozen=True)
class Evidence:
    source: PrioritySource
    facts: PublicationFacts
    reason: str = ""


@dataclass
class Catalogs:
    policies: list[SourcePolicyRead]
    api: list[SourcePolicyRead]
    gcd: GcdLocalSource | None
    cv: bool
    notices: set[str] = field(default_factory=set)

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


def _series_check(series: Series, title: str | None, year: int | None) -> str:
    if not title or title_key(title) != title_key(series.title):
        return "The provider title is missing or differs from the library title."
    if not year or year != series.year_start or series.year_start_uncertain:
        return "The series start year is missing, uncertain or different."
    return ""


def _series_profile(series: Series, profile: ProviderSeriesRead) -> Evidence:
    choices = profile.publication_choices
    binding, size = choices.get("binding"), choices.get("dimensions")
    facts = normalize(
        title=profile.title,
        label=profile.series_type,
        publication=profile.publication_type,
        publishing=profile.publishing_format,
        binding=binding if isinstance(binding, str) else None,
        dimensions=size if isinstance(size, str) else None,
    )
    reason = _series_check(series, profile.title, profile.year_start)
    if choices.get("year_start_uncertain"):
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

    def add_issue(self, iid: int, evidence: Evidence) -> None:
        if any(evidence.facts.model_dump().values()):
            self.issues.setdefault(iid, []).append(evidence)


async def _series(
    db: AsyncSession,
    series: Series,
    data: SeriesEvidence,
    catalogs: Catalogs,
) -> None:
    links = data.links
    if (link := links.get(Namespace.COMICVINE)) and catalogs.cv:
        try:
            cv = await get_catalog_reader().series(int(link[1]))
        except (ValueError, OSError, TimeoutError):
            catalogs.notices.add("Comic Vine Local could not check some series.")
        else:
            if cv and cv.provider_id == link[1]:
                data.series.append(
                    Evidence(
                        Source.COMICVINE_LOCAL,
                        normalize(title=cv.title),
                        _series_check(series, cv.title, cv.year_start),
                    )
                )
    if (link := links.get(Namespace.GCD)) and catalogs.gcd:
        try:
            gcd = (await catalogs.gcd.series(link[1])).data
        except (ValueError, MetadataSourceError, OSError, TimeoutError):
            catalogs.notices.add("GCD Local could not check some series.")
        else:
            if gcd and gcd.external_id == link[1]:
                data.series.append(_series_profile(series, gcd))

    saved = {
        r.identity_id: r
        for r in await db.scalars(
            select(SeriesProviderObservation).where(
                SeriesProviderObservation.identity_id.in_([v[0] for v in links.values()])
            )
        )
    }
    now = datetime.now(UTC)
    for namespace, (pk, external, revision) in links.items():
        record = saved.get(pk)
        if record and (record.external_id != external or record.checked_at > now):
            continue
        if namespace == Namespace.LOCG:
            if not external.isdecimal():
                continue
            if record:
                hit = locg_series_editor._verified(
                    record.values_json, series.id, external, revision
                )
            else:
                cached = await locg_cache.peek_series(db, int(external), series.title, now)
                hit = cached[1] if cached else None
            if hit:
                data.series.append(
                    Evidence(
                        "locg",
                        normalize(
                            title=hit.title,
                            publishing=hit.overview.archive_format if hit.overview else None,
                        ),
                        _series_check(series, hit.title, hit.year),
                    )
                )
            continue
        api = next((p for p in catalogs.api if p.source.identity_namespace == namespace), None)
        if record:
            try:
                source = Source(str(record.values_json.get("source")))
            except ValueError:
                continue
            if source.identity_namespace != namespace:
                continue
            values = series_editor_sources._retained_values(
                record.values_json, series.id, source, links
            )
            if values is None:
                continue
            year = values.get("year_start", "")
            data.series.append(
                Evidence(
                    source,
                    normalize(
                        title=values.get("title"),
                        label=values.get("series_type"),
                        binding=values.get("binding"),
                        publishing=values.get("archive_format"),
                    ),
                    _series_check(
                        series,
                        values.get("title"),
                        int(year) if len(year) == 4 and year.isdecimal() else None,
                    ),
                )
            )
        if api:
            profile = await metadata_read_cache.retained_detail(
                db,
                api.source,
                api.revision,
                external,
                SourceCapability.SERIES_DETAILS,
                MetadataFetch[ProviderSeriesRead],
            )
            if profile and series_editor_sources._matches(profile, api.source, external, links):
                data.series.append(_series_profile(series, profile))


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
            db, source, api.revision, remaining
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


async def collect(
    db: AsyncSession,
    series: Series,
    numbers: dict[int, str],
    catalogs: Catalogs,
) -> SeriesEvidence:
    links = await series_editor_sources._links(db, series.id)
    data = SeriesEvidence(links, {}, set())
    for claim in await db.scalars(
        select(IssueExternalIdentity)
        .join(Issue)
        .where(
            Issue.series_id == series.id,
            IssueExternalIdentity.verification_state == State.VERIFIED,
        )
    ):
        data.claims.setdefault(claim.issue_id, {})[claim.identity_namespace] = claim
        if (
            claim.identity_namespace == Namespace.GCD
            and Namespace.GCD in links
            and reviewed_edition(claim, links[Namespace.GCD][1])
        ):
            data.reviewed.add(claim.issue_id)
    if (
        Namespace.LOCG not in links
        and len(numbers) == 1
        and any(Namespace.LOCG in c for c in data.claims.values())
    ):
        data.edition = await locg_editions.linked_edition(db, series.id)
    await _series(db, series, data, catalogs)
    if Namespace.COMICVINE in links:
        await _comicvine(db, numbers, data, catalogs)
    await _locg(db, series, numbers, data)
    return data


async def verified_printing(
    db: AsyncSession,
    series_id: int,
    iid: int,
    number: str,
    snapshot: MetadataSnapshot | None,
    data: SeriesEvidence,
    catalogs: Catalogs,
) -> bool:
    """Run the refresh printing check on an immutable snapshot, without saving it."""
    detail = data.details.get(iid)
    if not snapshot or not detail or not detail.edition_format:
        return False
    claims = data.claims[iid]
    bindings = await editor_observations.issue_bindings(db, iid, series_id)
    saved = await editor_observations.retained(db, bindings, ProviderIssueRead)
    profiles: list[ProviderIssueRead] = []
    now = datetime.now(UTC)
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
                api.revision,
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
            and _number_matches(profile.issue_number_text, number)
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
    choices = locg_issue_editor.locg_choices(detail)
    edition = {k: custom_issue_value(k, choices[k]) for k in EDITION_FIELDS & choices.keys()}
    offers.append(EditionOffer("locg", edition, now, detail.alternate_covers))
    updated = apply_verified_editions(snapshot, offers, catalogs.policies)
    return bool(
        updated.values.edition_format
        and updated.values.edition_format != snapshot.values.edition_format
    )
