"""Preview and update library fields from exact provider links, never files."""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import batched
from typing import Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import TypeAdapter
from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.config import get_settings
from pullbox.core.config_resolver import get_application_secret
from pullbox.core.featured_names import APPEARANCE_GROUP
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.languages import language_label
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueAppearance, IssueStatus, IssueUniverse
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
from pullbox.schemas.metadata_snapshot import ContentRating, MetadataSnapshot
from pullbox.schemas.metadata_sources import (
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourceOutcome,
    SourcePolicyRead,
    SourceStatus,
)
from pullbox.services import library_refresh, locg_enrichment
from pullbox.services.character_registry import index_issue_cast, issue_credits
from pullbox.services.gcd_edition_fallback import LOCAL_MISSES, MissingEditionEvidenceError
from pullbox.services.gcd_unnumbered import (
    is_gcd_unnumbered,
    recheck_standalone_issue,
    verify_standalone_issue,
)
from pullbox.services.library_refresh import FieldGroup, RefreshMode
from pullbox.services.metadata_acceptance import (
    ISSUE_LABELS as _ISSUE,
)
from pullbox.services.metadata_acceptance import (
    ISSUE_SUPPLEMENTAL,
    Decision,
    accepted_fields,
    project_fields,
    source_decision,
)
from pullbox.services.metadata_acceptance import (
    ISSUE_WITH_APPEARANCES as _ENRICH_ISSUE,
)
from pullbox.services.metadata_acceptance import (
    SERIES_LABELS as _SERIES,
)
from pullbox.services.metadata_acceptance import (
    SERIES_SUPPLEMENTAL as SUPPLEMENTAL_SERIES_FIELDS,
)
from pullbox.services.metadata_acceptance import (
    missing_fields as _missing_fields,
)
from pullbox.services.metadata_assembly import (
    RATING_REVIEW,
    assemble_metadata,
    fill_issue_title,
    missing_metadata_value,
    note_locg_offers,
)
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_edition_refresh import (
    PRICE_REVIEW,
    EditionOffer,
    apply_verified_editions,
    provider_offers,
)
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_issue_collection import matches_identity
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_refresh_snapshot import (
    can_supply_issue_field,
    fetch_metadata_snapshot,
)
from pullbox.services.metadata_series_refresh_state import (
    RefreshEntityState,
    SeriesRefreshState,
    read_series_refresh_state,
)
from pullbox.services.metadata_service import MetadataService
from pullbox.services.metadata_source_notices import source_access_detail
from pullbox.services.metadata_sources import SourceRuntime, load_source_runtime
from pullbox.services.metadata_story_titles import gcd_inferences
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.series_metadata_links import SOURCE_LABELS

PAGE_SIZE = 25
NO_ELIGIBLE_GAPS = "No eligible gaps."
NO_LOCAL_VALUES = "No additional values found in local catalogs."
NO_OFFLINE_VALUES = "No additional values found in local catalogs or cached API results."
_LOCAL = frozenset({MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL})
_API = frozenset(
    {MetadataSource.COMICVINE_API, MetadataSource.METRON_API, MetadataSource.GCD_API_V2}
)


class EnrichmentCatalog(StrEnum):
    ALL = "all"
    COMICVINE = MetadataSource.COMICVINE_LOCAL.value
    GCD = MetadataSource.GCD_LOCAL.value
    LOCAL_CACHED = "local_cached"

    @property
    def sources(self) -> frozenset[MetadataSource]:
        # Only these sources may be opened. Cached responses are input, not live adapters.
        if self in (EnrichmentCatalog.ALL, EnrichmentCatalog.LOCAL_CACHED):
            return _LOCAL
        return frozenset({MetadataSource(self.value)})

    @property
    def label(self) -> str:
        return {
            EnrichmentCatalog.ALL: "Both local catalogs",
            EnrichmentCatalog.COMICVINE: "Comic Vine Local only",
            EnrichmentCatalog.GCD: "GCD Local only",
            EnrichmentCatalog.LOCAL_CACHED: "Local catalogs + cached API results",
        }[self]


def locg_cache_enabled() -> bool:
    return get_settings().metadata_locg_experimental_enabled


def cached_policies(policies: Sequence[SourcePolicyRead]) -> list[SourcePolicyRead]:
    gcd_enabled = get_settings().metadata_gcd_api_v2_enabled
    return [
        p
        for p in policies
        if p.source in _API
        and p.enabled
        and p.credential_configured
        and p.configuration_status is None
        and p.revision > 0
        and (p.source != MetadataSource.GCD_API_V2 or gcd_enabled)
    ]


# Persisted pre-Refresh runs and automatic linking have a narrower approval scope.
FIELD_GROUPS = {
    "titles": FieldGroup("Titles and summaries", ("sort_title", "description", "title")),
    "publication": FieldGroup(
        "Publication details",
        (
            "publisher",
            "year_start",
            "year_end",
            "volume",
            "language",
            "cover_date",
            "store_date",
            "archive_format",
            "genres",
            "keywords",
        ),
    ),
    "pages": FieldGroup("Catalog page count", ("page_count",)),
    "credits": FieldGroup("Creator credits", ("credits",)),
    "appearances": FieldGroup("Appearances", APPEARANCE_GROUP),
    "ratings": FieldGroup("Content rating", ("content_rating",)),
}


