"""Cross-page Series and Story Arc qualification on disposable libraries."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from pullbox.api.v1 import reader
from pullbox.api.v1 import series as api
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import IssueCatalogState, Series, SeriesStatus, SeriesType
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.schemas.reader import ReaderProgressUpdate
from pullbox.schemas.series import SeriesBulkUpdate
from pullbox.services.series_monitoring import BATCH_SIZE
from pullbox.ui import series_routes
from pullbox.ui.story_arc_presenters import load_story_arc_list_page
from tests.integration.metadata_identity.test_dashboard_acquisition import pending
from tests.integration.metadata_identity.test_reader_qualification import (
    _library,
    _manifest,
)
from tests.integration.metadata_identity.test_reader_qualification import _request as reader_request
from tests.unit.test_series_ui_route_branches import (
    _request,
    _user,
    configured_series_routes,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("configured_series_routes")


async def _listing(session, user, *, page=1, view="list", sort="title", q=None):
    response = await series_routes.series_list(
        _request(headers={"HX-Request": "true"} if view == "grid" else {}),
        user,
        session,
        q=q,
        status=None,
        monitored=None,
        sort=sort,
        page=page,
        per_page=25,
        partial=None,
        view_mode=view,
    )
    return response.context


async def test_both_listings_keep_reader_progress_and_review_scope_after_reconnect(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    (one, two), (first, second) = await _library(factory, tmp_path)
    originals = {path: path.read_bytes() for path in tmp_path.glob("*.cbz")}
    assert len(originals) == 2
    request = reader_request(factory, tmp_path)
    manifest = await _manifest(request, first, one)
    await reader.reader_progress(
        request,
        first.issue_id,
        ReaderProgressUpdate(
            revision=manifest.revision, page_index=4, page_count=5, completion_candidate=True
        ),
        one,
    )
    async with factory.begin() as db:
        series = await db.get(Series, manifest.reading_series_id)
        series.issue_catalog_state = IssueCatalogState.PARTIAL
        series.status = SeriesStatus.UNKNOWN
        # Both files count as owned, but the reader needs a consistent status too.
        (await db.get(Issue, second.issue_id)).status = IssueStatus.SKIPPED
        archive = StoryArc(name="Archived chapters", lifecycle=StoryArcLifecycle.ARCHIVED)
        gap = Issue(series_id=series.id, issue_number=3, status=IssueStatus.WANTED)
        db.add_all([archive, gap])
        await db.flush()
        db.add_all([pending(gap, "review-a"), pending(gap, "review-b")])
        db.add(
            IssueStoryArc(
                story_arc_id=first.story_arc_id,
                sequence_number=3,
                source_ordinal=3,
                issue_id=gap.id,
                resolution_state=StoryArcResolutionState.RESOLVED,
            )
        )
        db.add(
            IssueStoryArc(
                story_arc_id=archive.id,
                sequence_number=1,
                source_ordinal=1,
                resolution_state=StoryArcResolutionState.MISSING,
                source_series_name="Historical",
            )
        )
    await engine.dispose()

    for user, view, read_count in ((one, "list", 1), (two, "grid", 0)):
        async with factory() as db:
            result = await _listing(db, user, view=view)
            (row,) = result["series_data"]
            assert row["series"].status is SeriesStatus.UNKNOWN
            assert row["completion_pct"] is result["registry_metrics"]["completion_pct"] is None
            assert row["searchable_count"] == 0
            arcs = await load_story_arc_list_page(
                db, q=None, lifecycle=None, monitored=None, page=1, per_page=1, user_id=user.id
            )
            assert (arcs.membership_count, arcs.active_membership_count, arcs.review_count) == (
                4,
                3,
                1,
            )
            active = await load_story_arc_list_page(
                db,
                q=None,
                lifecycle=StoryArcLifecycle.ACTIVE,
                monitored=None,
                page=1,
                per_page=1,
                user_id=user.id,
            )
            (arc,) = active.items
            assert row["owned_count"] == arc.owned_count == 2
            assert row["readable_count"] == arc.readable_count == 1
            assert row["read_count"] == arc.read_count == read_count
            assert row["review_count"] == arc.review_count == 1
            assert arc.search_eligible_count == 0
            assert not (db.dirty or db.new or db.deleted)
    assert {path: path.read_bytes() for path in tmp_path.glob("*.cbz")} == originals


async def test_filtered_selection_crosses_batches_and_refuses_a_last_page_change(
    identity_probe_db,
    monkeypatch,
):
    engine, factory, _ = identity_probe_db
    actor = _user()
    bus = SimpleNamespace(emit=AsyncMock())
    monkeypatch.setattr(api, "get_event_bus", lambda: bus)
    query = " %_ "
    count = BATCH_SIZE + 1
    async with factory.begin() as db:
        series = [
            Series(title=f"%_ Book {i}", sort_title="tied", monitored=False) for i in range(count)
        ]
        series[-1].series_type = SeriesType.OMNIBUS
        other = Series(title="Not a literal match", sort_title="tied", monitored=False)
        db.add_all([*series, other])
        await db.flush()
        issues = [
            Issue(series_id=s.id, issue_number=1, status=IssueStatus.SKIPPED)
            for s in [*series, other]
        ]
        db.add_all(issues)

    ids = [s.id for s in series]
    async with factory() as db:
        selection = await series_routes.series_selection_ids(actor, db, query, None, None)
        assert json.loads(selection.body) == {"ids": ids, "total": count}
        first = await _listing(db, actor, q=query, sort="series_type")
        last = await _listing(
            db, actor, q=query, sort="series_type", view="grid", page=first["total_pages"]
        )
        assert first["series_data"][0]["series"].id == ids[-1]
        assert first["series_data"][0]["publication"].label == "Collected Edition"
        assert last["series_data"][-1]["series"].id == ids[-2]
        assert first["registry_metrics"] == last["registry_metrics"]
        # Display order and repeated selections must not duplicate changes or events.
        request = SeriesBulkUpdate(series_ids=[*reversed(ids), ids[0]], monitored=True)
        plan = await api.preview_monitoring(request, actor, db)
        assert plan.series_changes == plan.issue_changes == plan.eligible_now == count
        request.preview_token = plan.token
        assert not db.dirty

    async with factory.begin() as db:
        (await db.get(Issue, issues[-2].id)).manual_skip = True
    with pytest.raises(HTTPException) as changed:
        async with factory.begin() as db:
            await api.bulk_update_series(request, actor, db, interactive=True)
    assert changed.value.status_code == 409
    bus.emit.assert_not_awaited()

    async with factory() as db:
        assert not await db.scalar(select(Series.id).where(Series.monitored))
        assert not await db.scalar(select(Issue.id).where(Issue.status == IssueStatus.WANTED))
        preview = await api.preview_monitoring(request, actor, db)
        assert preview.issue_changes == count - 1
        request.preview_token = preview.token
        await api.bulk_update_series(request, actor, db, interactive=True)
    assert bus.emit.await_count == count - 1
    assert {call.args[0].issue_id for call in bus.emit.await_args_list} == {
        issue.id for issue in issues[:-2]
    }
    await engine.dispose()
    async with factory() as db:
        assert await db.scalar(select(func.count(Series.id)).where(Series.monitored)) == count
        assert not (await db.get(Series, other.id)).monitored
        assert (await db.get(Issue, issues[-2].id)).status == IssueStatus.SKIPPED
        assert (await db.get(Issue, issues[-1].id)).status == IssueStatus.SKIPPED
        after = await _listing(db, actor, view="grid", q=query)
        assert after["registry_metrics"]["monitored_count"] == count
        assert after["registry_metrics"]["wanted_issue_count"] == count - 1
