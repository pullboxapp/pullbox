"""Edition checks shared by LOCG issue linking and the Issue editor."""

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_community_rating import shared_score
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.providers.metadata.locg import Publication, SeriesHit
from pullbox.schemas.issue_metadata_links import IssueLinksRead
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


async def release_candidate(
    db: AsyncSession, issue: IssueLinksRead, parent: SeriesHit, number: str, now: datetime
) -> tuple[dict[str, object], str] | None:
    """Read the evidence again inside the confirming transaction, not from the client."""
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
    rows = [item for payload in payloads for item in release_rows(payload)]
    matches = []
    for row in rows:
        series = row.get("series")
        nested = series.get("locg_series_id") if isinstance(series, dict) else None
        if str(parent.id) not in (str(nested), str(row.get("locg_series_id"))):
            continue
        try:
            if normalize_issue_number_text(str(row.get("issue_number"))) == number:
                matches.append(row)
        except ValueError:
            continue
    # The feed lists cover variants as separate releases, often before the base issue.
    item = next((row for row in matches if "?" not in str(row.get("locg_url"))), None)
    if item is None:
        return None
    external_id = str(item.get("locg_issue_id"))
    if any(other != item for other in rows if str(other.get("locg_issue_id")) == external_id):
        return None
    hit = base_release(item, parent, number, external_id)
    if not hit or not hit.slug:
        return None
    for row in matches:
        if row == item:
            continue
        # Ignore only an explicit variant pointing back to this exact base address.
        variant = release_address(row, parent, number, external_id)
        if not variant or variant.slug != hit.slug:
            return None
    title = item["series"].get("title")
    if (
        not isinstance(title, str)
        or hit.title.partition("#")[0].strip().casefold() != title.strip().casefold()
    ):
        return None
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
        title=hit.title,
        issue_number_text=number,
        store_date=values.get("store_date"),
        price=values.get("prices"),
        release_revision=hashlib.sha256(evidence).hexdigest(),
    ), hit.slug