@dataclass(frozen=True)
class EnrichmentFields:
    keys: tuple[str, ...] = tuple(FIELD_GROUPS)

    mode: RefreshMode | None = None

    @classmethod
    def parse(cls, value: str, *, mode: str | None = None) -> "EnrichmentFields":
        selected_mode = RefreshMode(mode) if mode is not None else None
        groups = library_refresh.GROUPS if selected_mode else FIELD_GROUPS
        selected = list(groups) if value == "all" else value.split(",")
        keys = tuple(k for k in groups if k in selected)
        if len(keys) != len(selected):
            raise ValueError("Choose at least one valid field group.")
        return cls(keys, selected_mode)

    @property
    def groups(self) -> dict[str, FieldGroup]:
        return library_refresh.GROUPS if self.mode else FIELD_GROUPS

    @property
    def managed(self) -> bool:
        return self.mode == RefreshMode.MANAGED

    @property
    def config(self) -> dict[str, str]:
        return {"refresh_mode": self.mode.value} if self.mode else {}

    @property
    def value(self) -> str:
        return "all" if self.keys == tuple(self.groups) else ",".join(self.keys)

    @property
    def label(self) -> str:
        if self.value == "all":
            return "All fields"
        return ", ".join(self.groups[key].label for key in self.keys)

    @property
    def allowed(self) -> frozenset[str]:
        return frozenset(field for key in self.keys for field in self.groups[key].fields)

    @property
    def includes_series(self) -> bool:
        return not self.allowed.isdisjoint(
            library_refresh.SERIES_FIELD_LABELS if self.mode else _SERIES
        )

    def eligible(
        self,
        state: SeriesRefreshState,
        record: RefreshEntityState,
        parent: RefreshEntityState | None,
        classified: bool,
    ) -> frozenset[str]:
        if self.mode:
            return library_refresh.selection(
                record, parent, self.allowed, self.mode, classified=classified, state=state
            )
        return (
            _missing_fields(record, _ENRICH_ISSUE if parent else _SERIES, classified=classified)
            & self.allowed
        )


ALL_FIELDS = EnrichmentFields()


@dataclass(frozen=True)
class Proposal:
    key: str
    field: str
    value: str
    source: str
    previous: str | None = None


@dataclass(frozen=True)
class LinkOption:
    source: MetadataSource
    label: str
    issue_id: int | None


@dataclass(frozen=True)
class MatchReview:
    kind: Literal["unmatched", "check_match"]
    series: bool = False
    detail: str = ""


@dataclass(frozen=True)
class RecordPreview:
    label: str
    proposals: tuple[Proposal, ...] = ()
    notice: str = ""
    write: MetadataBaselineWrite | None = None
    unnumbered: ProviderIssueRead | None = None
    link_options: tuple[LinkOption, ...] = ()
    identity_conflict: bool = False
    match_review: MatchReview | None = None
    library_target: int | None = None
    cast_profiles: tuple[ProviderIssueRead, ...] = ()
    outcome: Decision = Decision.UNCHANGED


class IssueNoLongerOwnedError(ValueError):
    """An owned-only job target is no longer eligible in the selected series."""


@dataclass(frozen=True)
class _Selection:
    state: SeriesRefreshState
    issue_ids: tuple[int, ...]
    classified_ids: tuple[int, ...]
    total: int
    page: int
    # None selects a page; a background job targets one issue, or 0 for the series.
    target: int | None = None
    owned_count: int | None = None

    @property
    def owned_only(self) -> bool:
        return self.owned_count is not None


_SELECTION = TypeAdapter(_Selection)


def _signer(
    owned_only: bool, fields: EnrichmentFields, catalog: EnrichmentCatalog
) -> URLSafeTimedSerializer:
    salt = "metadata-enrichment-owned-page-v1" if owned_only else "metadata-enrichment-page-v1"
    if fields.mode:
        salt += "-refresh-" + fields.mode.value
    if fields.value != "all":
        salt += "-" + fields.value
    if catalog != EnrichmentCatalog.ALL:
        salt += "-catalog-" + catalog.value
    return URLSafeTimedSerializer(get_application_secret(), salt=salt)


@dataclass(frozen=True)
class EnrichmentPreview:
    selection: _Selection
    records: tuple[RecordPreview, ...]
    fields: EnrichmentFields = ALL_FIELDS
    catalog: EnrichmentCatalog = EnrichmentCatalog.ALL

    @property
    def title(self) -> str:
        return self.selection.state.series.values.title or "Untitled"

    @property
    def year(self) -> int | None:
        return self.selection.state.series.values.year_start

    @property
    def issue_count(self) -> int:
        if self.selection.owned_count is not None:
            return self.selection.owned_count
        return self.selection.total

    @property
    def proposal_count(self) -> int:
        return sum(len(record.proposals) for record in self.records)

    def fingerprint(self) -> str:
        # Bind the native values (not truncated display strings) and their sources.
        # Fresh observation times change on every read and are not part of consent.
        state = _SELECTION.dump_python(self.selection, mode="json")
        state.update(self.fields.config)
        if self.fields.value != "all":
            state["groups"] = self.fields.value
        if self.catalog != EnrichmentCatalog.ALL:
            state["catalog"] = self.catalog.value
        if not self.selection.owned_only:
            # Keep existing page confirmations and resumable job fingerprints valid.
            state.pop("owned_count")
        # A paused run can resume in another process with a different set order.
        parent = state["state"]["series"]
        parent["overrides"] = sorted(parent["overrides"])
        evidence = hashlib.sha256(json.dumps(state, sort_keys=True).encode())
        for record in self.records:
            if record.write:
                snapshot = record.write.snapshot
                evidence.update(snapshot.values.model_dump_json().encode())
                if record.unnumbered and record.unnumbered._gcd_api_proof:
                    evidence.update(record.unnumbered._gcd_api_proof.encode())
                evidence.update(json.dumps([(p.key, p.source) for p in record.proposals]).encode())
                # The same display names can represent different provider resources.
                for origin in snapshot.origins:
                    if origin.story_title_fallback and any(
                        p.key == "title" for p in record.proposals
                    ):
                        evidence.update(b"story_title_fallback")
                    if origin.resource_ids and any(p.key == origin.field for p in record.proposals):
                        evidence.update(json.dumps((origin.field, origin.resource_ids)).encode())
            evidence.update(record.notice.encode())
            for profile in record.cast_profiles:
                evidence.update(
                    json.dumps(
                        (
                            profile.source,
                            profile.external_id,
                            profile.series_external_id,
                            issue_credits(profile),
                        )
                    ).encode()
                )
        return evidence.hexdigest()

    def confirmation(self, user_id: int) -> str:
        return _signer(self.selection.owned_only, self.fields, self.catalog).dumps(
            [user_id, self.selection.state.series.local_id, self.selection.page, self.fingerprint()]
        )


