"""Interactive LOCG issue details. Scheduled catalog checks do not fetch issue pages."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    CatalogProgress,
    IssueDetails,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    LocgProxyError,
    LocgResponseLimitError,
)
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services import locg_issue_editor
from pullbox.services.editor_observations import issue_bindings
from pullbox.services.issue_metadata_editor import custom_issue_value
from pullbox.services.locg_budget import DetailTiming, detail_timeout
from pullbox.services.metadata_assembly import eligible as eligible
from pullbox.services.metadata_assembly import supplement as supplement
from pullbox.services.metadata_edition_refresh import EditionOffer
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.services.series_sync_waits import ProviderWaitError

_LOCG = IdentityNamespace.LOCG
DETAIL_TIMEOUT = 35
_DETAIL_FIELDS = ("store_date", "description", "page_count")
# LOCG universe labels describe individual character cards, not the issue.
_RELATIONSHIPS = ("credits", "characters")
AUTOMATIC_DETAIL_FIELDS = frozenset((*_DETAIL_FIELDS, *_RELATIONSHIPS))


def can_supply_detail(snapshot: MetadataSnapshot, policies: Sequence[SourcePolicyRead]) -> bool:
    return any(eligible(snapshot, field, policies) for field in AUTOMATIC_DETAIL_FIELDS)


async def prepare_issue(
    session: AsyncSession, reader: LocgDiscovery | None, state: SeriesRefreshState
) -> locg_issue_editor.LocgEditor | None:
    issue = state.issues[0]
    if not reader or not any(ref.namespace is _LOCG for ref in issue.identities):
        return None
    bindings = await issue_bindings(session, issue.local_id, state.series.local_id)
    return await locg_issue_editor.prepare(session, reader, state, bindings)


@dataclass(frozen=True)
class IssueResult:
    checked: datetime
    values: dict[str, object]
    edition: EditionOffer | None = None
    story_title: str | None = None


async def refresh_values(
    editor: locg_issue_editor.LocgEditor,
    state: SeriesRefreshState,
    checked: datetime,
    detail: IssueDetails,
) -> IssueResult:
    choices = locg_issue_editor.locg_choices(detail)
    story_title = choices.get("title")
    release = await editor.verified_release(state)
    if release:
        values = locg_issue_editor.compatible_release_values(detail.price, release[1])
        choices.update({k: v for k, v in values.items() if k not in choices})
    elif price := locg_issue_editor.verified_dollar_price(state, detail, checked):
        choices["prices"] = price
    fields = detail_values(detail)
    # detail_values already includes an actual issue date. A feed date belongs
    # to the separately rechecked release proof, not the detail timestamp.
    for key in ("foc_date", "community_rating"):
        if key in choices:
            fields[key] = custom_issue_value(key, choices[key])
    return IssueResult(
        checked,
        fields,
        locg_issue_editor.edition_offer(detail, choices, checked),
        story_title=story_title,
    )


def detail_values(detail: IssueDetails, *, include_story_title: bool = False) -> dict[str, object]:
    """General issue facts only. Printing evidence is checked separately on refresh."""
    choices = locg_issue_editor.locg_choices(detail)
    values = {k: custom_issue_value(k, choices[k]) for k in _DETAIL_FIELDS if k in choices}
    if include_story_title and "title" in choices:
        values["title"] = choices["title"]
    # An absent story index is not a reason to schedule another detail lookup.
    for field in (*_RELATIONSHIPS, "story_titles"):
        if selected := getattr(detail, field):
            values[field] = selected
    return values


async def issue_details(
    editor: locg_issue_editor.LocgEditor,
    state: SeriesRefreshState,
    *,
    cache_first: bool = False,
    defer_waits: bool = False,
    timing: DetailTiming | None = None,
) -> tuple[IssueResult | None, str | None]:
    timing = timing or DetailTiming()
    try:
        async with detail_timeout(DETAIL_TIMEOUT, timing):
            result = await editor.reader.editor_issue(
                editor.parent,
                editor.number,
                editor.external_id,
                editor.binding,
                linked=await editor.address(),
                revalidate=not cache_first,
            )
    except LocgDeniedError as exc:
        if defer_waits:
            raise
        return None, str(exc)
    except LocgPausedError as exc:
        if defer_waits and exc.status not in (401, 403):
            raise
        timing.failure = "paused"
        return None, str(exc)
    except LocgProxyError:
        timing.failure = "configuration"
        return None, "Check the LOCG connection in Metadata settings."
    except LocgResponseLimitError as exc:
        timing.failure = "response_too_large"
        return None, str(exc)
    except CatalogPreviewError as exc:
        timing.failure = "invalid_response"
        return None, str(exc)
    except TimeoutError:
        timing.failure = "timeout"
        return None, "LOCG issue details timed out. Try again later."
    except (OSError, RuntimeError, ValueError) as exc:
        if defer_waits and isinstance(exc, OSError):
            raise ProviderWaitError(60, "LOCG", reason="temporary outage", outage=True) from exc
        timing.failure = "unavailable"
        return None, "LOCG issue details are unavailable. Try again later."
    if isinstance(result, CatalogProgress):
        timing.failure = "catalog_incomplete"
        return (
            None,
            "LOCG needs another catalog page. Use Fetch provider values "
            "in Edit metadata to verify this issue.",
        )
    if result is None:
        if timing.status in {404, 410}:
            timing.failure = "not_found"
            return None, f"LOCG returned HTTP {timing.status}. Review the issue link."
        if timing.operation == "Issue details" and timing.status == 200:
            timing.failure = "unverified_response"
            return None, "LOCG returned HTTP 200, but Pullbox could not verify the issue details."
        timing.failure = "unverified_edition"
        return None, "LOCG could not verify this issue and edition. Check the provider link."
    checked, detail = result.observation
    editor.fresh = result.observation
    editor.checked_slug = result.slug
    return await refresh_values(editor, state, checked, detail), None
