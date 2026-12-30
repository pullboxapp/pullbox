"""Shared search predicates and compact edition cues for history tables."""

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.issue import Issue
from pullbox.models.search_log import SearchLog
from pullbox.schemas.publication import PublicationFacts
from pullbox.services.history_identity import history_match as history_match
from pullbox.services.history_identity import issue_publications
from pullbox.ui.detail_metadata import publication_labels


async def issue_captions(session: AsyncSession, issues: Sequence[Issue | None]) -> dict[int, str]:
    return {
        key: edition_caption(value)
        for key, value in (await issue_publications(session, issues)).items()
    }


def edition_caption(facts: PublicationFacts) -> str:
    # Don't repeat the ordinary "Single Issue / Regular" on every row.
    return " · ".join(
        label for label in publication_labels(facts) if label not in {"Single Issue", "Regular"}
    )


def search_captions(logs: list[SearchLog]) -> dict[int, str]:
    return {
        log.id: edition_caption(PublicationFacts.model_validate(log.details["publication"]))
        for log in logs
        if (log.details or {}).get("publication")
    }