def _fill_snapshot(
    record: RefreshEntityState,
    proposed: MetadataSnapshot,
    changes: list[Proposal],
    *,
    classified: bool = False,
    managed: bool = False,
    offers: dict[str, dict[str, int]] | None = None,
) -> MetadataBaselineWrite:
    """Merge only reviewed fields; do not adopt new crosswalks or relabel other edits."""
    keys = frozenset(item.key for item in changes)
    snapshot = project_fields(
        record, proposed, keys, classified=classified, missing_only=not managed
    )
    if offers is not None:
        offers = {k: v for k, v in offers.items() if k in keys}
    return MetadataBaselineWrite(record.local_id, snapshot, record.baseline_revision, offers=offers)


def _display(key: str, value: object) -> str:
    if key == "language" and isinstance(value, str):
        return language_label(value)
    if isinstance(value, ContentRating):
        return value.label
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, tuple):
        if key == "prices":
            return "; ".join(p.label() for p in value)
        if value and isinstance(value[0], str):
            return "; ".join(value)
        if value and isinstance(value[0], IssueUniverseEntry):
            return "; ".join(entry.label() for entry in value)
        return "; ".join(f"{c.name} ({c.role})" if c.role else c.name for c in value)
    return str(value)


def _proposals(
    snapshot: MetadataSnapshot,
    missing: frozenset[str],
    allowed: frozenset[MetadataSource],
    *,
    cached: bool = False,
    labels: dict[str, str] | None = None,
) -> list[Proposal]:
    sources = {origin.field: origin.managed_source for origin in snapshot.origins}
    changes = []
    fields = _ENRICH_ISSUE if snapshot.entity_kind == MetadataEntityKind.ISSUE else _SERIES
    for key, name in (labels or fields).items():
        source = sources.get(key)
        value = getattr(snapshot.values, key)
        if key not in missing or source not in allowed or missing_metadata_value(value):
            continue
        if key == "content_rating" and not can_supply_issue_field(source, key):
            continue
        label = SOURCE_LABELS[source] + (" (cached)" if cached and source in _API else "")
        changes.append(Proposal(key, name, _display(key, value), label))
    return changes


def _link_options(
    reader: MetadataSourceRegistry,
    record: RefreshEntityState,
    parent: RefreshEntityState | None,
    remaining: frozenset[str],
) -> tuple[LinkOption, ...]:
    """Offer the existing picker, never guess a match or replace an existing claim."""
    if not remaining:
        return ()
    claimed = {ref.namespace for ref, _, _ in record.claims}
    capabilities: tuple[SourceCapability, ...]
    if parent:
        eligible = {ref.namespace for ref in parent.identities}
        capabilities = (SourceCapability.ISSUE_LIST, SourceCapability.ISSUE_DETAILS)
    else:
        eligible = {source.identity_namespace for source in reader.runtime if source in _LOCAL}
        if any(ref.namespace in eligible for ref in record.identities):
            return ()
        capabilities = (SourceCapability.SERIES_SEARCH,)
    return tuple(
        LinkOption(source, SOURCE_LABELS[source], record.local_id if parent else None)
        for source in reader.ordered_sources()
        if source in _LOCAL
        and source.identity_namespace in eligible
        and source.identity_namespace not in claimed
        and (not parent or any(can_supply_issue_field(source, field) for field in remaining))
        and all(reader.source_availability(source, cap) is None for cap in capabilities)
    )


def _missing_link_review(
    record: RefreshEntityState,
    parent: RefreshEntityState | None,
    namespaces: set[IdentityNamespace],
) -> MatchReview | None:
    if not namespaces:
        return None
    # Inspect the series first unless an eligible provider already verifies it.
    linked = (
        namespaces.intersection(ref.namespace for ref in parent.identities) if parent else set()
    )
    owner = parent if parent and not linked else record
    series = not linked
    entity = "series" if series else "issue"
    if any(ref.namespace in (linked or namespaces) for ref, _, _ in owner.claims):
        return MatchReview("check_match", series, f"The saved {entity} link is not verified.")
    detail = (
        "Link the series before matching this issue."
        if parent and series
        else f"No verified {entity} link for the selected sources."
    )
    return MatchReview("unmatched", series, detail)


async def _cached_details(
    reader: MetadataSourceRegistry,
    record: RefreshEntityState,
    parent: RefreshEntityState | None,
    *,
    only_issue: bool,
) -> list[ProviderSeriesRead | ProviderIssueRead]:
    cache = reader.read_cache
    candidates: list[ProviderSeriesRead | ProviderIssueRead] = []
    if cache is None:
        return candidates
    ids = {ref.namespace: ref.external_id for ref in record.identities}
    parents = {ref.namespace for ref in parent.identities} if parent else set()
    for source, runtime in reader.runtime.items():
        if source not in _API:
            continue
        namespace = source.identity_namespace
        if namespace not in ids or (parent and namespace not in parents):
            continue
        revision = runtime.policy.cache_revision
        if parent:
            issue = await cache.peek_issue(source, revision, ids[namespace])
            if issue and is_gcd_unnumbered(issue[1]) and (not only_issue or record.gcd_edition):
                continue
            if issue:
                candidates.append(issue[1])
        else:
            series = await cache.peek_series(source, revision, ids[namespace])
            if series:
                candidates.append(series[1])
    return candidates


