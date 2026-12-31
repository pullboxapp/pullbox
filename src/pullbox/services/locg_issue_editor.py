"""On-demand LOCG comparisons for an already verified pair of links."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.countries import country_code
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.publication import normalize, publication_choices
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesExternalIdentity,
)
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    CatalogProgress,
    EditionDetail,
    IssueDetails,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    LocgProxyError,
    Publication,
    SeriesHit,
    StaleCatalogCursorError,
)
from pullbox.schemas.metadata_issue_prices import parse_cover_prices
from pullbox.schemas.metadata_sources import (
    LocgComparisonSource,
    LocgPriceConfirmation,
    LocgPriceOption,
    SourceStatus,
)
from pullbox.services import editor_observations as observations
from pullbox.services.creator_registry import index_credits
from pullbox.services.issue_metadata_editor import (
    custom_issue_value,
    display_editor_value,
    structured_rows,
)
from pullbox.services.locg_addresses import (
    linked_address,
    remember_addresses,
    remember_series_address,
)
from pullbox.services.locg_cache import DETAIL_TTL
from pullbox.services.locg_editions import Edition
from pullbox.services.locg_releases import base_release, release_choices
from pullbox.services.metadata_cover_listings import save_cover_listings
from pullbox.services.metadata_edition_refresh import EditionOffer, confirmed_edition_codes
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_editor_origins import choice_proof, locg_links, sign_comparison
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.services.metadata_story_titles import single_story_title
from pullbox.services.publication_classification import record_locg_issue
from pullbox.services.variant_facts import record_primary

_DOLLAR_PRICE = re.compile(r"\$[0-9]{1,5}(?:\.[0-9]{2})?")
_DOLLAR_CURRENCIES = ("USD", "CAD", "AUD", "NZD")


def compatible_release_values(price: str | None, values: dict[str, str]) -> dict[str, str]:
    """Never borrow an incompatible currency or amount from What's New."""
    if price and "prices" in values:
        (release,) = parse_cover_prices(values["prices"])
        if (
            not _DOLLAR_PRICE.fullmatch(price)
            or release.currency not in _DOLLAR_CURRENCIES
            or Decimal(price[1:]) != Decimal(release.amount)
        ):
            return {k: v for k, v in values.items() if k != "prices"}
    return values


def verified_dollar_price(
    state: SeriesRefreshState, detail: IssueDetails, checked: datetime
) -> str | None:
    """Only the verified US printing can supply the missing currency on a dollar price."""
    if not detail.price or not _DOLLAR_PRICE.fullmatch(detail.price):
        return None
    if country_code(state.series.values.country) != "US":
        return None
    member = state.issues[0]
    if member.gcd_edition or any(
        p.currency not in (None, "USD") or p.country not in (None, "US")
        for p in member.values.prices or ()
    ):
        return None
    fields: dict[str, object] = {
        "upc": detail.upc,
        "isbn": detail.isbn,
        "edition_format": detail.edition_format,
    }
    offer = EditionOffer("locg", fields, checked, detail.alternate_covers)
    if not offer.confirmed_for(member.values, confirmed_edition_codes(member.values, [offer])):
        return None
    return parse_cover_prices(f"{detail.price[1:]} USD")[0].label()


def locg_choices(detail: IssueDetails) -> dict[str, str]:
    """Validate each choice independently. A bare dollar sign is not a currency code."""
    values = publication_choices(
        issue=True,
        label=detail.edition_format,
        binding=detail.edition_format,
        construction=detail.cover_type,
    )
    if detail.credits:
        values["credits"] = display_editor_value(detail.credits)
    if detail.characters:
        values["characters"] = display_editor_value(detail.characters)
    if detail.story_titles:
        values["story_titles"] = display_editor_value(detail.story_titles)
    if detail.universes:
        values["universes"] = display_editor_value(detail.universes)
    for field, value in {
        "title": single_story_title(detail.contents),
        "description": detail.description,
        "store_date": detail.release_date,
        "page_count": detail.page_count,
        "foc_date": detail.foc_date,
        "edition_format": detail.edition_format,
        "cover_type": None
        if normalize(construction=detail.cover_type).construction
        else detail.cover_type,
        "distributor_sku": detail.distributor_sku,
        "upc": detail.upc,
        "isbn": detail.isbn,
    }.items():
        if value:
            try:
                text = display_editor_value(custom_issue_value(field, str(value)))
            except ValueError:
                continue
            if text:
                values[field] = text
    return values


