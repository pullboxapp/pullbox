"""Optional, interactive LOCG reads. Never register a website reader for scheduled work."""

import asyncio
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    CatalogProgress,
    IssueDetails,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
)
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.services import locg_cache, locg_issue_editor
from pullbox.services.editor_observations import issue_bindings
from pullbox.services.issue_metadata_editor import custom_issue_value
from pullbox.services.metadata_assembly import missing_metadata_value
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

_LOCG = IdentityNamespace.LOCG
_DETAIL_FIELDS = ("store_date", "description", "page_count")


def eligible(snapshot: MetadataSnapshot, field: str) -> bool:
    """LOCG is a fallback, below configured providers and explicit protections."""
    prior = next((o for o in snapshot.origins if o.field == field), None)
    if prior and (prior.user_override or prior.embedded_documents):
        return False
    if any(d.startswith(f"archive:{snapshot.entity_kind}:{field}:") for d in snapshot.diagnostics):
        return False
    return missing_metadata_value(getattr(snapshot.values, field)) or bool(
        prior and prior.provider_managed and prior.copied_from == "locg"
    )


def can_supply_detail(snapshot: MetadataSnapshot, *, relationships: bool = False) -> bool:
    return any(
        eligible(snapshot, field)
        for field in (
            (*_DETAIL_FIELDS, "credits", "characters", "universes")
            if relationships
            else _DETAIL_FIELDS
        )
    )


def supplement(
    snapshot: MetadataSnapshot, fields: dict[str, object], checked: datetime
) -> MetadataSnapshot:
    values = snapshot.values.model_dump()
    origins = {o.field: o for o in snapshot.origins}
    for field, value in fields.items():
        if missing_metadata_value(value) or not eligible(snapshot, field):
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


async def catalog_date(session: AsyncSession, editor: locg_issue_editor.LocgEditor) -> date | None:
    """Only an exact issue in a current catalog can override the library date for scheduling."""
    reader = editor.reader
    if reader.has_link_catalog(editor.parent) or not reader.store:
        return reader.catalog_store_date(editor.parent, editor.number, editor.external_id)
    # A resumed job may have lost the in-memory catalog.
    dates = await locg_cache.peek_dates(
        session, editor.parent.id, {editor.external_id: editor.number}, reader.store.now()
    )
    found = dates.get(editor.external_id)
    return found[1] if found else None


@dataclass(frozen=True)
class IssueResult:
    checked: datetime
    values: dict[str, object]


def detail_values(detail: IssueDetails) -> dict[str, object]:
    """Keep edition-specific values explicit editor choices, including on cache hits."""
    choices = locg_issue_editor.locg_choices(detail)
    values = {k: custom_issue_value(k, choices[k]) for k in _DETAIL_FIELDS if k in choices}
    for field in ("credits", "characters", "universes"):
        if selected := getattr(detail, field):
            values[field] = selected
    return values


async def issue_details(
    editor: locg_issue_editor.LocgEditor,
    *,
    cache_first: bool = False,
    defer_waits: bool = False,
    cache_only: bool = False,
) -> tuple[IssueResult | None, str | None]:
    # Unreleased issues may use a fresh verified comparison, never a new request.
    try:
        async with asyncio.timeout(35):
            result = await editor.reader.editor_issue(
                editor.parent,
                editor.number,
                editor.external_id,
                editor.binding,
                linked=editor.linked,
                revalidate=not (cache_first or cache_only),
                cache_only=cache_only,
            )
    except LocgDeniedError as exc:
        if defer_waits:
            raise
        return None, str(exc)
    except LocgPausedError as exc:
        if defer_waits and exc.status not in (401, 403):
            raise
        return None, str(exc)
    except CatalogPreviewError as exc:
        return None, str(exc)
    except (OSError, RuntimeError, ValueError):
        return None, "LOCG issue details are unavailable. Try again later."
    if isinstance(result, CatalogProgress):
        return (
            None,
            "LOCG needs another catalog page. Use Fetch provider values "
            "in Edit metadata to verify this issue.",
        )
    if result is None:
        if cache_only:
            return None, None
        return None, "LOCG could not verify this issue and edition. Check the provider link."
    checked, detail = result.observation
    values = detail_values(detail)
    editor.fresh = result.observation
    editor.checked_slug = result.slug
    return IssueResult(checked, values), None