async def _preview_record(
    reader: MetadataSourceRegistry,
    record: RefreshEntityState,
    parent: RefreshEntityState | None,
    *,
    allowed: frozenset[str],
    only_issue: bool,
    classified: bool = False,
    locg: locg_enrichment.Evidence | None = None,
    fields: EnrichmentFields = ALL_FIELDS,
    state: SeriesRefreshState | None = None,
    locg_edition: EditionOffer | None = None,
    db: AsyncSession | None = None,
) -> RecordPreview:
    number = record.values.issue_number_text
    label = f"#{number}" if parent else "Series"
    missing = (
        _missing_fields(record, _ENRICH_ISSUE if parent else _SERIES, classified=classified)
        & allowed
    )
    if state and fields.mode:
        missing = fields.eligible(state, record, parent, classified) & allowed
    if not parent:
        # Local catalogs cannot supply series genres. An absent Metron cache
        # should not turn that optional field into an unrelated link request.
        if "genres" not in (locg or {}) and (
            reader.read_cache is None
            or MetadataSource.METRON_API not in reader.runtime
            or not any(
                ref.namespace == MetadataSource.METRON_API.identity_namespace
                for ref in record.identities
            )
        ):
            missing = missing.difference({"genres"})
        missing = missing.difference(SUPPLEMENTAL_SERIES_FIELDS.difference(locg or {}))
        if "keywords" not in (locg or {}) and not any(
            ref.namespace == IdentityNamespace.GCD for ref in record.identities
        ):
            missing = missing.difference({"keywords"})
    if not missing:
        return RecordPreview(label, notice=NO_ELIGIBLE_GAPS)
    # An optional list alone shouldn't turn an otherwise complete issue into
    # a new provider-link task in the default workflow.
    link_gaps = (
        missing.difference(APPEARANCE_GROUP, {"keywords"}) if fields.value == "all" else missing
    )
    if fields.mode and fields.value == "all":
        # Optional printing and publication facts alone should not prompt relinking.
        link_gaps = link_gaps.intersection(_ISSUE if parent else _SERIES)
    if fields.managed:
        link_gaps = _missing_fields(record, link_gaps, classified=classified)
    links = {ref.namespace for ref in record.identities}
    if parent:
        links.intersection_update(ref.namespace for ref in parent.identities)
    cached = await _cached_details(reader, record, parent, only_issue=only_issue)
    if (
        not cached
        and not (locg_edition and missing & EDITION_FIELDS)
        and not (locg and missing.intersection(locg))
        and not any(
            source in _LOCAL and source.identity_namespace in links for source in reader.runtime
        )
    ):
        # A verified detail can legitimately contain none of the requested fields.
        # An empty evidence map is different from a cache miss (None).
        if locg is not None or (
            parent
            and reader.read_cache is not None
            and links == {IdentityNamespace.LOCG}
            and missing.isdisjoint(locg_enrichment.CACHE_FIELDS)
        ):
            return RecordPreview(
                label,
                notice=NO_OFFLINE_VALUES,
                link_options=_link_options(reader, record, parent, link_gaps),
            )
        capability = SourceCapability.ISSUE_DETAILS if parent else SourceCapability.SERIES_DETAILS
        if len(reader.runtime) == 1:
            source = next(iter(reader.runtime))
            source_label = SOURCE_LABELS[source]
            status = reader.source_availability(source, capability)
            if status is not None:
                reason = source_access_detail(SourceOutcome(source=source, status=status))
                return RecordPreview(
                    label,
                    notice=f"{source_label}: {reason or 'unavailable'}.",
                    outcome=source_decision(status),
                )
            if parent and any(
                ref.namespace == source.identity_namespace for ref in parent.identities
            ):
                notice = f"No verified {source_label} issue link."
            else:
                notice = f"No verified {source_label} series link. Link the series first."
        elif links and reader.read_cache is not None:
            notice = (
                "No linked local catalog or usable cached API result. No online request was made."
            )
        elif links:
            notice = "No local catalog link. Online providers were not queried."
        elif parent:
            notice = "No verified issue and series link from the same provider."
        else:
            notice = "No verified provider link."
        review = None
        # Missing cached data is not evidence that an existing link is wrong.
        if not ((links or record.edition) and reader.read_cache is not None):
            available = {
                source.identity_namespace
                for source in reader.runtime
                if source in _LOCAL and reader.source_availability(source, capability) is None
            }
            review = _missing_link_review(record, parent, available)
        decision = Decision.NEEDS_RETRIEVAL if links or record.edition else Decision.UNLINKED
        if review:
            decision = Decision.CONFLICT if review.kind == "check_match" else Decision.UNLINKED
        return RecordPreview(
            label,
            notice=notice,
            link_options=_link_options(reader, record, parent, link_gaps),
            match_review=review,
            outcome=decision,
        )
    try:
        native = missing.difference(ISSUE_SUPPLEMENTAL, EDITION_FIELDS) if parent else missing
        fetched = await fetch_metadata_snapshot(
            reader,
            MetadataEntityKind.ISSUE if parent else MetadataEntityKind.SERIES,
            record.identities,
            now=datetime.now(UTC),
            requested_fields=native,
            supplemental_only=not native,
            edition_evidence=bool(parent and missing & EDITION_FIELDS),
            ranking=state.policies if state and fields.mode else (),
            publisher_names=state.publisher_names if state and fields.mode else None,
            replace_managed=fields.managed,
            initial_candidates=cached,
            current=record.values,
            previous=record.baseline,
            overrides=record.overrides,
            parent_identities=parent.identities if parent else (),
            reviewed_issue_year=parent.values.year_start if parent and only_issue else None,
            edition_witnesses=record.witnesses,
            gcd_edition=record.gcd_edition,
            include_issue_contents=bool(parent and "title" in missing),
        )
        for candidate in fetched.candidates:
            if isinstance(candidate, ProviderIssueRead) and not (
                (
                    is_gcd_unnumbered(candidate)
                    and only_issue
                    and parent
                    and parent.values.year_start
                )
                or normalize_issue_number_text(candidate.issue_number_text) == number
            ):
                return RecordPreview(
                    label,
                    notice="Review the provider issue number.",
                    identity_conflict=True,
                    outcome=Decision.CONFLICT,
                    match_review=MatchReview(
                        "check_match",
                        detail=(
                            f"{SOURCE_LABELS[candidate.source]} lists "
                            f"#{candidate.issue_number_text}. Your library has #{number}."
                        ),
                    ),
                )
    except ValueError:
        return RecordPreview(
            label,
            notice="Review the provider match and saved metadata.",
            identity_conflict=True,
            outcome=Decision.CONFLICT,
            match_review=MatchReview("check_match", series=parent is None),
        )

    snapshot = fetched.snapshot
    policies = [runtime.policy for runtime in reader.runtime.values()]
    if state and fields.mode:
        policies.extend(p for p in state.policies if p.source not in reader.runtime)
    offers = {field: ranks.copy() for field, ranks in fetched.offers.items()}
    if locg:
        note_locg_offers(
            offers,
            snapshot.entity_kind,
            {
                key: value
                for key, (_, value) in locg.items()
                if key in missing and (not parent or key != "title")
            },
            policies,
        )
        # The parent synopsis is only a fallback for a standalone book.
        permitted = (
            missing - {"description"}
            if record.edition and not parent and snapshot.values.description
            else missing
        )
        snapshot = locg_enrichment.fill(snapshot, locg, permitted, policies)
    profiles = [p for p in fetched.candidates if isinstance(p, ProviderIssueRead)]
    if parent and "title" in missing and not snapshot.values.title:
        story = (locg or {}).get("title")
        snapshot = fill_issue_title(
            snapshot,
            profiles,
            policies,
            locg_title=story[1] if story and isinstance(story[1], str) else None,
            locg_checked=story[0] if story else None,
            inferred=await gcd_inferences(db, record.local_id, profiles) if db else frozenset(),
        )
    if parent and missing & EDITION_FIELDS:
        editions = provider_offers(
            profiles, datetime.now(UTC), reviewed_gcd=record.gcd_edition is not None
        )
        if locg_edition:
            editions.append(locg_edition)
        snapshot = apply_verified_editions(snapshot, editions, policies)
    if (
        state
        and parent
        and "imprint" in missing
        and parent.values.publisher
        and snapshot.values.imprint
    ):
        imprint = state.publisher_names.imprint(parent.values.publisher, snapshot.values.imprint)
        snapshot = snapshot.model_copy(
            update={"values": snapshot.values.model_copy(update={"imprint": imprint})}
        )
    notices = []
    if fields.mode:
        if "prices" in missing and PRICE_REVIEW in snapshot.diagnostics:
            notices.append("Conflicting cover prices. Review the edition in Edit metadata.")
        if "content_rating" in missing and RATING_REVIEW in snapshot.diagnostics:
            notices.append("Review the content rating in Edit metadata.")
    missing = accepted_fields(
        record, snapshot, selected=missing, missing_only=not fields.managed, classified=classified
    )
    labels = library_refresh.ISSUE_LABELS if parent else library_refresh.SERIES_FIELD_LABELS
    changes = _proposals(
        snapshot,
        missing,
        frozenset(reader.runtime),
        cached=bool(cached),
        labels=labels if fields.mode else None,
    )
    if locg or locg_edition:
        for origin in snapshot.origins:
            key = origin.field
            if key in missing and origin.copied_from == "locg":
                changes.append(
                    Proposal(
                        key,
                        labels[key],
                        _display(key, getattr(snapshot.values, key)),
                        "LOCG (cached)",
                    )
                )
    if fields.managed:
        changes = [
            replace(p, previous=_display(p.key, value))
            if not missing_metadata_value(value := getattr(record.values, p.key))
            else p
            for p in changes
        ]
    decisions = set()
    api_verified = any(c.source == MetadataSource.GCD_API_V2 for c in fetched.candidates)
    for outcome in fetched.outcomes:
        if (
            api_verified
            and outcome.source == MetadataSource.GCD_LOCAL
            and outcome.status in LOCAL_MISSES
        ):
            continue
        if outcome.status not in {SourceStatus.OK, SourceStatus.NOT_QUERIED}:
            decisions.add(source_decision(outcome.status))
            reason = source_access_detail(outcome) or "no matching record"
            notices.append(f"{SOURCE_LABELS[outcome.source]}: {reason}.")
    if not changes and not notices:
        notices.append(NO_OFFLINE_VALUES if reader.read_cache is not None else NO_LOCAL_VALUES)
    decision = Decision.PROPOSED if changes else Decision.UNCHANGED
    if Decision.CONFLICT in decisions:
        decision = Decision.CONFLICT
    elif Decision.UNAVAILABLE in decisions:
        decision = Decision.UNAVAILABLE
    elif Decision.NEEDS_RETRIEVAL in decisions and not changes:
        decision = Decision.NEEDS_RETRIEVAL
    return RecordPreview(
        label,
        tuple(changes),
        " ".join(notices),
        _fill_snapshot(
            record, snapshot, changes, offers=offers, classified=classified, managed=fields.managed
        )
        if changes
        else None,
        next(
            (
                c
                for c in fetched.candidates
                if isinstance(c, ProviderIssueRead) and is_gcd_unnumbered(c)
            ),
            None,
        ),
        _link_options(reader, record, parent, link_gaps.difference(p.key for p in changes)),
        outcome=decision,
        cast_profiles=tuple(
            item
            for item in fetched.candidates
            if isinstance(item, ProviderIssueRead) and issue_credits(item)
        )
        if changes and ("characters" in missing if fields.mode else "characters" in allowed)
        else (),
    )


