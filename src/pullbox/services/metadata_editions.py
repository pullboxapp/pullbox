"""Issue-owned selection, kept in the same transaction as its revision and origins."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_barcodes import barcode_gtin, upc_supplement
from pullbox.models import IssueEdition as Edition
from pullbox.models import IssueEditionIdentifier as Code
from pullbox.models import IssueEditionPrice as Price
from pullbox.schemas.metadata_issue_prices import IssuePriceEntry
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

SCHEMES = ("isbn", "upc", "gtin")
EDITION_FIELDS = frozenset((*SCHEMES, "prices"))


def accepted_edition(snapshot: MetadataSnapshot) -> dict[str, Any]:
    return {
        origin.field: value
        for origin in snapshot.origins
        if origin.field in EDITION_FIELDS
        and (origin.user_override or origin.provider_managed or origin.copied_from or origin.source)
        and (value := getattr(snapshot.values, origin.field)) is not None
    }


async def read_editions(session: AsyncSession, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    where = Edition.issue_id.in_(ids) & (Edition.edition_key == "library")
    result: dict[int, dict[str, Any]] = {}
    for issue_id, scheme, literal in await session.execute(
        select(Edition.issue_id, Code.scheme, Code.literal).join_from(Edition, Code).where(where)
    ):
        result.setdefault(issue_id, {})[scheme] = literal
    for issue_id, country, amount, currency in await session.execute(
        select(Edition.issue_id, Price.country, Price.amount, Price.currency)
        .join_from(Edition, Price)
        .where(where)
        .order_by(Edition.issue_id, Price.position)
    ):
        result.setdefault(issue_id, {}).setdefault("prices", []).append(
            IssuePriceEntry(country=country, amount=amount, currency=currency)
        )
    for edition in result.values():
        if "prices" in edition:
            edition["prices"] = tuple(edition["prices"])
    return result


async def write_editions(
    session: AsyncSession, changes: Mapping[int, tuple[dict[str, Any], dict[str, Any]]]
) -> None:
    if not changes:
        return
    ids = list(changes)
    owners = dict(
        (
            await session.execute(
                select(Edition.issue_id, Edition.id)
                .where(Edition.issue_id.in_(ids), Edition.edition_key == "library")
                .with_for_update()
            )
        )
        .tuples()
        .all()
    )
    missing = [{"issue_id": key, "edition_key": "library"} for key in ids if key not in owners]
    if missing:
        owners.update(
            (
                await session.execute(
                    insert(Edition).returning(Edition.issue_id, Edition.id), missing
                )
            )
            .tuples()
            .all()
        )
    codes: list[dict[str, Any]] = []
    prices: list[dict[str, Any]] = []
    for scheme in (*SCHEMES, "prices"):
        changed = [key for key, (old, new) in changes.items() if old.get(scheme) != new.get(scheme)]
        if not changed:
            continue
        parent_ids = [owners[key] for key in changed]
        if scheme == "prices":
            await session.execute(delete(Price).where(Price.issue_edition_id.in_(parent_ids)))
        else:
            await session.execute(
                delete(Code).where(Code.issue_edition_id.in_(parent_ids), Code.scheme == scheme)
            )
        for key in changed:
            value = changes[key][1].get(scheme)
            if value is None:
                continue
            if scheme == "prices":
                prices.extend(
                    {"issue_edition_id": owners[key], "position": index, **entry.model_dump()}
                    for index, entry in enumerate(value)
                )
            else:
                codes.append(
                    {
                        "issue_edition_id": owners[key],
                        "scheme": scheme,
                        "literal": value,
                        "normalized": barcode_gtin(scheme, value),
                        "supplement": upc_supplement(value) if scheme == "upc" else None,
                    }
                )
    if codes:
        await session.execute(insert(Code), codes)
    if prices:
        await session.execute(insert(Price), prices)