def edition_offer(detail: IssueDetails, choices: dict[str, str], checked: datetime) -> EditionOffer:
    fields = {k: custom_issue_value(k, choices[k]) for k in EDITION_FIELDS & choices.keys()}
    # An unfamiliar cover may rule out a printing without being an editable choice.
    unknown = None
    if "cover_type" not in fields and not normalize(construction=detail.cover_type).construction:
        unknown = detail.cover_type
    return EditionOffer(
        "locg", fields, checked, detail.alternate_covers, unrecognized_cover=unknown
    )


class _Facts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_id: str
    parent_id: str
    number: str
    detail: IssueDetails


type _Observation = tuple[datetime, IssueDetails]


def verified_observation(
    record: IssueProviderObservation,
    binding: observations.Binding,
    external_id: str,
    parent_id: str,
    number: str,
) -> _Observation | None:
    """A saved comparison is only evidence for the exact current issue and parent."""
    if record.source != "locg" or (
        record.identity_id,
        record.identity_revision,
        record.parent_id,
        record.parent_revision,
    ) != (binding.id, binding.revision, binding.parent_id, binding.parent_revision):
        return None
    try:
        facts = _Facts.model_validate(record.values_json)
    except ValueError:
        return None
    if (facts.issue_id, facts.parent_id, facts.number) != (external_id, parent_id, number):
        return None
    return record.checked_at, facts.detail


