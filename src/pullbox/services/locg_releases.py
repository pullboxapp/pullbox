"""Edition checks shared by LOCG issue linking and the Issue editor."""

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy import Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_community_rating import shared_score
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.providers.metadata.locg import Publication, SeriesHit
from pullbox.schemas.issue_metadata_links import IssueLinksRead
from pullbox.schemas.series_metadata_links import SeriesLinksRead
from pullbox.services.issue_metadata_editor import custom_issue_value, display_editor_value
from pullbox.services.locg_cache import release_address, release_rows
from pullbox.services.whats_new_cache_service import DEFAULT_STALE_AFTER


def base_release(
    item: dict[str, Any], parent: SeriesHit, number: str, external_id: str
) -> Publication | None:
    # A variant's URL may locate the base issue, but cannot prove its identity or values.
    hit = release_address(item, parent, number, external_id)
    title = item.get("title")
    if (
        not hit
        or str(item.get("locg_issue_id")) != external_id
        or any(
            item.get(key)
            for key in ("is_variant", "variant_of", "variant_parent_issue_id", "variant_id")
        )
        or not isinstance(title, str)
        or len(title) > 512
    ):
        return None
    actual = hit.model_copy(update={"title": title})
    return actual if actual.matches_issue(number) else None


def release_choices(item: dict[str, Any]) -> dict[str, str]:
    # Display titles include issue numbers and variant names, not story titles.
    fields: dict[str, str] = {}
    day = item.get("store_date")
    if isinstance(day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        fields["store_date"] = day
    amount, currency = str(item.get("price")), item.get("currency")
    if (
        isinstance(currency, str)
        and re.fullmatch("[A-Za-z]{3}", currency)
        and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6})?", amount)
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


class ReleaseIndex:
    """One bounded read of fresh releases, shared by manual and series-wide linking."""

    def __init__(self, parent: SeriesHit, rows: list[dict[str, Any]]):
        self.parent = parent
        self.by_number: dict[str, list[dict[str, Any]]] = {}
        self.by_id: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            self.by_id.setdefault(str(row.get("locg_issue_id")), []).append(row)
            series = row.get("series")
            nested = series.get("locg_series_id") if isinstance(series, dict) else None
            if str(parent.id) not in (str(nested), str(row.get("locg_series_id"))):
                continue
            try:
                number = normalize_issue_number_text(str(row.get("issue_number")))
            except ValueError:
                continue
            self.by_number.setdefault(number, []).append(row)

    def unparented(self, number: str, row: Publication) -> tuple[dict[str, Any], str] | None:
        """Check an incomplete weekly row against a known catalog page, never the reverse."""
        items = self.by_id.get(str(row.id), [])
        if not items or number in self.by_number or not row.slug:
            return None
        item = items[0]
        series = item.get("series")
        if (
            any(other != item for other in items[1:])
            or not isinstance(series, dict)
            or series.get("locg_series_id") is not None
            or item.get("locg_series_id") is not None
            or series.get("title") != self.parent.title
            or item.get("title") != row.title
            or str(item.get("issue_number")) != number
            or item.get("locg_url") != f"https://leagueofcomicgeeks.com/comic/{row.id}/{row.slug}"
            or any(
                item.get(key)
                for key in ("is_variant", "variant_of", "variant_parent_issue_id", "variant_id")
            )
        ):
            return None
        return item, row.slug

    def base(self, number: str) -> tuple[dict[str, Any], str] | None:
        matches = self.by_number.get(number, [])
        # Cover variants may precede the base in a release feed.
        item = next((row for row in matches if "?" not in str(row.get("locg_url"))), None)
        if item is None:
            return None
        external_id = str(item.get("locg_issue_id"))
        if any(other != item for other in self.by_id[external_id]):
            return None
        hit = base_release(item, self.parent, number, external_id)
        if not hit or not hit.slug:
            return None
        for row in matches:
            if row == item:
                continue
            # Ignore only explicit variants pointing back to this exact base address.
            variant = release_address(row, self.parent, number, external_id)
            if not variant or variant.slug != hit.slug:
                return None
        title = item["series"].get("title")
        if (
            not isinstance(title, str)
            or hit.title.partition("#")[0].strip().casefold() != title.strip().casefold()
        ):
            return None
        return item, hit.slug


