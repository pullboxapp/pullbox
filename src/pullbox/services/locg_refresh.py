"""Optional, interactive LOCG reads. Never register a website reader for scheduled work."""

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
    LocgDetailTooLargeError,
    LocgDiscovery,
    LocgPausedError,
    LocgProxyError,
)
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services import locg_issue_editor
from pullbox.services.editor_observations import issue_bindings
from pullbox.services.issue_metadata_editor import custom_issue_value
from pullbox.services.locg_budget import DetailTiming, detail_timeout
from pullbox.services.metadata_assembly import missing_metadata_value
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

_LOCG = IdentityNamespace.LOCG
DETAIL_TIMEOUT = 35
_DETAIL_FIELDS = ("store_date", "description", "page_count")
# LOCG universe labels describe individual character cards, not the issue.
_RELATIONSHIPS = ("credits", "characters")
AUTOMATIC_DETAIL_FIELDS = frozenset((*_DETAIL_FIELDS, *_RELATIONSHIPS))


def eligible(
    snapshot: MetadataSnapshot, field: str, policies: Sequence[SourcePolicyRead] = ()
) -> bool:
    """Only compete with ranked provider values, never unowned or protected data."""
    prior = next((o for o in snapshot.origins if o.field == field), None)
    if prior and (prior.user_override or prior.embedded_documents):
        return False
    if any(d.startswith(f"archive:{snapshot.entity_kind}:{field}:") for d in snapshot.diagnostics):
        return False
    if missing_metadata_value(getattr(snapshot.values, field)):
        return True
    if not prior:
        return False
    if prior.provider_managed and prior.copied_from == "locg":
        return True
    return any(p.source == prior.managed_source and p.prefers_locg(prior.domain) for p in policies)


def can_supply_detail(snapshot: MetadataSnapshot, policies: Sequence[SourcePolicyRead]) -> bool:
    return any(eligible(snapshot, field, policies) for field in AUTOMATIC_DETAIL_FIELDS)


def supplement(
    snapshot: MetadataSnapshot,
    fields: dict[str, object],
    checked: datetime,
    policies: Sequence[SourcePolicyRead] = (),
) -> MetadataSnapshot:
    values = snapshot.values.model_dump()
    origins = {o.field: o for o in snapshot.origins}
    for field, value in fields.items():
        if missing_metadata_value(value) or not eligible(snapshot, field, policies):
            continue
        values[field] = value
        origins[field] = FieldOrigin(
            field=field,
            domain=field_domain(snapshot.entity_kind, field),
            observed_at=checked,
            provider_managed=True,
            copied_from="locg",
        )
    return MetadataSnapshot.model_validate(
        {**snapshot.model_dump(), "values": values, "origins": tuple(origins.values())}
    )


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


def detail_values(detail: IssueDetails) -> dict[str, object]:
    """Keep edition-specific values explicit editor choices, including on cache hits."""
    choices = locg_issue_editor.locg_choices(detail)
    values = {k: custom_issue_value(k, choices[k]) for k in _DETAIL_FIELDS if k in choices}
    # An absent story index is not a reason to schedule another detail lookup.
    for field in (*_RELATIONSHIPS, "story_titles"):
        if selected := getattr(detail, field):
            values[field] = selected
    return values


async def issue_details(
    editor: locg_issue_editor.LocgEditor,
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
    except LocgDetailTooLargeError as exc:
        timing.failure = "response_too_large"
        return None, str(exc)
    except CatalogPreviewError as exc:
        timing.failure = "invalid_response"
        return None, str(exc)
    except TimeoutError:
        timing.failure = "timeout"
        return None, "LOCG issue details timed out. Try again later."
    except (OSError, RuntimeError, ValueError):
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
    values = detail_values(detail)
    editor.fresh = result.observation
    editor.checked_slug = result.slug
    return IssueResult(checked, values), None