@dataclass
class LocgEditor:
    reader: LocgDiscovery
    binding: observations.Binding
    parent: SeriesHit
    external_id: str
    number: str
    local_id: int
    linked: Publication | None = None
    checked_slug: str | None = None
    stale: bool = False
    last: _Observation | None = None
    fresh: _Observation | None = None
    edition: Edition | None = None
    located: Publication | None = None

    async def address(self) -> Publication | None:
        if not self.edition or self.linked:
            return self.linked
        if not self.located:
            self.located = await self.reader.recover_edition(self.parent.id, self.external_id)
        return self.edition.address(self.located, self.number)

    def same_address(self, current: "LocgEditor") -> bool:
        if self.edition and self.located:
            return current.edition == self.edition and current.linked in (
                None,
                self.edition.address(self.located, self.number),
            )
        return current.linked == self.linked

    @property
    def parent_id(self) -> str:
        return str(self.parent.id)

    def is_fresh(self, checked: datetime) -> bool:
        now = self.reader.store.now() if self.reader.store else datetime.now(UTC)
        return timedelta(0) <= now - checked < DETAIL_TTL

    def _price_options(self, state: SeriesRefreshState, price: str) -> LocgPriceConfirmation:
        # The reader only supplies the amount. Bind each explicit confirmation to both links.
        options = []
        links = locg_links(state)
        for currency in _DOLLAR_CURRENCIES:
            value = parse_cover_prices(f"{price[1:]} {currency}")[0].label()
            proof = choice_proof(
                MetadataEntityKind.ISSUE,
                self.local_id,
                "prices",
                value,
                "locg",
                self.external_id,
                self.parent_id,
                series_links=links,
            )
            options.append(LocgPriceOption(value=value, proof=proof))
        return LocgPriceConfirmation(display=price, choices=tuple(options))

    async def verified_release(
        self, state: SeriesRefreshState
    ) -> tuple[datetime, dict[str, str]] | None:
        store = self.reader.store
        if not store or self.edition or isinstance(self.linked, EditionDetail):
            return None
        found = None
        for checked, item in await store.release_items(self.external_id):
            hit = base_release(item, self.parent, self.number, self.external_id)
            if not hit or (self.linked and hit.slug != self.linked.slug):
                return None
            for entity, raw, kind in (
                (state.series, item["series"], "series"),
                (state.issues[0], item, "issue"),
            ):
                for ref in entity.identities:
                    other = raw.get(f"{ref.namespace.value}_{kind}_id")
                    if other is not None and str(other) != ref.external_id:
                        return None
            values = release_choices(item)
            if not values or (found and found[1] != values):
                return None
            if not found:
                found = checked, values
        return found

    async def compare(
        self,
        state: SeriesRefreshState,
        *,
        remote: bool,
        cursor: str | None = None,
        force: bool = False,
    ) -> LocgComparisonSource:
        row = LocgComparisonSource(label="LOCG", status=SourceStatus.NOT_QUERIED)
        args = self.parent, self.number, self.external_id, self.binding
        last = self.last
        publication = self.edition is not None or isinstance(self.linked, EditionDetail)
        if (
            not self.stale
            and not publication
            and (cached := self.reader.cached_editor_issue(*args))
            and (not last or cached[0] > last[0])
        ):
            last = cached
        store = self.reader.store
        if store and not self.stale:
            # Series synchronization can refresh details independently of this editor.
            # A catalog preview must not supersede a saved linked observation.
            saved = await store.detail(
                self.parent.id,
                self.number,
                self.external_id,
                self.binding,
                bound_only=publication or last is not None,
            )
            if saved and (not last or saved[0] > last[0]):
                last = saved
        release = await self.verified_release(state)
        now = store.now() if store else datetime.now(UTC)
        if store and not cursor and (not last or (release and now - last[0] >= DETAIL_TTL)):
            try:
                usage = await store.diagnostics()
                if usage.hold:
                    row.status = SourceStatus.UNAVAILABLE
                    row.notice = usage.message
            except CatalogPreviewError as exc:
                row.status = SourceStatus.UNAVAILABLE
                row.notice = str(exc)
            if row.notice or (release and not force):
                if release and remote:
                    await store.hit()
                remote = False
        if remote and last and not cursor and not force and self.is_fresh(last[0]):
            if store:
                await store.hit()
            if not self.last or last[0] > self.last[0]:
                self.fresh = last
            row.notice = "Using cached issue details."
        elif remote:
            try:
                result = await self.reader.editor_issue(
                    *args,
                    revalidate=self.stale or force or bool(last),
                    cursor=cursor,
                    linked=await self.address(),
                )
                if isinstance(result, CatalogProgress):
                    units = "entry" if result.checked == 1 else "entries"
                    row.locg_cursor = result.cursor
                    row.notice = (
                        f"Checked {result.checked} catalog {units}, including variants, "
                        f"for issue #{self.number}."
                    )
                    return row
                if not result:
                    row.status = SourceStatus.INCOMPATIBLE_RESPONSE
                    row.notice = (
                        "LOCG could not confirm this issue and edition. Check its provider link."
                    )
                    return row
                self.fresh = result.observation
                self.checked_slug = result.slug
                last = self.fresh
            except StaleCatalogCursorError:
                raise
            except LocgPausedError as exc:
                row.status = SourceStatus.RATE_LIMITED
                row.notice = str(exc)
            except (LocgDeniedError, LocgProxyError) as exc:
                row.status = SourceStatus.UNAVAILABLE
                row.notice = str(exc)
            except CatalogPreviewError as exc:
                row.status = SourceStatus.INCOMPATIBLE_RESPONSE
                row.notice = str(exc)
                return row
            except (OSError, RuntimeError, ValueError):
                row.status = SourceStatus.UNAVAILABLE
                row.notice = "LOCG issue details are unavailable. Try again later."
        if not last and not release:
            if row.status == SourceStatus.NOT_QUERIED and not row.notice:
                row.notice = "No issue details cached. Choose Fetch provider values to load them."
            return row
        if row.status == SourceStatus.NOT_QUERIED:
            row.status = SourceStatus.OK
        elif last:
            row.notice = f"{row.notice} Showing the last successful comparison."
        if last:
            row.checked_at, detail = last
            row.values = locg_choices(detail)
            if "title" in row.values:
                row.field_labels["title"] = "LOCG (story title)"
            if worlds := structured_rows(detail.universes):
                row.structured["universes"] = worlds
                row.field_labels["universes"] = "LOCG (character cards)"
        price = last[1].price if last else None
        if release:
            checked, values = release
            for field, value in compatible_release_values(price, values).items():
                if field not in row.values:
                    row.values[field] = value
                    row.field_labels[field] = "LOCG (What's New)"
            if not last:
                row.checked_at = checked
                row.notice = (
                    f"{row.notice or ''} Using cached What's New release values only.".strip()
                )
                if row.status == SourceStatus.OK:
                    row.notice += " Use Refresh LOCG for full issue details."
        if last and not release and (verified := verified_dollar_price(state, last[1], last[0])):
            row.values["prices"] = verified
        if price and "prices" not in row.values and _DOLLAR_PRICE.fullmatch(price):
            row.price_options = self._price_options(state, price)
            row.notice = (
                (row.notice or "") + f" Cover price {price} has no currency code."
                " Choose a country and currency under Cover prices."
            ).strip()
        sign_comparison(
            row,
            MetadataEntityKind.ISSUE,
            state.issues[0].local_id,
            self.external_id,
            self.parent_id,
            series_links=locg_links(state),
        )
        return row

    async def remember(self, session: AsyncSession, *, accept_publication: bool = True) -> None:
        if not self.fresh:
            return
        if self.edition and (row := self.located or self.edition.publication):
            await self.edition.retain_address(session, row)
        elif self.checked_slug and not self.linked:
            await remember_addresses(
                session, [(self.local_id, int(self.external_id), self.checked_slug)]
            )
        checked, detail = self.fresh
        if self.edition and detail.parent_slug:
            from pullbox.services.locg_edition_parents import remember_address

            await remember_address(session, self.edition, detail.parent_slug)
        facts = _Facts(
            issue_id=self.external_id, parent_id=self.parent_id, number=self.number, detail=detail
        )
        # The detail cache is bound to the publication confirmation event. Do
        # not attach observations to an unrelated series through a parent FK.
        saved = self.edition is not None or await observations.store(
            session,
            IssueProviderObservation,
            self.binding,
            "locg",
            facts.model_dump(mode="json", exclude_none=True),
            checked,
        )
        if saved:
            link = await session.get(IssueExternalIdentity, self.binding.id)
            if (
                link
                and link.issue_id == self.local_id
                and link.external_id == self.external_id
                and link.revision == self.binding.revision
            ):
                if not self.edition and detail.parent_slug and self.binding.parent_id is not None:
                    parent = await session.get(SeriesExternalIdentity, self.binding.parent_id)
                    if (
                        parent
                        and parent.revision == self.binding.parent_revision
                        and not parent.resource_url
                    ):
                        await remember_series_address(
                            session,
                            parent.series_id,
                            self.parent.model_copy(update={"slug": detail.parent_slug}),
                            missing_only=True,
                        )
                if accept_publication:
                    await record_locg_issue(
                        session,
                        link,
                        self.located
                        or self.linked
                        or (self.edition.publication if self.edition else None),
                        detail,
                    )
            await index_credits(
                session,
                self.local_id,
                "locg",
                self.external_id,
                self.parent_id,
                detail.creator_credits,
                cover_upc=detail.upc,
            )
            await save_index(
                session, self.local_id, "locg", self.external_id, self.parent_id, detail.contents
            )
            await save_cover_listings(
                session, self.local_id, "locg", self.external_id, detail.alternate_covers
            )
            await record_primary(
                session,
                self.local_id,
                "locg",
                self.external_id,
                detail.upc,
                detail.isbn,
                detail.distributor_sku,
                detail.creator_credits,
            )