async def _selection(
    session: AsyncSession,
    series_id: int,
    page: int,
    target: int | None,
    *,
    owned_only: bool,
    fields: EnrichmentFields,
) -> _Selection:
    # GCD standalone evidence must always consider the entire library series.
    count = (
        await session.scalar(select(func.count(Issue.id)).where(Issue.series_id == series_id)) or 0
    )
    query = select(Issue.id, Issue.age_classification).where(Issue.series_id == series_id)
    owned_count = None
    if owned_only:
        if target == 0:
            raise ValueError("Owned issues only excludes the series record.")
        query = query.where(Issue.status == IssueStatus.OWNED)
        # An individual queued target must not depend on ownership of its siblings.
        owned_count = (
            1
            if target is not None
            else await session.scalar(query.with_only_columns(func.count(Issue.id))) or 0
        )
    offset = (page - 1) * PAGE_SIZE
    if offset and offset >= (owned_count if owned_count is not None else count):
        raise ValueError("This page is no longer available.")
    if target is not None:
        query = query.where(Issue.id == target)
    rows = await session.execute(
        query.order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
        .offset(offset)
        .limit(PAGE_SIZE)
    )
    members = rows.tuples().all()
    ids = tuple(pk for pk, _ in members)
    if target and ids != (target,):
        if owned_only:
            raise IssueNoLongerOwnedError("This issue is no longer owned in the selected series.")
        raise ValueError("The issue is no longer in this series.")
    classified = tuple(pk for pk, rating in members if rating is not None)
    state = await read_series_refresh_state(
        session,
        series_id,
        issue_ids=ids or None,
        include_issues=bool(ids),
        allow_partial_catalog=bool(ids),
    )
    # Older or externally populated rows may exist without a baseline. Never
    # treat them as gaps. This same bounded selection is rebuilt under lock.
    if ids and "appearances" in fields.keys:
        values = {member.local_id: member.values for member in state.issues}
        for pk, field in await session.execute(
            select(IssueAppearance.issue_id, IssueAppearance.kind)
            .where(IssueAppearance.issue_id.in_(ids))
            .union(
                select(IssueUniverse.issue_id, literal("universes")).where(
                    IssueUniverse.issue_id.in_(ids)
                )
            )
        ):
            if getattr(values[pk], field) is None:
                raise ValueError(f"{field.capitalize()} changed. Review the issue before saving.")
    return _Selection(state, ids, classified, count, page, target, owned_count)


