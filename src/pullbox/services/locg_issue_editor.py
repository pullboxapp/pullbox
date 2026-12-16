"""On-demand LOCG comparisons for an already verified pair of links."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_community_rating import shared_score
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueProviderObservation
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    CatalogProgress,
    IssueDetails,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    SeriesHit,
    StaleCatalogCursorError,
)
from pullbox.schemas.metadata_sources import LocgComparisonSource, SourceStatus
from pullbox.services import editor_observations as observations
from pullbox.services.issue_metadata_editor import custom_issue_value, display_editor_value
from pullbox.services.locg_addresses import linked_address, remember_addresses
from pullbox.services.locg_cache import DETAIL_TTL, release_address
from pullbox.services.metadata_editor_origins import locg_links, sign_comparison
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState


def locg_choices(detail: IssueDetails) -> dict[str, str]:
    """Validate each choice independently. A bare dollar sign is not a currency code."""
    values = {}
    for field, value in {
        "description": detail.description,
        "store_date": detail.release_date,
        "page_count": detail.page_count,
        "foc_date": detail.foc_date,
        "edition_format": detail.edition_format,
        "cover_type": detail.cover_type,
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


def _release_choices(item: dict[str, Any]) -> dict[str, str]:
    # Display titles include issue numbers and variant names, not story titles.
    fields: dict[str, str] = {}
    day = item.get("store_date")
    if isinstance(day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        fields["store_date"] = day
    amount, currency = str(item.get("price")), item.get("currency")
    if (
        isinstance(currency, str)
        and re.fullmatch("[A-Z]{3}", currency)
        and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", amount)
    ):
        fields["prices"] = f"{amount} {currency}"
    score = shared_score(str(item.get("community_rating")))
    if score and score != "0":
        fields["community_rating"] = score
    choices = {}
    for field, raw in fields.items():
        try:
            choices[field] = display_editor_value(custom_issue_value(field, raw))
        except ValueError:
            continue
    return choices


class _Facts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_id: str
    parent_id: str
    number: str
    detail: IssueDetails


type _Observation = tuple[datetime, IssueDetails]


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

    @property
    def parent_id(self) -> str:
        return str(self.parent.id)

    async def _release(self, state: SeriesRefreshState) -> tuple[datetime, dict[str, str]] | None:
        store = self.reader.store
        if not store:
            return None
        found = None
        for checked, item in await store.release_items(self.external_id):
            # A variant can point to the base issue's address, but its metadata
            # belongs to a different edition. Check the raw title as well as the ID.
            hit = release_address(item, self.parent, self.number, self.external_id)
            if (
                not hit
                or item.get("is_variant")
                or item.get("variant_of")
                or item.get("variant_parent_issue_id")
                or item.get("variant_id")
                or not isinstance(item.get("title"), str)
                or len(item["title"]) > 512
                or not hit.model_copy(update={"title": item["title"]}).matches_issue(self.number)
                or (self.linked and hit.slug != self.linked.slug)
            ):
                return None
            for entity, raw, kind in (
                (state.series, item["series"], "series"),
                (state.issues[0], item, "issue"),
            ):
                for ref in entity.identities:
                    other = raw.get(f"{ref.namespace.value}_{kind}_id")
                    if other is not None and str(other) != ref.external_id:
                        return None
            values = _release_choices(item)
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
        if (
            not self.stale
            and (cached := self.reader.cached_editor_issue(*args))
            and (not last or cached[0] > last[0])
        ):
            last = cached
        store = self.reader.store
        if store and not last and not self.stale:
            last = await store.detail(self.parent.id, self.number, self.external_id, self.binding)
        release = await self._release(state)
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
        if (
            remote
            and last
            and not cursor
            and not force
            and timedelta(0) <= now - last[0] < DETAIL_TTL
        ):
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
                    linked=self.linked,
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
            except LocgDeniedError as exc:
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
            return row
        if row.status == SourceStatus.NOT_QUERIED:
            row.status = SourceStatus.OK
        elif last:
            row.notice = f"{row.notice} Showing the last successful comparison."
        if last:
            row.checked_at, detail = last
            row.values = locg_choices(detail)
        if release:
            checked, values = release
            # Never attach a release currency to a different issue-page amount.
            if last and last[1].price and "prices" in values:
                amount = values["prices"].split()[0]
                price = last[1].price
                if not re.fullmatch(r"\$[0-9]{1,5}(?:\.[0-9]{2})?", price) or Decimal(
                    price[1:]
                ) != Decimal(amount):
                    del values["prices"]
            for field, value in values.items():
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
        if last and row.status == SourceStatus.OK and last[1].price and "prices" not in row.values:
            row.notice = (
                (row.notice or "") + f" Cover price {last[1].price} has no currency code."
                " Confirm before entering it."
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

    async def remember(self, session: AsyncSession) -> None:
        if not self.fresh:
            return
        if self.checked_slug and not self.linked:
            await remember_addresses(
                session, [(self.local_id, int(self.external_id), self.checked_slug)]
            )
        checked, detail = self.fresh
        facts = _Facts(
            issue_id=self.external_id, parent_id=self.parent_id, number=self.number, detail=detail
        )
        await observations.store(
            session,
            IssueProviderObservation,
            self.binding,
            "locg",
            facts.model_dump(mode="json", exclude_none=True),
            checked,
        )


async def prepare(
    session: AsyncSession,
    reader: LocgDiscovery | None,
    state: SeriesRefreshState,
    bindings: observations.Bindings,
) -> LocgEditor | None:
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
    editor = LocgEditor(
        reader,
        binding,
        parent,
        external_id,
        number,
        member.local_id,
        linked=linked_address(url, parent, number, external_id),
    )
    if record:
        editor.stale = True
        try:
            facts = _Facts.model_validate(record.values_json)
        except ValueError:
            return editor
        if (record.identity_revision, record.parent_id, record.parent_revision) == (
            binding.revision,
            binding.parent_id,
            binding.parent_revision,
        ) and (facts.issue_id, facts.parent_id, facts.number) == (external_id, parent_id, number):
            editor.last = record.checked_at, facts.detail
            editor.stale = False
    return editor
