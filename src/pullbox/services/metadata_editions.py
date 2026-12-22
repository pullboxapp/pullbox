"""Issue-owned selection, kept in the same transaction as its revision and origins."""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_barcodes import barcode_gtin, upc_supplement
from pullbox.models import IssueEdition as Edition
from pullbox.models import IssueEditionIdentifier as Code
from pullbox.models import IssueEditionPrice as Price
from pullbox.schemas.metadata_issue_prices import IssuePriceEntry
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

IDENTIFIER_FIELDS = {"isbn": "isbn", "upc": "upc", "gtin": "gtin", "sku": "distributor_sku"}
EDITION_LABELS = ("variant_name", "cover_type", "printing", "edition_format")
EDITION_FIELDS = frozenset((*IDENTIFIER_FIELDS.values(), "prices", *EDITION_LABELS))


def accepted_edition(snapshot: MetadataSnapshot) -> dict[str, Any]:
    return {
        origin.field: value
        for origin in snapshot.origins
        if origin.field in EDITION_FIELDS
        and (
            origin.user_override
            or origin.provider_managed
            or origin.copied_from
            or origin.source
            or (origin.field == "prices" and origin.embedded_documents == ("MetronInfo.xml",))
        )
        and (value := getattr(snapshot.values, origin.field)) is not None
    }


async def read_editions(session: AsyncSession, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    where = Edition.issue_id.in_(ids) & (Edition.edition_key == "library")
    result: dict[int, dict[str, Any]] = {}
    # An edition can have labels even without a barcode or price.
    for issue_id, scheme, literal, *labels in await session.execute(
        select(
            Edition.issue_id,
            Code.scheme,
            Code.literal,
            Edition.variant_name,
            Edition.cover_type,
            Edition.printing,
            Edition.edition_format,
        )
        .outerjoin_from(Edition, Code)
        .where(where)
    ):
        edition = result.setdefault(issue_id, {})
        if scheme is not None:
            edition[IDENTIFIER_FIELDS[scheme]] = literal
        for field, value in zip(EDITION_LABELS, labels, strict=True):
            if value is not None:
                edition[field] = value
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
    updates = []
    for key, (old, new) in changes.items():
        labels = {
            field: new.get(field) for field in EDITION_LABELS if new.get(field) != old.get(field)
        }
        if labels:
            updates.append({"id": owners[key], **labels})
    if updates:
        await session.execute(update(Edition), updates)
    codes: list[dict[str, Any]] = []
    prices: list[dict[str, Any]] = []
    for scheme, field in (*IDENTIFIER_FIELDS.items(), ("prices", "prices")):
        changed = [key for key, (old, new) in changes.items() if old.get(field) != new.get(field)]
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
            value = changes[key][1].get(field)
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
                        # There is no common normalization rule for distributor codes.
                        "normalized": value if scheme == "sku" else barcode_gtin(scheme, value),
                        "supplement": upc_supplement(value) if scheme == "upc" else None,
                    }
                )
    if codes:
        await session.execute(insert(Code), codes)
    if prices:
        await session.execute(insert(Price), prices)