async def preview_series_enrichment(
    session: AsyncSession,
    series_id: int,
    page: int = 1,
    *,
    target: int | None = None,
    owned_only: bool = False,
    fields: EnrichmentFields = ALL_FIELDS,
    catalog: EnrichmentCatalog = EnrichmentCatalog.ALL,
) -> EnrichmentPreview:
    """Inspect one bounded page; never invoke API, catalog discovery or write paths."""
    if page < 1 or session.new or session.dirty or session.deleted:
        raise ValueError("Preview requires a valid page and no pending changes.")
    include_parent = not owned_only and fields.includes_series
    if target == 0 and not include_parent:
        raise ValueError("The series record is outside this selection.")
    selected = await _selection(
        session, series_id, page, target, owned_only=owned_only, fields=fields
    )
    if not include_parent and not selected.issue_ids:
        await session.rollback()
        return EnrichmentPreview(selected, (), fields, catalog)
    runtime = await load_source_runtime(session, gcd_api_enabled=False, sources=catalog.sources)
    use_cache = catalog == EnrichmentCatalog.LOCAL_CACHED
    if use_cache:
        # The assembler needs field priorities, never credentials or a network fallback.
        runtime.extend(
            SourceRuntime(policy, unavailable=SourceStatus.NOT_QUERIED)
            for policy in cached_policies(selected.state.policies)
        )
    reader = MetadataSourceRegistry(
        runtime,
        read_cache=source_read_cache(session) if use_cache else None,
        gcd_api_enabled=any(r.policy.source == MetadataSource.GCD_API_V2 for r in runtime),
    )
    parent = selected.state.series
    members = {issue.local_id: issue for issue in selected.state.issues}
    allowed = fields.allowed
    locg = {}
    editions: dict[int, EditionOffer] = {}
    if (
        use_cache
        and locg_cache_enabled()
        and (
            parent.edition
            or any(ref.namespace == IdentityNamespace.LOCG for ref in parent.identities)
        )
    ):
        gaps = {
            pk: fields.eligible(selected.state, member, parent, pk in selected.classified_ids)
            for pk, member in members.items()
        }
        if include_parent and not target:
            gaps[0] = fields.eligible(selected.state, parent, None, False)
        locg = await locg_enrichment.read_cached(
            session, selected.state, gaps, editions=editions if fields.mode else None
        )
    await session.rollback()
    if catalog == EnrichmentCatalog.COMICVINE:
        allowed = allowed.difference(APPEARANCE_GROUP, {"content_rating"})
    records = []
    if include_parent and not target:
        series = await _preview_record(
            reader,
            parent,
            None,
            allowed=allowed,
            only_issue=False,
            locg=locg.get(0),
            fields=fields,
            state=selected.state,
        )
        records.append(replace(series, library_target=0))
    # Comic Vine Local admits only two reads. Leave a slot for normal browsing.
    for pk in selected.issue_ids:
        issue = await _preview_record(
            reader,
            members[pk],
            parent,
            allowed=allowed,
            only_issue=selected.total == 1,
            classified=pk in selected.classified_ids,
            locg=locg.get(pk),
            fields=fields,
            state=selected.state,
            locg_edition=editions.get(pk),
            db=session,
        )
        records.append(replace(issue, library_target=pk))
        if session.in_transaction():
            await session.rollback()
    return EnrichmentPreview(selected, tuple(records), fields, catalog)


@dataclass(frozen=True)
class OnlineGapResult:
    preview: EnrichmentPreview
    notice: str = ""
    deferred_until: datetime | None = None
    match_review: MatchReview | None = None
    outcome: Decision | None = None


