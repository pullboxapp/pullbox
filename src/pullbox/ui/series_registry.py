"""Batched, read-only publication labels for the Series listing."""

from dataclasses import dataclass
from itertools import batched

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.publication import publication_label
from pullbox.schemas.publication import PublicationRead
from pullbox.services.metadata_assembly import FieldPriority
from pullbox.services.metadata_baselines import MetadataBaselineConflictError
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.publication_classification import PublicationTarget, classifications
from pullbox.ui.detail_metadata import publication_labels


@dataclass(frozen=True)
class RegistryPublication:
    label: str
    description: str


def _publication(facts: PublicationRead) -> RegistryPublication:
    # Distinguish one-shots and limited runs without presenting bindings as types.
    kind = facts.publication_type
    if kind in (None, "single_issue"):
        if facts.issue_designation in ("annual", "special"):
            kind = facts.issue_designation
        else:
            kind = facts.publishing_format or kind
    label = publication_label(kind) if kind else "Unknown"
    return RegistryPublication(label, " · ".join(publication_labels(facts)) or label)


async def registry_publications(
    session: AsyncSession, targets: list[PublicationTarget]
) -> dict[int, RegistryPublication]:
    if not targets:
        return {}
    priority = FieldPriority(await read_source_policies(session))
    labels: dict[int, RegistryPublication] = {}

    async def resolve(batch: tuple[PublicationTarget, ...]) -> None:
        try:
            values = await classifications(session, batch, editor=True, priority=priority)
        except MetadataBaselineConflictError:
            # Isolate bad evidence without guessing through a possible protected blank.
            if len(batch) > 1:
                mid = len(batch) // 2
                await resolve(batch[:mid])
                await resolve(batch[mid:])
                return
            sid = batch[0].series_id
            structlog.get_logger(__name__).warning("registry_invalid_baseline", series_id=sid)
            labels[sid] = RegistryPublication("Unknown", "Review saved publication metadata")
            return
        for target, facts in zip(batch, values, strict=True):
            labels[target.series_id] = _publication(facts)

    for chunk in batched(targets, 200):
        await resolve(chunk)
    return labels