async def release_series_candidate(
    db: AsyncSession, series_id: int, links: SeriesLinksRead, query: str
) -> tuple[SeriesHit, str] | None:
    """Historical weeks can suggest a parent for manual review, never link an issue."""
    title = links.current.title.strip()
    if (
        query.casefold() != title.casefold()
        or await db.scalar(select(Series.series_type).where(Series.id == series_id))
        != SeriesType.STANDARD
    ):
        return None
    issues = (
        await db.execute(
            select(Issue.issue_number_text, Issue.store_date)
            .where(Issue.series_id == series_id, Issue.store_date.is_not(None))
            .limit(10001)
        )
    ).all()
    if not issues or len(issues) > 10000:
        return None
    dates = {number: day.isoformat() for number, day in issues if day and number}
    weeks = await db.stream_scalars(
        select(WhatsNewReleaseCache.payload)
        .where(cast(WhatsNewReleaseCache.payload, Text).icontains(title, autoescape=True))
        .order_by(WhatsNewReleaseCache.fetched_at.desc())
        .limit(53)
        .execution_options(yield_per=1)
    )
    evidence: dict[str, tuple[str, str]] = {}
    hit: SeriesHit | None = None
    checked = 0
    async for payload in weeks:
        checked += 1
        if checked > 52:
            return None
        for item in release_rows(payload):
            series = item.get("series")
            if (
                not isinstance(series, dict)
                or str(series.get("title")).strip().casefold() != title.casefold()
            ):
                continue
            number = str(item.get("issue_number"))
            if number not in dates or dates[number] != item.get("store_date"):
                continue
            match = re.fullmatch(
                r"https://leagueofcomicgeeks\.com/comics/series/([1-9][0-9]{0,18})/([a-zA-Z0-9_-]{1,200})",
                str(series.get("locg_url")),
            )
            if not match or str(series.get("locg_series_id")) != match[1]:
                continue
            publisher = item.get("publisher")
            try:
                parent = SeriesHit(
                    id=int(match[1]),
                    title=title,
                    slug=match[2],
                    year=series.get("start_year"),
                    publisher=publisher.get("name") if isinstance(publisher, dict) else None,
                )
            except ValueError:
                continue
            external_id = str(item.get("locg_issue_id"))
            row = base_release(item, parent, number, external_id)
            if not row or row.title.partition("#")[0].strip().casefold() != title.casefold():
                continue
            if parent.year and links.current.year_start and parent.year != links.current.year_start:
                continue
            for identity in links.identities:
                claim = series.get(f"{identity.namespace.value}_series_id")
                if claim is not None and str(claim) != identity.external_id:
                    return None
            if hit and (
                hit.id != parent.id
                or hit.slug != parent.slug
                or (hit.year and parent.year and hit.year != parent.year)
            ):
                return None
            if not hit or (not hit.year and parent.year):
                hit = parent
            proof = (external_id, dates[number])
            if evidence.setdefault(number, proof) != proof:
                return None
    if not hit:
        return None
    snapshot = json.dumps([hit.model_dump(), hit.slug, evidence], sort_keys=True)
    return hit, hashlib.sha256(snapshot.encode()).hexdigest()


async def release_index(db: AsyncSession, parent: SeriesHit, now: datetime) -> ReleaseIndex | None:
    payloads = (
        await db.scalars(
            select(WhatsNewReleaseCache.payload)
            .where(WhatsNewReleaseCache.fetched_at.between(now - DEFAULT_STALE_AFTER, now))
            .limit(9)
            .with_for_update()
        )
    ).all()
    # Never pick a winner from a truncated set of releases.
    if len(payloads) > 8:
        return None
    return ReleaseIndex(parent, [item for payload in payloads for item in release_rows(payload)])


async def release_candidate(
    db: AsyncSession, issue: IssueLinksRead, parent: SeriesHit, number: str, now: datetime
) -> tuple[dict[str, object], str] | None:
    """Read the evidence again inside the confirming transaction, not from the client."""
    index = await release_index(db, parent, now)
    if index is None or not (base := index.base(number)):
        return None
    item, slug = base
    external_id = str(item["locg_issue_id"])
    parents = await db.scalars(
        select(SeriesExternalIdentity).where(
            SeriesExternalIdentity.series_id == issue.current.series_id
        )
    )
    for identity in parents:
        other = item["series"].get(f"{identity.identity_namespace.value}_series_id")
        if other is not None and str(other) != identity.external_id:
            return None
    for claim in issue.identities:
        other = item.get(f"{claim.namespace.value}_issue_id")
        if other is not None and str(other) != claim.external_id:
            return None
    values = release_choices(item)
    evidence = json.dumps(item, sort_keys=True).encode()
    return dict(
        source="locg",
        identity_namespace="locg",
        external_id=external_id,
        title=item["title"],
        issue_number_text=number,
        store_date=values.get("store_date"),
        price=values.get("prices"),
        release_revision=hashlib.sha256(evidence).hexdigest(),
    ), slug