async def preview_online_gaps(
    session: AsyncSession,
    offline: EnrichmentPreview,
    source: MetadataSource,
    revision: int,
) -> OnlineGapResult:
    """Warm one issue and its parent if needed. Only offline evidence can become a proposal."""
    selected = offline.selection
    if (
        not selected.target
        or offline.catalog != EnrichmentCatalog.LOCAL_CACHED
        or source not in _API
    ):
        raise ValueError("Online lookup requires a selected issue and cached results.")
    (record,) = offline.records
    (issue,) = selected.state.issues
    missing = _missing_fields(
        issue,
        library_refresh.ISSUE_LABELS if offline.fields.mode else _ENRICH_ISSUE,
        classified=bool(selected.classified_ids),
    )
    remaining = (
        (missing & offline.fields.allowed) - {"content_rating"} - {p.key for p in record.proposals}
    )
    if (
        not any(can_supply_issue_field(source, field) for field in remaining)
        or record.identity_conflict
    ):
        return OnlineGapResult(offline)

    label = SOURCE_LABELS[source]
    namespace = source.identity_namespace
    ids = {ref.namespace: ref.external_id for ref in issue.identities}
    parent = selected.state.series
    parents = {ref.namespace: ref.external_id for ref in parent.identities}
    if namespace not in ids or namespace not in parents:
        review = _missing_link_review(issue, parent, {namespace})
        return OnlineGapResult(
            offline,
            f"{label}: needs verified issue and series links.",
            match_review=review,
            outcome=Decision.CONFLICT
            if review and review.kind == "check_match"
            else Decision.UNLINKED,
        )
    eligible = {p.source: p for p in cached_policies(selected.state.policies)}
    changed = f"{label} settings changed. Select the provider again."
    if source not in eligible or eligible[source].revision != revision:
        return OnlineGapResult(offline, changed, outcome=Decision.UNAVAILABLE)

    cache = source_read_cache(session)
    unavailable = f"{label}: could not retain the result for offline review. Try again."
    if cache is None:
        return OnlineGapResult(offline, unavailable, outcome=Decision.UNAVAILABLE)
    identifier = ids[namespace]
    hit = await cache.peek_issue(source, eligible[source].cache_revision, identifier)
    if hit and not is_gcd_unnumbered(hit[1]):
        return OnlineGapResult(offline)

    gcd_enabled = source == MetadataSource.GCD_API_V2
    runtime = await load_source_runtime(
        session,
        gcd_api_enabled=gcd_enabled,
        sources=frozenset({source, MetadataSource.GCD_LOCAL})
        if gcd_enabled
        else frozenset({source}),
    )
    await session.rollback()
    reader = MetadataSourceRegistry(runtime, read_cache=cache, gcd_api_enabled=gcd_enabled)
    if source not in reader.runtime or reader.runtime[source].policy.revision != revision:
        return OnlineGapResult(offline, changed, outcome=Decision.UNAVAILABLE)
    result = await reader.issue(source, identifier)
    if result.data and (
        result.data.series_external_id != parents[namespace]
        or (is_gcd_unnumbered(result.data) and (selected.total != 1 or issue.gcd_edition))
    ):
        return OnlineGapResult(
            offline,
            f"{label}: review the provider issue and series links.",
            match_review=MatchReview("check_match"),
            outcome=Decision.CONFLICT,
        )
    if result.data and is_gcd_unnumbered(result.data):
        try:
            await verify_standalone_issue(
                reader,
                result.data,
                issue.values.issue_number_text,
                parent.values.year_start,
                store_date=issue.values.store_date,
                witnesses=issue.witnesses,
            )
        except MissingEditionEvidenceError as exc:
            result = result.model_copy(
                update={
                    "status": exc.status,
                    "data": None,
                    "retry_after_seconds": exc.retry_after_seconds,
                }
            )
        except ValueError:
            return OnlineGapResult(
                offline,
                f"{label}: review the edition.",
                match_review=MatchReview("check_match"),
                outcome=Decision.CONFLICT,
            )
    if result.status != SourceStatus.OK or result.data is None:
        reason = source_access_detail(
            SourceOutcome(
                source=source, status=result.status, retry_after_seconds=result.retry_after_seconds
            )
        )
        due = None
        if result.status in (
            SourceStatus.RATE_LIMITED,
            SourceStatus.TIMEOUT,
            SourceStatus.UNAVAILABLE,
        ):
            delay = max(0, min(result.retry_after_seconds or 0, 7 * 86400))
            due = datetime.now(UTC) + timedelta(seconds=delay)
        return OnlineGapResult(
            offline,
            f"{label}: {reason or 'no matching issue'}.",
            due,
            MatchReview("unmatched") if result.status == SourceStatus.NOT_FOUND else None,
            source_decision(result.status)
            if result.status != SourceStatus.OK
            else Decision.NEEDS_RETRIEVAL,
        )
    if not await cache.peek_issue(source, eligible[source].cache_revision, identifier):
        return OnlineGapResult(offline, unavailable, outcome=Decision.UNAVAILABLE)
    refreshed = await preview_series_enrichment(
        session,
        parent.local_id,
        target=selected.target,
        owned_only=selected.owned_only,
        fields=offline.fields,
        catalog=offline.catalog,
    )
    return OnlineGapResult(refreshed)


async def _fill_series(
    session: AsyncSession, series: Series, snapshot: MetadataSnapshot, fields: set[str]
) -> None:
    values = snapshot.values
    if "publisher" in fields:
        if series.publisher_id is not None or not values.publisher:
            raise ValueError("Publisher is no longer missing.")
        series.publisher_id = await MetadataService._ensure_publisher(session, values.publisher)
    if "sort_title" in fields and values.sort_title:
        series.sort_title = values.sort_title
    if "description" in fields:
        series.description = values.description
    if "year_start" in fields:
        series.year_start = values.year_start
    if "year_end" in fields:
        series.year_end = values.year_end
    if "volume" in fields:
        series.volume = values.volume
    if "language" in fields:
        series.language = values.language
    series.updated_at = datetime.now(UTC)


def _fill_issue(issue: Issue, snapshot: MetadataSnapshot, fields: set[str]) -> None:
    values = snapshot.values
    if "title" in fields:
        issue.title = values.title
    if "description" in fields:
        issue.description = values.description
    if "cover_date" in fields:
        issue.release_date = values.cover_date
    if "store_date" in fields:
        issue.store_date = values.store_date
    if "page_count" in fields:
        if not isinstance(values.page_count, int):
            raise ValueError("Only exact catalog counts can be filled.")
        issue.page_count = values.page_count
    if "content_rating" in fields:
        if issue.age_classification is not None or not values.content_rating:
            raise ValueError("Rating is no longer missing.")
        issue.content_rating = values.content_rating.label
        issue.age_classification = values.content_rating.normalized
    issue.updated_at = datetime.now(UTC)


async def apply_series_enrichment(
    session: AsyncSession,
    series_id: int,
    page: int,
    user_id: int,
    token: str,
    *,
    owned_only: bool = False,
    fields: EnrichmentFields = ALL_FIELDS,
    catalog: EnrichmentCatalog = EnrichmentCatalog.ALL,
) -> EnrichmentPreview:
    """Rebuild a confirmed page, then fill it atomically in the caller's transaction."""
    try:
        proof = _signer(owned_only, fields, catalog).loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Preview has expired or is invalid.") from exc
    if proof[:3] != [user_id, series_id, page]:
        raise ValueError("Preview belongs to a different selection.")
    preview = await preview_series_enrichment(
        session, series_id, page, owned_only=owned_only, fields=fields, catalog=catalog
    )
    if not preview.proposal_count or preview.fingerprint() != proof[3]:
        raise ValueError("The reviewed suggestions changed.")
    await save_reviewed_enrichment(session, preview)
    return preview


