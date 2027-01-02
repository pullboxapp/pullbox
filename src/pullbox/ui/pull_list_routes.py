"""Pull list UI route and context loading."""

import json
from collections.abc import Callable, Mapping
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.responses import Response

from pullbox.api.deps import AuthenticatedUser, DbSession
from pullbox.config import get_settings
from pullbox.core.events import IssueWanted, get_event_bus
from pullbox.models.series import Series
from pullbox.services.pull_list import (
    ResumeChangedError,
    confirm_resume,
    resume_impact,
)
from pullbox.services.pull_list_page import PULL_LIST_FILTERS as _PULL_LIST_FILTERS
from pullbox.services.pull_list_page import PULL_LIST_SORTS as _PULL_LIST_SORTS
from pullbox.services.pull_list_page import load_pull_list
from pullbox.services.series_interest import active_watches
from pullbox.services.whats_new_actions import local_release_series
from pullbox.ui.pull_list_attention import load_attention

router = APIRouter()

_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None


def configure_pull_list_routes(
    *,
    get_templates: _GetTemplates,
    build_context: _BuildContext,
) -> None:
    """Provide shared UI runtime dependencies from the facade module."""
    global _get_templates, _build_context
    _get_templates = get_templates
    _build_context = build_context


def _templates() -> Jinja2Templates:
    if _get_templates is None:
        msg = "pull list routes have not been configured with templates"
        raise RuntimeError(msg)
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        msg = "pull list routes have not been configured with a context builder"
        raise RuntimeError(msg)
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


@router.get("/pull-list", response_class=HTMLResponse, include_in_schema=False)
async def pull_list(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    filter: str | None = Query(None),
    search: str | None = Query(None),
    sort: str | None = Query("title"),
    page: int = Query(1, ge=1),
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
) -> Response:
    """Render the pull list page with monitored series and issue counts."""
    filter_value = filter if filter in _PULL_LIST_FILTERS else ""
    search_query = (search or "").strip()
    sort_value = sort if sort in _PULL_LIST_SORTS else "title"

    summary, total, rows = await load_pull_list(
        session,
        filter_value=filter_value,
        search_query=search_query,
        sort_value=sort_value,
        offset=(page - 1) * per_page,
        per_page=per_page,
        clamp_page=True,
        literal_search=False,
    )
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    pull_data = []
    attention = await load_attention(
        session, {r.series.id for r in rows if r.review_count or r.arc_count}
    )
    for row in rows:
        pull_data.append(
            {
                **row._asdict(),
                "attention": attention.get(row.series.id),
                "completion_pct": row.completion_pct,
            }
        )

    tracked = max(summary.monitored_series + summary.paused_series, 1)
    pull_metrics = {
        "monitored_series": summary.monitored_series,
        "paused_series": summary.paused_series,
        "wanted_series": summary.wanted_series,
        "total_wanted": summary.total_wanted,
        "downloading_series": summary.downloading_series,
        "completion_pct": summary.completion_pct,
        "wanted_ratio": min(summary.total_wanted / max(summary.monitored_issues, 1), 1.0),
        "downloading_ratio": min(summary.downloading_series / tracked, 1.0),
        "paused_ratio": min(summary.paused_series / tracked, 1.0),
    }
    pull_list_return_url = "/pull-list?" + urlencode(
        {
            "filter": filter_value,
            "search": search_query,
            "sort": sort_value,
            "page": page,
            "per_page": per_page,
        }
    )

    watch_enabled = get_settings().metadata_whats_new_actions_enabled
    watches = await active_watches(session) if watch_enabled else []
    ctx = _ctx(
        request,
        user,
        pull_data=pull_data,
        review_total=summary.review_total,
        arc_total=summary.arc_total,
        review_arc_total=summary.review_arc_total,
        pull_metrics=pull_metrics,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        filter_value=filter_value,
        search_query=search_query,
        sort=sort_value,
        pull_list_return_url=pull_list_return_url,
        watching=watches,
        watch_owners=await local_release_series(session, (w.source_series_id for w in watches)),
        whats_new_actions_enabled=watch_enabled,
    )

    if request.headers.get("HX-Request"):
        return _templates().TemplateResponse(
            request,
            "partials/pull_list_content_bundle.html",
            ctx,
        )

    return _templates().TemplateResponse(
        request,
        "pages/pull_list.html",
        ctx,
    )


@router.get("/pull-list/{series_id}/monitoring/preview", include_in_schema=False)
async def preview_pull_list_resume(
    series_id: int, user: AuthenticatedUser, session: DbSession, response: Response
) -> dict[str, str | int]:
    title = await session.scalar(
        select(Series.title).where(Series.id == series_id, Series.monitored.is_(False))
    )
    if title is None:
        raise HTTPException(409, "This series is no longer paused. Reload Pull List.")
    impact = await resume_impact(session, series_id)
    response.headers["Cache-Control"] = "no-store"
    return {
        "title": title,
        "token": impact.token,
        "new_wanted": impact.new_wanted,
        "due": impact.due,
        "future": impact.future,
        "pending": impact.pending,
    }


@router.post(
    "/pull-list/{series_id}/monitoring",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def update_pull_list_monitoring(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
    series_id: int,
    monitored: bool = Form(...),
    resume_token: str = Form("", max_length=64),
    filter: str | None = Form(None),
    search: str | None = Form(None),
    sort: str | None = Form("title"),
    page: int = Form(1),
    per_page: Annotated[int, Form(ge=1, le=100)] = 25,
) -> Response:
    """Update monitoring from the pull list and return the refreshed list fragment."""
    from pullbox.composition.services import build_domain_series_service

    wanted: list[tuple[int, int]] = []
    if monitored:
        try:
            wanted = await confirm_resume(session, series_id, resume_token)
        except ResumeChangedError:
            await session.rollback()
            message = "The series changed. Reload Pull List and review the issues before resuming."
            if request.headers.get("HX-Request"):
                return Response(
                    status_code=204,
                    headers={
                        "HX-Trigger": json.dumps(
                            {"toast": {"level": "warning", "message": message}}
                        )
                    },
                )
            raise HTTPException(409, message) from None
    else:
        series_svc = await build_domain_series_service(session)
        await series_svc.toggle_monitoring(session, series_id, False)
    await session.commit()
    for issue_id, owner_id in wanted:
        await get_event_bus().emit(IssueWanted(issue_id=issue_id, series_id=owner_id))

    return await pull_list(
        request,
        user=user,
        session=session,
        filter=filter,
        search=search,
        sort=sort,
        page=max(page, 1),
        per_page=per_page,
    )
