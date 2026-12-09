"""Verify one printing using fresh, source-bound reads; never treat a search hit as proof."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.edition_evidence import EditionConflictError, EditionReading, agrees, title_key
from pullbox.core.metadata_identity import MetadataSource
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus

if TYPE_CHECKING:
    from pullbox.services.metadata_discovery import MetadataSourceRegistry


def _data[T](read: MetadataFetch[T]) -> T | None:
    if read.status == SourceStatus.INCOMPATIBLE_RESPONSE:
        raise EditionConflictError
    return read.data if read.status == SourceStatus.OK else None


async def read_remote_edition(
    registry: MetadataSourceRegistry,
    source: MetadataSource,
    series_id: str,
    title: str,
    year: int,
    binding: str,
) -> EditionReading | None:
    profile = _data(await registry.series(source, series_id))
    if not profile:
        return None
    facts = [
        agrees(title_key(profile.title), title),
        agrees(profile.year_start, year),
        agrees(profile.issue_count, 1),
    ]
    cross_ids = tuple(profile.cross_identities)
    incomplete = EditionReading(profile.title, None, None, False, cross_ids)
    if source == MetadataSource.GCD_API_V2:
        # The normal GCD issue list filters out variants. Series detail includes ALL
        # active issue IDs, so a second printing cannot masquerade as a singleton.
        catalog = profile.edition_catalog
        if not catalog:
            return incomplete
        facts.extend(
            (
                agrees(profile.year_end, year),
                agrees(catalog.member_count, 1),
                agrees(catalog.publication, "collected edition"),
                agrees(catalog.binding, binding),
            )
        )
        member_id = catalog.member_id
    else:
        facts.extend(
            (
                agrees(profile.status if profile.status != "unknown" else None, "ended"),
                agrees(profile.series_type, "tpb" if binding == "trade paperback" else "hardcover"),
                agrees(profile.volume, "1"),
            )
        )
        page = _data(await registry.issues(source, series_id, page=1))
        if not page:
            return incomplete
        if page.total > 1 or len(page.results) > 1 or page.next_page is not None:
            raise EditionConflictError
        if page.truncated or page.total != 1 or len(page.results) != 1:
            return incomplete
        listed = page.results[0]
        if listed.issue_number_text.strip().casefold() not in {"1", "[nn]"}:
            raise EditionConflictError
        member_id = listed.external_id
        cross_ids += tuple(listed.cross_identities)
    if not member_id:
        return incomplete
    detail = _data(await registry.issue(source, member_id))
    if not detail:
        return EditionReading(profile.title, member_id, None, False, cross_ids)
    if (
        detail.series_external_id != series_id
        or detail.issue_number_text.strip().casefold() not in {"1", "[nn]"}
    ):
        raise EditionConflictError
    printing = detail.edition_printing
    facts.extend(
        (
            agrees(printing.base_printing if printing else None, True),
            agrees(printing.year if printing else None, year),
        )
    )
    if source == MetadataSource.GCD_API_V2:
        facts.append(agrees(printing.first_volume if printing else None, True))
    return EditionReading(
        profile.title,
        member_id,
        printing.isbn if printing else None,
        all(facts),
        (*cross_ids, *detail.cross_identities),
    )