async def save_reviewed_enrichment(
    session: AsyncSession, preview: EnrichmentPreview, *, publisher_id: int | None = None
) -> None:
    """Persist a freshly rebuilt, verified result with its caller's checkpoint."""
    series_id = preview.selection.state.series.local_id
    async with metadata_write_scope(session):
        # Lock in refresh order. Never hold a library lock across the catalog lookups.
        await session.execute(
            select(MetadataSourceConfig.id)
            .order_by(MetadataSourceConfig.source)
            .with_for_update(read=True)
        )
        series = await session.scalar(
            select(Series)
            .where(Series.id == series_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if series is None or (publisher_id is not None and series.publisher_id != publisher_id):
            raise ValueError("The series is no longer in scope.")
        issues = {
            issue.id: issue
            for issue in await session.scalars(
                select(Issue)
                .where(Issue.series_id == series_id, Issue.id.in_(preview.selection.issue_ids))
                .order_by(Issue.id)
                .with_for_update()
            )
        }
        if (
            await _selection(
                session,
                series_id,
                preview.selection.page,
                preview.selection.target,
                owned_only=preview.selection.owned_only,
                fields=preview.fields,
            )
            != preview.selection
        ):
            raise ValueError("The library changed during the catalog check.")

        await _save_records(session, series, issues, preview.records, mode=preview.fields.mode)


async def _save_records(
    session: AsyncSession,
    series: Series,
    issues: dict[int, Issue],
    records: tuple[RecordPreview, ...],
    *,
    mode: RefreshMode | None = None,
) -> None:
    writes = []
    credits = {}
    for record in records:
        write = record.write
        if not write:
            continue
        fields = {p.key for p in record.proposals}
        if write.snapshot.entity_kind == MetadataEntityKind.SERIES:
            if mode:
                await library_refresh.apply_series(session, series, write.snapshot.values, fields)
            else:
                await _fill_series(session, series, write.snapshot, fields)
        else:
            for profile in record.cast_profiles:
                await index_issue_cast(session, write.local_id, profile)
            if record.unnumbered:
                reader = MetadataSourceRegistry(
                    await load_source_runtime(
                        session, gcd_api_enabled=False, sources=EnrichmentCatalog.GCD.sources
                    )
                )
                await recheck_standalone_issue(
                    session, reader, series.id, write.local_id, record.unnumbered
                )
            if mode:
                library_refresh.apply_issue(issues[write.local_id], write.snapshot.values, fields)
            else:
                _fill_issue(issues[write.local_id], write.snapshot, fields)
            if "credits" in fields:
                credits[write.local_id] = write.snapshot.values.credits
        writes.append(write)
    await write_issue_credits(session, credits)
    await save_metadata_baselines(session, writes, workflow="refresh" if mode else "enrich")
    await session.flush()


def _linked_record(
    state: SeriesRefreshState,
    record: RefreshEntityState,
    candidate: ProviderSeriesRead | ProviderIssueRead,
    *,
    classified: bool = False,
) -> RecordPreview | None:
    issue = isinstance(candidate, ProviderIssueRead)
    missing = _missing_fields(record, _ISSUE if issue else _SERIES, classified=classified)
    # Linking is not consent to the broader cached comparison scope.
    if not issue:
        missing = missing.difference(SUPPLEMENTAL_SERIES_FIELDS, {"keywords"})
    elif candidate.source != MetadataSource.GCD_LOCAL:
        missing = missing.difference({"content_rating"})
    if not missing:
        return None
    try:
        if isinstance(candidate, ProviderIssueRead) and (
            normalize_issue_number_text(candidate.issue_number_text)
            != record.values.issue_number_text
        ):
            return None
        snapshot = assemble_metadata(
            MetadataEntityKind.ISSUE if issue else MetadataEntityKind.SERIES,
            record.identities,
            [candidate],
            state.policies,
            now=datetime.now(UTC),
            current=record.values,
            previous=record.baseline,
            overrides=record.overrides,
            parent_identities=state.series.identities if issue else (),
            fields=missing,
        )
    except ValueError:
        # Disputed metadata is not grounds to undo an independently verified identity.
        return None
    proposals = _proposals(snapshot, missing, frozenset({candidate.source}))
    if not proposals:
        return None
    return RecordPreview(
        candidate.external_id,
        tuple(proposals),
        write=_fill_snapshot(record, snapshot, proposals, classified=classified),
        outcome=Decision.PROPOSED,
    )


async def fill_linked_metadata(
    session: AsyncSession,
    series_id: int,
    profile: ProviderSeriesRead | None,
    matches: dict[int, ProviderIssueRead],
) -> int:
    """Use only confirmed records in the caller's locked transaction; never fetch more."""
    from pullbox.services.issue_reference_pages import remember_metron_pages

    series = await session.get(Series, series_id, populate_existing=True)
    if series is None:
        return 0
    filled = 0
    await remember_metron_pages(session, matches.items())
    # Leave one slot for the parent in the first 200-entity baseline write.
    batches = batched(matches, 199) if matches else [()]
    for index, ids in enumerate(batches):
        state = await read_series_refresh_state(
            session, series_id, issue_ids=ids or None, include_issues=bool(ids)
        )
        issues = (
            {
                item.id: item
                for item in await session.scalars(
                    select(Issue).where(Issue.series_id == series_id, Issue.id.in_(ids))
                )
            }
            if ids
            else {}
        )
        records = []
        if (
            index == 0
            and profile is not None
            and (parent := _linked_record(state, state.series, profile))
        ):
            records.append(parent)
        for member in state.issues:
            detail = matches[member.local_id]
            if (
                issue_credits(detail)
                and matches_identity(state.series, member, detail.source, detail)
                and normalize_issue_number_text(detail.issue_number_text)
                == member.values.issue_number_text
            ):
                # Index the confirmed provider's credits even if every library field is full.
                await index_issue_cast(session, member.local_id, detail)
            result = _linked_record(
                state,
                member,
                matches[member.local_id],
                classified=issues[member.local_id].age_classification is not None,
            )
            if result:
                records.append(result)
        if records:
            await _save_records(session, series, issues, tuple(records))
            filled += sum(len(record.proposals) for record in records)
    return filled
