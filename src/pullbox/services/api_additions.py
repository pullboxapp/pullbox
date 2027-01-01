"""Rebuild reviewed provider additions from trusted catalogs, not client projections."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from itsdangerous import URLSafeTimedSerializer
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import PullboxError
from pullbox.core.library_policy import (
    load_effective_library_ingest_policy,
    load_search_on_add_default,
    serialize_library_ingest_policy,
)
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.models.library import LibraryRoot
from pullbox.providers.metadata.locg import CatalogSelection, LocgDiscovery
from pullbox.schemas.api_additions import (
    AddIssue,
    AddKind,
    AddReview,
    ArcChoice,
    Destination,
    LocgChoice,
    LocgResults,
    LocgSearch,
    SeriesChoice,
)
from pullbox.schemas.api_provider_links import LocgMatchCard
from pullbox.schemas.metadata_arc_catalog import ArcCatalogAdd
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services.api_provider_links import read_decision
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.library_root_management import available_add_series_roots
from pullbox.services.locg_addresses import publication_page, series_page
from pullbox.services.locg_links import edition_result, series_result
from pullbox.services.locg_series_add import plan_locg_add
from pullbox.services.metadata_arc_catalog import fetch_source_arc_catalog
from pullbox.services.metadata_arc_commands import describe_arc_catalog
from pullbox.services.metadata_catalog_review import approve_catalog_review, catalog_review
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_series_adoption import SourceSeriesBundle, fetch_source_series_bundle
from pullbox.services.story_arc_catalog_identity import catalog_owners
from pullbox.services.story_arc_catalog_types import StoryArcCatalogPreview
from pullbox.services.story_arc_file_defaults import load_story_arc_file_defaults
from pullbox.services.story_arc_placement_integration import (
    validate_story_arc_placement_policy_input,
)

type Selection = SeriesChoice | ArcChoice | LocgChoice


class Ticket(BaseModel):
    selection: dict[str, Any]
    destination: str
    catalog: str
    revision: int | None
    exclusions: bool

    def choice(self, kind: AddKind) -> Selection:
        if kind == "story-arcs":
            return ArcChoice.model_validate(self.selection)
        if self.selection["source"] == "locg":
            return LocgChoice.model_validate(self.selection)
        return SeriesChoice.model_validate(self.selection)


def _signer(key: ApiPrincipal, kind: AddKind) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        get_application_secret(), salt=f"api-v2-add:{key.user_id}:{key.key_id}:{kind}"
    )


def decision(key: ApiPrincipal, kind: AddKind, confirmation: str) -> Ticket:
    return read_decision(_signer(key, kind), confirmation, Ticket)


def _digest(*values: object) -> str:
    encoded = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


async def destinations(db: AsyncSession) -> list[Destination]:
    return [
        Destination(id=r["id"], name=r["name"], default=r["is_default_managed_destination"])
        for r in await available_add_series_roots(db, require_default=False)
    ]


async def destination(
    db: AsyncSession, choice: Selection, expected: str | None = None
) -> tuple[Destination, str]:
    root = await db.get(LibraryRoot, choice.library_root_id, populate_existing=True)
    selected = next((r for r in await destinations(db) if r.id == choice.library_root_id), None)
    if not root or not selected or (choice.search and not await load_search_on_add_default(db)):
        raise ValueError("Destination or search policy not available")
    policy = await load_effective_library_ingest_policy(db, root)
    revision = _digest(root.id, root.path, root.name, serialize_library_ingest_policy(policy))
    if expected and expected != revision:
        raise ValueError("Destination changed")
    return selected, revision


async def require_new_catalog(db: AsyncSession, choice: SeriesChoice | ArcChoice) -> None:
    # Avoid a repeat provider lookup on retries. The writer also checks for racing owners.
    kind = (
        MetadataEntityKind.SERIES
        if isinstance(choice, SeriesChoice)
        else MetadataEntityKind.STORY_ARC
    )
    if await catalog_owners(db, kind, [choice.external_id], choice.source):
        raise PullboxError("This provider record is already in the library.", "ALREADY_ADDED", 409)


@dataclass(frozen=True)
class ArcPlan:
    catalog: StoryArcCatalogPreview
    command: ArcCatalogAdd


@dataclass(frozen=True)
class LocgPlan:
    selection: CatalogSelection
    token: str


@dataclass(frozen=True)
class Plan:
    review: AddReview
    data: SourceSeriesBundle | ArcPlan | LocgPlan


def _issue(
    row: ProviderIssueRead, series_title: str, *, excluded: bool = False, skipped: bool = False
) -> AddIssue:
    return AddIssue(
        external_id=row.external_id,
        series_external_id=row.series_external_id,
        series_title=series_title,
        number=row.issue_number_text,
        title=row.title,
        excluded=excluded,
        skipped=skipped,
    )


async def plan_source(
    db: AsyncSession,
    registry: MetadataSourceRegistry,
    key: ApiPrincipal,
    choice: SeriesChoice | ArcChoice,
    root: Destination,
    stamp: str,
    previous: Ticket | None = None,
) -> Plan:
    source = choice.source
    runtime = registry.runtime.get(source)
    if not runtime or (previous and previous.revision != runtime.policy.revision):
        raise ValueError("Source changed")
    revision = runtime.policy.revision
    if isinstance(choice, SeriesChoice):
        bundle = await fetch_source_series_bundle(
            registry, source, choice.external_id, source_revision=revision, for_add=True
        )
        exclusions = catalog_review(bundle)
        if exclusions and not exclusions.supported_count:
            raise ValueError("No supported issues")
        excluded = {x.external_id for x in exclusions.excluded} if exclusions else set()
        # Ignore the fetch timestamp, but bind every issue and field in the reviewed catalog.
        profile = bundle.series
        digest = _digest(
            profile.model_dump(mode="json"),
            [row.model_dump(mode="json") for row in bundle.issues],
            bundle.catalog_total,
        )
        ticket = Ticket(
            selection=choice.model_dump(mode="json"),
            destination=stamp,
            catalog=digest,
            revision=revision,
            exclusions=bool(excluded),
        )
        if previous and ticket != previous:
            raise ValueError("Series changed")
        review = AddReview(
            source=source,
            external_id=choice.external_id,
            title=profile.title,
            publisher=profile.publisher,
            year=profile.year_start,
            issues=[
                _issue(i, profile.title, excluded=i.external_id in excluded) for i in bundle.issues
            ],
            destination=root,
            search=choice.search,
            requires_file_write=choice.create_folder,
            create_series_json=choice.create_series_json,
            confirmation=_signer(key, "series").dumps(ticket.model_dump()),
        )
        if previous and exclusions:
            bundle = approve_catalog_review(bundle, exclusions.token)
        return Plan(review, bundle)

    catalog = await fetch_source_arc_catalog(
        registry, source, choice.external_id, source_revision=revision
    )
    described = await describe_arc_catalog(db, catalog)
    defaults = await load_story_arc_file_defaults(db)
    placement = None
    if choice.place_files:
        if not defaults.enabled:
            raise ValueError("No placement enabled")
        policy = await validate_story_arc_placement_policy_input(
            db, defaults.proposal(), revision=1
        )
        placement = next(
            (r for r in await destinations(db) if r.id == policy.target_library_root_id), None
        )
        if not placement:
            raise ValueError("Placement destination unavailable")
    parents = {s.external_id: s.title for s in described.series}
    by_id = {row.external_id: row for row in described.issues}
    order = choice.ordered_issue_ids or list(by_id)
    skip = set(choice.skipped_issue_ids)
    if (
        len(order) != len(described.issues)
        or len(set(order)) != len(order)
        or set(order) != set(by_id)
        or not skip.issubset(by_id)
        or len(skip) != len(choice.skipped_issue_ids)
    ):
        raise ValueError("Review all members exactly once")
    command = ArcCatalogAdd(
        source=source,
        external_id=choice.external_id,
        source_revision=revision,
        fingerprint=catalog.fingerprint,
        file_defaults_fingerprint=defaults.fingerprint,
        ordered_issue_ids=order,
        skipped_issue_ids=choice.skipped_issue_ids,
        library_root_id=root.id,
        monitored=choice.search,
    )
    ticket = Ticket(
        selection=choice.model_dump(mode="json"),
        destination=stamp,
        catalog=_digest(command.model_dump(mode="json")),
        revision=revision,
        exclusions=False,
    )
    if previous and ticket != previous:
        raise ValueError("Arc changed")
    review = AddReview(
        source=source,
        external_id=choice.external_id,
        title=described.arc.title,
        publisher=described.arc.publisher,
        issues=[
            _issue(by_id[i], parents[by_id[i].series_external_id], skipped=i in skip) for i in order
        ],
        destination=root,
        placement_destination=placement,
        search=choice.search,
        requires_file_write=choice.place_files,
        file_policy=defaults.summary_label if choice.place_files else "No separate folder",
        synchronize=choice.place_files and defaults.synchronize,
        order_basis="custom" if choice.ordered_issue_ids else described.order_basis,
        confirmation=_signer(key, "story-arcs").dumps(ticket.model_dump()),
    )
    return Plan(review, ArcPlan(catalog, command))


async def discover_locg(reader: LocgDiscovery, body: LocgSearch) -> LocgResults:
    selected = int(body.selected) if body.selected else None
    found = (
        await reader.more_series(body.query, body.more_ticket)
        if body.more_ticket
        else await reader.search(body.query, selected=selected)
    )
    cards = []
    for group in found.groups:
        hit = group.series
        if selected and selected != hit.id:
            continue
        cards.append(
            LocgMatchCard.model_validate(
                {
                    **series_result(hit),
                    "page_url": series_page(hit),
                    "browse_editions": not group.publications and not group.failed,
                }
            )
        )
        for row, _ in group.editions:
            cards.append(
                LocgMatchCard.model_validate(
                    {
                        **edition_result(hit, row),
                        "page_url": publication_page(str(row.id), row.slug),
                    }
                )
            )
    end = body.offset + body.limit
    return LocgResults(
        results=cards[body.offset : end],
        next_offset=end if end < len(cards) else None,
        more_ticket=found.more_ticket
        if found.more_ticket and not selected and end >= len(cards)
        else None,
        notice=found.notice,
    )


async def plan_locg(
    db: AsyncSession,
    reader: LocgDiscovery,
    key: ApiPrincipal,
    choice: LocgChoice,
    root: Destination,
    stamp: str,
    previous: Ticket | None = None,
) -> Plan:
    parent = int(choice.edition_parent_id or choice.external_id)
    publication = int(choice.external_id) if choice.edition_parent_id else None
    # A pending page is never an approval. Confirmation itself uses only the reviewed selection.
    if not publication and previous is None:
        # Cached pages do not raise CatalogPendingError. Walk them until the next
        # live step or the verified end; the reader owns offsets and rate limits.
        page = await reader.catalog(choice.query, parent, 1, stepwise=True)
        while page.has_next:
            page = await reader.catalog(choice.query, parent, page.page + 1, stepwise=True)
    selection = reader.selection(choice.query, parent, publication)
    add = await plan_locg_add(db, selection, key.user_id, root_id=root.id, monitored=choice.search)
    ticket = Ticket(
        selection=choice.model_dump(mode="json"),
        destination=stamp,
        catalog=add.token,
        revision=None,
        exclusions=False,
    )
    if previous and ticket != previous:
        raise ValueError("LOCG selection changed")
    review = AddReview(
        source="locg",
        external_id=choice.external_id,
        title=selection.title,
        publisher=selection.series.publisher,
        year=selection.year,
        issues=[
            AddIssue(
                external_id=str(i.id),
                number=i.text,
                series_external_id=str(parent),
                series_title=selection.series.title,
            )
            for i in selection.issues
        ],
        destination=root,
        search=choice.search,
        requires_file_write=choice.create_folder,
        create_series_json=choice.create_series_json,
        confirmation=_signer(key, "series").dumps(ticket.model_dump()),
    )
    return Plan(review, LocgPlan(selection, add.token))
