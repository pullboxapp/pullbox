"""Issue-scoped assessment of saved cover identifiers, independent of ownership."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.models import IssueVariant as Variant
from pullbox.models import IssueVariantIdentifier as Code
from pullbox.models import IssueVariantSource as Source
from pullbox.services.variant_catalog import _NAMESPACES

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession


class Confidence(StrEnum):
    INCOMPLETE = "incomplete"
    SINGLE_SOURCE = "single_source"
    CORROBORATED = "corroborated"
    SHARED = "shared"
    CONFLICTING = "conflicting"


@dataclass(frozen=True)
class IdentifierEvidence:
    scheme: str
    normalized: str
    supplement: str | None
    sources: tuple[str, ...]
    confidence: Confidence


async def identifier_confidence(
    db: AsyncSession, iid: int
) -> dict[int, tuple[IdentifierEvidence, ...]]:
    """Recompute from the registry, including Cover A, after any regroup or unlink."""
    rows = await db.execute(
        select(Variant.id, Code)
        .join_from(Variant, Source)
        .join_from(Source, Code)
        .where(Variant.issue_id == iid)
    )
    return assess_identifiers(rows.tuples())


def assess_identifiers(
    rows: Iterable[tuple[int, Code]],
) -> dict[int, tuple[IdentifierEvidence, ...]]:
    """Compare all verified covers of one issue, never codes across unrelated issues."""
    type Key = tuple[str, str, str]
    sources: dict[tuple[int, Key], set[str]] = defaultdict(set)
    covers: dict[Key, set[int]] = defaultdict(set)
    values: dict[tuple[int, str], set[Key]] = defaultdict(set)
    partial: set[tuple[int, Key]] = set()
    for vid, code in rows:
        key = (code.scheme, code.normalized, code.supplement or "")
        sources[vid, key].add(code.source)
        if code.scheme == "upc" and not exact_cover_code(code.literal):
            partial.add((vid, key))
            continue
        covers[key].add(vid)
        values[vid, code.scheme].add(key)

    result: dict[int, list[IdentifierEvidence]] = defaultdict(list)
    for (vid, key), feeds in sorted(sources.items()):
        scheme, normalized, supplement = key
        if (vid, key) in partial:
            status = Confidence.INCOMPLETE
        elif len(values[vid, scheme]) > 1:
            status = Confidence.CONFLICTING
        elif len(covers[key]) > 1:
            status = Confidence.SHARED
        elif len({_NAMESPACES.get(feed, feed) for feed in feeds}) > 1:
            status = Confidence.CORROBORATED
        else:
            status = Confidence.SINGLE_SOURCE
        result[vid].append(
            IdentifierEvidence(scheme, normalized, supplement or None, tuple(sorted(feeds)), status)
        )
    return {vid: tuple(records) for vid, records in result.items()}
