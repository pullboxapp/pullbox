"""Opt-in operator linking, separate from normal provider refresh and automation."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession, InteractiveOperatorUser
from pullbox.core.exceptions import ValidationError
from pullbox.core.metadata_proxy import locg_enabled, locg_route
from pullbox.providers.metadata.locg import (
    CatalogPendingError,
    CatalogPreviewError,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    SeriesHit,
)
from pullbox.services import locg_editions
from pullbox.services import series_provider_sync as sync
from pullbox.services.locg_addresses import publication_page, series_page
from pullbox.services.locg_issue_linking import check_series_issues
from pullbox.services.locg_links import (
    LinkChoice,
    available_series,
    cached_release_result,
    edition_result,
    issue_designation,
    issue_options,
    linked_parent,
    series_result,
)
from pullbox.services.locg_releases import release_series_candidate
from pullbox.services.metadata_sync import before_sync

router = APIRouter(tags=["metadata"])
LocalId = Annotated[int, Path(gt=0, lt=2**63)]
ProviderId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
Title = Annotated[str, Field(min_length=2, max_length=120)]
Kind = Literal["series", "issues"]


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    query: Title
    offset: int = Field(default=0, ge=0, le=10000)
    limit: int = Field(default=20, ge=1, le=1000)
    selected: ProviderId | None = None
    check_single: bool = False
    more_ticket: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class LinkedSeries(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    parent_id: ProviderId


class Browse(LinkedSeries):
    page: int = Field(default=1, ge=1, le=10000)


class DetailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    parent_id: ProviderId
    external_id: ProviderId


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    external_id: ProviderId
    query: Title | None = None
    edition_parent_id: ProviderId | None = None
    parent_id: ProviderId | None = None
    release_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    def choice(self, kind: Kind, local_id: int, user_id: int) -> LinkChoice:
        if (
            (kind == "issues") != bool(self.parent_id)
            or (kind == "series") != bool(self.query)
            or (self.edition_parent_id and self.release_revision)
            or (kind != "series" and self.edition_parent_id)
        ):
            raise HTTPException(422, "Select a result for this library record.")
        return LinkChoice(
            local_id,
            user_id,
            self.external_id,
            self.query,
            self.parent_id,
            self.release_revision,
            self.edition_parent_id,
        )


class Confirmation(Selection):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


def configured_discovery(request: Request) -> LocgDiscovery | None:
    """Settings and cache management remain accessible while lookups are off."""
    reader = getattr(request.app.state, "locg_discovery", None)
    return reader if isinstance(reader, LocgDiscovery) else None


def get_discovery(request: Request) -> LocgDiscovery | None:
    return configured_discovery(request) if locg_enabled() else None


def discovery(request: Request, *, allow_disabled: bool = False) -> LocgDiscovery:
    reader = configured_discovery(request) if allow_disabled else get_discovery(request)
    if reader is None:
        raise HTTPException(404, "LOCG discovery is not enabled.")
    return reader


class ResumeAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    hold: str = Field(pattern=r"^[a-f0-9]{32}$")
    confirmed: bool
    scope: Literal["metadata", "artwork"] = "metadata"


@router.post("/metadata/locg/resume")
async def resume_access(
    request: Request, body: ResumeAccess, _user: InteractiveOperatorUser
) -> dict[str, bool]:
    if not body.confirmed:
        raise HTTPException(422, "Confirm access is restored before resuming LOCG.")
    store = discovery(request, allow_disabled=True).store
    if not store:
        raise HTTPException(409, "LOCG request history is unavailable.")
    if locg_route() is None:
        raise HTTPException(409, "Enable LOCG and check its connection before resuming.")
    ledger = store.artwork if body.scope == "artwork" else store
    try:
        if not await ledger.resume(body.hold):
            raise HTTPException(409, "The LOCG pause changed. Reload Metadata settings.")
    except CatalogPreviewError as exc:
        raise HTTPException(503, str(exc)) from exc
    if queue := getattr(request.app.state, "cover_queue", None):
        queue.wake()
    return {"resumed": True}


def _edition_card(parent: SeriesHit, row: Publication) -> dict[str, object]:
    return {**edition_result(parent, row), "page_url": publication_page(str(row.id), row.slug)}


@router.post("/series/{local_id}/metadata-links/locg/search")
async def search(
    request: Request,
    local_id: LocalId,
    body: Search,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> dict[str, object]:
    return await search_cards(discovery(request), local_id, body, session)


async def search_cards(
    reader: LocgDiscovery, local_id: int, body: Search, session: DbSession
) -> dict[str, object]:
    if body.more_ticket and (body.selected or body.check_single):
        raise HTTPException(422, "Choose just one LOCG search action.")
    try:
        links = await available_series(session, local_id)
        target = await locg_editions.target(session, local_id)
        cached = (
            None
            if target.issue
            else await release_series_candidate(session, local_id, links, body.query)
        )
    except CatalogPreviewError as exc:
        raise HTTPException(409, str(exc)) from exc
    await session.rollback()
    editions = target.issue is not None
    selected = int(body.selected) if body.selected and editions else None
    if body.more_ticket:
        try:
            found = await reader.more_series(body.query, body.more_ticket)
        except LocgPausedError as exc:
            raise HTTPException(429, str(exc)) from exc
        except CatalogPreviewError as exc:
            raise HTTPException(409, str(exc)) from exc
    else:
        found = await reader.search(
            body.query,
            cached_only=bool(body.offset or body.check_single),
            series_only=not editions,
            selected=selected,
            year=links.current.year_start,
        )
    rows: list[dict[str, object]] = []
    # A continuation counts previously delivered provider cards, not the
    # temporary What's New suggestion. Never pass this UI offset upstream.
    start = body.offset
    if cached and not any(group.series.id == cached[0].id for group in found.groups):
        hit, revision = cached
        rows.append(
            {**series_result(hit), "page_url": series_page(hit), "release_revision": revision}
        )
        if body.more_ticket and start:
            start += 1
    for group in found.groups:
        if selected and group.series.id != selected:
            continue
        if body.check_single:
            if not selected or not group.publications or group.publications.more or group.editions:
                raise HTTPException(409, "Review the current LOCG edition results first.")
            try:
                page = await reader.catalog(body.query, selected, 1)
                if not page.ready_for_review or len(page.items) != 1:
                    raise CatalogPreviewError(
                        "LOCG did not verify a single primary publication. No match was made."
                    )
                reader.reviewed_edition(body.query, selected, page.items[0].id)
            except LocgPausedError as exc:
                raise HTTPException(429, str(exc)) from exc
            except CatalogPreviewError as exc:
                raise HTTPException(409, str(exc)) from exc
            rows.append(_edition_card(group.series, page.items[0]))
            continue
        card = {**series_result(group.series), "page_url": series_page(group.series)}
        if not target.edition_only:
            rows.append(card)
        if editions:
            if group.publications is None and not group.failed:
                rows.append({**card, "browse_editions": True})
            elif group.publications and not group.publications.more and not group.editions:
                rows.append({**card, "browse_editions": True, "check_single": True})
            rows.extend(_edition_card(group.series, row) for row, _ in group.editions)
    if not rows and found.notice:
        raise HTTPException(409, found.notice)
    end = start + body.limit
    return dict(
        count_ticket="" if editions or body.offset else found.count_ticket,
        more_ticket=found.more_ticket if not selected and end >= len(rows) else "",
        notice=found.notice,
        results=rows[start:end],
        outcome=dict(source="locg", next_offset=end if end < len(rows) else None),
    )


@router.post("/issues/{local_id}/metadata-links/locg/candidates")
async def candidates(
    request: Request,
    local_id: LocalId,
    body: Browse,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> dict[str, object]:
    return await candidate_cards(
        discovery(request),
        local_id,
        body,
        session,
        stepwise=request.headers.get("X-Pullbox-Catalog-Steps") == "1",
    )


async def candidate_cards(
    reader: LocgDiscovery, local_id: int, body: Browse, session: DbSession, *, stepwise: bool
) -> dict[str, object]:
    try:
        issue, parent, _ = await linked_parent(session, local_id, body.parent_id)
        if body.page == 1 and reader.store:
            cached = await cached_release_result(session, reader, parent, issue, browsing=True)
            if cached:
                await session.rollback()
                await reader.store.hit()
                row, release_slug = cached
                page_url = publication_page(str(row["external_id"]), release_slug)
                return dict(next_page=None, results=[{**row, "page_url": page_url}])
        await session.rollback()
        next_page = await reader.linked_catalog(parent, body.page, stepwise=stepwise)
        if next_page is not None:
            return dict(next_page=next_page, results=[])
        options = await issue_options(session, reader, parent, issue, local_id)
        return dict(next_page=None, results=[options.result(row) for row in options.publications])
    except CatalogPendingError as pending:
        return {"catalog_progress": pending.progress}
    except LocgPausedError as exc:
        raise HTTPException(429, str(exc)) from exc
    except (CatalogPreviewError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/issues/{local_id}/metadata-links/locg/details")
async def issue_details(
    request: Request,
    local_id: LocalId,
    body: DetailRequest,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> dict[str, object]:
    return await candidate_details(discovery(request), local_id, body, session)


async def candidate_details(
    reader: LocgDiscovery, local_id: int, body: DetailRequest, session: DbSession
) -> dict[str, object]:
    try:
        issue, parent, _ = await linked_parent(session, local_id, body.parent_id)
        number = issue_designation(issue.current)
        await session.rollback()
        details = await reader.linked_details(parent, number, body.external_id)
        return (
            details.model_dump(exclude_none=True, include={"price", "page_count", "release_date"})
            if details
            else {}
        )
    except (CatalogPreviewError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{kind}/{local_id}/metadata-links/locg/preview")
async def preview(
    request: Request,
    kind: Kind,
    local_id: LocalId,
    body: Selection,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> dict[str, object]:
    reader = discovery(request)
    try:
        return dict(await body.choice(kind, local_id, user.id).review(session, reader))
    except (CatalogPreviewError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{kind}/{local_id}/metadata-links/locg/confirm")
async def confirm(
    request: Request,
    kind: Kind,
    local_id: LocalId,
    body: Confirmation,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> dict[str, object]:
    reader = discovery(request)
    username = user.username
    queue = getattr(request.app.state, "series_sync", None) if kind == "series" else None
    background = queue is not None and request.headers.get("X-Pullbox-Series-Sync") == "background"
    try:
        parents = await sync.verified_parents(session, local_id) if background else None
        before = await before_sync(session, local_id, include_sidecars=True) if background else None
        parent = await body.choice(kind, local_id, user.id).confirm(
            session, reader, body.fingerprint
        )
        if background:
            await sync.enqueue(
                session, local_id, username, linked=True, before=before, prior_parents=parents
            )
        await session.commit()
    except sync.SyncBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            409, "This identity changed or was already linked. Review it again."
        ) from exc
    except (CatalogPreviewError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc
    result: dict[str, object] = {"source": "locg", "external_id": body.external_id}
    if background and queue is not None:
        queue.changed.set()
        return {**result, "sync_queued": True, "edition": bool(body.edition_parent_id)}
    if body.edition_parent_id:
        result["edition"] = True
        await _sync_link(request, session, local_id, username, result)
    if parent:
        result.update(
            await check_series_issues(
                session,
                reader,
                local_id,
                parent,
                stepwise=request.headers.get("X-Pullbox-Catalog-Steps") == "1",
            )
        )
        await _sync_link(request, session, local_id, username, result)
    return result


async def _sync_link(
    request: Request, db: DbSession, sid: int, username: str, result: dict[str, object]
) -> None:
    queue = getattr(request.app.state, "series_sync", None)
    if not queue or "catalog_progress" in result:
        return
    try:
        before = await before_sync(db, sid, include_sidecars=True)
        parents = await sync.verified_parents(db, sid)
        parents.pop("locg", None)
        await sync.enqueue(db, sid, username, linked=True, before=before, prior_parents=parents)
        await db.commit()
        queue.changed.set()
    except sync.SyncBusyError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/series/{local_id}/metadata-links/locg/continue")
async def continue_issue_links(
    request: Request,
    local_id: LocalId,
    body: LinkedSeries,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> dict[str, object]:
    """Recheck current ownership and eligibility before resuming a confirmed series."""
    from pullbox.models import Series

    reader = discovery(request)
    username = _user.username
    series = await session.get(Series, local_id)
    if series is None or int(body.parent_id) >= 2**63:
        raise HTTPException(409, "Check the linked LOCG series before continuing.")
    parent = SeriesHit(id=int(body.parent_id), title=series.title)
    try:
        result = await check_series_issues(
            session, reader, local_id, parent, stepwise=True, resuming=True
        )
    except LocgPausedError as exc:
        raise HTTPException(429, str(exc)) from exc
    except CatalogPreviewError as exc:
        raise HTTPException(409, str(exc)) from exc
    await _sync_link(request, session, local_id, username, result)
    return {"source": "locg", "external_id": body.parent_id, **result}