async def prepare(
    session: AsyncSession,
    reader: LocgDiscovery | None,
    state: SeriesRefreshState,
    bindings: observations.Bindings,
) -> LocgEditor | None:
    if reader and (edition := state.series.edition) and len(state.issues) == 1:
        member = state.issues[0]
        row = edition.publication
        if member.local_id != edition.issue_id or len(locg_links(state)) != 2:
            return None
        try:
            number = normalize_issue_number_text(member.values.issue_number_text or "")
            address = edition.address(row, number) if row and row.slug else None
        except ValueError:
            return None
        return LocgEditor(
            reader,
            edition.binding,
            SeriesHit(id=int(edition.parent_id), title=row.title if row else "LOCG"),
            edition.external_id,
            number,
            member.local_id,
            linked=address,
            edition=edition,
        )
    binding = bindings.get(IdentityNamespace.LOCG)
    if not reader or not binding or len(locg_links(state)) != 2:
        return None
    member = state.issues[0]
    if not member.values.issue_number_text:
        return None
    parent_id, external_id = (
        next(
            ref.external_id for ref in entity.identities if ref.namespace == IdentityNamespace.LOCG
        )
        for entity in (state.series, member)
    )
    try:
        number = normalize_issue_number_text(member.values.issue_number_text)
        parent = SeriesHit(id=int(parent_id), title=state.series.values.title or "LOCG")
    except ValueError:
        return None
    saved = (
        await session.execute(
            select(IssueExternalIdentity.resource_url, IssueProviderObservation)
            .select_from(IssueExternalIdentity)
            .outerjoin(
                IssueProviderObservation,
                (IssueProviderObservation.identity_id == IssueExternalIdentity.id)
                & (IssueProviderObservation.source == "locg"),
            )
            .where(
                IssueExternalIdentity.id == binding.id,
                IssueExternalIdentity.revision == binding.revision,
                IssueExternalIdentity.external_id == external_id,
                IssueExternalIdentity.issue_id == member.local_id,
            )
        )
    ).one_or_none()
    if not saved:
        return None
    url, record = saved
    linked = linked_address(url, parent, number, external_id)
    if edition := member.edition:
        if (
            not edition.publication
            or edition.parent_id != parent_id
            or edition.external_id != external_id
        ):
            return None
        linked = edition.address(edition.publication, number)
    editor = LocgEditor(
        reader,
        binding,
        parent,
        external_id,
        number,
        member.local_id,
        linked=linked,
    )
    if record:
        editor.last = verified_observation(record, binding, external_id, parent_id, number)
        editor.stale = editor.last is None
    return editor
